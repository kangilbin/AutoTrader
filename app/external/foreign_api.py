"""
KIS (한국투자증권) API 해외 주식 통합 모듈
미국 주식 (나스닥) 전용 API 호출
"""
import asyncio
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.market_code import to_ovrs_excg_cd
from app.core.order import Order, ModifyOrder, same_order_no
from app.core.account_expiry import is_account_expired_message
from app.exceptions import AccountExpiredError, ExternalServiceError
from app.external.headers import kis_headers
from app.external.kis_api import _get_user_auth, _quote_auth, is_simulation, kis_fetch

logger = logging.getLogger(__name__)
settings = get_settings()


# ============================================================
# 잔고 조회
# ============================================================


def _raise_if_account_expired(body: dict, access_data: dict, user_data: dict) -> None:
    """모의투자 만료 응답이면 AccountExpiredError — 그 외 거절은 기존 처리를 그대로 둔다 (조용히 빈 값으로 흐르는 경로가 있다)"""
    if body.get("rt_cd") == "0" or access_data.get("simulation_yn") != "Y":
        return
    if is_account_expired_message(body.get("msg1")):
        raise AccountExpiredError(user_data.get("ACCOUNT_NO"))
    # 미국 만료 문구 실측용 — 모르는 거절은 조용히 빈 값으로 흐르므로 원문을 남긴다
    logger.warning("[해외 잔고] 모의 거절 응답 (만료 문구 확인용): msg_cd=%s msg1=%s",
                   body.get("msg_cd"), body.get("msg1"))


async def get_stock_balance(
    user_id: str, db: AsyncSession,
    excg_cd: str = "NASD", crcy_cd: str = "USD",
    fk200="", nk200="", result: Optional[List] = None,
    account_no: str = None,
):
    """해외 주식 잔고 조회 (TTTS3012R) — 체결 즉시 반영되는 보유 종목/평가금액

    실시간 보유 수량/매입금액/평가손익은 본 API를 사용한다.
    output2에는 외화 예수금이 없으므로, USD 현금/주문가능금액은
    `get_present_balance`(체결기준현재잔고)에서 별도로 가져온다.
    """
    user_data, access_data = await _get_user_auth(user_id, db, account_no)

    path = "uapi/overseas-stock/v1/trading/inquire-balance"
    url = settings.DEV_API_URL if access_data.get("simulation_yn") == "Y" else settings.REAL_API_URL
    api_url = f"{url}/{path}"

    tr_id = "VTTS3012R" if access_data.get("simulation_yn") == "Y" else "TTTS3012R"

    headers = kis_headers(access_data, tr_id=tr_id)
    query = {
        "CANO": user_data.get("ACCOUNT_NO")[:8],
        "ACNT_PRDT_CD": user_data.get("ACCOUNT_NO")[-2:],
        "OVRS_EXCG_CD": excg_cd,
        "TR_CRCY_CD": crcy_cd,
        "CTX_AREA_FK200": fk200,
        "CTX_AREA_NK200": nk200,
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    _raise_if_account_expired(body, access_data, user_data)
    header = response["header"]
    tr_cont = header.get("tr_cont")

    if result is None:
        result = list(body.get("output1", []))
    else:
        result.extend(body.get("output1", []))

    output2 = body.get("output2", {})

    if tr_cont in ("F", "M"):
        await asyncio.sleep(0.3)  # KIS API 초당 거래건수 제한 방지
        return await get_stock_balance(
            user_id, db, excg_cd, crcy_cd,
            body.get("ctx_area_fk200", ""),
            body.get("ctx_area_nk200", ""),
            result, account_no
        )

    # 보유 종목 정규화 — mapping_swing이 기대하는 키 이름으로 변환 (USD 기준)
    output1 = [
        {
            "pdno": item.get("ovrs_pdno"),
            "prdt_name": item.get("ovrs_item_name"),
            "hldg_qty": item.get("ovrs_cblc_qty", "0"),
            "ord_psbl_qty": item.get("ord_psbl_qty", "0"),
            "pchs_avg_pric": item.get("pchs_avg_pric", "0"),
            "pchs_amt": item.get("frcr_pchs_amt1", "0"),
            "evlu_amt": item.get("ovrs_stck_evlu_amt", "0"),
            "evlu_pfls_amt": item.get("frcr_evlu_pfls_amt", "0"),
            "evlu_pfls_rt": item.get("evlu_pfls_rt", "0"),
            "prpr": item.get("now_pric2", "0"),
            "ovrs_excg_cd": item.get("ovrs_excg_cd"),
        }
        for item in result
    ]

    return {"output1": output1, "output2": output2}


async def get_present_balance(
    user_id: str, db: AsyncSession, crcy_cd: str = "USD", account_no: str = None,
):
    """해외주식 체결기준현재잔고 (CTRP6504R / 모의 VTRP6504R) — 외화 예수금 조회

    가용자본과 현금 표시 모두 외화예수금 기준이다.
    - 총평가·현금 산출(mapping_swing): 국내(dnca_tot_amt 예수금총금액)와 같은 예수금 기준.
      스윙 배정은 예산 분할이지 주문이 아니므로 수수료 예비분을 뺀 주문가능금액을 쓰지 않는다.
      (해외증거금 API의 외화주문가능금액은 실전 계좌에서 예수금이 있어도 0으로 내려왔다.)
    - 현금 자산 표시(mapping_swing): 외화예수금

    실전/모의 소스가 다르다 (2026-10 실측):
    - 실전: output2 통화별 행의 frcr_dncl_amt_2 (외화 원본 값, 예: 400.000000)
    - 모의: output2 금액이 전부 0이고 output3만 유효 → frcr_evlu_tota(외화 현금의 원화 환산)
      ÷ 해당 통화 환율. 실전에서 535680 ÷ 1339.2 = 400 으로 해석을 검증했다.
      frcr_evlu_tota는 전 외화 합계라 USD 외 외화가 있으면 섞인다 (모의는 USD만 사용).
    ⚠️ output3의 dncl_amt는 실전/모의 모두 0, tot_dncl_amt·tot_asst_amt는 원화 현금이 섞인다.

    Returns:
        {"dnca_amt": 외화예수금, "exrt": 환율} (값은 문자열)
        모의에서 환율이 없어 환산할 수 없으면 None — 호출부는 현금을 '미지원'으로 처리한다.
    """
    user_data, access_data = await _get_user_auth(user_id, db, account_no)
    sim = access_data.get("simulation_yn") == "Y"

    path = "uapi/overseas-stock/v1/trading/inquire-present-balance"
    api_url = f"{settings.DEV_API_URL if sim else settings.REAL_API_URL}/{path}"

    tr_id = "VTRP6504R" if sim else "CTRP6504R"

    headers = kis_headers(access_data, tr_id=tr_id)
    query = {
        "CANO": user_data.get("ACCOUNT_NO")[:8],
        "ACNT_PRDT_CD": user_data.get("ACCOUNT_NO")[-2:],
        "WCRC_FRCR_DVSN_CD": "01",  # 01: 원화, 02: 외화
        "NATN_CD": "840",           # 미국
        "TR_MKET_CD": "00",         # 전체
        "INQR_DVSN_CD": "00",       # 전체
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    _raise_if_account_expired(body, access_data, user_data)

    output2 = body.get("output2") or []
    if isinstance(output2, dict):  # 단건이 dict로 오는 경우 대비
        output2 = [output2]
    currency_row = next((row for row in output2 if row.get("crcy_cd") == crcy_cd), {})
    exrt = currency_row.get("frst_bltn_exrt", "0")

    if not sim:
        # 외화 행이 없으면 해당 통화 예수금이 없는 것 → 0
        return {"dnca_amt": currency_row.get("frcr_dncl_amt_2", "0"), "exrt": exrt}

    try:
        rate = Decimal(str(exrt or 0))
        frcr_krw = Decimal(str((body.get("output3") or {}).get("frcr_evlu_tota") or 0))
    except InvalidOperation:
        rate = Decimal(0)
    if rate <= 0:
        logger.warning(f"모의 해외 예수금 환산 불가 (환율={exrt!r}) → 현금 미지원 처리")
        return None

    return {"dnca_amt": str((frcr_krw / rate).quantize(Decimal("0.01"))), "exrt": exrt}


async def get_us_holdings(user_id: str, db: AsyncSession, account_no: str = None):
    """미국 전 거래소 보유종목 조회 — OVRS_EXCG_CD="NASD"(미국전체) 1회 호출 (실전·모의 공통)

    KIS 명세상 모의는 거래소별(NASD/NYSE/AMEX) 조회지만, 실측상 모의 NASD 조회도
    NYSE 종목(CRCL, S)을 함께 돌려줘 실전처럼 1회로 조회한다 (예전엔 3회 순회 + pdno 중복 제거).
    ⚠️ 모의 NASD 조회에 AMEX 종목이 포함되는지는 미확인. 빠진다면 모의에서 AMEX 스윙이
       실보유 0주로 판정된다 (fetch_broker_position → 배치 실보유 대조).

    소비처는 output1만 사용한다 (평가합계 재계산, 현금은 get_present_balance 별도).
    """
    return await get_stock_balance(user_id, db, excg_cd="NASD", account_no=account_no)


async def get_buying_power(
    user_id: str, db: AsyncSession, st_code: str, excd: str, price: float = 1.0, account_no: str = None,
) -> Optional[dict]:
    """해외 매수가능금액조회 (실전 TTTS3007R / 모의 VTTS3007R) — 지금 이 계좌로 **실제 주문할 수 있는 외화**

    체결기준현재잔고의 외화예수금과 다르다 (모의 실측: 예수금 $240,095 vs 주문가능외화 $86,212). 주문 거절을 피하려면
    '살 수 있는 돈'은 이 값으로 판단한다. `sll_ruse_psbl_amt`(매도대금 재사용 가능)도 함께 돌려준다 — 파킹 ETF 를 판 뒤
    곧바로 재매수할 수 있는지의 근거다. 금액은 종목·가격에 영향을 받지 않는다(수량 계산용 입력).

    KIS 명세(2026-11-01 확인):
    - ovrs_ord_psbl_amt: 해외주문가능금액 — 앱 해외주식 주문화면의 **"외화"** 기준 주문가능금액
    - ord_psbl_frcr_amt: 주문가능외화금액
    - sll_ruse_psbl_amt: 매도재사용가능금액 — "가능금액 산정 시 사용"하는 값이라 위 주문가능금액에 이미 반영된 입력으로 본다.
      더하면 이중 계산이 될 수 있어 더하지 않고 `reuse` 로 돌려주기만 한다 (파킹 ETF 해제 직후 변화는 모의 주문 테스트로 측정)
    - frcr_ord_psbl_amt1: 앱 주문화면의 **"통합"**(원화 환전 포함) 기준 주문가능금액 — 쓰지 않는다
    - echm_af_ord_psbl_*: 명세상 사용되지 않는 항목 (모의에서는 값이 채워져 나오지만 쓰지 않는다)

    cash = min(ord_psbl_frcr_amt, ovrs_ord_psbl_amt) — 통합증거금으로 원화가 환전돼 쓰이는 매수력은 세지 않는다 (보수적:
    통합증거금 계좌는 실제로는 더 살 수 있지만 모자라서 거절되는 일은 없다).

    Returns:
        {"cash": 주문가능외화, "reuse": 매도대금 재사용 가능액, "raw": 응답 output} — 조회 실패·이상 응답은 None
        (호출부가 '알 수 없음'으로 처리한다. 예외를 던지지 않는다)
    """
    try:
        user_data, access_data = await _get_user_auth(user_id, db, account_no)
        sim = access_data.get("simulation_yn") == "Y"
        url = settings.DEV_API_URL if sim else settings.REAL_API_URL
        api_url = f"{url}/uapi/overseas-stock/v1/trading/inquire-psamount"
        headers = kis_headers(access_data, tr_id="VTTS3007R" if sim else "TTTS3007R")
        query = {
            "CANO": user_data.get("ACCOUNT_NO")[:8],
            "ACNT_PRDT_CD": user_data.get("ACCOUNT_NO")[-2:],
            "OVRS_EXCG_CD": to_ovrs_excg_cd(excd),
            # 지수 표기(1e-05)가 되지 않게 고정 소수점으로 쓰되 뒤의 0 은 뗀다. 명세의 (23.8)은 소수 '최대' 8자리라는 뜻이고,
            # 8자리를 채워 보내면(100.00000000) 증권사가 INVALID INPUT_FILED_SIZE 로 거절한다 (모의 실측 2026-11-01)
            "OVRS_ORD_UNPR": f"{float(price):.8f}".rstrip("0").rstrip(".") or "0",
            "ITEM_CD": st_code,
        }
        response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
        body = response["body"]
        if body.get("rt_cd") != "0":
            logger.warning(f"[해외 매수가능조회] 실패: {body.get('msg1')}")
            return None
        out = body.get("output") or {}
        cash = min(float(out.get("ord_psbl_frcr_amt")), float(out.get("ovrs_ord_psbl_amt")))
        return {"cash": cash, "reuse": float(out.get("sll_ruse_psbl_amt") or 0), "raw": out}
    except Exception as e:
        logger.warning(f"[해외 매수가능조회] 오류 → 알 수 없음으로 처리: {e}")
        return None


# ============================================================
# 주문
# ============================================================

async def place_order_api(user_id: str, order: Order, db: AsyncSession, account_no: str = None):
    """해외 주식 주문 (미국)"""
    user_data, access_data = await _get_user_auth(user_id, db, account_no)
    url = settings.DEV_API_URL if access_data.get("simulation_yn") == "Y" else settings.REAL_API_URL
    path = "uapi/overseas-stock/v1/trading/order"
    api_url = f"{url}/{path}"

    sim = access_data.get("simulation_yn") == "Y"
    if order.ord_dv == "buy":
        tr_id = "VTTT1002U" if sim else "JTTT1002U"  # 미국 매수
    elif order.ord_dv == "sell":
        tr_id = "VTTT1001U" if sim else "JTTT1006U"  # 미국 매도
    else:
        return None

    headers = kis_headers(access_data, tr_id=tr_id)
    query = {
        "CANO": user_data.get("ACCOUNT_NO")[:8],
        "ACNT_PRDT_CD": user_data.get("ACCOUNT_NO")[-2:],
        "OVRS_EXCG_CD": to_ovrs_excg_cd(order.excg_cd),  # 정식코드(NAS/NYS/AMS) → NASD/NYSE/AMEX
        "PDNO": order.itm_no,
        "ORD_QTY": str(order.qty),
        "OVRS_ORD_UNPR": str(order.unpr),
        "ORD_SVR_DVSN_CD": "0",
        "ORD_DVSN": "00",  # 지정가 (미국 시장가 제한)
    }
    if order.ord_dv == "sell":
        query["SLL_TYPE"] = "00"  # 판매유형 — 매도만 "00", 매수는 필드를 보내지 않는다 (KIS 명세)
    response = await kis_fetch("POST", api_url, access_data, json=query, headers=headers, order=True)
    body = response["body"]
    return body


# ============================================================
# 주문 정정/취소
# ============================================================

async def modify_or_cancel_order_api(user_id: str, order: ModifyOrder, db: AsyncSession, account_no: str = None):
    """해외 주식 주문 정정/취소"""
    user_data, access_data = await _get_user_auth(user_id, db, account_no)
    url = settings.DEV_API_URL if access_data.get("simulation_yn") == "Y" else settings.REAL_API_URL
    path = "uapi/overseas-stock/v1/trading/order-rvsecncl"
    api_url = f"{url}/{path}"

    sim = access_data.get("simulation_yn") == "Y"
    tr_id = "VTTT1004U" if sim else "JTTT1004U"

    ord_qty = 0 if order.qty_all_ord_yn == 'Y' else order.ord_qty

    headers = kis_headers(access_data, tr_id=tr_id)
    query = {
        "CANO": user_data.get("ACCOUNT_NO")[:8],
        "ACNT_PRDT_CD": user_data.get("ACCOUNT_NO")[-2:],
        "OVRS_EXCG_CD": to_ovrs_excg_cd(order.excg_cd or "NAS"),
        "PDNO": order.pdno,
        "ORGN_ODNO": order.orgn_odno,
        "RVSE_CNCL_DVSN_CD": order.rvse_cncl_dvsn_cd,
        "ORD_QTY": str(ord_qty),
        "OVRS_ORD_UNPR": str(order.ord_unpr) if order.rvse_cncl_dvsn_cd == '01' else "0",
    }
    response = await kis_fetch("POST", api_url, access_data, json=query, headers=headers)
    body = response["body"]
    return body


# ============================================================
# 미체결 내역 조회
# ============================================================

async def get_inquire_daily_ccld_obj(user_id: str, db: AsyncSession, excg_cd: str = "NAS", fk200="", nk200="",
                                     account_no: str = None):
    """해외 주식 미체결 내역 조회 (excg_cd: 정식코드 NAS/NYS/AMS)

    ⚠️ 체결 확인에 쓰지 말 것 — 완전 체결된 주문은 이 목록에서 빠지므로
    "체결됨"과 "주문이 없음"을 구분할 수 없다. 체결 확인은
    get_inquire_ccnl_obj(주문체결내역)를 사용한다. 본 API는 잔량 확인 용도다.

    ⚠️ KIS 명세상 모의투자 미지원(TTTS3018R) → 모의 계정은 None 반환.
    """
    user_data, access_data = await _get_user_auth(user_id, db, account_no)

    # 모의투자는 본 API(TTTS3018R) 미지원 — 실전 호스트 오호출 방지
    if access_data.get("simulation_yn") == "Y":
        return None

    url = settings.REAL_API_URL
    tr_id = "TTTS3018R"

    path = 'uapi/overseas-stock/v1/trading/inquire-nccs'
    api_url = f"{url}/{path}"

    headers = kis_headers(access_data, tr_id=tr_id)
    query = {
        "CANO": user_data.get("ACCOUNT_NO")[:8],
        "ACNT_PRDT_CD": user_data.get("ACCOUNT_NO")[-2:],
        "OVRS_EXCG_CD": to_ovrs_excg_cd(excg_cd),
        "SORT_SQN": "DS",
        "CTX_AREA_FK200": fk200,
        "CTX_AREA_NK200": nk200,
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    return body


CCNL_MAX_PAGES = 20   # 주문체결내역 연속조회 상한 — 무한 반복 방지


async def get_inquire_ccnl_obj(
    user_id: str, db: AsyncSession, excg_cd: str = "NAS",
    ord_strt_dt: str = None, ord_end_dt: str = None,
    ccld_nccs_dvsn: str = "00", fk200="", nk200="",
    account_no: str = None,
):
    """해외 주식 주문체결내역 조회 (TTTS3035R / 모의 VTTS3035R)

    체결·미체결을 모두 담으므로 체결 확인의 소스로 사용한다.
    미체결내역(TTTS3018R)은 완전 체결된 주문이 목록에서 빠지므로 쓸 수 없다.

    Args:
        ccld_nccs_dvsn: 00 전체 / 01 체결 / 02 미체결
        ord_strt_dt~ord_end_dt: 주문일자 구간. 기본값은 전일~당일 —
            미국 정규장(22:30~05:00 KST)이 자정을 넘겨 주문일자가 갈리기 때문.
    """
    user_data, access_data = await _get_user_auth(user_id, db, account_no)
    sim = access_data.get("simulation_yn") == "Y"

    url = settings.DEV_API_URL if sim else settings.REAL_API_URL
    tr_id = "VTTS3035R" if sim else "TTTS3035R"
    path = "uapi/overseas-stock/v1/trading/inquire-ccnl"
    api_url = f"{url}/{path}"

    now = datetime.now()
    if ord_strt_dt is None:
        ord_strt_dt = (now - timedelta(days=1)).strftime("%Y%m%d")
    if ord_end_dt is None:
        ord_end_dt = now.strftime("%Y%m%d")

    headers = kis_headers(access_data, tr_id=tr_id)
    query = {
        "CANO": user_data.get("ACCOUNT_NO")[:8],
        "ACNT_PRDT_CD": user_data.get("ACCOUNT_NO")[-2:],
        "PDNO": "",
        "ORD_STRT_DT": ord_strt_dt,
        "ORD_END_DT": ord_end_dt,
        "SLL_BUY_DVSN": "00",  # 전체
        "CCLD_NCCS_DVSN": ccld_nccs_dvsn,
        "OVRS_EXCG_CD": to_ovrs_excg_cd(excg_cd),
        "SORT_SQN": "DS",
        "ORD_DT": "",
        "ORD_GNO_BRNO": "",
        "ODNO": "",
        "CTX_AREA_FK200": fk200,
        "CTX_AREA_NK200": nk200,
    }
    # 한 페이지만 읽으면 하루 주문이 쌓였을 때 방금 낸 주문이 목록에서 빠진다 (모의: 1페이지 15건, 오래된 순 —
    # 정렬 옵션은 모의가 무시한다). 체결 확인·미확인 주문 복구가 모두 이 목록에 의존하므로 끝까지 읽는다.
    body = None
    for _ in range(CCNL_MAX_PAGES):
        response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
        page = response["body"]
        if body is None:
            body = page
        else:
            body["output"] = (body.get("output") or []) + (page.get("output") or [])
        if page.get("rt_cd") != "0" or response["header"].get("tr_cont") not in ("F", "M"):
            break
        query = {**query, "CTX_AREA_FK200": page.get("ctx_area_fk200", ""), "CTX_AREA_NK200": page.get("ctx_area_nk200", "")}
        headers = kis_headers(access_data, tr_id=tr_id, extra={"tr_cont": "N"})
    return body


# ============================================================
# 체결 확인
# ============================================================


class _Unsupported:
    """체결 조회 자체가 불가함을 나타내는 마커 (모의투자 미지원 등)

    '아직 미체결(None)'과 '확인할 방법이 없음'을 호출부가 구분해야 하므로 별도 값으로 둔다.
    falsy라서 기존 `if not execution` 검사에는 그대로 걸린다.
    """
    __slots__ = ()

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "UNSUPPORTED"


UNSUPPORTED = _Unsupported()

async def check_order_execution(
    user_id: str, order_no: str, db: AsyncSession,
    excg_cd: str = "NAS",
    max_retry: int = 3, delay: float = 2.0,
    account_no: str = None,
) -> Optional[dict]:
    """
    해외 주식 체결 확인 (폴링) — 주문체결내역(TTTS3035R/VTTS3035R) 기준
    미국 장은 체결 지연이 길 수 있어 delay 2초 기본값

    Returns:
        체결 정보 / None(아직 미체결) / UNSUPPORTED(조회 자체가 불가 - 모의 미지원 등)
    """
    sim = await is_simulation(user_id, db, account_no)

    for attempt in range(max_retry):
        try:
            body = await get_inquire_ccnl_obj(user_id, db, excg_cd, account_no=account_no)
        except ExternalServiceError as e:
            # 모의는 TR 미지원 시 오류가 나므로 재시도 없이 '확인 불가'로 확정한다
            if sim:
                logger.warning(f"[체결확인-해외] 모의투자 주문체결내역 조회 불가({e}) → 확인 미지원 처리")
                return UNSUPPORTED
            logger.error(f"[체결확인-해외] 오류: {e}, 재시도 {attempt + 1}/{max_retry}")
            await asyncio.sleep(delay)
            continue

        if not body or body.get("rt_cd") != "0":
            msg = body.get("msg1", "응답 없음") if body else "응답 없음"
            if sim:
                logger.warning(f"[체결확인-해외] 모의투자 주문체결내역 응답 오류({msg}) → 확인 미지원 처리")
                return UNSUPPORTED
            logger.warning(f"[체결확인-해외] 응답 오류({msg}), 재시도 {attempt + 1}/{max_retry}")
            await asyncio.sleep(delay)
            continue

        for order in body.get("output") or []:
            # KIS는 주문 전송 응답('0000041672')과 체결내역('41672')의 패딩이 달라
            # 문자열 직접 비교 시 같은 주문을 못 찾는다 → 선행 0 무시 비교
            if not same_order_no(order.get("odno"), order_no):
                continue

            executed_qty = int(float(order.get("ft_ccld_qty") or 0))
            if executed_qty > 0:
                return {
                    "order_no": order_no,
                    "st_code": order.get("pdno"),
                    "avg_price": float(order.get("ft_ccld_unpr3") or 0),
                    "executed_qty": executed_qty,
                    "executed_amt": float(order.get("ft_ccld_amt3") or 0),
                    "trade_type": order.get("sll_buy_dvsn_cd"),
                    "remaining_qty": int(float(order.get("nccs_qty") or 0)),
                }

            reject = order.get("rjct_rson_name") or order.get("rjct_rson")
            logger.info(
                f"[체결확인-해외] 주문 {order_no} 미체결"
                + (f" (거부사유: {reject})" if reject else "")
                + f", 재시도 {attempt + 1}/{max_retry}"
            )
            break

        await asyncio.sleep(delay)

    logger.warning(f"[체결확인-해외] 주문 {order_no} 체결 확인 실패 (max_retry 초과)")
    return None


async def find_executions(user_id: str, db: AsyncSession, st_code: str, side: str,
                          start_dt: str, end_dt: str, excg_cd: str = "NAS",
                          account_no: str = None) -> Optional[list]:
    """주문번호 없이 종목·매수/매도 구분으로 주문 내역 조회 (해외) — kis_api.find_executions 와 같은 형태

    주문일시는 KST 로 통일한다 — 국내주문일자(dmst_ord_dt)·당사주문시각(thco_ord_tmd)을 우선 쓴다.
    모의계좌 실측(2026-09-29)에서는 ord_dt/ord_tmd 도 같은 값(KST)이었지만, 이름이 KST 를
    보장하는 필드를 먼저 봐서 실전 응답이 현지 일자를 주더라도 매칭 시각이 어긋나지 않게 한다.

    Returns:
        [{order_no, ord_dt, ord_tmd, ord_qty, executed_qty, avg_price, executed_amt}]
        조회 실패·모의 미지원 시 None ('없음'과 구분)
    """
    from app.external.kis_api import SIDE_CODES

    try:
        body = await get_inquire_ccnl_obj(
            user_id, db, excg_cd, ord_strt_dt=start_dt, ord_end_dt=end_dt, account_no=account_no
        )
    except ExternalServiceError as e:
        logger.error(f"[체결조회-해외] {st_code} 주문내역 조회 실패: {e}")
        return None
    if not body or body.get("rt_cd") != "0":
        logger.error(f"[체결조회-해외] {st_code} 주문내역 응답 오류: {body.get('msg1') if body else None}")
        return None

    side_cd = SIDE_CODES[side]
    return [
        {
            "order_no": o.get("odno"),
            "ord_dt": o.get("dmst_ord_dt") or o.get("ord_dt", ""),
            "ord_tmd": o.get("thco_ord_tmd") or o.get("ord_tmd", ""),
            "ord_qty": int(float(o.get("ft_ord_qty") or 0)),
            "executed_qty": int(float(o.get("ft_ccld_qty") or 0)),
            "avg_price": float(o.get("ft_ccld_unpr3") or 0),
            "executed_amt": float(o.get("ft_ccld_amt3") or 0),
        }
        for o in body.get("output") or []
        if o.get("pdno") == st_code and o.get("sll_buy_dvsn_cd") == side_cd
    ]


# ============================================================
# 시세 조회
# ============================================================

async def get_inquire_price(user_id: str, code: str, db: AsyncSession, excd: str = "NAS", account_no: str = None,
                            access_data: Optional[dict] = None):
    """해외 주식 현재가상세 조회 (HHDFS76200200) — excd: 정식코드 NYS/NAS/AMS
ㅂ
    현재체결가(HHDFS00000300)와 달리 open/high/low 를 함께 제공하여
    실시간 지표(ATR 등) 계산에 필요한 당일 고가/저가를 얻을 수 있다.
    단, 현지통화 등락률 필드는 없으므로 (last-base)/base 로 계산해 사용한다.

    access_data: 호출측이 미리 고른 인증 (여러 TR을 같은 키로 이어 부를 때)
    """
    access_data = access_data or await _quote_auth(user_id, db, account_no)
    url = settings.DEV_API_URL if access_data.get("simulation_yn") == "Y" else settings.REAL_API_URL
    path = "uapi/overseas-price/v1/quotations/price-detail"
    api_url = f"{url}/{path}"

    headers = kis_headers(access_data, tr_id="HHDFS76200200")
    query = {
        "AUTH": "",
        "EXCD": excd,
        "SYMB": code,
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    return body.get("output")


async def get_target_price(user_id: str, code: str, db: AsyncSession, excd: str = "NAS",
                           access_data: dict = None):
    """해외 종목 일별 시세 조회 (배치용 — BATCH_USER_ID의 인증키로 조회)

    kis_api.get_target_price와 동일한 이유로 `mgnt` 전용 토큰 경로를 제거했다.
    시세 TR은 계좌가 필요 없으므로 계좌 무관 토큰을 쓴다.
    URL 규칙은 같은 TR(HHDFS76240000)을 쓰는 get_stock_data와 일치시킨다.
    """
    access_data = access_data or await _quote_auth(user_id, db)

    url = settings.DEV_API_URL if access_data.get("simulation_yn") == "Y" else settings.REAL_API_URL
    path = 'uapi/overseas-price/v1/quotations/dailyprice'
    api_url = f"{url}/{path}"

    headers = kis_headers(access_data, tr_id="HHDFS76240000")
    query = {
        "AUTH": "",
        "EXCD": excd,
        "SYMB": code,
        "GUBN": "0",
        "BYMD": "",
        "MODP": "0",
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    output = body.get("output2", [])
    if not output:
        # 조용히 None을 돌려주면 수집 배치가 '성공'으로 집계해 그날 미국 일봉이
        # 로그 없이 비고, 그 구멍이 이후 지표 워밍업을 오염시킨다. 국내와 동일하게 실패로 올린다.
        raise ExternalServiceError("KIS", f"{code}({excd}) 일별 시세 조회 실패")
    return output[0]


async def get_stock_data(user_id: str, code: str, start_date: str, end_date: str, db: AsyncSession, excd: str = "NAS", account_no: str = None,
                         access_data: Optional[dict] = None):
    """해외 주식 기간별 데이터 조회 (excd: 정식코드 NYS/NAS/AMS)

    TR은 end_date(BYMD)부터 과거로 최대 100봉을 준다 — start_date 는 쓰지 않는다.
    """
    access_data = access_data or await _quote_auth(user_id, db, account_no)
    url = settings.DEV_API_URL if access_data.get("simulation_yn") == "Y" else settings.REAL_API_URL
    path = "uapi/overseas-price/v1/quotations/dailyprice"
    api_url = f"{url}/{path}"

    headers = kis_headers(access_data, tr_id="HHDFS76240000")

    params = {
        "AUTH": "",
        "EXCD": excd,
        "SYMB": code,
        "GUBN": "0",
        "BYMD": end_date,
        "MODP": "0",
    }

    response = await kis_fetch("GET", api_url, access_data, params=params, headers=headers)
    body = response["body"]

    # API 응답 키를 DB 스키마에 맞게 변환
    if body and "output2" in body:
        for item in body["output2"]:
            converted_item = {}
            column_mapping = {
                'open': 'STCK_OPRC',
                'high': 'STCK_HGPR',
                'low': 'STCK_LWPR',
                'clos': 'STCK_CLPR',
                'tvol': 'ACML_VOL',
                'xymd': 'STCK_BSOP_DATE',
            }
            for api_key, db_key in column_mapping.items():
                if api_key in item:
                    converted_item[db_key] = item[api_key]

            converted_item["ST_CODE"] = code
            item.clear()
            item.update(converted_item)

    return body


async def get_news_titles(user_id: str, code: str, db: AsyncSession, excd: str = "NAS",
                          data_dt: str = "", data_tm: str = "", access_data: Optional[dict] = None) -> list:
    """해외뉴스종합(제목) — 최대 10건, 최신순. 제목은 한국어 번역본

    NATION_CD·EXCHANGE_CD·SYMB 를 모두 지정해야 해당 종목 기사가 온다 (거래소를 비우면 0건).
    다음 페이지는 받은 목록 마지막 기사의 data_dt/data_tm 을 넘긴다 — 그 기사가 다시 포함되므로
    호출측에서 news_key 로 중복을 걸러야 한다.
    """
    access_data = access_data or await _quote_auth(user_id, db)
    url = settings.DEV_API_URL if access_data.get("simulation_yn") == "Y" else settings.REAL_API_URL
    headers = kis_headers(access_data, tr_id="HHPSTH60100C1")
    query = {
        "INFO_GB": "",
        "CLASS_CD": "",
        "NATION_CD": "US",
        "EXCHANGE_CD": excd,
        "SYMB": code,
        "DATA_DT": data_dt,
        "DATA_TM": data_tm,
        "CTS": "",
    }
    response = await kis_fetch("GET", f"{url}/uapi/overseas-price/v1/quotations/news-title",
                               access_data, params=query, headers=headers)
    return response["body"].get("outblock1") or []


async def get_inquire_asking_price(user_id: str, code: str, db: AsyncSession, excd: str = "NAS", account_no: str = None):
    """해외 주식 호가 조회 (excd: 정식코드 NYS/NAS/AMS)"""
    access_data = await _quote_auth(user_id, db, account_no)
    url = settings.DEV_API_URL if access_data.get("simulation_yn") == "Y" else settings.REAL_API_URL
    path = "uapi/overseas-price/v1/quotations/inquire-asking-price"
    api_url = f"{url}/{path}"

    headers = kis_headers(access_data, tr_id="HHDFS76200100")
    query = {
        "AUTH": "",
        "EXCD": excd,
        "SYMB": code,
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    return body


def _to_float(value) -> float:
    """KIS 응답 문자열 → float (빈값/비정상 값은 0)"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


async def get_best_quote(user_id: str, code: str, db: AsyncSession, excd: str = "NAS",
                         account_no: str = None) -> Optional[dict]:
    """해외 주식 최우선 호가 조회 (매도1호가/매수1호가)

    미국은 지정가(ORD_DVSN "00")만 가능하므로 주문 단가를 직접 정해야 한다.
    현재가(last)는 '마지막 체결가'라 그 사이 호가가 움직였으면 체결되지 않으므로,
    즉시 체결되는 반대편 호가를 단가로 쓴다. (매수→ask, 매도→bid)

    Returns:
        {"ask": 매도1호가, "bid": 매수1호가} 또는 None(조회/파싱 실패)
    """
    body = await get_inquire_asking_price(user_id, code, db, excd, account_no=account_no)
    if not body:
        return None

    # 해외 호가는 output2에 1~10호가를 pask1..pask10 / pbid1..pbid10 형태로 평면 담아
    # '단일 객체'로 내려준다(국내와 달리 배열이 아님). 다만 배열로 오는 케이스도 방어한다.
    # (output1은 기본 시세(last/open/high/low)라 호가 필드가 없다)
    rows = body.get("output2")
    if isinstance(rows, dict):
        quote = rows
    elif isinstance(rows, list) and rows:
        quote = rows[0]
    else:
        quote = None

    if not isinstance(quote, dict):
        logger.warning(
            f"[호가조회] {code}({excd}) output2 없음/형식 불일치 "
            f"(type={type(rows).__name__}, 응답 키={list(body.keys())})"
        )
        return None

    ask = _to_float(quote.get("pask1"))
    bid = _to_float(quote.get("pbid1"))

    if ask <= 0 and bid <= 0:
        logger.warning(f"[호가조회] {code}({excd}) 최우선호가 없음 (output2 키={list(quote.keys())})")
        return None

    return {"ask": ask, "bid": bid}


# ============================================================
# 순위 조회
# ============================================================

async def get_fluctuation_rank(user_id: str, db: AsyncSession, rank_sort_cls_code: str = "0", excd: str = "NAS", account_no: str = None):
    """해외주식 등락률 순위"""
    access_data = await _quote_auth(user_id, db, account_no)
    path = "uapi/overseas-stock/v1/ranking/price-fluct"
    url = settings.REAL_API_URL
    api_url = f"{url}/{path}"

    headers = kis_headers(access_data, tr_id="HHDFS76260000")
    query = {
        "KEYB": "",
        "AUTH": "",
        "EXCD": excd,
        "GUBN": rank_sort_cls_code,
        "MINX": "4",
        "VOL_RANG": "5",
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    return body.get("output2")


async def get_volume_rank(user_id: str, db: AsyncSession, excd: str = "NAS", account_no: str = None):
    """해외주식 거래량 순위 (excd: 정식코드 NYS/NAS/AMS)"""
    access_data = await _quote_auth(user_id, db, account_no)
    path = "uapi/overseas-stock/v1/ranking/trade-vol"
    url = settings.REAL_API_URL
    api_url = f"{url}/{path}"

    headers = kis_headers(access_data, tr_id="HHDFS76270000")
    query = {
        "KEYB": "",
        "AUTH": "",
        "EXCD": excd,
        "NDAY": "0",
        "MINX": "4",
        "VOL_RANG": "4",
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    return body.get("output2")


async def get_volume_power_rank(user_id: str, db: AsyncSession, excd: str = "NAS", account_no: str = None):
    """해외주식 체결강도 순위"""
    access_data = await _quote_auth(user_id, db, account_no)
    path = "uapi/overseas-stock/v1/ranking/volume-power"
    url = settings.REAL_API_URL
    api_url = f"{url}/{path}"

    headers = kis_headers(access_data, tr_id="HHDFS76280000")
    query = {
        "KEYB": "",
        "AUTH": "",
        "EXCD": excd,
        "NDAY": "8",
        "VOL_RANG": "4",
    }
    response = await kis_fetch("GET", api_url, access_data, params=query, headers=headers)
    body = response["body"]
    return body.get("output2")
