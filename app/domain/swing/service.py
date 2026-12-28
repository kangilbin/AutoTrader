"""
Swing Service - 비즈니스 로직 및 트랜잭션 관리
"""
import asyncio

from dateutil.relativedelta import relativedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import SQLAlchemyError, IntegrityError
from typing import List, Dict, Any
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from app.domain.swing.indicators import TechnicalIndicators
from app.core.bars import clean_bars
from app.domain.swing.trading.strategies.base_ichimoku import BaseIchimokuStrategy
from app.domain.swing.trading.strategies.base_single_ema import BaseSingleEMAStrategy
from app.domain.swing.repository import SwingRepository
from app.domain.account.repository import AccountRepository
from app.domain.pool.entity import PARK_ETF, is_park_etf, pool_market_of
from app.domain.pool.repository import PoolRepository
from app.domain.trade_history.repository import TradeHistoryRepository
from app.domain.swing.entity import SwingTrade, EmaOption
from app.domain.swing.schemas import SwingCreateRequest, SwingResponse
from app.domain.stock.service import StockService
from app.domain.stock.stock_data_batch import fetch_and_store_3_years_data
from app.exceptions import (
    AccountExpiredError, DatabaseError, NotFoundError, DuplicateError, BusinessRuleError, ValidationError,
)
from app.core.account_expiry import expired_key
from app.core.market_code import is_overseas, from_ovrs_excg_cd
from app.external.kis_api import get_stock_balance
from app.external import foreign_api
from app.common.database import Database
from app.common.redis import Redis
import logging
import json
import pandas as pd

logger = logging.getLogger(__name__)


# ===== 시장별 캐시 만료 기준 시각 (해당 시장 마감 = 지표 갱신 경계) =====
# J: 국내장(16:00 KST), NYS/NAS/AMS: 미국장(16:00 ET, 3거래소 동일)
_US_CLOSE = {"close": time(16, 0), "tz": "America/New_York"}
_MARKET_CLOSE_CONFIG = {
    "J":   {"close": time(16, 0), "tz": "Asia/Seoul"},
    "NYS": _US_CLOSE,
    "NAS": _US_CLOSE,
    "AMS": _US_CLOSE,
}
_DEFAULT_CLOSE = _MARKET_CLOSE_CONFIG["J"]


def market_cache_ttl(mrkt_code: str, min_ttl: int = 60) -> int:
    """
    해당 시장의 '다음 마감 시각'까지 남은 초를 반환 (서버 타임존 무관).

    지표 캐시는 그 시장 마감 후 새 일봉 데이터로 갱신되므로,
    캐시 수명을 시장별 마감 시각(16:00 현지)에 맞춘다.
    ZoneInfo 기반 타임존-aware 계산이라 컨테이너가 UTC든 KST든
    동일하게 동작한다. (기존 naive datetime.now() + 16:00 KST 고정 방식은
    UTC 컨테이너에서 오작동했고, 밤에 도는 미국 워밍업은 음수→60초로 클램프되어
    매매 시점엔 캐시가 사라지는 버그가 있었다.)
    """
    config = _MARKET_CLOSE_CONFIG.get(mrkt_code, _DEFAULT_CLOSE)
    tz = ZoneInfo(config["tz"])
    now = datetime.now(tz)
    target = datetime.combine(now.date(), config["close"], tzinfo=tz)
    if now >= target:
        target += timedelta(days=1)
    return max(int((target - now).total_seconds()), min_ttl)


class SwingService:
    """스윙 서비스"""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = SwingRepository(db)

    async def create_swing(self, user_id: str, request: SwingCreateRequest) -> dict:
        """스윙 전략 등록"""
        # 요청 본문의 ACCOUNT_NO 는 클라이언트가 정하는 값이라 이 사용자의 계좌인지 서버가 확인해야 한다
        # (활성화·수정·삭제는 소유권을 검증하지만 등록만 비어 있어, 남의 계좌번호로 행을 만들 수 있었다).
        # 남의 계좌는 '없음'으로 응답해 계좌 존재 여부를 드러내지 않는다.
        if await AccountRepository(self.db).find_auth_id_by_account_no(user_id, request.ACCOUNT_NO) is None:
            raise NotFoundError("계좌", request.ACCOUNT_NO)
        # 파킹 ETF 는 스윙이 아니다 — 스윙으로 등록하면 신호 때 파킹 해제와 같은 보유를 서로 사고판다
        if is_park_etf(pool_market_of(request.MRKT_CODE), request.ST_CODE):
            raise BusinessRuleError(
                f"{request.ST_CODE}는 현금 파킹 ETF라 스윙으로 등록할 수 없습니다", rule="PARK_ETF_NOT_SWING")

        try:
            # 도메인 엔티티 생성 (비즈니스 검증) — 등록 시 USE_YN='N'이므로 자본 검증 불필요 (활성화 시 검증)
            swing = SwingTrade.create(
                account_no=request.ACCOUNT_NO,
                mrkt_code=request.MRKT_CODE,
                st_code=request.ST_CODE,
                swing_type=request.SWING_TYPE,
            )

            db_swing = await self.repo.save(swing)
            # 배정금이 없어 풀이 유일한 매수 방식이다 — 스윙을 만들면 이 계좌·시장의 풀도 켜져 있게 한다
            await PoolRepository(self.db).ensure_active(request.ACCOUNT_NO, pool_market_of(request.MRKT_CODE))

            # 이평선 전략인 경우 옵션 저장
            if request.SWING_TYPE == 'A':
                ema = EmaOption(
                    ACCOUNT_NO=request.ACCOUNT_NO,
                    ST_CODE=request.ST_CODE,
                    SHORT_TERM=request.SHORT_TERM,
                    MEDIUM_TERM=request.MEDIUM_TERM,
                    LONG_TERM=request.LONG_TERM
                )
                ema.validate()
                await self.repo.save_ema_option(ema)

            await self.db.commit()

            # 주가 데이터 적재는 여기서 하지 않는다 (등록 시 USE_YN='N')
            # → 활성화 시점(update_swing)의 _ensure_stock_data에서 일괄 처리
            return SwingResponse.model_validate(db_swing).model_dump()

        except IntegrityError as e:
            await self.db.rollback()
            logger.error(f"스윙 등록 실패 (중복): {e}", exc_info=True)
            raise DuplicateError("스윙 전략", request.ST_CODE)
        except SQLAlchemyError as e:
            await self.db.rollback()
            logger.error(f"스윙 등록 실패: {e}", exc_info=True)
            raise DatabaseError("스윙 등록에 실패했습니다")

    @staticmethod
    async def _fetch_and_cache(user_id: str, mrkt_code: str, st_code: str, stock_info: dict):
        """데이터 적재 후 지표 캐싱 (백그라운드 태스크용)"""
        await fetch_and_store_3_years_data(user_id, mrkt_code, st_code, stock_info)

        db = await Database.get_session()
        try:
            service = SwingService(db)
            await service.cache_single_indicators(mrkt_code, st_code)
        finally:
            await db.close()

    async def _ensure_stock_data(self, user_id: str, mrkt_code: str, st_code: str) -> str:
        """주가 데이터 적재 보장 (활성화 시점 단일 트리거)

        적재는 활성화(USE_YN 'N'→'Y') 시점에만 수행한다.
        등록/목록조회 시점에 적재하면 활성화하지 않을 종목까지 3년치를 받고,
        DATA_YN='Y'가 되면 day_collect_job이 영구히 매일 수집하게 된다.

        Returns:
            "READY"     - 이미 적재 완료 (DATA_YN='Y')
            "PREPARING" - 적재 진행중 또는 백그라운드 태스크 시작
            "SKIP"      - STOCK_INFO 미등록 종목 (적재 불가)
        """
        stock_service = StockService(self.db)
        try:
            stock_info = await stock_service.get_stock_info(mrkt_code, st_code)
        except NotFoundError:
            # 계좌 보유종목 중 STOCK_INFO에 없는 종목 — 적재만 건너뛰고 활성화는 허용
            logger.warning(f"[{mrkt_code}/{st_code}] STOCK_INFO 미등록 - 데이터 적재 건너뜀")
            return "SKIP"

        data_yn = stock_info.get("DATA_YN")
        if data_yn == 'Y':
            return "READY"

        if data_yn == 'P':
            # 적재 진행중 — 재요청 시 3년치를 중복으로 받지 않도록 차단
            logger.info(f"[{mrkt_code}/{st_code}] 데이터 적재 진행중(DATA_YN=P) - 중복 적재 생략")
            return "PREPARING"

        asyncio.create_task(
            self._fetch_and_cache(user_id, mrkt_code, st_code, stock_info)
        )
        logger.info(f"[{mrkt_code}/{st_code}] 활성화 - 데이터 적재 + 캐싱 백그라운드 태스크 시작")
        return "PREPARING"

    async def fetch_broker_position(self, user_id: str, mrkt_code: str, st_code: str,
                                    account_no: str = None) -> dict | None:
        """증권사 실보유 수량/평단 조회 (포지션 편입 기준값)

        DB의 HOLD_QTY는 매핑 시점 스냅샷이므로 신뢰하지 않는다.
        (그 사이 사용자가 증권사 앱에서 직접 매도/추가매수했을 수 있음)

        활성화 시점(_adopt_position_on_activate)과 배치 진입 가드(auto_swing_batch)
        양쪽에서 쓴다 — 포지션 편입의 기준값은 항상 증권사여야 한다.

        Returns:
            {"qty": int, "avg_price": float, "prpr": float} — 보유 목록에 없으면 qty=0
            None — 조회 실패 (편입 보류)
        """
        try:
            if is_overseas(mrkt_code):
                holdings = await foreign_api.get_us_holdings(user_id, self.db, account_no=account_no)
            else:
                holdings = await get_stock_balance(user_id, self.db, account_no=account_no)

            for item in holdings.get("output1", []):
                if item.get("pdno") != st_code:
                    continue
                return {
                    "qty": int(float(item.get("hldg_qty", 0) or 0)),
                    "avg_price": float(item.get("pchs_avg_pric", 0) or 0),
                    "prpr": float(item.get("prpr", 0) or 0),
                }
            return {"qty": 0, "avg_price": 0.0, "prpr": 0.0}

        except Exception as e:
            # 조회 실패로 활성화 자체를 막지는 않는다 (배치 진입 가드가 안전망)
            logger.error(f"[{mrkt_code}/{st_code}] 실보유 조회 실패 - 편입 보류: {e}", exc_info=True)
            return None

    async def _adopt_position_on_activate(self, user_id: str, swing) -> None:
        """활성화 시 기존 보유 포지션 편입 (실보유 기준)

        SIGNAL=0 + HOLD_QTY>0 은 성립할 수 없는 상태다. 그대로 활성화하면
        배치가 매수대기로 보아 손절/익절을 평가하지 않고, 투자금 증액 시엔
        신규 매수가 기존 수량/평단을 덮어써 포지션이 유실된다.
        """
        position = await self.fetch_broker_position(
            user_id, swing.MRKT_CODE, swing.ST_CODE, account_no=swing.ACCOUNT_NO
        )
        if position is None:
            return

        try:
            if position["qty"] <= 0:
                # 매핑 후 사용자가 증권사에서 직접 전량 매도 → 잔여 수량 정리하고 정상 매수대기
                swing.clear_orphan_position()
                logger.info(f"[{swing.ST_CODE}] 실보유 0주 - 잔여 수량 정리, 매수대기 유지")
            else:
                swing.adopt_position(
                    hold_qty=position["qty"],
                    entry_price=position["avg_price"],
                    current_price=position["prpr"] or position["avg_price"],
                )
                logger.info(
                    f"[{swing.ST_CODE}] 포지션 편입: {position['qty']}주 "
                    f"@ {position['avg_price']:,.2f} → SIGNAL=1 (손절/익절 관리 시작)"
                )
        except ValidationError as e:
            # 편입 실패로 활성화 응답을 422로 만들지 않는다 — 활성화는 이미 commit됐으므로
            # 예외를 올리면 "실패로 보이지만 실제로는 활성화됨" 불일치가 생긴다.
            # (예: 증권사가 qty>0인데 평단 0을 반환)
            # 배치 진입 가드가 다음 사이클에 DB값으로 같은 상태를 다시 처리한다.
            logger.error(f"[{swing.ST_CODE}] 포지션 편입 실패 - 보류: {e}", exc_info=True)
            return

        await self.db.commit()

    async def get_swing(self, user_id: str, swing_id: int) -> dict:
        """스윙 조회 - 소유권 검증 포함

        남의 스윙은 '없음'으로 응답한다. 403으로 구분하면 해당 ID의 스윙이
        존재한다는 사실 자체가 노출된다.
        """
        swing = await self.repo.find_by_id_with_ownership(user_id, swing_id)
        if not swing:
            raise NotFoundError("스윙 전략", swing_id)
        return SwingResponse.model_validate(swing).model_dump()

    @staticmethod
    def list_strategies() -> List[Dict[str, Any]]:
        """앱이 설정 화면에서 보여 줄 선택 가능한 실전 전략 목록 — 실전 팩토리에 등록된 전략 전부

        BACKTEST 는 같은 SWING_TYPE 으로 백테스트(POST /backtesting)를 돌릴 수 있는지다. 실전·백테스트는 같은 규칙 모듈을 쓴다.
        """
        from app.domain.swing.backtest.strategy_factory import StrategyFactory
        from app.domain.swing.trading.trading_strategy_factory import TradingStrategyFactory
        backtestable = set(StrategyFactory.get_available_strategies())
        return [
            {"SWING_TYPE": code, "NAME": d["이름"], "SUMMARY": d["요약"], "ENTRY": d["매수조건"], "EXIT": d["청산"],
             "SIZING": d["매수수량"], "CAUTION": d["안맞는종목"], "BACKTEST": code in backtestable}
            for code, d in TradingStrategyFactory.describe_all().items()
        ]

    @staticmethod
    def _validate_type_change(swing, data: dict) -> None:
        """전략 타입(SWING_TYPE)을 바꾸는 수정 요청 검증 — 이 경로는 엔티티 검증을 거치지 않아 아무 값이나 저장될 수 있었다

        - 실전 팩토리에 등록된 타입만 허용 (미등록 타입은 실전에서 단일 EMA 로 폴백해 설정과 실제 매매가 어긋난다)
        - 모멘텀 행(M)은 월간 배치가 관리하므로 바꿀 수 없다
        - 보유 중이거나 SIGNAL 이 0이 아니면 바꿀 수 없다 (전략마다 청산선·쿨다운 상태가 달라 진행 중인 사이클을 넘겨받을 수 없다)
        """
        if "SWING_TYPE" not in data or data["SWING_TYPE"] == swing.SWING_TYPE:
            return
        from app.domain.swing.trading.trading_strategy_factory import TradingStrategyFactory
        new_type = data["SWING_TYPE"]
        if new_type not in TradingStrategyFactory.get_available_strategies():
            raise ValidationError(f"선택할 수 없는 전략입니다: {new_type}")
        if (swing.HOLD_QTY or 0) > 0 or swing.SIGNAL != 0:
            raise BusinessRuleError("보유 중이거나 진행 중인 사이클이 있으면 전략을 바꿀 수 없습니다. 청산이 끝난 뒤 바꿔주세요",
                                    rule="STRATEGY_CHANGE_WHILE_HOLDING")

    @staticmethod
    async def _reject_if_account_expired(account_no: str) -> None:
        """만료가 확인된 모의 계좌의 스윙은 켤 수 없다 — 켜도 주문이 모두 거절되고 배치가 다시 끈다

        표식은 주문 거절·목록 조회가 남긴다. Redis 를 읽지 못하면 막지 않는다 (배치가 다시 끈다).
        """
        try:
            redis_client = await Redis.get_connection()
            expired = await redis_client.exists(expired_key(account_no))
        except Exception as e:
            logger.warning(f"계좌 만료 표식 조회 실패 → 활성화 허용: {e}")
            return
        if expired:
            raise AccountExpiredError(account_no, "모의투자 기간이 끝난 계좌의 스윙은 활성화할 수 없습니다")

    async def update_swing(self, swing_id: int, data: dict, user_id: str) -> dict:
        """스윙 수정 - 소유권 검증 포함

        user_id는 소유권 확인에 쓰이므로 필수다.
        (기본값 None이던 시절엔 호출자가 빠뜨리면 검증이 통째로 꺼졌다)
        """
        try:
            swing = await self.repo.find_by_id_with_ownership(user_id, swing_id)
            if not swing:
                raise NotFoundError("스윙 전략", swing_id)

            self._validate_type_change(swing, data)

            # 비활성 → 활성 전환 여부 (풀 켜기 + 데이터 적재 트리거 기준)
            is_activating = data.get("USE_YN") == "Y" and swing.USE_YN == "N"
            if is_activating:
                await self._reject_if_account_expired(swing.ACCOUNT_NO)

            data["MOD_DT"] = datetime.now()
            result = await self.repo.update(swing_id, data)
            if is_activating:
                # 활성화한 종목이 실제로 매수되려면 이 계좌·시장의 풀이 켜져 있어야 한다 (풀 스위치는 앱에서 없앴다)
                await PoolRepository(self.db).ensure_active(swing.ACCOUNT_NO, pool_market_of(swing.MRKT_CODE))
            await self.db.commit()

            # 보유 수량이 남은 스윙(계좌 보유종목 자동등록분)은 신규 진입이 아니라 포지션 편입 대상
            if is_activating and user_id and (result.HOLD_QTY or 0) > 0 and result.SIGNAL == 0:
                await self._adopt_position_on_activate(user_id, result)

            # repo.update는 Core bulk UPDATE(synchronize_session=False)라 identity map의
            # 인스턴스가 갱신되지 않는다 → refresh 없이는 응답이 변경 전 값을 돌려준다
            # (활성화해도 USE_YN='N'으로 응답되던 문제)
            await self.db.refresh(result)
            response = SwingResponse.model_validate(result).model_dump()

            # 활성화 시점에만 주가 데이터 적재 (미적재면 백그라운드 진행)
            # 적재 완료 전 배치가 돌면 지표 캐시가 없어 해당 종목만 스킵되고,
            # 적재 후 cache_single_indicators가 캐시를 채우면 다음 틱부터 자동 합류한다.
            if is_activating and user_id:
                response["DATA_STATUS"] = await self._ensure_stock_data(
                    user_id, result.MRKT_CODE, result.ST_CODE
                )

            return response
        except SQLAlchemyError as e:
            await self.db.rollback()
            logger.error(f"스윙 수정 실패: {e}", exc_info=True)
            raise DatabaseError("스윙 수정에 실패했습니다")

    async def delete_swing(self, user_id: str, swing_id: int, swing_type: str) -> bool:
        """스윙 삭제 - 소유권 검증 + 이평선 옵션 동반 정리

        EMA_OPT는 (ACCOUNT_NO, ST_CODE) 키라 계좌+종목을 알아야 지울 수 있다.
        시장코드가 키에 없어 같은 계좌·종목의 J/NX/UN 스윙이 한 행을 공유하므로,
        형제 스윙이 남아 있으면 지우지 않는다. swing_type은 클라이언트가 보내는
        값이라 틀리면 행이 남으므로 판단 근거로 쓰지 않는다.
        """
        try:
            swing = await self.repo.find_by_id_with_ownership(user_id, swing_id)
            if not swing:
                raise NotFoundError("스윙 전략", swing_id)
            account_no, st_code = swing.ACCOUNT_NO, swing.ST_CODE

            result = await self.repo.delete(swing_id)

            if not await self.repo.exists_by_account_stock(account_no, st_code):
                await self.repo.delete_ema_option(account_no, st_code)

            await self.db.commit()
            return result
        except SQLAlchemyError as e:
            await self.db.rollback()
            logger.error(f"스윙 삭제 실패: {e}", exc_info=True)
            raise DatabaseError("스윙 삭제에 실패했습니다")

    async def mapping_swing(self, user_id: str, account_no: str, mrkt_code: str = "J") -> dict:
        """스윙 목록과 보유 주식 매핑"""
        try:
            # 통화별 정밀도: KRW=정수, USD=소수점 2자리 (센트)
            overseas = is_overseas(mrkt_code)

            def _to_amount(value):
                """문자열/숫자를 출력용 금액으로 변환 (KRW=int, USD=float 2자리)"""
                try:
                    f = float(value or 0)
                except (TypeError, ValueError):
                    return 0.0 if overseas else 0
                return round(f, 2) if overseas else int(f)

            def _to_decimal(value) -> Decimal:
                """산술용 Decimal (Decimal + 문자열 호환)"""
                try:
                    return Decimal(str(value or 0))
                except (TypeError, ValueError, InvalidOperation):
                    return Decimal(0)

            cash_supported = True  # 모의투자(현금 소스 없음)면 False → CASH_ASSET 미지원
            account_expired = False
            swing_list = await self.repo.find_all_by_account_no(account_no, mrkt_code)
            try:
                if overseas:
                    # 해외: 보유 종목은 TTTS3012R(체결 즉시 반영), USD 현금은 체결기준현재잔고
                    holdings = await foreign_api.get_us_holdings(user_id, self.db, account_no=account_no)
                    margin = await foreign_api.get_present_balance(user_id, self.db, account_no=account_no)
                    buy_list = holdings["output1"]

                    # 035에는 평가금액/손익이 없어 보유종목(TTTS3012R)을 합산해 summary용 output2를 구성
                    evlu_sum = sum((_to_decimal(i.get("evlu_amt")) for i in buy_list), Decimal(0))
                    pfls_sum = sum((_to_decimal(i.get("evlu_pfls_amt")) for i in buy_list), Decimal(0))
                    if margin is None:
                        # 예수금 산출 불가(모의 환율 미수신 등) → 총평가는 보유종목만, CASH_ASSET 미지원
                        cash_amt = Decimal(0)
                        cash_supported = False
                        dnca_display = "0"
                    else:
                        cash_amt = _to_decimal(margin.get("dnca_amt"))
                        dnca_display = margin.get("dnca_amt", "0")
                    output2 = {
                        "tot_evlu_amt": str(evlu_sum + cash_amt),  # 현금 포함 총평가 (예수금 산출 불가 시 현금 0)
                        "evlu_pfls_smtl_amt": str(pfls_sum),
                        "dnca_tot_amt": dnca_display,  # 외화예수금 → CASH_ASSET
                    }
                else:
                    balance_data = await get_stock_balance(user_id, self.db, account_no=account_no)
                    buy_list = balance_data["output1"]
                    output2 = balance_data["output2"]
            except AccountExpiredError:
                # 모의투자 기간 만료 — 보유·잔고를 읽을 수 없다. 스윙 목록(DB)은 그대로 주고 앱이 만료 표시를 하게 한다
                account_expired = True
                buy_list, output2, cash_supported = [], {}, False
            await self._sync_expired_flag(account_no, account_expired)

            buy_dict = {item.get("pdno"): item for item in buy_list if item.get("pdno")}
            swing_codes = {swing["ST_CODE"] for swing in swing_list}

            # 1. 스윙 미등록 보유 종목 자동 등록 (USE_YN='N')
            #    buy_dict 기준이라 증권사 응답에 같은 종목이 중복돼도 1회만 등록한다.
            inserted = False
            for st_code, buy_item in buy_dict.items():
                if st_code in swing_codes:
                    continue
                # 파킹 ETF 보유는 스윙이 아니다 — 자동 등록하면 목록에 섞이고 활성화 시 해제와 충돌한다
                if is_park_etf("US" if overseas else "KR", st_code):
                    continue
                # 새 스윙 등록 — 배정금은 없다 (매수는 총자산 기준 풀 방식). 이미 보유 중인 포지션이라 편입 대상이 된다
                # 해외: 요청값(mrkt_code='US' 그룹)이 아니라 종목의 실제 거래소(ovrs_excg_cd)를
                #       정식코드(NYS/NAS/AMS)로 역매핑해 저장
                if overseas:
                    item_mrkt_code = from_ovrs_excg_cd(buy_item.get("ovrs_excg_cd") or "NASD")
                else:
                    item_mrkt_code = buy_item.get("mrkt_code", "J")
                try:
                    async with self.db.begin_nested():
                        swing = SwingTrade.create(
                            account_no=account_no,
                            mrkt_code=item_mrkt_code,
                            st_code=st_code,
                            swing_type='S'
                        )
                        swing.ENTRY_PRICE = _to_decimal(buy_item.get("pchs_avg_pric", 0))
                        swing.HOLD_QTY = int(float(buy_item.get("hldg_qty", 0) or 0))
                        swing.USE_YN = 'N'
                        await self.repo.save(swing)
                except IntegrityError:
                    pass  # 동시 요청이 먼저 등록함 — 아래 재조회에 포함된다
                inserted = True

            # 목록 조회는 보유종목 전체를 USE_YN='N'으로 자동 등록하는 경로다.
            # 여기서 적재하면 활성화하지 않을 종목까지 3년치를 받고
            # DATA_YN='Y'가 되어 day_collect_job이 영구히 매일 수집한다.
            # → 적재는 활성화 시점(update_swing)으로 미룬다.
            if inserted:
                # 재조회로 신규 행도 기존 행과 같은 형태(ST_NM 조인 등)로 맞춘다
                swing_list = await self.repo.find_all_by_account_no(account_no, mrkt_code)

            # 풀 모드 — 매도 후 행이 0 으로 표시되면 손절 손실이 요약에서 사라지므로,
            # 확정 손익(TRADE_HISTORY)을 읽어 총자산 기준으로 보여준다.
            # 풀 설정이 없거나 꺼져 있으면(또는 현금 미산출·조회 실패) 보유 행만 증권사 값으로 보여준다.
            total_eval_dec = _to_decimal(output2.get("tot_evlu_amt", 0))
            pool_active = False
            pool_setting = None
            realized_by_swing = {}
            try:
                pool_setting = await PoolRepository(self.db).find(account_no, pool_market_of(mrkt_code))
                # 현금을 산출하지 못한 경우(미국 모의 환율 미수신)는 총평가에 현금이 빠져 총자산 기준이 성립하지 않는다 —
                # 행·요약 모두 기존 방식으로 둔다 (일부만 풀 방식이면 원금이 0 이 되는 어정쩡한 요약이 된다)
                pool_active = bool(pool_setting and pool_setting.is_active() and cash_supported and total_eval_dec)
                if pool_active:
                    realized_by_swing = await TradeHistoryRepository(self.db).sum_realized_pnl(
                        [s["SWING_ID"] for s in swing_list]
                    )
            except Exception as e:
                logger.warning(f"풀 손익 조회 실패 → 기존 표시로 대체: {e}")
                pool_active, realized_by_swing = False, {}

            # 만료 계좌 — 잔고를 못 읽어 총자산 기준(풀 모드)이 성립하지 않지만, 매매 이력은 DB 에 그대로 있다.
            # 행에는 확정 손익(TRADE_HISTORY 합)을 보여주고 보유·평가는 알 수 없어 비워 둔다.
            realized_expired = {}
            if account_expired:
                try:
                    realized_expired = await TradeHistoryRepository(self.db).sum_realized_pnl(
                        [s["SWING_ID"] for s in swing_list]
                    )
                except Exception as e:
                    logger.warning(f"만료 계좌 확정 손익 조회 실패 → 손익 없이 표시: {e}")

            def _pct_of_total(value: Decimal) -> float:
                return round(float(value / total_eval_dec * 100), 2) if total_eval_dec else 0.0

            # 2. 스윙 리스트 기준 머지 — 스윙 1행 = 결과 1건
            #    요약의 원금·종합 수익은 행 값의 합이다 (목록 손익 합 = 상단 종합 수익)
            results = []
            principal_sum = Decimal(0)
            profit_sum = Decimal(0)
            for swing in swing_list:
                buy_item = buy_dict.get(swing["ST_CODE"])
                pool_row = pool_active
                realized = realized_by_swing.get(swing["SWING_ID"], Decimal(0)) if pool_row else Decimal(0)
                if buy_item is None:
                    if pool_row:
                        # 풀 모드, 보유 없음 — 확정 손익이 행에 남는다 (수익률은 현재 총평가 대비)
                        profit_sum += realized
                        results.append({
                            **swing,
                            "EVLU_PFLS_RT": _pct_of_total(realized),
                            "EVLU_PFLS_AMT": _to_amount(realized),
                            "REALIZED_PFLS_AMT": _to_amount(realized),
                        })
                        continue
                    if account_expired:
                        realized = realized_expired.get(swing["SWING_ID"], Decimal(0))
                        profit_sum += realized
                        results.append({
                            **swing,
                            "EVLU_PFLS_RT": 0.0,   # 총자산을 알 수 없어 비율은 말하지 않는다
                            "EVLU_PFLS_AMT": _to_amount(realized),
                            "REALIZED_PFLS_AMT": _to_amount(realized),
                        })
                        continue
                    # 보유 주식 없음 (evlu_amt = 0) — 풀 방식 표시를 못 쓰는 경우(현금 미산출 등)라 손익을 말하지 않는다
                    results.append({
                        **swing,
                        "EVLU_PFLS_RT": 0.0,
                        "EVLU_PFLS_AMT": 0.0 if overseas else 0,
                    })
                    continue

                # 보유 주식 있음 — 증권사 값 merge
                evlu_amt_dec = _to_decimal(buy_item.get("evlu_amt", 0))
                # KIS API 값 사용 — 행 수익률은 이 포지션의 평가손익 ÷ 매입금액
                rate = float(buy_item.get("evlu_pfls_rt", 0) or 0)
                pfls_amt = _to_amount(buy_item.get("evlu_pfls_amt", 0))
                if pool_row:
                    # 풀 모드: 지난 사이클의 확정 손익은 따로 내려준다.
                    # 원금은 행의 매입금액을 더하지 않는다 — 요약이 총자산 기준으로 정한다.
                    profit_sum += _to_decimal(buy_item.get("evlu_pfls_amt", 0)) + realized
                else:
                    # 풀 방식 표시를 못 쓰는 경우(현금 미산출 등): 행 수익률이 KIS 값이라 원금도 매입금액으로 맞춘다
                    principal_sum += _to_decimal(buy_item.get("pchs_amt", 0))
                    profit_sum += _to_decimal(buy_item.get("evlu_pfls_amt", 0))

                results.append({
                    **swing,
                    "ST_NM": buy_item.get("prdt_name"),
                    "HLDG_QTY": buy_item.get("hldg_qty"),
                    "EVLU_AMT": _to_amount(evlu_amt_dec),
                    "EVLU_PFLS_RT": rate,
                    "EVLU_PFLS_AMT": pfls_amt,
                    "PRPR": float(buy_item.get("prpr", 0) or 0),
                    **({"REALIZED_PFLS_AMT": _to_amount(realized)} if pool_row else {}),
                })

            # 정렬 — 보유 중인 종목(활성·비활성 모두: 비활성이어도 돈이 들어가 있어 손익을 봐야 하고 청산선도 작동하지 않는다)
            # → 활성 신호 대기 → 비활성(보유 없음). 보유 그룹은 평가금액이 큰 순, 나머지는 이름순.
            def _sort_key(r):
                name = (r.get("ST_NM") or "", r.get("ST_CODE") or "")
                if _to_decimal(r.get("HLDG_QTY") or 0) > 0:
                    return (0, -float(_to_decimal(r.get("EVLU_AMT") or 0)), *name)
                return (1 if r.get("USE_YN") == "Y" else 2, 0.0, *name)
            results.sort(key=_sort_key)

            await self.db.commit()

            # output2에서 계좌 요약 정보 매핑
            total_eval = _to_amount(output2.get("tot_evlu_amt", 0))  # 현재 총평가금(현금 포함)
            unrealized = _to_decimal(output2.get("evlu_pfls_smtl_amt", 0))  # 보유종목 평가손익
            # 파킹 ETF 는 스윙이 아니라 목록에 없다 — 매입금액·평가손익에서 빼야 ETF 가격 변동이
            # 스윙 손익(+/-)으로 섞이지 않는다. 파킹 손익은 PARKING 필드로 따로 내려간다.
            pool_market = "US" if overseas else "KR"
            park_items = [i for i in buy_list if is_park_etf(pool_market, i.get("pdno"))]
            unrealized -= sum((_to_decimal(i.get("evlu_pfls_amt")) for i in park_items), Decimal(0))
            # 매입금액 = 스윙 종목 매입금액 합계 (국내·해외 모두 output1 pchs_amt)
            purchase = sum((_to_decimal(i.get("pchs_amt")) for i in buy_list if i not in park_items), Decimal(0))

            def _rate(profit: Decimal, base: Decimal) -> float:
                return round(float(profit / base * 100), 2) if base else 0.0

            # 보유 기준: 평가손익 ÷ 매입금액 (현금을 분모에 넣으면 예수금이 클수록 0에 수렴)
            # 누적 기준(풀 방식을 못 쓰는 폴백): 보유 행 평가손익 합 ÷ 보유 매입금액 합.
            #   풀 방식이면 아래에서 원금 = 총평가 − 누적 손익, 수익률 = 누적 손익 ÷ 그 원금으로 덮어쓴다.
            summary = {
                "TOTAL_INVESTMENT_AMOUNT": total_eval,
                "TOTAL_PURCHASE_AMOUNT": _to_amount(purchase),
                "UNREALIZED_PROFIT": _to_amount(unrealized),
                "UNREALIZED_PROFIT_RATE": _rate(unrealized, purchase),
                "TOTAL_PRINCIPAL": _to_amount(principal_sum),
                "TOTAL_VALUE": _to_amount(principal_sum + profit_sum),
                "TOTAL_PROFIT": _to_amount(profit_sum),
                "TOTAL_PROFIT_RATE": _rate(profit_sum, principal_sum),
                "CASH_ASSET": _to_amount(output2.get("dnca_tot_amt", 0)) if cash_supported else None,
                "POOL_MODE": False,  # 앱이 '배정금'/'원금(추정)' 표기를 고르는 기준
                # 파킹 ETF — 스윙이 아니라 목록에 넣지 않고 요약에 '현금 + 파킹'으로 보여준다 (이미 읽은 보유에서 꺼내 KIS 호출 없음).
                # 파킹을 쓰지 않거나 보유가 없으면 None
                "PARKING": self._parking_summary(pool_setting, buy_dict, _to_amount, _to_decimal),
            }

            if pool_active:
                # 풀 모드: 원금 = 총평가 − 누적 손익(추정, 입출금 무시), 수익률 = 누적 손익 ÷ 그 원금
                # (표시되는 원금과 같은 분모 — 총평가로 나누면 이익일 때 화면의 원금 대비 수익률보다 작게 보인다)
                pool_principal = total_eval_dec - profit_sum
                summary.update({
                    "POOL_MODE": True,
                    "TOTAL_PRINCIPAL": _to_amount(pool_principal),
                    "TOTAL_VALUE": _to_amount(total_eval_dec),
                    "TOTAL_PROFIT": _to_amount(profit_sum),
                    # 입출금을 반영하지 않아 출금 뒤에는 누적 이익이 총자산보다 클 수 있다 → 원금이 0 이하면 수익률을 말하지 않는다
                    "TOTAL_PROFIT_RATE": _rate(profit_sum, pool_principal) if pool_principal > 0 else 0.0,
                })

            if account_expired:
                # 원금·평가는 알 수 없다 — 확정 손익 합계(종합 수익)만 의미가 있다
                summary.update({"TOTAL_VALUE": _to_amount(0), "TOTAL_PROFIT_RATE": 0.0})

            return {"list": results, "summary": summary, "ACCOUNT_EXPIRED": account_expired}

        except SQLAlchemyError as e:
            await self.db.rollback()
            logger.error(f"스윙 매핑 실패: {e}", exc_info=True)
            raise DatabaseError("스윙 매핑에 실패했습니다")

    @staticmethod
    async def _sync_expired_flag(account_no: str, expired: bool) -> None:
        """잔고 조회 결과로 만료 표식(Redis)을 맞춘다 — 활성화 차단(update_swing)이 읽는다. Redis 오류는 무시"""
        try:
            redis_client = await Redis.get_connection()
            if expired:
                await redis_client.set(expired_key(account_no), "1")
            else:
                await redis_client.delete(expired_key(account_no))
        except Exception as e:
            logger.warning(f"계좌 만료 표식 갱신 실패(무시): {e}")

    @staticmethod
    def _parking_summary(pool_setting, buy_dict: dict, to_amount, to_decimal):
        """요약에 보여줄 파킹 ETF 보유 — 파킹을 켠 풀에서 보유 중일 때만, 아니면 None"""
        if pool_setting is None or not pool_setting.parking_enabled():
            return None
        item = buy_dict.get(pool_setting.park_code)
        qty = to_decimal(item.get("hldg_qty")) if item else Decimal(0)
        if not item or qty <= 0:
            return None
        return {
            "PARK_CODE": pool_setting.park_code,
            "PARK_NM": item.get("prdt_name") or PARK_ETF[pool_setting.MARKET]["name"],
            "QTY": int(qty),
            "VALUE": to_amount(to_decimal(item.get("evlu_amt"))),
            "PROFIT": to_amount(to_decimal(item.get("evlu_pfls_amt"))),
        }

    async def get_active_swings(self) -> List:
        """활성화된 스윙 목록 조회 (배치용)"""
        return await self.repo.find_active_swings()

    async def get_active_domestic_swings(self) -> List:
        """활성화된 국내 스윙 목록 조회"""
        return await self.repo.find_active_domestic_swings()

    async def get_active_overseas_swings(self) -> List:
        """활성화된 해외 스윙 목록 조회"""
        return await self.repo.find_active_overseas_swings()

    async def _calculate_indicators(self, mrkt_code: str, st_code: str) -> dict | None:
        """지표 계산 공통 로직

        Args:
            mrkt_code: 시장 코드
            st_code: 종목 코드

        Returns:
            지표 데이터 dict 또는 None (데이터 부족/검증 실패 시)
        """
        stock_service = StockService(self.db)
        start_date = datetime.now() - relativedelta(years=3)
        price_history = await stock_service.get_stock_history(mrkt_code, st_code, start_date)

        if not price_history or len(price_history) < 20:
            logger.warning(
                f"[{st_code}] 데이터 부족: "
                f"{len(price_history) if price_history else 0}일"
            )
            return None

        df = pd.DataFrame(price_history)

        # 일평균 거래대금 계산 (최근 20일)
        recent_20 = df.tail(20) if len(df) >= 20 else df
        avg_daily_amount = float(
            (recent_20['ACML_VOL'].astype(float) * recent_20['STCK_CLPR'].astype(float)).mean()
        )

        # 백테스트와 동일하게 매수용 OBV z-score 14일 기준으로 통일
        indicators = TechnicalIndicators.prepare_indicators_from_df(
            df, obv_lookback=14, accum_ema_period=BaseSingleEMAStrategy.ACCUM_EMA_PERIOD
        )

        if len(indicators) < 15:
            logger.warning(f"[{st_code}] 지표 데이터 부족 (15일 미만, OBV z-score 14일 계산 불가)")
            return None

        # 장기 추세(SMA200) — 회복 재진입 판정용. 200일 미만이면 None (그 종목은 회복 재진입 대상이 아니다)
        sma200 = indicators['STCK_CLPR'].astype(float).rolling(200).mean()
        sma200_now = sma200.iloc[-1]
        sma200_prev20 = sma200.iloc[-21] if len(sma200) >= 21 else float('nan')

        yesterday = indicators.iloc[-1]
        required_cols = ['ema20', 'adx', 'plus_di', 'minus_di', 'atr', 'obv', 'obv_z']
        if not all(col in yesterday.index for col in required_cols):
            logger.warning(f"[{st_code}] 필수 지표 누락")
            return None

        if any(pd.isna(yesterday[col]) for col in required_cols):
            logger.warning(f"[{st_code}] 지표 값 NaN")
            return None

        # OBV diff 최근 13일 추출 (NaN 필터링)
        # 슬라이스 크기 13은 다음 사용처를 모두 커버:
        #   - 매수용 OBV z-score 14일 (13개 과거 diff + 오늘 1개 = 14개)
        #   - 2차 익절용 OBV z-score 14일 (동일)
        #   - 단기 OBV 누적 변화 3일 (2개 과거 diff + 오늘 1개)
        # ⚠️ 매수/익절 lookback을 14 초과로 늘리려면 이 슬라이스도 함께 키워야 함
        obv_diffs = indicators['obv'].diff()
        recent_obv_diffs = [float(x) for x in obv_diffs.iloc[-13:].tolist() if not pd.isna(x)]

        # DM14 역산 (+DM14 = +DI × ATR / 100)
        atr = float(yesterday['atr'])
        plus_dm14 = (float(yesterday['plus_di']) * atr) / 100
        minus_dm14 = (float(yesterday['minus_di']) * atr) / 100

        indicators_data = {
            "ema20": float(yesterday['ema20']),
            "adx": float(yesterday['adx']),
            "plus_dm14": plus_dm14,
            "minus_dm14": minus_dm14,
            "atr": atr,
            "obv": float(yesterday['obv']),
            "obv_z": float(yesterday['obv_z']),
            "obv_recent_diffs": recent_obv_diffs,
            "obv_ema": float(yesterday['obv_ema']),        # OBV의 EMA (실시간 증분 기준)
            "avg_vol20": float(yesterday['avg_vol20']),    # 20일 평균거래량 (accum 정규화)
            "close": float(yesterday['STCK_CLPR']),
            "open": float(yesterday['STCK_OPRC']),
            "high": float(yesterday['STCK_HGPR']),
            "low": float(yesterday['STCK_LWPR']),
            "date": yesterday['STCK_BSOP_DATE'],
            "avg_daily_amount": avg_daily_amount,
            "sma200": None if pd.isna(sma200_now) else float(sma200_now),
            "sma200_prev20": None if pd.isna(sma200_prev20) else float(sma200_prev20),
        }

        # 일목균형표(SWING_TYPE='I') 신호 값 — 같은 페이로드에 얹는다 (캐시 키가 종목 단위라 전략마다 따로 둘 수 없다. EMA 키는 그대로).
        # 분할·병합 미보정 구간이 있으면 가짜 신호가 나므로 연구와 같은 보정을 거친다. 봉이 모자라면 ichi_* 가 없고 일목 전략은 판단하지 않는다.
        ichimoku = BaseIchimokuStrategy.snapshot(clean_bars(df))
        if ichimoku:
            indicators_data.update(ichimoku)

        return indicators_data

    async def cache_single_indicators(self, mrkt_code: str, st_code: str) -> bool:
        """단일 종목 지표 캐싱 (스윙 등록 시 호출)"""
        try:
            redis_client = await Redis.get_connection()
            indicators_data = await self._calculate_indicators(mrkt_code, st_code)
            if not indicators_data:
                return False

            ttl = market_cache_ttl(mrkt_code)

            await redis_client.setex(
                f"indicators:{st_code}",
                ttl,
                json.dumps(indicators_data)
            )

            logger.info(
                f"[{st_code}] 지표 캐싱 완료: EMA={indicators_data['ema20']:.2f}, "
                f"ADX={indicators_data['adx']:.1f}, "
                f"ATR={indicators_data['atr']:.2f}, "
                f"OBV_Z={indicators_data['obv_z']:.2f}"
            )
            return True

        except Exception as e:
            logger.error(f"[{st_code}] 지표 캐싱 실패: {e}")
            return False

    async def warmup_ema_cache(self, redis_client, scope: str = "all") -> Dict[str, Any]:
        """
        지표 캐시 워밍업 (애플리케이션 시작 시 또는 스케줄 배치)

        - 대상: SWING_TRADE.USE_YN = 'Y'인 종목
        - 작업: 과거 3년 데이터로 지표 계산 → Redis 저장
        - 저장 지표: EMA20, ADX, +DI, -DI, ATR, OBV-Z

        Args:
            redis_client: Redis 클라이언트
            scope: 워밍업 대상 시장
                - "domestic": 국내(J 등 미국장 외)만
                - "overseas": 미국(NYS/NAS/AMS)만
                - "all": 전체 (기본값, 앱 시작 시 사용)

        Returns:
            워밍업 결과 (성공/실패 건수)
        """

        logger.info(f"=== 지표 캐시 워밍업 시작 (scope={scope}) ===")

        success_count = 0
        fail_count = 0

        try:
            # 1. 활성 종목 코드 조회
            active_codes = await self.repo.find_active_stock_codes()
            if scope == "overseas":
                active_codes = [(m, s) for m, s in active_codes if is_overseas(m)]
            elif scope == "domestic":
                active_codes = [(m, s) for m, s in active_codes if not is_overseas(m)]
            logger.info(f"활성 종목 수: {len(active_codes)}개")

            if not active_codes:
                logger.info("활성 종목 없음, 워밍업 스킵")
                return {"success": 0, "fail": 0, "total": 0}

            # 2. 각 종목별 지표 계산 및 캐싱
            for mrkt_code, st_code in active_codes:
                try:
                    indicators_data = await self._calculate_indicators(mrkt_code, st_code)
                    if not indicators_data:
                        fail_count += 1
                        continue

                    ttl = market_cache_ttl(mrkt_code)

                    await redis_client.setex(
                        f"indicators:{st_code}",
                        ttl,
                        json.dumps(indicators_data)
                    )

                    logger.info(
                        f"[{st_code}] 지표 캐싱 완료: EMA={indicators_data['ema20']:.2f}, "
                        f"ADX={indicators_data['adx']:.1f}, "
                        f"+DM14={indicators_data['plus_dm14']:.2f}, "
                        f"-DM14={indicators_data['minus_dm14']:.2f}, "
                        f"ATR={indicators_data['atr']:.2f}, "
                        f"OBV={indicators_data['obv']:.0f}, "
                        f"OBV_Z={indicators_data['obv_z']:.2f}"
                    )
                    success_count += 1

                except Exception as e:
                    logger.error(f"[{st_code}] 지표 캐싱 실패: {e}", exc_info=True)
                    fail_count += 1

            result = {
                "success": success_count,
                "fail": fail_count,
                "total": len(active_codes)
            }
            logger.info(
                f"=== 지표 캐시 워밍업 완료: 성공 {success_count}, 실패 {fail_count} ==="
            )
            return result

        except SQLAlchemyError as e:
            logger.error(f"지표 캐시 워밍업 DB 오류: {e}", exc_info=True)
            raise DatabaseError("지표 캐시 워밍업에 실패했습니다")