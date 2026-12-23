"""
스윙 매매 배치 작업 (5분 간격)
단일 20EMA 전략 + 2단계 분할 익절

SIGNAL 상태:
- 0: 대기 (포지션 없음)
- 1: 보유 (1차 익절 전)
- 2: 보유 (1차 익절 후, 잔량 보유)

배치 스케줄 (국내 기준. 미국 잡은 ET 기준으로 별도 등록):
- 08:29: ema_cache_warmup_job (EMA 캐시 워밍업)
- 08:00-15:20 5분 간격: trade_job — 단, 정규장 가드(is_market_open)를 통과한 09:00-15:30만 실제 실행
- 15:40: day_collect_job (일별 데이터 수집 — 일봉 확정 15:35 + 여유)

오케스트레이션 패턴:
- Strategy: 신호 판단만 (check_entry_signal, check_exit_signal 등)
- Entity (SwingTrade): 상태 전환 (transition_to_buy, transition_to_partial, reset_cycle 등)
- OrderExecutor: 주문 실행 (execute_buy, execute_sell — 신호 1회당 단일 주문)
- Orchestrator (이 파일): 위 세 계층을 조율
"""
import json
from dataclasses import replace as dc_replace
import logging
import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, time as dt_time
from decimal import Decimal
from zoneinfo import ZoneInfo
from app.domain.swing.indicators import TechnicalIndicators
from app.core.config import get_settings
from app.core.market_code import is_overseas
from app.core.price import to_price
from app.external.kis_api import get_target_price, get_inquire_price, get_quote_auth
from app.external import foreign_api
from app.common.database import Database
from app.exceptions import ValidationError, ExternalServiceError
from app.domain.swing.service import SwingService
from app.domain.swing.repository import SwingRepository
from app.domain.pool.entity import pool_market_of
from app.domain.pool.repository import PoolRepository
from app.domain.stock.service import StockService
from app.domain.stock.stock_data_batch import is_today_incomplete
from app.domain.trade_history import TradeHistoryService
from .order_executor import SwingOrderExecutor
from .pool_allocator import (
    BUY_ADOPTED, BUY_FAILED, BUY_FILLED, BUY_HALT, BUY_SKIPPED, BUY_UNCONFIRMED,
    BuyOutcome, EntryCandidate, run_pool_entries,
)
from .pool_state import fetch_account_snapshot, load_positions
from . import close_confirm, credit_gate, loss_guard, parking, recovery_reentry
from .trading_strategy_factory import TradingStrategyFactory
from .strategies.base_single_ema import BaseSingleEMAStrategy
from app.common.redis import Redis
from app.domain.notification.service import PushNotificationService

logger = logging.getLogger(__name__)

# ===== 시장별 정규장 시간 (로컬 타임존 기준) =====
_US_OPEN = {"open": dt_time(9, 30), "close": dt_time(16, 0), "tz": "America/New_York"}
_KR_OPEN = {"open": dt_time(9, 0), "close": dt_time(15, 30), "tz": "Asia/Seoul"}
_MARKET_OPEN_CONFIG = {
    "J":   _KR_OPEN,
    "NX":  _KR_OPEN,
    "UN":  _KR_OPEN,
    "NYS": _US_OPEN,
    "NAS": _US_OPEN,
    "AMS": _US_OPEN,
}


def is_market_open(mrkt_code: str, now: datetime = None) -> bool:
    """정규장 시간 여부 (주말 제외)

    스케줄 범위가 넓어도 프리마켓/장 마감 후에 주문이 나가지 않도록 배치 진입점에서 사용한다.
    프리마켓 시세는 거래량이 사실상 0이라 실시간 지표(OBV/accum/ATR)가 왜곡되고,
    그 상태로 낸 주문은 개장까지 대기하다 의도치 않은 가격에 체결된다.

    ⚠️ 공휴일(휴장일)은 판별하지 않는다 — 휴장일에는 시세가 전일 종가로 고정되므로
       신호가 발생할 수 있고 주문은 다음 거래일로 넘어간다. 휴장일 캘린더가 필요하면 별도 도입.
    """
    config = _MARKET_OPEN_CONFIG.get(mrkt_code, _KR_OPEN)
    tz = ZoneInfo(config["tz"])
    now = now.astimezone(tz) if now else datetime.now(tz)

    if now.weekday() >= 5:  # 토·일
        return False

    return config["open"] <= now.time() < config["close"]


def is_opening_guard(mrkt_code: str, guard_minutes: int = 10) -> bool:
    """
    개장 초기 보호 기간인지 판단

    개장 직후 호가 불균형/시초가 오버슈팅으로 인한
    장중고가 스파이크가 PEAK_PRICE를 오염시키는 것을 방지합니다.
    """
    config = _MARKET_OPEN_CONFIG.get(mrkt_code, _MARKET_OPEN_CONFIG["J"])
    tz = ZoneInfo(config["tz"])
    now = datetime.now(tz).time()

    open_dt = datetime.combine(datetime.today(), config["open"])
    guard_end = (open_dt + timedelta(minutes=guard_minutes)).time()

    return config["open"] <= now < guard_end


def _reset_cycle(swing, obv_z=None) -> None:
    """전량 청산 뒤 사이클 초기화 — 쿨다운 여부는 전략이 정한다 (단일 EMA 는 OBV 쿨다운 SIGNAL 3, 일목은 없음 → SIGNAL 0)"""
    strategy = TradingStrategyFactory.get_strategy(swing.SWING_TYPE)
    swing.reset_cycle(obv_z=obv_z, cooldown=strategy.COOLDOWN_AFTER_EXIT)


def _trading_allowed(mrkt_code: str, label: str) -> bool:
    """매매 배치 실행 가능 여부 (정규장 가드)

    cron 범위가 넓게 잡혀 있어도 장 시간 밖에는 실행하지 않는다.
    DB 세션 획득 전에 판단해 휴장 시간대의 불필요한 커넥션/쿼리도 막는다.
    """
    if is_market_open(mrkt_code):
        return True

    if get_settings().ALLOW_OFFHOURS_TRADING:
        logger.warning(f"[{label}] 정규장 시간이 아니지만 ALLOW_OFFHOURS_TRADING=true → 실행")
        return True

    logger.debug(f"[{label}] 정규장 시간 아님 → 스킵")
    return False


# ===== 동시 실행 제어 =====
# 동시에 최대 5개 종목 처리. 이 값은 병렬성 손잡이이자 **동시 DB 세션 상한**이다 —
# process_single_swing 이 슬롯마다 세션을 열고, 풀은 DB_POOL_SIZE(10)+DB_MAX_OVERFLOW(20)
# 이라 5를 배치가 쓰고 나머지를 사용자 요청이 쓴다. 올리기 전에 풀 여유부터 봐야 한다.
#
# 유량 제한은 여기가 아니라 앱키별 슬라이딩 창(rate_limiter)이 맡는다. 같은 계좌의
# 종목은 그 창이 먼저 묶으므로 이 값을 올려도 빨라지지 않고, 계좌가 다르면 창이
# 서로 독립이라 이 값이 그대로 상한이 된다.
_SEMAPHORE = asyncio.Semaphore(5)

# 배치 주기(초). scheduler.py 의 trade_job cron(minute='*/5')과 같은 값이어야 한다.
# 소요 시간이 이 값에 가까워지면 다음 트리거가 스킵된다 — APScheduler 기본값이
# max_instances=1, misfire_grace_time=1 이라 이전 실행이 안 끝나면 다음 사이클이
# 경고 한 줄만 남기고 통째로 사라진다. "느려짐"이 아니라 "매매 누락"으로 나타난다.
_CYCLE_SEC = 300
_CYCLE_WARN_RATIO = 0.5

# 배치 처리 결과. process_single_swing이 예외를 내부에서 삼키므로 gather는 항상
# 정상 반환을 받는다 — 반환값으로 구분하지 않으면 전부 실패해도 '성공'으로 집계되어
# 매매가 멈춘 사실이 모니터링에서 사라진다 (실제로 그렇게 은폐됐다).
RESULT_OK = "ok"
RESULT_SKIPPED = "skipped"   # 판단 불가로 건너뜀 (지표 캐시 없음, 시세 없음 등)
RESULT_FAILED = "failed"     # 예외 발생


async def trade_job():
    """국내 매매 신호 확인 및 실행 (5분 단위) — 국내 종목만"""
    if not _trading_allowed("J", "BATCH"):
        return

    started = asyncio.get_running_loop().time()

    db = await Database.get_session()
    try:
        swing_service = SwingService(db)
        redis_client = await Redis.get_connection()
        swing_list = await swing_service.get_active_domestic_swings()
        logger.info(f"[BATCH START] 활성 국내 스윙 수: {len(swing_list)}")
    except Exception as e:
        logger.error(f"trade_job 스윙 목록 조회 실패: {e}", exc_info=True)
        return
    finally:
        await db.close()

    pool_settings = await _load_pool_settings("KR")
    pool_candidates = defaultdict(list)
    final_batch = close_confirm.is_final_batch("J")   # 잡 시작 시각으로 한 번만 판정 (처리가 길어져도 배치 안에서 바뀌지 않게)
    tasks = [
        process_single_swing(swing_row, redis_client, pool_settings, pool_candidates, final_batch=final_batch)
        for swing_row in swing_list
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    await _run_pool_entries("BATCH", pool_settings, pool_candidates, redis_client)

    _log_batch_end("BATCH", results, asyncio.get_running_loop().time() - started)


def _log_batch_end(label: str, results, elapsed: float) -> None:
    """배치 마감 집계 + 주기 사용률 기록

    소요 시간을 남기는 이유: 동시 실행 상한(_SEMAPHORE)을 언제 올려야 하는지는
    종목 수가 아니라 '주기를 얼마나 쓰고 있는지'로 판단해야 한다. 종목당 최악
    소요는 조회 타임아웃 재시도까지 포함해 40초대이고, 주기를 넘기는 순간
    다음 사이클이 조용히 사라지므로 넘기기 전에 알아야 한다.
    """
    summary = _summarize(results)
    ratio = elapsed / _CYCLE_SEC if _CYCLE_SEC else 0
    logger.info(
        f"[{label} END] 배치 작업 완료 - "
        f"성공: {summary['ok']}, 실패: {summary['failed']}, "
        f"건너뜀: {summary['skipped']}, 총: {len(results)}, "
        f"소요: {elapsed:.1f}초 (주기의 {ratio:.0%})"
    )

    if ratio > _CYCLE_WARN_RATIO:
        logger.warning(
            f"[{label} END] 소요 {elapsed:.1f}초가 주기({_CYCLE_SEC}초)의 "
            f"{_CYCLE_WARN_RATIO:.0%}를 넘었다 — 동시 실행 상한(_SEMAPHORE={_SEMAPHORE._value}) "
            f"상향을 검토할 시점. 주기를 넘기면 다음 사이클이 스킵된다."
        )

    if summary["failed"]:
        # 전량 실패는 개별 종목 문제가 아니라 인증·유량·네트워크 장애다.
        logger.error(
            f"[{label} END] 실패 {summary['failed']}건 - "
            f"{'전 종목 실패, 외부 연동 상태 확인 필요' if summary['failed'] == len(results) else '개별 종목 로그 확인'}"
        )


def _summarize(results) -> dict:
    """배치 결과 집계

    gather(return_exceptions=True)가 돌려준 예외는 process_single_swing 바깥에서
    터진 것(세션 획득 실패 등)이므로 실패로 센다.
    """
    counts = {"ok": 0, "failed": 0, "skipped": 0}
    for r in results:
        if isinstance(r, Exception) or r == RESULT_FAILED:
            counts["failed"] += 1
        elif r == RESULT_SKIPPED:
            counts["skipped"] += 1
        else:
            counts["ok"] += 1
    return counts


async def process_single_swing(
    swing_row,
    redis_client,
    pool_settings=None,
    pool_candidates=None,
    final_batch=False,
):
    """
    개별 스윙 매매 오케스트레이터 (세마포어로 동시 실행 제어)

    Strategy(신호 판단) + Entity(상태 전환) + OrderExecutor(주문 실행) 조율

    Args:
        swing_row: SWING_TRADE 조인 결과 (USER_ID, API_KEY, SECRET_KEY 포함)
        redis_client: Redis 클라이언트
        pool_settings: 풀 매수가 켜진 {(계좌, 시장): PoolSetting}. None/비면 모든 스윙이 기존 방식(배정금)이다
        pool_candidates: 풀별 매수 후보 목록 {(계좌, 시장): [EntryCandidate]}. 풀 대상 스윙은 매수 신호가
            확정돼도 여기에 후보만 넣고 주문하지 않는다 (사이클 끝에 풀 할당기가 한도를 보고 주문한다)
        final_batch: 이번 배치가 그 시장의 마지막 배치(종가 확인 시각)인가 — close_confirm.is_final_batch 를 잡 시작에 한 번 판정한 값
    """
    async with _SEMAPHORE:
        db = await Database.get_session()
        try:
            swing_service = SwingService(db)
            swing_id = swing_row.SWING_ID
            st_code = swing_row.ST_CODE
            user_id = swing_row.USER_ID if hasattr(swing_row, 'USER_ID') else None
            swing_type = swing_row.SWING_TYPE if hasattr(swing_row, 'SWING_TYPE') else 'S'

            if not user_id:
                logger.warning(f"[SWING_ID={swing_id}] USER_ID가 없습니다. 계좌-인증키 연결을 확인하세요.")
                return RESULT_SKIPPED


            swing = await swing_service.repo.find_by_id(swing_id)
            if not swing:
                logger.warning(f"[{swing_id}] 스윙 엔티티 로드 실패")
                return RESULT_SKIPPED

            # 사이클 도중 꺼진 스윙(계좌 만료로 일괄 비활성화 등)은 판정·주문하지 않는다 — 목록은 사이클 시작 시점 것이다
            if swing.USE_YN != 'Y':
                logger.info(f"[{st_code}] 사이클 중 비활성화됨 → 건너뜀")
                return RESULT_SKIPPED

            # 전략 선택
            strategy = TradingStrategyFactory.get_strategy(swing_type)

            # === 1. 데이터 수집 ===
            mrkt_code = swing.MRKT_CODE
            _overseas = is_overseas(mrkt_code)

            cached_indicators = await strategy.get_cached_indicators(redis_client, st_code)
            if not cached_indicators:
                # SIGNAL=0이어도 HOLD_QTY>0이면 실제 포지션이 남아있다 (편입 대기 상태).
                # has_position()만 보면 이 경우를 warning으로 흘려보내 무방비 상태를 놓친다.
                if swing.has_position() or (swing.HOLD_QTY or 0) > 0:
                    # 지표가 없으면 손절/익절 판단 자체가 불가 — 포지션이 무방비로 남는다
                    logger.error(
                        f"[{st_code}] 지표 캐시 없음 + 포지션 보유(SIGNAL={swing.SIGNAL}, "
                        f"{swing.HOLD_QTY}주) → 손절/익절 평가 불가, 캐시 재생성 필요"
                    )
                else:
                    logger.warning(f"[{st_code}] 등록된 캐시 정보가 없습니다.")
                return RESULT_SKIPPED

            if _overseas:
                current_price_data = await foreign_api.get_inquire_price(
                    user_id, st_code, swing_service.db, excd=mrkt_code, account_no=swing.ACCOUNT_NO
                )
            else:
                response = await get_inquire_price(user_id, st_code, swing_service.db, account_no=swing.ACCOUNT_NO)
                current_price_data = response.get("output", {}) if isinstance(response, dict) else response
            if not current_price_data:
                logger.warning(f"[{st_code}] 현재가 조회 실패")
                return RESULT_SKIPPED

            if _overseas:
                current_price = Decimal(str(current_price_data.get("last", 0)))
                current_high = Decimal(str(current_price_data.get("high", current_price)))
                current_low = Decimal(str(current_price_data.get("low", current_price)))
                acml_vol = int(current_price_data.get("tvol", 0))
                frgn_ntby_qty = 0  # 해외 시 외국인 순매수 미제공
                prdy_vrss_vol_rate = 100.0  # 해외 시 미제공, 기본값
                # 현재가상세(HHDFS76200200)엔 현지통화 등락률 필드가 없어
                # 국장 prdy_ctrt(전일 대비율)와 동일하게 (last-base)/base 로 계산
                base_price = float(current_price_data.get("base", 0))
                prdy_ctrt = round((float(current_price) - base_price) / base_price * 100, 2) if base_price else 0.0
            else:
                current_price = Decimal(str(current_price_data.get("stck_prpr", 0)))
                current_high = Decimal(str(current_price_data.get("stck_hgpr", current_price)))
                current_low = Decimal(str(current_price_data.get("stck_lwpr", current_price)))
                acml_vol = int(current_price_data.get("acml_vol", 0))
                frgn_ntby_qty = int(current_price_data.get("frgn_ntby_qty", 0))
                prdy_vrss_vol_rate = float(current_price_data.get("prdy_vrss_vol_rate", 100))
                prdy_ctrt = float(current_price_data.get("prdy_ctrt", 0))

            # 실시간 지표 증분 계산 (base 전략 상수와 동기화)
            if strategy.ENRICH_REALTIME_INDICATORS:      # EMA/OBV 증분 지표가 필요 없는 전략(일목 등)은 건너뛴다
                cached_indicators = TechnicalIndicators.enrich_cached_indicators_with_realtime(
                    cached_indicators=cached_indicators,
                    current_price=float(current_price),
                    current_volume=acml_vol,
                    current_high=float(current_high),
                    current_low=float(current_low),
                    ema_period=BaseSingleEMAStrategy.EMA_PERIOD,
                    atr_period=14,
                    obv_lookback=BaseSingleEMAStrategy.OBV_LOOKBACK,
                    accum_ema_period=BaseSingleEMAStrategy.ACCUM_EMA_PERIOD
                )

            # 장중 5분 샘플 저장 (장중 규칙 검증용) — 실패해도 매매는 계속한다
            today_open = float(current_price_data.get("open" if _overseas else "stck_oprc", 0) or 0)
            await _store_intraday_sample(
                mrkt_code, st_code, current_price, today_open,
                current_high, current_low, acml_vol,
            )

            avg_daily_amount = cached_indicators["avg_daily_amount"]

            # === 2. 체결 미확인 주문 재확인 (신호 로직보다 우선) ===
            pending_key = f"pending_order:{swing_id}"
            pending_str = await redis_client.get(pending_key)

            if pending_str and user_id:
                entry_price = float(swing.ENTRY_PRICE) if swing.ENTRY_PRICE else 0
                hold_qty = swing.HOLD_QTY or 0
                prev_signal = swing.SIGNAL

                # 확인 전까지 신규 주문 금지 (중복 주문 방지)
                pending_result = await SwingOrderExecutor.resolve_pending_order(
                    pending=json.loads(pending_str),
                    swing_id=swing_id,
                    user_id=user_id,
                    st_code=st_code,
                    current_price=current_price,
                    current_entry_price=entry_price,
                    current_hold_qty=hold_qty,
                    db=db,
                    account_no=swing.ACCOUNT_NO,
                )

                # 포지션 보유 중 미확인 주문이 남으면 손절/익절 평가가 최대
                # MAX_PENDING_ATTEMPTS 사이클 동안 멈춘다. 주문을 방치하는 것보다
                # 포지션이 무방비인 게 위험하므로, 주문을 정리하고 이번 사이클에
                # 정상 평가로 복귀한다. (취소 실패 = 체결됐을 수 있음 → 기존대로 재확인 대기)
                resume_normal_flow = False
                # 갱신된 pending_state 를 본다 — 결과 미상 주문은 이번 조회로 주문번호를 알게 됐을 수 있고,
                # 아직 모르면(order_no 없음) 취소할 대상이 없다.
                _pending = pending_result.get("pending_state") or {}
                if _pending.get("order_no") and swing.has_position():
                    if await SwingOrderExecutor.cancel_order(
                        user_id, _pending.get("order_no"), st_code,
                        _pending.get("mrkt_code", mrkt_code), db,
                        _pending.get("ord_orgno", ""), swing.ACCOUNT_NO,
                    ):
                        # 취소 직전 체결이 있었을 수 있다 — 재조회 결과로 교체해 아래 상태 반영에 태운다
                        # (pending_state 가 없으므로 아래 Redis 정리에서 키 삭제)
                        pending_result = await SwingOrderExecutor.settle_after_cancel(
                            pending=_pending,
                            swing_id=swing_id,
                            user_id=user_id,
                            st_code=st_code,
                            current_price=current_price,
                            current_entry_price=entry_price,
                            current_hold_qty=hold_qty,
                            db=db,
                            account_no=swing.ACCOUNT_NO,
                        )
                        resume_normal_flow = True
                        logger.warning(
                            f"[{st_code}] 포지션 보유 중 미확인 주문 취소 → 손절/익절 평가 재개"
                        )

                if pending_result.get("completed"):
                    new_signal = pending_result.get("signal_on_complete", swing.SIGNAL)
                    if new_signal == 0:
                        obv_z = cached_indicators.get('realtime_obv_z', 0) if cached_indicators else 0
                        _reset_cycle(swing, obv_z=obv_z)
                        await close_confirm.record_full_exit(
                            redis_client, swing.SWING_ID, mrkt_code,
                            entry_price=entry_price, exit_price=pending_result.get("avg_price"))
                    elif new_signal == 2 and swing.SIGNAL == 1:
                        # 부분 익절 지연 체결 확인 (PEAK 유지 — transition_to_partial 참고)
                        swing.transition_to_partial(hold_qty - pending_result.get("hold_qty", hold_qty))
                    else:
                        swing.SIGNAL = new_signal
                        swing.MOD_DT = datetime.now()

                # 지연 체결이 반영됐으면 수정 시각을 갱신한다 (실보유 대조가 MOD_DT 이후 체결을 누락 후보로 본다)
                if pending_result.get("chunk_amount", 0) > 0:
                    swing.touch()

                # Entity 상태 업데이트
                if pending_result.get("entry_price"):
                    swing.ENTRY_PRICE = to_price(pending_result["entry_price"])
                if pending_result.get("hold_qty") is not None:
                    swing.HOLD_QTY = pending_result["hold_qty"]

                # 지연 체결로 포지션만 생긴 경우 PEAK 초기화 (익절 추적 기준 확보)
                # 급락 중이면 현재가가 평단가보다 낮으므로 평단가를 하한으로 둔다
                # (PEAK가 평단 아래로 잡히면 트레일링 익절 기준이 비정상적으로 낮아짐)
                if swing.has_position() and not swing.PEAK_PRICE:
                    entry_floor = float(swing.ENTRY_PRICE) if swing.ENTRY_PRICE else 0
                    swing.PEAK_PRICE = to_price(max(float(current_price), entry_floor))

                await db.flush()
                await db.commit()

                # DB commit 성공 후 Redis 정리/갱신
                if pending_result.get("pending_state"):
                    # 아직 체결 미확인 → 재확인 횟수 갱신
                    await redis_client.setex(
                        pending_key, 86400,
                        json.dumps(pending_result["pending_state"])
                    )
                else:
                    # 확인 완료(또는 추적 종료) → 다음 사이클부터 정상 신호 로직
                    await redis_client.delete(pending_key)

                # 푸쉬 알림
                if user_id and swing.SIGNAL != prev_signal:
                    _fire_trade_notification(
                        user_id, swing, prev_signal, st_code,
                        prev_hold_qty=hold_qty, current_price=float(current_price)
                    )

                # 미확인 주문을 취소한 경우에만 이어서 손절/익절 평가를 수행한다
                # (SIGNAL 1/2 상태이므로 신규 진입 로직은 타지 않는다)
                if not resume_normal_flow:
                    return

            # === 2-1. 불변식 강제: SIGNAL 0(매수대기) + HOLD_QTY>0 은 성립할 수 없다 ===
            # 신규 진입으로 처리하면 transition_to_buy가 기존 수량/평단을 덮어써 포지션이 유실된다.
            # 발생원: 계좌 보유종목 자동등록분(mapping_swing)
            #
            # 편입 기준값은 DB가 아니라 증권사다. DB의 HOLD_QTY/ENTRY_PRICE는
            # 매핑 시점 스냅샷이고 이후 갱신되지 않아 활성화까지 몇 달 묵을 수 있다.
            # 어긋난 수량으로 편입하면 과다 시 매도 주문이 매 사이클 거절되고(자가 회복 불가),
            # 과소 시 reset_cycle이 잔여 주식을 추적 밖으로 흘린다.
            if swing.is_waiting() and (swing.HOLD_QTY or 0) > 0:
                # adopt_position/clear_orphan_position이 HOLD_QTY를 덮어쓰므로 로그용으로 미리 잡는다
                _db_qty = swing.HOLD_QTY or 0
                position = await swing_service.fetch_broker_position(
                    user_id, mrkt_code, st_code, account_no=swing.ACCOUNT_NO
                )
                if position is None:
                    logger.error(
                        f"[{st_code}] SIGNAL=0 + DB {_db_qty}주 보유 + 실보유 조회 실패 "
                        f"→ 편입 보류, 이번 사이클 스킵 (다음 사이클 재시도)"
                    )
                    return

                if position["qty"] <= 0:
                    # 사용자가 증권사에서 직접 전량 매도했거나, 분할매수가 한 주도 체결된 적 없음
                    # → 잔여 수량 정보만 정리하고 SIGNAL 0 유지 (정상 매수대기로 진행)
                    logger.warning(
                        f"[{st_code}] DB {_db_qty}주 / 실보유 0주 "
                        f"→ 잔여 수량 정리, 매수대기 유지"
                    )
                    swing.clear_orphan_position()
                else:
                    try:
                        swing.adopt_position(
                            hold_qty=position["qty"],
                            entry_price=position["avg_price"],
                            current_price=float(current_price),
                        )
                    except ValidationError as e:
                        # 증권사가 qty>0인데 평단 0을 반환하는 등 — 손절/익절 기준을 세울 수 없다
                        logger.error(
                            f"[{st_code}] 포지션 편입 실패 → 이번 사이클 스킵 (수동 확인 필요): {e}"
                        )
                        return
                    logger.warning(
                        f"[{st_code}] 고아 포지션 편입: {position['qty']}주 "
                        f"@ {position['avg_price']:,.2f} (DB {_db_qty}주) "
                        f"→ SIGNAL=1 (신규 매수 차단, 손절/익절 평가로 전환)"
                    )
                # prev_signal 캡처보다 앞에 둔다 — 편입은 체결이 아니므로
                # 0→1 전환을 매수 완료 푸시로 오인해서는 안 된다 (_fire_trade_notification)

            # === 3. PEAK_PRICE 갱신 (현재가 기준, 노이즈 방지) ===
            if swing.has_position():
                swing.update_peak_price(float(current_price))

            # 변경 전 SIGNAL/수량 저장 (알림용)
            # 전량 매도 시 reset_cycle이 HOLD_QTY를 0으로 지우므로 미리 잡아둔다
            prev_signal = swing.SIGNAL
            prev_hold_qty = swing.HOLD_QTY or 0

            # 포지션이 없는 상태(대기·쿨다운)에 매도 예약이 있을 이유는 없다 — 청산 경로가 기록에 실패했거나 한 번도 지우지 못한 낡은 예약이다.
            # 새 포지션이 이것을 물려받아 첫 배치에 팔리지 않도록 보유 전에 정리한다 (포지션은 항상 대기 사이클을 거친다)
            if not swing.has_position():
                await close_confirm.discard_pending(redis_client, swing.SWING_ID)

            # === 4. SIGNAL별 오케스트레이션 ===
            outcome = None
            if swing.is_waiting():
                pool_bucket = _pool_bucket_for(swing, mrkt_code, pool_settings, pool_candidates)
                outcome = await _handle_waiting(
                    swing, strategy, redis_client, db, user_id, st_code,
                    current_price, frgn_ntby_qty, acml_vol,
                    prdy_vrss_vol_rate, prdy_ctrt,
                    cached_indicators, avg_daily_amount, mrkt_code,
                    pool_bucket=pool_bucket, final_batch=final_batch,
                )

            elif swing.has_position():
                outcome = await _handle_position(
                    swing, strategy, redis_client, db, user_id, st_code,
                    current_price, frgn_ntby_qty, acml_vol,
                    cached_indicators, mrkt_code, final_batch=final_batch
                )

            elif swing.is_cooling_down():
                _handle_cooling_down(swing, strategy, st_code, cached_indicators)
                pool_bucket = _pool_bucket_for(swing, mrkt_code, pool_settings, pool_candidates)
                await _handle_recovery(
                    swing, strategy, redis_client, user_id, st_code, current_price,
                    cached_indicators, avg_daily_amount, mrkt_code,
                    pool_bucket=pool_bucket, final_batch=final_batch)

            # === 5. 변경사항 저장 ===
            await db.flush()
            await db.commit()

            # === 5-1. 체결 미확인 주문 → 다음 사이클 재확인 대상으로 등록 (DB commit 성공 후) ===
            pending_order = getattr(swing, '_pending_order_state', None)
            if pending_order:
                await redis_client.setex(
                    f"pending_order:{swing.SWING_ID}", 86400,
                    json.dumps(pending_order)
                )
                swing._pending_order_state = None

            # === 6. 푸쉬 알림 ===
            # 실보유 대조로 상태만 맞춘 경우는 이번 사이클 체결이 아니므로 매매 푸시를 보내지 않는다
            if user_id and swing.SIGNAL != prev_signal and outcome != OUTCOME_STATE_SYNCED:
                _fire_trade_notification(
                    user_id, swing, prev_signal, st_code,
                    prev_hold_qty=prev_hold_qty, current_price=float(current_price)
                )

            return RESULT_OK

        except ExternalServiceError as e:
            # 외부 연동 실패(타임아웃·KIS 오류 응답)는 http_client 가 원인을 메시지에
            # 담아 올린 '예상된 실패'라 트레이스백이 진단에 보태는 게 없다. 한 줄로만
            # 남겨, 트레이스백이 찍혔다 = 코드 버그 로 로그만 보고 구분되게 한다.
            await db.rollback()
            logger.error(
                f"스윙 처리 실패 - 외부 연동 (SWING_ID={swing_row.SWING_ID}, ST_CODE={swing_row.ST_CODE}): {e}"
            )
            return RESULT_FAILED
        except Exception as e:
            await db.rollback()
            logger.error(
                f"스윙 처리 실패 (SWING_ID={swing_row.SWING_ID}, ST_CODE={swing_row.ST_CODE}): {e}",
                exc_info=True
            )
            return RESULT_FAILED
        finally:
            await db.close()


async def _store_intraday_sample(mrkt_code, st_code, current_price, today_open,
                                 current_high, current_low, acml_vol) -> None:
    """장중 5분 시세 샘플 저장 — 매매 세션과 분리된 세션 (실패가 매매 상태 커밋을 건드리지 않게)"""
    db = await Database.get_session()
    try:
        await StockService(db).save_intraday_sample({
            "MRKT_CODE": mrkt_code, "ST_CODE": st_code,
            "SAMPLE_DT": datetime.now().replace(second=0, microsecond=0),
            "CUR_PRICE": current_price, "OPEN_PRICE": today_open or None,
            "HIGH_PRICE": current_high, "LOW_PRICE": current_low, "ACML_VOL": acml_vol,
        })
    except Exception as e:
        logger.warning(f"[{st_code}] 장중 샘플 저장 실패 (매매는 계속): {e}")
    finally:
        await db.close()


# ==================== SIGNAL 핸들러 ====================


def _handle_cooling_down(swing, strategy, st_code: str, cached_indicators: dict):
    """
    수급 안정화 대기 (2단계)

    SIGNAL 3 (수급 이탈 대기): OBV z < COOLDOWN_OBV_EXIT → SIGNAL 4
    SIGNAL 4 (수급 재유입 대기): OBV z > COOLDOWN_OBV_REENTRY → SIGNAL 0
    """
    obv_z = cached_indicators.get('realtime_obv_z', 0)

    if swing.SIGNAL == 3:
        if obv_z < strategy.COOLDOWN_OBV_EXIT:
            swing.transition_to_reentry_waiting()
            logger.info(f"[{st_code}] 수급 이탈 확인 (OBV z={obv_z:.2f} < {strategy.COOLDOWN_OBV_EXIT}) → 재유입 대기(SIGNAL 4)")
        else:
            logger.debug(f"[{st_code}] 수급 이탈 대기 중 (OBV z={obv_z:.2f})")

    elif swing.SIGNAL == 4:
        if obv_z > strategy.COOLDOWN_OBV_REENTRY:
            swing.transition_to_waiting()
            logger.info(f"[{st_code}] 수급 재유입 확인 (OBV z={obv_z:.2f} > {strategy.COOLDOWN_OBV_REENTRY}) → 매수 대기(SIGNAL 0)")
        else:
            logger.debug(f"[{st_code}] 수급 재유입 대기 중 (OBV z={obv_z:.2f})")


async def _defer_reentry(redis_client, swing, st_code: str, mrkt_code: str, final_batch: bool) -> bool:
    """재진입 매수를 이번 배치에서는 미룰지 판정 — 직전 전량 청산 후 REENTRY_WINDOW_DAYS 일 이내이고 마지막 배치가 아니면 True

    장중에 EMA20 위로 올라 재진입했다가 종가에서 깨지는 경우(SNOW 2026-10-28)를 줄이려고, 재진입만 종가 근처에서 확정한다.
    첫 진입은 그대로 실시간이다. 마지막 청산일을 알 수 없으면(키 없음·만료) 첫 진입으로 본다.
    """
    if final_batch or not close_confirm.enabled():
        return False
    last_exit = await close_confirm.get_last_exit(redis_client, swing.SWING_ID)
    if last_exit is None:
        return False
    days = (close_confirm.trading_date(mrkt_code) - last_exit).days
    if days > close_confirm.REENTRY_WINDOW_DAYS:
        return False
    logger.info(f"[{st_code}] 재진입 신호 (직전 청산 {days}일 전) → 마지막 배치 구간에서 확정, 이번 배치는 보류")
    return True


def _pool_bucket_for(swing, mrkt_code, pool_settings, pool_candidates):
    """이 스윙의 (계좌, 시장) 풀 후보 목록 — 풀이 꺼져 있거나 설정이 없으면 None (사지 않는다)"""
    if pool_settings and pool_candidates is not None:
        key = _pool_key(swing.ACCOUNT_NO, mrkt_code)
        if key in pool_settings:
            return pool_candidates[key]
    return None


def _build_candidate(swing, strategy, user_id, st_code, mrkt_code, current_price,
                     cached_indicators, avg_daily_amount, reasons, recovery=False) -> EntryCandidate:
    """풀 매수 후보 — 신호 매수와 회복 재진입이 같은 필드·같은 확신도 계산을 쓴다"""
    realtime_adx = cached_indicators.get('realtime_adx', 0)
    realtime_obv_z = cached_indicators.get('realtime_obv_z', 0)
    calc_conviction = getattr(strategy, "calc_conviction", None)     # EMA 전용 확신도 — 없는 전략은 모두 같은 우선순위
    return EntryCandidate(
        swing_id=swing.SWING_ID, user_id=user_id, account_no=swing.ACCOUNT_NO, st_code=st_code,
        mrkt_code=mrkt_code or swing.MRKT_CODE, price=float(current_price),
        conviction=calc_conviction(realtime_adx, realtime_obv_z) if calc_conviction else 1.0,
        atr=float(cached_indicators.get('atr', 0) or 0),
        avg_daily_amount=float(avg_daily_amount or 0),
        reasons=reasons, recovery=recovery,
        initial_stop=strategy.initial_stop(float(current_price), cached_indicators),
    )


async def _entry_blocked(redis_client, swing, st_code: str, mrkt_code: str) -> bool:
    """신규 매수 차단 여부 — 연속 손실 가드 > 신용 스프레드 게이트(Q3) 순으로 확인 (신호 매수·회복 재진입 공통)

    막혀도 신호 상태(연속 확인 카운터)는 건드리지 않아서, 풀리면 같은 신호로 바로 진입한다.
    Redis·데이터 문제는 차단하지 않는다(fail-open). 청산·실보유 편입 경로는 이 함수를 지나지 않아 영향이 없다.
    """
    if loss_guard.enabled():
        try:
            banned = await loss_guard.banned_until(redis_client, swing.SWING_ID, close_confirm.trading_date(mrkt_code))
        except Exception as e:
            logger.warning(f"[{st_code}] 연속 손실 가드 상태 조회 실패 → 차단하지 않음: {e}")
            banned = None
        if banned:
            logger.info(f"[{st_code}] 매수 신호가 있으나 연속 손실 가드로 차단: {banned} 까지")
            return True

    gate = await credit_gate.check(redis_client, close_confirm.trading_date(mrkt_code))
    if not gate.allowed:
        logger.info(f"[{st_code}] 매수 신호가 있으나 신용 스프레드 게이트로 차단: {gate.reason}")
        return True
    return False


async def _handle_recovery(
    swing, strategy, redis_client, user_id, st_code, current_price,
    cached_indicators, avg_daily_amount, mrkt_code="", pool_bucket=None, final_batch=False
):
    """회복 재진입 — 청산 뒤 장기 상승 추세로 돌아오면 신호·OBV 쿨다운 없이 풀 후보로 올린다 (SIGNAL 0·3·4 에서 호출)

    판정은 recovery_reentry.decide, 가드·Q3 는 신호 매수와 같은 _entry_blocked 를 쓴다.
    쿨다운(3/4) 상태는 여기서 바꾸지 않는다 — 실제로 체결될 때 _pool_buy 가 0 을 거쳐 보유로 전환하므로,
    풀 한도·실패로 못 사면 상태가 그대로 남는다. 종가 확인 모드에서는 마지막 배치에서만 산다.
    """
    if not recovery_reentry.enabled() or not user_id or pool_bucket is None or not cached_indicators:
        return
    if close_confirm.enabled() and not final_batch:
        return
    try:
        last_exit = await close_confirm.get_last_exit(redis_client, swing.SWING_ID)
        today = close_confirm.trading_date(mrkt_code)
        if last_exit is None or not 0 <= (today - last_exit).days <= recovery_reentry.RECOVERY_WINDOW_DAYS:
            return   # 대부분의 대기 종목 — 청산 이력이 없거나 윈도우 밖이면 청산가는 읽지 않는다
        last_px = await close_confirm.get_last_exit_price(redis_client, swing.SWING_ID)
    except Exception as e:
        logger.warning(f"[{st_code}] 회복 재진입 상태 조회 실패 → 건너뜀: {e}")
        return
    decision = recovery_reentry.decide(cached_indicators, last_exit, last_px, today, current_price)
    if not decision.ok:
        logger.debug(f"[{st_code}] 회복 재진입 아님: {decision.reason}")
        return
    if await _entry_blocked(redis_client, swing, st_code, mrkt_code):
        return

    logger.info(f"[{st_code}] 회복 재진입 후보: {decision.reason}")
    pool_bucket.append(_build_candidate(
        swing, strategy, user_id, st_code, mrkt_code, current_price, cached_indicators, avg_daily_amount,
        reasons=("회복 재진입", decision.reason), recovery=True))


async def _handle_waiting(
    swing, strategy, redis_client, db, user_id, st_code,
    current_price, frgn_ntby_qty, acml_vol,
    prdy_vrss_vol_rate, prdy_ctrt,
    cached_indicators, avg_daily_amount, mrkt_code="", pool_bucket=None, final_batch=False
):
    """대기 상태 → 매수 신호 확인

    매수는 총자산 기준 풀 방식 하나뿐이다. 주문하지 않고 pool_bucket 에 후보만 모은 뒤 돌아가며,
    수량·한도는 풀 할당기가 정한다. pool_bucket 이 없으면(이 계좌·시장의 풀이 꺼짐·미설정) 사지 않는다.
    """
    entry_result = await strategy.check_entry_signal(
        redis_client=redis_client,
        swing_id=swing.SWING_ID,
        symbol=st_code,
        current_price=current_price,
        frgn_ntby_qty=frgn_ntby_qty,
        acml_vol=acml_vol,
        prdy_vrss_vol_rate=prdy_vrss_vol_rate,
        prdy_ctrt=prdy_ctrt,
        cached_indicators=cached_indicators
    )

    if not (entry_result and entry_result.get("action") == "BUY"):
        if not strategy.USES_ENTRY_FILTERS:
            return                    # 회복 재진입은 단일 EMA 의 SMA200·EMA20 규칙이라 다른 전략에는 적용하지 않는다
        # 신호가 없어도 청산 뒤 장기 추세로 복귀했으면 회복 재진입을 본다
        return await _handle_recovery(
            swing, strategy, redis_client, user_id, st_code, current_price,
            cached_indicators, avg_daily_amount, mrkt_code, pool_bucket, final_batch)

    # 종가 확인 재진입·연속 손실 가드·신용 게이트는 단일 EMA 로 검증한 필터라 그 전략에서만 쓴다 (전략 속성 USES_ENTRY_FILTERS)
    if strategy.USES_ENTRY_FILTERS:
        # 재진입은 마지막 배치(종가 근처)에서만 산다 — 신호는 장중 내내 유지되면 그때 다시 충족된다
        if await _defer_reentry(redis_client, swing, st_code, mrkt_code, final_batch):
            return

        if await _entry_blocked(redis_client, swing, st_code, mrkt_code):
            return

    if not user_id:
        logger.warning(f"[{st_code}] USER_ID 없음, 주문 실행 불가")
        return

    if pool_bucket is None:
        logger.info(f"[{st_code}] 매수 신호가 있으나 이 계좌·시장의 풀이 꺼져 있어 매수하지 않음")
        return

    pool_bucket.append(_build_candidate(
        swing, strategy, user_id, st_code, mrkt_code, current_price, cached_indicators, avg_daily_amount,
        reasons=tuple(entry_result.get("reasons", ["매수"]))))


async def _handle_position(
    swing, strategy, redis_client, db, user_id, st_code,
    current_price, frgn_ntby_qty, acml_vol,
    cached_indicators, mrkt_code="", final_batch=False
):
    """보유 상태 → 단일 청산선 판정 + (선택) 부분 익절

    청산선 하나가 손실 제한 → 본전 확보 → 이익 확정을 순서대로 수행하므로
    손절/1차 익절/2차 익절을 따로 판정하지 않는다.
    """
    entry_price = float(swing.ENTRY_PRICE) if swing.ENTRY_PRICE else 0
    hold_qty = swing.HOLD_QTY or 0
    peak_price = float(swing.PEAK_PRICE) if swing.PEAK_PRICE else 0

    if entry_price <= 0 or hold_qty <= 0:
        return

    # 1. 청산선 이탈 확인 (최우선)
    exit_result = await strategy.check_exit_signal(
        redis_client=redis_client,
        position_id=swing.SWING_ID,
        symbol=st_code,
        current_price=current_price,
        entry_price=Decimal(str(entry_price)),
        frgn_ntby_qty=frgn_ntby_qty,
        acml_vol=acml_vol,
        cached_indicators=cached_indicators,
        signal=swing.SIGNAL,
        peak_price=peak_price,
        mrkt_code=mrkt_code,        # 종가 확인 모드: 청산선 터치는 마지막 배치에서 확인하고, 장중엔 안전망만 즉시 매도
        final_batch=final_batch,
    )

    if exit_result and exit_result.get("action") == "SELL":
        return await _execute_full_sell(
            swing, redis_client, db, user_id, st_code,
            current_price, hold_qty,
            exit_result.get("reasons", ["청산"]),
            f"[{user_id} - 주식: {st_code}] 청산선 이탈 전량 매도, 사이클 종료",
            mrkt_code=mrkt_code,
            cached_indicators=cached_indicators
        )

    # 2. 부분 익절 (목표 수익률 도달 시 절반, SIGNAL 1에서 1회)
    tp_result = await strategy.check_partial_take_profit(
        symbol=st_code,
        current_price=current_price,
        entry_price=Decimal(str(entry_price)),
        signal=swing.SIGNAL,
    )

    if tp_result and tp_result.get("action") == "SELL_HALF":
        sell_qty = int(hold_qty * strategy.FIRST_PROFIT_TAKE_RATIO)

        # 1주뿐이면 절반 분할이 불가능하다. 그대로 두면 매 사이클 신호만 반복되므로
        # 전량 매도로 사이클을 종료한다.
        if sell_qty <= 0:
            return await _execute_full_sell(
                swing, redis_client, db, user_id, st_code,
                current_price, hold_qty,
                tp_result.get("reasons", ["부분익절"]) + ["잔량 1주 전량 매도"],
                f"[{user_id} - 주식: {st_code}] 잔량 1주 익절 전량 매도, 사이클 종료",
                mrkt_code=mrkt_code,
                cached_indicators=cached_indicators
            )

        return await _execute_partial_sell(
            swing, redis_client, db, user_id, st_code,
            current_price, sell_qty,
            tp_result.get("reasons", ["부분익절"]),
            f"[{user_id} - 주식: {st_code}] 부분 익절 {sell_qty}주 매도 완료",
            mrkt_code=mrkt_code
        )


# ==================== 공통 매도 헬퍼 ====================


async def _execute_partial_sell(
    swing, redis_client, db, user_id, st_code,
    current_price, sell_qty,
    reasons, success_log_msg, mrkt_code=""
):
    """1차 익절 50% 매도 실행 → Entity transition_to_partial()"""
    if not user_id:
        logger.warning(f"[{st_code}] USER_ID 없음, 매도 주문 실행 불가")
        return

    order_result = await SwingOrderExecutor.execute_sell(
        swing_id=swing.SWING_ID,
        user_id=user_id,
        st_code=st_code,
        current_price=current_price,
        target_qty=sell_qty,
        signal_on_complete=2,
        db=db,
        mrkt_code=mrkt_code,
        reasons=list(reasons),
        account_no=swing.ACCOUNT_NO,
    )

    if not order_result.get("success"):
        logger.error(f"[{st_code}] 1차 익절 매도 실패: {order_result.get('reason')}")
        # 주문 자체가 안 나간 경우(호가 실패·계좌 만료)는 실보유 대조가 필요 없다 — 만료 계좌는 대조 조회도 거절된다
        if order_result.get("reason") != "호가 조회 실패" and not order_result.get("account_expired"):
            return await _reconcile_after_sell_rejected(swing, redis_client, db, user_id, st_code, mrkt_code)
        return

    if order_result.get("unconfirmed"):
        swing._pending_order_state = order_result.get("pending_order")
        logger.warning(f"[{st_code}] 1차 익절 매도 체결 미확인 → 다음 사이클 재확인 대기")
        return

    sold_qty = order_result["qty"]

    # 일부만 체결돼도 부분 익절 완료 — SIGNAL 1에서 1회뿐이라 잔량을 다시 팔지 않는다
    swing.transition_to_partial(sold_qty)
    # PEAK를 현재가로 리셋 → 2차 익절 새로 추적
    swing.PEAK_PRICE = to_price(current_price)

    logger.info(success_log_msg)


async def _execute_full_sell(
    swing, redis_client, db, user_id, st_code,
    current_price, hold_qty,
    reasons, success_log_msg, mrkt_code="",
    cached_indicators=None
):
    """전량 매도 실행 → Entity reset_cycle(obv_z)"""
    if not user_id:
        logger.warning(f"[{st_code}] USER_ID 없음, 매도 주문 실행 불가")
        return

    order_result = await SwingOrderExecutor.execute_sell(
        swing_id=swing.SWING_ID,
        user_id=user_id,
        st_code=st_code,
        current_price=current_price,
        target_qty=hold_qty,
        signal_on_complete=0,
        db=db,
        mrkt_code=mrkt_code,
        reasons=list(reasons),
        account_no=swing.ACCOUNT_NO,
    )

    if not order_result.get("success"):
        logger.error(f"[{st_code}] 매도 실패: {order_result.get('reason')}")
        # 주문 자체가 안 나간 경우(호가 실패·계좌 만료)는 실보유 대조가 필요 없다 — 만료 계좌는 대조 조회도 거절된다
        if order_result.get("reason") != "호가 조회 실패" and not order_result.get("account_expired"):
            return await _reconcile_after_sell_rejected(swing, redis_client, db, user_id, st_code, mrkt_code)
        return

    if order_result.get("unconfirmed"):
        swing._pending_order_state = order_result.get("pending_order")
        logger.warning(f"[{st_code}] 전량 매도 체결 미확인 → 다음 사이클 재확인 대기")
        return

    sold_qty = order_result["qty"]

    if order_result["completed"]:
        obv_z = cached_indicators.get('realtime_obv_z', 0) if cached_indicators else 0
        entry_price = swing.ENTRY_PRICE   # reset_cycle 이 지우기 전에 — 연속 손실 판정용
        _reset_cycle(swing, obv_z=obv_z)
        await close_confirm.record_full_exit(
            redis_client, swing.SWING_ID, mrkt_code,
            entry_price=entry_price, exit_price=order_result.get("avg_price"))
    else:
        # 잔량은 취소됐다 — 보유만 줄이고 SIGNAL 유지. 다음 사이클 청산 판정이 잔량을 다시 판다
        swing.update_hold_qty_partial(sold_qty)

    logger.info(success_log_msg)


# ==================== 증권사 실보유 대조 (기록 누락 복구) ====================
#
# 주문 응답이 유실되면(타임아웃·5xx 후 롤백 등) 증권사에서는 체결됐는데 DB 에는 흔적이
# 없을 수 있다. 결과 미상 주문은 order_executor 가 추적하지만, 그 경로를 빠져나간
# 누락(과거 버그·증권사 앱 직접 주문 포함)은 여기서 실보유 기준으로 바로잡는다.
# 잔고 조회 비용 때문에 매 사이클이 아니라 '매도 거부 시'와 '매수 직전'에만 대조한다.

# 핸들러 반환값 — 체결 없이 상태만 실보유에 맞춘 경우. 매매 푸시(매수/매도 완료)를 보내지 않는다.
OUTCOME_STATE_SYNCED = "STATE_SYNCED"


async def _record_recovered_fills(swing, db, fills: list, side: str, max_qty: int, label: str,
                                  mrkt_code: str, user_id: str = None) -> tuple[int, float]:
    """누락 체결을 TRADE_HISTORY 에 기록 (max_qty 까지). Returns: (복구 수량, 복구 금액)"""
    trade_service = TradeHistoryService(db)
    recovered_qty, recovered_amt = 0, 0.0
    for f in fills:
        if recovered_qty >= max_qty:
            break
        qty = min(f["executed_qty"], max_qty - recovered_qty)
        price = f["avg_price"] or (f["executed_amt"] / f["executed_qty"])
        amount = qty * price
        amount_reason = await SwingOrderExecutor._amount_reason(
            swing.SWING_ID, amount, db, "투입" if side == "buy" else "회수", user_id=user_id
        )
        await trade_service.record_trade(
            swing_id=swing.SWING_ID,
            trade_type="B" if side == "buy" else "S",
            order_result={"qty": qty, "avg_price": price, "order_no": f["order_no"], "amount": amount},
            reasons=[label, "체결 복구"] + ([amount_reason] if amount_reason else []),
            mrkt_code=mrkt_code,
            trade_date=datetime.strptime(f"{f['ord_dt']}{str(f['ord_tmd']).zfill(6)}", "%Y%m%d%H%M%S"),
        )
        recovered_qty += qty
        recovered_amt += amount
    return recovered_qty, recovered_amt


async def _reconcile_after_sell_rejected(swing, redis_client, db, user_id, st_code, mrkt_code) -> str | None:
    """매도 거부 시 실보유 대조 → 기록 누락 매도 복구

    DB 가 실보유보다 많은 수량을 들고 있으면 매도가 매 사이클 거부되고(자가 회복 불가)
    목록은 '보유 없음'인데 확정 손익(TRADE_HISTORY)이 비어 손실이 요약에서 빠진다.
    """
    position = await SwingService(db).fetch_broker_position(
        user_id, mrkt_code, st_code, account_no=swing.ACCOUNT_NO
    )
    if position is None:
        return None
    db_qty = swing.HOLD_QTY or 0
    missing_qty = db_qty - position["qty"]
    if missing_qty <= 0:
        return None  # 수량은 맞다 — 거부 사유는 다른 데 있다

    since = swing.MOD_DT or swing.REG_DT
    fills = await SwingOrderExecutor.find_unrecorded_fills(
        user_id, st_code, mrkt_code, "sell", since, db, swing.ACCOUNT_NO
    )
    if fills is None:
        logger.error(f"[{st_code}] DB {db_qty}주 / 실보유 {position['qty']}주 불일치, 체결내역 조회 실패 → 다음 사이클 재시도")
        return None

    fully_sold = position["qty"] <= 0
    recovered_qty, recovered_amt = await _record_recovered_fills(
        swing, db, fills, "sell", missing_qty, "전량 매도" if fully_sold else "부분 매도", mrkt_code, user_id
    )
    if recovered_amt > 0:
        swing.touch()
    if fully_sold:
        entry_price = swing.ENTRY_PRICE   # reset_cycle 이 지우기 전에 — 연속 손실 판정용
        _reset_cycle(swing)
        # 체결내역을 일부만 찾았거나 없으면 청산가를 신뢰할 수 없다 → 연속 손실 횟수는 그대로 둔다
        exit_price = recovered_amt / recovered_qty if recovered_qty >= missing_qty > 0 else None
        await close_confirm.record_full_exit(
            redis_client, swing.SWING_ID, mrkt_code, entry_price=entry_price, exit_price=exit_price)
    else:
        swing.update_hold_qty_partial(missing_qty)

    logger.warning(
        f"[{st_code}] 기록 누락 매도 복구: DB {db_qty}주 → 실보유 {position['qty']}주, "
        f"체결내역 {recovered_qty}주 {recovered_amt:,.2f} 기록"
        + (" → 사이클 종료(SIGNAL 3)" if fully_sold else "")
    )
    if recovered_qty < missing_qty:
        # 결정: 가짜 체결을 만들지 않는다 — 이력 없이 수량만 실보유에 맞춘다
        logger.error(
            f"[{st_code}] 누락 매도 {missing_qty - recovered_qty}주의 체결내역을 찾지 못함 "
            f"(since {since}) → 거래 내역 없이 수량만 정리 (수동 확인 필요)"
        )
    return OUTCOME_STATE_SYNCED


async def _adopt_before_buy(swing, db, user_id, st_code, mrkt_code, current_price) -> str | bool:
    """매수 직전 실보유 확인 — 이미 보유 중이면 신규 매수 대신 편입

    매수 체결 기록이 누락되면 DB 는 SIGNAL 0·0주로 남아 다음 신호에 한 번 더 매수한다(중복 매수).

    Returns:
        True — 실보유 없음, 매수 진행
        False — 실보유 확인 실패, 이번 사이클 매수 보류
        OUTCOME_STATE_SYNCED — 편입 완료, 매수하지 않음
    """
    position = await SwingService(db).fetch_broker_position(
        user_id, mrkt_code, st_code, account_no=swing.ACCOUNT_NO
    )
    if position is None:
        logger.warning(f"[{st_code}] 매수 전 실보유 확인 실패 → 이번 사이클 매수 보류 (중복 매수 방지)")
        return False
    if position["qty"] <= 0:
        return True

    since = swing.MOD_DT or swing.REG_DT  # adopt_position 이 MOD_DT 를 갱신하기 전에 잡는다

    # 편입을 먼저 한다 — 이력을 먼저 쓰고 편입이 실패하면 이력·자금 차감만 커밋되고 SIGNAL 0 이 남는다
    try:
        swing.adopt_position(
            hold_qty=position["qty"],
            entry_price=position["avg_price"],
            current_price=float(current_price),
        )
    except ValidationError as e:
        logger.error(f"[{st_code}] 매수 전 실보유 {position['qty']}주 발견, 편입 실패 → 매수 보류 (수동 확인 필요): {e}")
        return False

    fills = await SwingOrderExecutor.find_unrecorded_fills(
        user_id, st_code, mrkt_code, "buy", since, db, swing.ACCOUNT_NO
    )
    recovered_qty, recovered_amt = (0, 0.0)
    if fills:
        recovered_qty, recovered_amt = await _record_recovered_fills(
            swing, db, fills, "buy", position["qty"], "매수", mrkt_code, user_id
        )
        swing.touch()
    # 체결내역에 없으면(또는 조회 실패) 외부(증권사 앱) 매수로 본다 — /list 자동등록과 같이 이력 없이 편입

    logger.warning(
        f"[{st_code}] 매수 전 실보유 {position['qty']}주 발견 → 신규 매수 대신 편입 (SIGNAL 1), "
        f"누락 체결 {recovered_qty}주 {recovered_amt:,.2f} 기록"
    )
    return OUTCOME_STATE_SYNCED


# ==================== 풀 매수 (계좌 × 시장 단위 총자산 공유) ====================


def _pool_key(account_no: str, mrkt_code: str) -> tuple:
    """풀 키 — 스윙의 시장코드(J/NX/UN/NYS/NAS/AMS)를 KR/US 로 묶는다"""
    return (account_no, pool_market_of(mrkt_code))


async def _load_pool_settings(market: str) -> dict:
    """풀 매수가 켜진 {(계좌, 시장): PoolSetting} — 읽지 못하면 빈 값

    빈 값이면 이번 사이클은 어느 스윙도 사지 않는다 (청산은 풀과 무관하게 계속된다).
    """
    db = await Database.get_session()
    try:
        active = await PoolRepository(db).find_all_active()
        return {(s.ACCOUNT_NO, s.MARKET): s for s in active if s.MARKET == market}
    except Exception as e:
        logger.error(f"풀 설정 조회 실패 → 이번 사이클 매수 없음: {e}", exc_info=True)
        return {}
    finally:
        await db.close()


async def _pool_buy(c: EntryCandidate, qty: int, redis_client, equity: float = None,
                    before_order=None) -> BuyOutcome:
    """풀 할당기가 정한 수량으로 실제 매수 — 기존 매수 경로(_handle_waiting 꼬리)와 같은 순서

    실보유 확인·편입 → (before_order) → 주문·체결 확인(이력 저장) → SIGNAL 0→1 → 커밋 → (미확인이면) Redis → 푸시.

    before_order: 주문 직전에 부르는 게이트 — 파킹 ETF 해제처럼 '사기로 확정된 뒤에만 해야 하는 일'을 맡는다.
    None 을 돌려주면 주문을 낸다. BuyOutcome 을 돌려주면 그 결과로 끝낸다(주문 안 함).
    스윙 상태 확인·편입 판단 뒤에 부르므로, 어차피 사지 않을 후보 때문에 파킹 ETF를 팔지 않는다.
    """
    db = await Database.get_session()
    order_placed = False
    swing = None
    origin_signal = None
    try:
        swing = await SwingService(db).repo.find_by_id(c.swing_id)
        # 후보를 모은 뒤 상태가 바뀌었을 수 있다 (사용 중지·다른 처리의 체결) — 이미 달라졌으면 사지 않는다
        # 회복 재진입은 쿨다운(3/4) 중에도 산다 — 아래에서 메모리상 0 으로 돌린 뒤 체결 시 보유(1)로 전환하고,
        # 실패하면 rollback 으로 쿨다운 상태가 그대로 남는다
        buyable = swing is not None and (swing.is_waiting() or (c.recovery and swing.is_cooling_down()))
        if swing is None or swing.USE_YN != 'Y' or not buyable or (swing.HOLD_QTY or 0) > 0:
            logger.warning(f"[{c.st_code}] 풀 매수 직전 스윙 상태가 바뀜 → 매수 안 함")
            return BuyOutcome(BUY_SKIPPED)
        origin_signal = swing.SIGNAL
        if c.recovery and swing.is_cooling_down():
            swing.SIGNAL = 0

        current_price = Decimal(str(c.price))
        proceed = await _adopt_before_buy(swing, db, c.user_id, c.st_code, c.mrkt_code, current_price)
        if proceed == OUTCOME_STATE_SYNCED:
            await db.flush()
            await db.commit()     # 편입은 체결이 아니므로 매수 완료 푸시를 보내지 않는다
            return BuyOutcome(BUY_ADOPTED, swing.HOLD_QTY or 0, float(swing.ENTRY_PRICE or c.price))
        if proceed is not True:
            await db.rollback()
            return BuyOutcome(BUY_FAILED)

        if before_order is not None:
            gate = await before_order()
            if gate is not None:
                await db.rollback()
                return gate

        prev_signal, prev_hold_qty = swing.SIGNAL, swing.HOLD_QTY or 0
        # execute_buy 안에서 주문이 나간 뒤(체결 확인 조회·이력 저장)에 예외가 날 수 있고 그때는 체결됐을 수 있다.
        # 호출 시작부터 '주문이 나갔을 수 있음'으로 본다 — 주문 전에 실패했다면 이번 사이클에 현금을 예약만 하고
        # 끝나 보수적이고, 실제 체결을 '실패'로 알리면 같은 사이클의 다음 후보가 같은 현금을 또 쓴다.
        order_placed = True
        order_result = await SwingOrderExecutor.execute_buy(
            swing_id=swing.SWING_ID, user_id=c.user_id, st_code=c.st_code, current_price=current_price,
            qty=qty, signal_on_complete=1, db=db, mrkt_code=c.mrkt_code,
            reasons=list(c.reasons), account_no=swing.ACCOUNT_NO, equity=equity,
        )
        if not order_result.get("success"):
            if order_result.get("account_expired"):
                # 계좌의 스윙은 이미 모두 비활성화됐다 (account_expiry) — 에러가 아니라 정상 종료 경로
                logger.warning(f"[{c.st_code}] 모의투자 만료 계좌 → 매수 중단")
            else:
                logger.error(f"[{c.st_code}] 풀 매수 실패: {order_result.get('reason')}")
            await db.rollback()
            return BuyOutcome(BUY_FAILED)

        if order_result.get("unconfirmed"):
            # 주문은 나갔으나 체결 미확인 — 상태·이력 반영 없이 다음 사이클에 재확인 (중복 주문 방지)
            swing.SIGNAL = origin_signal   # 회복 재진입이 메모리에서 푼 쿨다운을 되돌린다 — 체결되면 지연 체결 확인이 1로 전환한다
            await db.commit()
            await redis_client.setex(f"pending_order:{swing.SWING_ID}", 86400,
                                     json.dumps(order_result.get("pending_order")))
            logger.warning(f"[{c.st_code}] 풀 매수 주문 체결 미확인 → 다음 사이클 재확인 대기")
            return BuyOutcome(BUY_UNCONFIRMED)

        avg_price = order_result.get("avg_price", c.price)
        filled_qty = order_result.get("qty", 0)
        # 일부만 체결돼도 진입 완료 — 진입은 1회뿐이라 잔량을 다시 사지 않는다
        swing.transition_to_buy(avg_price, filled_qty, c.price)
        await close_confirm.discard_pending(redis_client, swing.SWING_ID)
        await db.flush()
        await db.commit()
        _fire_trade_notification(c.user_id, swing, prev_signal, c.st_code,
                                 prev_hold_qty=prev_hold_qty, current_price=c.price)
        return BuyOutcome(BUY_FILLED, filled_qty, avg_price)

    except Exception as e:
        await db.rollback()
        if order_placed:
            # 주문이 나갔을 수 있는데 체결 확인·상태 반영이 실패 — 체결됐을 수 있으니 '돈을 안 썼다'고 알리지 않는다.
            # 다음 사이클의 _adopt_before_buy 가 실보유를 보고 편입한다.
            logger.error(f"[{c.st_code}] 풀 매수 주문 중/후 오류 → 체결 미확인으로 처리: {e}", exc_info=True)
            if c.recovery and origin_signal in (3, 4) and swing is not None:
                # 쿨다운 상태로 남으면 실보유가 있어도 편입(SIGNAL 0 + HOLD_QTY>0 대조·매수 직전 편입)이 돌지 않아 포지션이 방치된다.
                # 대기(0)로 저장해 일반 경로의 실보유 편입이 받게 한다 (일반 매수 실패와 같은 상태)
                try:
                    swing.SIGNAL = 0
                    swing.touch()
                    await db.commit()
                except Exception as e2:
                    await db.rollback()
                    logger.error(f"[{c.st_code}] 회복 재진입 실패 후 대기 상태 저장 실패: {e2}")
            return BuyOutcome(BUY_UNCONFIRMED)
        logger.error(f"[{c.st_code}] 풀 매수 처리 실패: {e}", exc_info=True)
        return BuyOutcome(BUY_FAILED)
    finally:
        await db.close()


async def _run_pool_entries(label: str, pool_settings: dict, pool_candidates: dict, redis_client) -> None:
    """청산이 모두 끝난 뒤 풀별로 총자산·현금을 읽고 후보를 주문한다

    스냅샷을 이 시점에 읽는 이유: 같은 사이클에서 난 매도대금과 청산 후 보유 수가 반영돼야 한다.
    총자산을 읽지 못하면 그 풀은 이번 사이클 매수를 건너뛴다 (신호 상태는 유지되어 다음 사이클에 재시도).
    """
    for key, candidates in pool_candidates.items():
        if not candidates or key not in pool_settings:
            continue
        account_no, market = key
        setting = pool_settings[key]
        user_id = candidates[0].user_id
        db = await Database.get_session()
        lock_token = None
        try:
            if setting.parking_enabled():
                # 파킹 버튼과 같은 풀을 동시에 건드리지 않는다 — 버튼 처리 중이면 이번 사이클만 보류 (다음 사이클 재평가)
                lock_token = await parking.acquire_pool_lock(redis_client, account_no, market)
                if lock_token is None:
                    logger.warning(f"[{label}] 풀 {market} 파킹 처리 중 → 매수 후보 {len(candidates)}건 보류")
                    continue

            snapshot = await fetch_account_snapshot(user_id, db, account_no, market)
            if snapshot is None:
                logger.warning(f"[{label}] 풀 {market} 계좌 상태를 읽지 못해 매수 후보 {len(candidates)}건 보류")
                continue
            positions = await load_positions(SwingRepository(db), redis_client, account_no, market)

            # 파킹 ETF 평가금은 총자산에 이미 들어 있고, 매수 가능 금액만 현금 + 파킹 평가금으로 본다
            # (모자란 현금은 buy 에서 파킹 ETF를 팔아 만든다). 파킹을 읽지 못하면 0 — 매수 가능 금액을 늘리지 않는다.
            equity = snapshot.equity
            if setting.parking_enabled():
                park_value = await parking.fetch_park_value(user_id, db, account_no, setting)
                snapshot = dc_replace(snapshot, cash=min(snapshot.cash + park_value, snapshot.equity))

            async def buy(c, qty):
                before_order = None
                if setting.parking_enabled():
                    async def before_order():
                        # 긴 사이클에서 락이 만료돼 파킹 버튼이 끼어들지 않도록 후보마다 연장한다
                        await parking.refresh_pool_lock(redis_client, account_no, market, lock_token)
                        ensured = await parking.ensure_cash(
                            user_id, db, setting, parking.buy_cash_needed(qty, c.price), redis_client)
                        if ensured.ok:
                            return None
                        logger.warning(f"[{c.st_code}] 파킹 해제로 매수 현금을 만들지 못해 이번 매수 보류: {ensured.message}")
                        # 모자란 것은 이 후보만 건너뛴다(실패 아님) / 해제 결과를 모르면 사이클 중단 / 그 외는 실패
                        return BuyOutcome({parking.ENSURE_INSUFFICIENT: BUY_SKIPPED,
                                           parking.ENSURE_HALT: BUY_HALT}.get(ensured.kind, BUY_FAILED))
                return await _pool_buy(c, qty, redis_client, equity=equity, before_order=before_order)

            result = await run_pool_entries(setting, candidates, snapshot, positions, buy)
            logger.info(
                f"[{label}] 풀 {market} 매수 완료 - 후보 {len(candidates)} · 시도 {result.attempted} · "
                f"체결 {result.filled} · 보류 {dict(result.skipped)} · "
                f"총자산 {snapshot.equity:,.0f} · 매수가능 {snapshot.cash:,.0f} · 보유 {len(positions)}종목"
            )
        except Exception as e:
            logger.error(f"[{label}] 풀 {market} 매수 처리 실패: {e}", exc_info=True)
        finally:
            try:
                if lock_token is not None:
                    await parking.release_pool_lock(redis_client, account_no, market, lock_token)
            except Exception as e:
                # Redis 오류로 락 해제가 실패해도 배치를 멈추지 않는다 — 락은 TTL 로 풀린다
                logger.error(f"[{label}] 풀 {market} 락 해제 실패(TTL 로 해제됨): {e}")
            await db.close()


# ==================== 기타 배치 작업 ====================


# STOCK_DAY_HISTORY 의 OHLCV 컬럼은 전부 NOT NULL 이다(stock/entity.py). 저장을 잡당 1회로
# 모은 뒤에는 불량 행 하나가 그날 INSERT 전체를 롤백시키므로, 행을 만드는 시점에 걸러낸다.
_REQUIRED_HISTORY_FIELDS = (
    "STCK_BSOP_DATE", "STCK_OPRC", "STCK_HGPR", "STCK_LWPR", "STCK_CLPR", "ACML_VOL",
)


async def _store_collected_rows(stock_service: StockService, results: list, tag: str) -> None:
    """수집 결과를 한 번에 저장하고 집계를 남긴다 (국내·미국 공통)

    종목별로 저장하지 않는 이유: 코루틴들이 잡의 AsyncSession 을 공유하므로 각자 commit 하면,
    한쪽의 commit 이 MySQL 왕복에서 await 로 멈춘 사이 다른 쪽이 같은 트랜잭션 상태를 바꿔
    세션이 깨진다 (IllegalStateChangeError — 2026-09-18 06:40 운영 장애).
    저장 주체를 잡 한 곳으로 모으면 경합 자체가 성립하지 않고, 5종목 쓰기가 한 트랜잭션에
    뒤섞여 한쪽 롤백이 다른 쪽 행을 지우던 문제도 함께 사라진다.

    저장 실패를 삼키는 이유: 여기서 예외를 올리면 잡의 except 가 받아 같은 내용을 두 번
    기록할 뿐이고, 이미 수집은 끝난 상태라 되돌릴 것도 없다. 다음 날 재적재로 복구된다.
    """
    rows = [r for r in results if isinstance(r, dict)]
    failed = sum(1 for r in results if isinstance(r, Exception))
    skipped = len(results) - len(rows) - failed

    saved = 0
    if rows:
        try:
            saved = await stock_service.save_history_bulk(rows)
        except Exception as e:
            logger.error(f"{tag} 일별 데이터 저장 실패 ({len(rows)}건): {e}", exc_info=True)

    logger.info(
        f"{tag} 데이터 수집 완료 - "
        f"수집: {len(rows)}, 저장: {saved}, 실패: {failed}, 건너뜀: {skipped}, 총: {len(results)}"
    )


async def day_collect_job():
    """
    국내 일별 데이터 수집 (일봉 확정 15:35 + 여유 → 15:40 KST 실행)

    작업: 국내 활성 스윙의 당일 OHLCV 데이터 수집
    병렬 처리: 최대 5개 종목 동시 실행
    """
    if is_today_incomplete("J"):
        # 여기 걸리면 그날 OHLCV가 통째로 비고 재시도도 없다 (다음 워밍업 지표까지 오염)
        logger.error("[DAY COLLECT KR] 세션 미완료 상태에서 수집 잡 실행 → 전 종목 스킵. 스케줄 확인 필요")
        return

    # 배치는 로그인 세션이 없으므로 시세 조회에 쓸 인증키 소유자를 환경변수로 지정한다
    user_id = get_settings().BATCH_USER_ID
    if not user_id:
        logger.error("[DAY COLLECT KR] BATCH_USER_ID 미설정 - 잡 중단")
        return

    logger.info("[DAY COLLECT KR] 국내 데이터 수집 시작")
    db = await Database.get_session()

    try:
        stock_service = StockService(db)

        # 시세 토큰은 잡 진입 시 한 번만 해석한다. 종목마다 해석하면 gather로
        # 동시 실행되는 코루틴들이 공유 AsyncSession에 SELECT를 몰아넣는다
        # (저장은 _store_collected_rows 가 잡 끝에서 1회만 수행한다).
        access_data = await get_quote_auth(user_id, db)

        data_target_stocks = await stock_service.get_data_target_stocks(overseas=False)
        logger.info(f"[DAY COLLECT KR] 데이터 수집 대상 종목 수: {len(data_target_stocks)}")

        # 병렬 처리: asyncio.gather로 모든 종목 동시 실행
        tasks = [
            collect_single_stock(stock, stock_service, user_id, access_data)
            for stock in data_target_stocks
        ]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 저장은 여기서 단 한 번. 종목별 commit 이 공유 세션을 깨뜨리던 경로를 없앤다.
        await _store_collected_rows(stock_service, results, "[DAY COLLECT KR]")

    except Exception as e:
        logger.error(f"[DAY COLLECT KR] day_collect_job 실패: {e}", exc_info=True)
    finally:
        await db.close()


async def us_day_collect_job():
    """
    미국 일별 데이터 수집 (일봉 확정 16:35 ET + 여유 → 16:40 ET 실행)

    작업: 해외 활성 스윙의 당일 OHLCV 데이터 수집
    병렬 처리: 최대 5개 종목 동시 실행
    """
    if is_today_incomplete("NAS"):
        logger.error("[DAY COLLECT US] 세션 미완료 상태에서 수집 잡 실행 → 전 종목 스킵. 스케줄 확인 필요")
        return

    user_id = get_settings().BATCH_USER_ID
    if not user_id:
        logger.error("[DAY COLLECT US] BATCH_USER_ID 미설정 - 잡 중단")
        return

    logger.info("[DAY COLLECT US] 미국 데이터 수집 시작")
    db = await Database.get_session()

    try:
        stock_service = StockService(db)

        # 국내 잡과 동일 — 토큰 1회 해석 후 종목별로 전달 (공유 세션 동시 접근 방지)
        access_data = await get_quote_auth(user_id, db)

        data_target_stocks = await stock_service.get_data_target_stocks(overseas=True)
        logger.info(f"[DAY COLLECT US] 데이터 수집 대상 종목 수: {len(data_target_stocks)}")

        tasks = [
            collect_single_stock(stock, stock_service, user_id, access_data)
            for stock in data_target_stocks
        ]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 국내 잡과 동일 — 수집은 병렬, 저장은 1회
        await _store_collected_rows(stock_service, results, "[DAY COLLECT US]")

    except Exception as e:
        logger.error(f"[DAY COLLECT US] us_day_collect_job 실패: {e}", exc_info=True)
    finally:
        await db.close()


async def collect_single_stock(stock, stock_service: StockService, user_id: str, access_data: dict):
    """
    개별 종목 데이터 수집 (세마포어로 동시 실행 제어)

    Args:
        stock: STOCK_INFO 레코드
        stock_service: StockService 인스턴스
        user_id: 시세 조회에 사용할 인증키 소유자 (BATCH_USER_ID)
        access_data: 잡 진입 시 1회 해석한 시세 토큰 (종목별 DB/Redis 재조회 방지)

    Returns:
        dict | None: 저장할 STOCK_DAY_HISTORY 행. 저장은 하지 않는다 —
        잡이 gather 결과를 모아 한 번에 기록한다 (_store_collected_rows 참고).
        세션 미완료·필드 누락이면 None.
    """
    async with _SEMAPHORE:
        code = stock.ST_CODE
        mrkt_code = stock.MRKT_CODE
        _overseas = is_overseas(mrkt_code)

        # 세션 미완료(프리마켓/장중/주말)면 당일 부분봉 저장 방지 — 완성봉만 적재
        if is_today_incomplete(mrkt_code):
            logger.info(f"[DAY COLLECT] {code} 세션 미완료 — 당일 저장 스킵")
            return

        try:
            if _overseas:
                excd = mrkt_code
                response = await foreign_api.get_target_price(
                    user_id, code, stock_service.db, excd=excd, access_data=access_data
                )
            else:
                response = await get_target_price(user_id, code, stock_service.db, access_data=access_data)

            if response:
                if _overseas:
                    history_row = {
                        "MRKT_CODE": mrkt_code,
                        "ST_CODE": code,
                        # KIS 응답의 실제 거래일(xymd, ET 기준) 사용 — 서버 시계 무관. 누락 시 ET 오늘로 폴백
                        "STCK_BSOP_DATE": response.get('xymd') or datetime.now(ZoneInfo("America/New_York")).strftime('%Y%m%d'),
                        "STCK_OPRC": response.get('open'),
                        "STCK_HGPR": response.get('high'),
                        "STCK_LWPR": response.get('low'),
                        "STCK_CLPR": response.get('clos'),
                        "ACML_VOL": response.get('tvol'),
                        "FRGN_NTBY_QTY": 0,
                        "REG_DT": datetime.now()
                    }
                else:
                    history_row = {
                        "MRKT_CODE": mrkt_code,
                        "ST_CODE": code,
                        # KIS 응답의 실제 거래일(stck_bsop_date) 사용. 누락 시 KST 오늘로 폴백
                        "STCK_BSOP_DATE": response.get('stck_bsop_date') or datetime.now(ZoneInfo("Asia/Seoul")).strftime('%Y%m%d'),
                        "STCK_OPRC": response.get('stck_oprc'),
                        "STCK_HGPR": response.get('stck_hgpr'),
                        "STCK_LWPR": response.get('stck_lwpr'),
                        "STCK_CLPR": response.get('stck_clpr'),
                        "ACML_VOL": response.get('acml_vol'),
                        "FRGN_NTBY_QTY": response.get('frgn_ntby_qty'),
                        "REG_DT": datetime.now()
                    }

                missing = [f for f in _REQUIRED_HISTORY_FIELDS if history_row.get(f) in (None, "")]
                if missing:
                    logger.warning(f"[DAY COLLECT] {code} 응답 필드 누락 {missing} — 저장 대상에서 제외")
                    return None

                return history_row

            # 빈 응답도 침묵하지 않는다. 집계의 '건너뜀' 숫자만으로는 어느 종목이
            # 왜 빠졌는지 추적할 수 없어, 수집이 조용히 비어가는 것을 놓친다.
            logger.warning(f"[DAY COLLECT] {code} 시세 응답 없음 — 저장 대상에서 제외")
            return None

        except Exception as e:
            logger.error(f"[DAY COLLECT] 데이터 수집 실패 ({code}): {e}")
            raise


def _fire_trade_notification(
    user_id: str, swing, prev_signal: int, st_code: str,
    prev_hold_qty: int = 0, current_price: float = 0
):
    """SIGNAL 변경에 따른 푸쉬 알림 (fire-and-forget)

    전량 매도는 reset_cycle이 HOLD_QTY/ENTRY_PRICE를 지우므로 swing에서 체결 정보를
    읽을 수 없다. 매도 직전 수량(prev_hold_qty)과 평가 시점 현재가를 인자로 받는다.
    """
    new_signal = swing.SIGNAL
    entry_price = float(swing.ENTRY_PRICE) if swing.ENTRY_PRICE else 0
    hold_qty = swing.HOLD_QTY or 0

    # 매수 체결 (SIGNAL 0→1)
    if new_signal == 1 and prev_signal == 0:
        task = asyncio.create_task(
            PushNotificationService.send_trade_notification(
                user_id=user_id,
                noti_type="TRADE",
                st_code=st_code,
                qty=hold_qty,
                price=entry_price,
                reasons=["매수 완료"],
            )
        )
        task.add_done_callback(_on_notification_done)

    # 1차 익절 (SIGNAL 1→2)
    elif new_signal == 2 and prev_signal == 1:
        # transition_to_partial이 HOLD_QTY에서 매도분을 차감하므로 매도 수량은 차이로 구한다
        # (swing.HOLD_QTY를 그대로 쓰면 '잔여 수량'을 매도 수량으로 표기하게 된다)
        sold_qty = max(0, prev_hold_qty - hold_qty)
        task = asyncio.create_task(
            PushNotificationService.send_trade_notification(
                user_id=user_id,
                noti_type="TRADE",
                st_code=st_code,
                qty=sold_qty,
                price=current_price or entry_price,
                reasons=["1차 익절 50% 매도 완료"],
            )
        )
        task.add_done_callback(_on_notification_done)

    # 전량 매도 (SIGNAL 1,2→3)
    # reset_cycle은 항상 SIGNAL=3(수급 안정화 대기)으로 전이한다. 0을 기대하면
    # 조건이 영원히 성립하지 않아 전량매도 알림이 조용히 누락된다.
    elif new_signal == 3 and prev_signal in (1, 2):
        reason = "2차 익절 전량 매도 완료" if prev_signal == 2 else "전량 매도 완료"
        task = asyncio.create_task(
            PushNotificationService.send_trade_notification(
                user_id=user_id,
                noti_type="TRADE",
                st_code=st_code,
                qty=prev_hold_qty,
                price=current_price or entry_price,
                reasons=[reason],
            )
        )
        task.add_done_callback(_on_notification_done)


def _on_notification_done(task: asyncio.Task):
    """알림 태스크 완료 콜백 — 예외 로깅"""
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        logger.warning(f"푸쉬 알림 전송 실패: {exc}")


async def us_trade_job():
    """미국 장 매매 신호 확인 및 실행 (5분 단위) — 해외 종목만"""
    if not _trading_allowed("NAS", "US BATCH"):
        return

    started = asyncio.get_running_loop().time()

    db = await Database.get_session()
    try:
        swing_service = SwingService(db)
        redis_client = await Redis.get_connection()
        swing_list = await swing_service.get_active_overseas_swings()
        logger.info(f"[US BATCH START] 활성 해외 스윙 수: {len(swing_list)}")
    except Exception as e:
        logger.error(f"us_trade_job 스윙 목록 조회 실패: {e}", exc_info=True)
        return
    finally:
        await db.close()


    pool_settings = await _load_pool_settings("US")
    pool_candidates = defaultdict(list)
    final_batch = close_confirm.is_final_batch("NAS")   # 잡 시작 시각으로 한 번만 판정
    tasks = [
        process_single_swing(swing_row, redis_client, pool_settings, pool_candidates, final_batch=final_batch)
        for swing_row in swing_list
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    await _run_pool_entries("US BATCH", pool_settings, pool_candidates, redis_client)

    _log_batch_end("US BATCH", results, asyncio.get_running_loop().time() - started)


async def hy_oas_refresh_job():
    """신용 스프레드(FRED 하이일드 OAS) 갱신 — 진입 게이트(credit_gate)가 읽는 최근 관측치를 Redis 에 저장

    앱 시작 직후 1회와 평일 미국 장 시작 전(09:00 ET)에 돈다(국내 장도 그 값을 다음 날 그대로 쓴다). 실패해도 기존 값은 그대로 남고
    게이트는 데이터가 낡으면 허용(fail-open)으로 동작하므로 매매에는 영향이 없다 — 경고만 남긴다.
    """
    if not credit_gate.enabled():
        return
    try:
        redis_client = await Redis.get_connection()
        count = await credit_gate.refresh(redis_client)
        decision = await credit_gate.check(redis_client)
        logger.info(f"신용 스프레드 갱신: 관측치 {count}개 · 현재 판정 {decision.reason}")
    except Exception as e:
        logger.warning(f"신용 스프레드 갱신 실패 (기존 값 유지, 게이트는 낡으면 허용): {e}")


async def us_ema_cache_warmup_job():
    """해외 종목 지표 캐시 워밍업 (미국 장 시작 전)"""
    db = await Database.get_session()
    try:
        redis_client = await Redis.get_connection()
        swing_service = SwingService(db)
        result = await swing_service.warmup_ema_cache(redis_client, scope="overseas")
        logger.info(f"해외 지표 캐시 워밍업 결과: {result}")
    except Exception as e:
        logger.error(f"해외 지표 캐시 워밍업 실패: {e}", exc_info=True)
    finally:
        await db.close()


async def ema_cache_warmup_job():
    """
    국내 지표 캐시 워밍업 배치 (스케줄러에서 호출)

    - 실행 시점: 매일 08:29 KST (국내장 시작 전)
    - 대상: SWING_TRADE.USE_YN = 'Y'인 국내 종목 (미국은 us_ema_cache_warmup_job이 담당)
    - 작업: 과거 3년 데이터로 지표 계산 → Redis 저장
    - 저장 지표: EMA20, ADX, +DI, -DI, ATR, OBV-Z
    """
    db = await Database.get_session()

    try:
        redis_client = await Redis.get_connection()
        swing_service = SwingService(db)

        result = await swing_service.warmup_ema_cache(redis_client, scope="domestic")
        logger.info(f"국내 지표 캐시 워밍업 결과: {result}")

    except Exception as e:
        logger.error(f"지표 캐시 워밍업 실패: {e}", exc_info=True)
    finally:
        await db.close()
