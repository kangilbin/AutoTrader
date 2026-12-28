"""수동 전량 매도(SWING_ID 포함) — 스윙 매도와 같은 경로로 이력·상태가 남는지

실행: uv run pytest tests/test_sell_all_swing.py -v
KIS·Redis·DB 는 목킹한다 (주문은 나가지 않는다).
"""
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from app.domain.order.schemas import SellAllRequest
from app.domain.order.service import OrderService
from app.domain.swing.entity import SwingTrade
from app.exceptions import BusinessRuleError, NotFoundError

EXEC = "app.domain.swing.trading.order_executor.SwingOrderExecutor.execute_sell"


def _swing(swing_type="S", hold=10, signal=1):
    s = SwingTrade()
    s.SWING_ID, s.ACCOUNT_NO, s.ST_CODE, s.SWING_TYPE = 7, "1234", "005930", swing_type
    s.SIGNAL, s.HOLD_QTY, s.ENTRY_PRICE = signal, hold, 70000
    return s


def _req(**kw):
    return SellAllRequest(ST_CODE="005930", MRKT_CODE="J", QTY=10, SWING_ID=7, **kw)


class SellAllSwingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = MagicMock(commit=AsyncMock(), rollback=AsyncMock())
        self.redis = MagicMock(get=AsyncMock(return_value=None), setex=AsyncMock())
        self.swing = _swing()
        stack = [
            patch("app.domain.swing.repository.SwingRepository.find_by_id_with_ownership",
                  new=AsyncMock(side_effect=lambda u, i: self.swing)),
            patch("app.common.redis.Redis.get_connection", new=AsyncMock(return_value=self.redis)),
            patch.object(OrderService, "_current_price", new=AsyncMock(return_value=Decimal(70000))),
            patch("app.domain.swing.trading.close_confirm.record_full_exit", new=AsyncMock()),
        ]
        self.mocks = [p.start() for p in stack]
        self.addCleanup(patch.stopall)
        self.svc = OrderService(self.db)

    async def test_full_fill_records_via_executor_and_cools_down(self):
        with patch(EXEC, new=AsyncMock(return_value={
                "success": True, "completed": True, "qty": 10, "avg_price": 71000, "amount": 710000})) as ex:
            res = await self.svc.sell_all("u", _req())
        self.assertEqual(ex.await_args.kwargs["signal_on_complete"], 0)   # 이력 라벨 = 전량 매도
        self.assertEqual(ex.await_args.kwargs["reasons"], ["수동 매도"])
        self.assertEqual((self.swing.SIGNAL, self.swing.HOLD_QTY), (3, 0))
        self.mocks[3].assert_awaited_once()
        self.db.commit.assert_awaited_once()
        self.assertTrue(res["completed"])

    async def test_partial_fill_keeps_signal_and_reduces_hold(self):
        with patch(EXEC, new=AsyncMock(return_value={
                "success": True, "completed": False, "qty": 4, "avg_price": 71000, "amount": 284000})):
            await self.svc.sell_all("u", _req())
        self.assertEqual((self.swing.SIGNAL, self.swing.HOLD_QTY), (1, 6))
        self.mocks[3].assert_not_awaited()

    async def test_unconfirmed_stores_pending_and_keeps_state(self):
        with patch(EXEC, new=AsyncMock(return_value={
                "success": True, "unconfirmed": True, "pending_order": {"type": "sell"}})):
            res = await self.svc.sell_all("u", _req())
        self.redis.setex.assert_awaited_once()
        self.assertEqual((self.swing.SIGNAL, self.swing.HOLD_QTY), (1, 10))
        self.assertTrue(res["unconfirmed"])

    async def test_existing_pending_order_rejected(self):
        self.redis.get = AsyncMock(return_value="{}")
        with patch(EXEC, new=AsyncMock()) as ex:
            with self.assertRaises(BusinessRuleError):
                await self.svc.sell_all("u", _req())
        ex.assert_not_awaited()

    async def test_wrong_stock_rejected(self):
        self.swing.ST_CODE = "000660"
        with self.assertRaises(BusinessRuleError):
            await self.svc.sell_all("u", _req())

    async def test_failure_rolls_back_and_raises(self):
        with patch(EXEC, new=AsyncMock(return_value={"success": False, "reason": "주문 실패"})):
            with self.assertRaises(Exception):
                await self.svc.sell_all("u", _req())
        self.db.rollback.assert_awaited_once()
        self.assertEqual(self.swing.SIGNAL, 1)

    async def test_momentum_or_empty_swing_uses_legacy_path(self):
        for s in (_swing("M"), _swing(hold=0)):
            self.swing = s
            self.assertIsNone(await self.svc._find_sellable_swing("u", _req()))


class NotFoundTest(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_swing(self):
        with patch("app.domain.swing.repository.SwingRepository.find_by_id_with_ownership",
                   new=AsyncMock(return_value=None)):
            with self.assertRaises(NotFoundError):
                await OrderService(MagicMock())._find_sellable_swing("u", _req())


if __name__ == "__main__":
    unittest.main()
