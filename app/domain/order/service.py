"""
Order Service - 비즈니스 로직
"""
import json
import logging
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.market_code import is_overseas
from app.core.order import Order, ModifyOrder
from app.core.price import normalize_order_price
from app.domain.order.schemas import OrderModifyRequest, SellAllRequest
from app.exceptions import BusinessRuleError, ExternalServiceError, NotFoundError

logger = logging.getLogger(__name__)


class OrderService:
    """주문 서비스"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_cancelable_orders(
        self,
        user_id: str,
        fk100: str = "",
        nk100: str = ""
    ) -> dict:
        """
        정정/취소 가능 주문 내역 조회

        Args:
            user_id: 사용자 ID
            fk100: 페이징 키
            nk100: 페이징 키

        Returns:
            주문 내역 리스트
        """
        from app.external.kis_api import get_cancelable_orders_api

        return await get_cancelable_orders_api(user_id, self.db, fk100, nk100)

    async def modify_or_cancel_order(
        self,
        user_id: str,
        request: OrderModifyRequest
    ) -> dict:
        """
        주문 정정/취소

        Args:
            user_id: 사용자 ID
            request: 정정/취소 요청

        Returns:
            처리 결과
        """
        from app.external.kis_api import modify_or_cancel_order_api

        # 도메인 엔티티 생성 및 검증
        modify_order = ModifyOrder.create(
            ord_orgno=request.ORD_ORGNO,
            orgn_odno=request.ORGN_ODNO,
            ord_dvsn=request.ORD_DVSN,
            rvse_cncl_dvsn_cd=request.RVSE_CNCL_DVSN_CD,
            ord_qty=request.ORD_QTY,
            ord_unpr=request.ORD_UNPR,
            qty_all_ord_yn=request.QTY_ALL_ORD_YN
        )

        # KIS API 호출
        result = await modify_or_cancel_order_api(user_id, modify_order, self.db)
        return result

    async def sell_all(self, user_id: str, request: SellAllRequest) -> dict:
        """
        전량 매도 주문

        MRKT_CODE로 국내/해외 판별 후 해당 시장의 place_order_api 호출
        - 국내: 시장가 매도 (unpr=0)
        - 해외: 미국은 시장가 미지원 → 매수1호가 지정가로 매도
        """
        from app.external import kis_api, foreign_api

        if request.SWING_ID is not None:
            swing = await self._find_sellable_swing(user_id, request)
            if swing is not None:
                return await self._sell_all_for_swing(user_id, request, swing)

        overseas = is_overseas(request.MRKT_CODE)
        ord_price = 0.0

        if overseas:
            quote = await foreign_api.get_best_quote(
                user_id, request.ST_CODE, self.db, excd=request.MRKT_CODE
            )
            if not quote or quote["bid"] <= 0:
                raise ExternalServiceError("KIS", "전량 매도 실패: 호가 조회 실패")
            ord_price = normalize_order_price(quote["bid"], is_buy=False)

        order = Order.create(
            ord_dv="sell", itm_no=request.ST_CODE, qty=request.QTY,
            unpr=ord_price, excg_cd=request.MRKT_CODE if overseas else ""
        )

        if overseas:
            result = await foreign_api.place_order_api(user_id, order, self.db)
        else:
            result = await kis_api.place_order_api(user_id, order, self.db)

        if not result or result.get("rt_cd") != "0":
            error_msg = result.get("msg1", "주문 실패") if result else "응답 없음"
            raise ExternalServiceError("KIS", f"전량 매도 실패: {error_msg}")

        return result

    async def _find_sellable_swing(self, user_id: str, request: SellAllRequest):
        """스윙 매도로 처리할 수 있는 스윙을 찾는다 — 없으면 None (주문만 하는 기존 경로로)

        소유권 검증을 건너뛰면 스윙 ID만 아는 사용자가 남의 스윙 상태를 바꿀 수 있다.
        모멘텀('M') 행은 매 실행이 KIS 잔고에 맞춰 스스로 정리하므로 여기서 건드리지 않는다.
        """
        from app.domain.swing.repository import SwingRepository

        swing = await SwingRepository(self.db).find_by_id_with_ownership(user_id, request.SWING_ID)
        if swing is None:
            raise NotFoundError("스윙 전략", request.SWING_ID)
        if swing.ST_CODE != request.ST_CODE:
            raise BusinessRuleError("스윙의 종목과 매도 종목이 다릅니다")
        if swing.SWING_TYPE == "M" or (swing.HOLD_QTY or 0) <= 0:
            return None
        return swing

    async def _current_price(self, user_id: str, request: SellAllRequest, account_no: str) -> Decimal:
        """체결가를 알 수 없을 때의 대체 기준가 (국내 시장가는 주문단가가 없다)"""
        from app.external import kis_api, foreign_api

        if is_overseas(request.MRKT_CODE):
            output = await foreign_api.get_inquire_price(
                user_id, request.ST_CODE, self.db, excd=request.MRKT_CODE, account_no=account_no
            )
            price = (output or {}).get("last")
        else:
            body = await kis_api.get_inquire_price(user_id, request.ST_CODE, self.db, account_no=account_no)
            price = (body.get("output") or {}).get("stck_prpr")
        return Decimal(str(price or 0))

    async def _sell_all_for_swing(self, user_id: str, request: SellAllRequest, swing) -> dict:
        """스윙의 전량 매도 — 자동 매도(_execute_full_sell)와 같은 경로로 이력·상태를 남긴다

        체결 이력 저장은 SwingOrderExecutor.execute_sell 안에서만 한다 (저장 지점 단일화).
        """
        from app.common.redis import Redis
        from app.domain.swing.trading import close_confirm
        from app.domain.swing.trading.order_executor import SwingOrderExecutor
        from app.domain.swing.trading.trading_strategy_factory import TradingStrategyFactory

        redis_client = await Redis.get_connection()
        pending_key = f"pending_order:{swing.SWING_ID}"
        if await redis_client.get(pending_key):
            # 확인 전까지 신규 주문 금지 — 같은 매도가 두 번 나가는 것을 막는다 (배치와 같은 규칙)
            raise BusinessRuleError("체결 확인 중인 주문이 있습니다. 잠시 후 다시 시도하세요")

        current_price = await self._current_price(user_id, request, swing.ACCOUNT_NO)
        entry_price = swing.ENTRY_PRICE  # reset_cycle 이 지우기 전에 — 연속 손실 판정용

        try:
            order_result = await SwingOrderExecutor.execute_sell(
                swing_id=swing.SWING_ID, user_id=user_id, st_code=request.ST_CODE,
                current_price=current_price, target_qty=request.QTY, signal_on_complete=0,
                db=self.db, mrkt_code=request.MRKT_CODE, reasons=["수동 매도"],
                account_no=swing.ACCOUNT_NO,
            )
            if not order_result.get("success"):
                raise ExternalServiceError("KIS", f"전량 매도 실패: {order_result.get('reason')}")

            if order_result.get("unconfirmed"):
                # 주문은 나갔으나 체결 미확인 — 다음 배치가 pending_order 로 재확인해 이력을 남긴다
                await redis_client.setex(pending_key, 86400, json.dumps(order_result["pending_order"]))
                logger.warning(f"[{request.ST_CODE}] 수동 전량 매도 체결 미확인 → 다음 사이클 재확인 대기")
                return {"rt_cd": "0", "unconfirmed": True, "msg1": "주문 접수 (체결 확인 중)"}

            if order_result["completed"]:
                strategy = TradingStrategyFactory.get_strategy(swing.SWING_TYPE)
                swing.reset_cycle(cooldown=strategy.COOLDOWN_AFTER_EXIT)
                await close_confirm.record_full_exit(
                    redis_client, swing.SWING_ID, request.MRKT_CODE,
                    entry_price=entry_price, exit_price=order_result.get("avg_price"))
            else:
                # 잔량은 취소됐다 — 보유만 줄이고 SIGNAL 유지 (자동 매도와 같다)
                swing.update_hold_qty_partial(order_result["qty"])

            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        return {"rt_cd": "0", "qty": order_result["qty"], "avg_price": order_result["avg_price"],
                "completed": order_result["completed"], "msg1": "전량 매도 체결"}
