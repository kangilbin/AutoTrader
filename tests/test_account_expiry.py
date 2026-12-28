"""모의투자 계좌 만료 처리 테스트

만료는 계좌의 속성 — 잔고 조회는 TypeError(500) 대신 AccountExpiredError 를, 주문 거절은 계좌 단위 비활성화를 부른다.

실행:
  PYTHONPATH=. python -m unittest tests.test_account_expiry -v
"""
import unittest
from unittest.mock import AsyncMock, patch

from app.core.account_expiry import is_account_expired_message
from app.domain.swing.trading.order_executor import SwingOrderExecutor
from app.exceptions import AccountExpiredError, ExternalServiceError
from app.external import foreign_api, kis_api

EXPIRED = "모의투자 주문이 불가한 계좌입니다."
EXPIRED_BALANCE = "모의투자 신청내역을 확인하세요."
ACCOUNT = "5020627801"


class MatcherTest(unittest.TestCase):
    def test_expired_phrase(self):
        self.assertTrue(is_account_expired_message(EXPIRED))
        self.assertTrue(is_account_expired_message(f"  {EXPIRED}  "))
        self.assertTrue(is_account_expired_message(EXPIRED_BALANCE))  # 잔고 조회 실측 문구

    def test_other_messages_do_not_match(self):
        for msg in ("초당 거래건수를 초과하였습니다.", "주문가능금액을 초과", "", None):
            self.assertFalse(is_account_expired_message(msg))


class KisBalanceTest(unittest.IsolatedAsyncioTestCase):
    """국내 잔고 조회 — 거절 응답(output1 없음)을 구분해서 올린다"""

    async def _call(self, simulation_yn, body):
        access = {"simulation_yn": simulation_yn, "access_token": "t", "api_key": "k", "secret_key": "s"}
        with patch.object(kis_api, "_get_user_auth", AsyncMock(return_value=({"ACCOUNT_NO": ACCOUNT}, access))), \
                patch.object(kis_api, "kis_headers", lambda *a, **k: {}), \
                patch.object(kis_api, "kis_fetch", AsyncMock(return_value={"body": body, "header": {}})):
            return await kis_api.get_stock_balance("U", None, account_no=ACCOUNT)

    async def test_expired_mock_raises_account_expired(self):
        with self.assertRaises(AccountExpiredError):
            await self._call("Y", {"rt_cd": "1", "msg_cd": "X", "msg1": EXPIRED})

    async def test_balance_expired_phrase_raises_account_expired(self):
        with self.assertRaises(AccountExpiredError):
            await self._call("Y", {"rt_cd": "1", "msg_cd": "X", "msg1": EXPIRED_BALANCE})

    async def test_other_rejection_is_external_error_not_type_error(self):
        with self.assertRaises(ExternalServiceError):
            await self._call("Y", {"rt_cd": "1", "msg_cd": "X", "msg1": "기타 거절"})

    async def test_real_account_never_classified_as_expired(self):
        with self.assertRaises(ExternalServiceError):
            await self._call("N", {"rt_cd": "1", "msg_cd": "X", "msg1": EXPIRED})

    async def test_success_unchanged(self):
        out = await self._call("Y", {"rt_cd": "0", "output1": [{"pdno": "005930"}], "output2": [{"dnca_tot_amt": "1"}]})
        self.assertEqual(out["output1"], [{"pdno": "005930"}])


class ForeignGuardTest(unittest.TestCase):
    def test_raises_only_for_mock_expired(self):
        user = {"ACCOUNT_NO": ACCOUNT}
        with self.assertRaises(AccountExpiredError):
            foreign_api._raise_if_account_expired({"rt_cd": "1", "msg1": EXPIRED}, {"simulation_yn": "Y"}, user)
        foreign_api._raise_if_account_expired({"rt_cd": "1", "msg1": EXPIRED}, {"simulation_yn": "N"}, user)
        foreign_api._raise_if_account_expired({"rt_cd": "0"}, {"simulation_yn": "Y"}, user)


class OrderRejectionTest(unittest.IsolatedAsyncioTestCase):
    """주문 거절이 만료면 계좌 단위 비활성화를 호출하고 account_expired 를 표시한다"""

    async def _place(self, msg, sim=True):
        rejected = ({"rt_cd": "1", "msg1": msg}, 100.0)
        deactivate = AsyncMock(return_value=3)
        with patch.object(SwingOrderExecutor, "place_order", AsyncMock(return_value=rejected)), \
                patch("app.domain.swing.trading.order_executor.kis_api.is_simulation", AsyncMock(return_value=sim)), \
                patch("app.domain.swing.trading.account_expiry.deactivate_expired_account", deactivate):
            result = await SwingOrderExecutor._place_and_confirm(
                "buy", 1, "U", "PWR", 100, 1, 1, None, "NYS", ACCOUNT, {})
        return result, deactivate

    async def test_expired_deactivates_account(self):
        result, deactivate = await self._place(EXPIRED)
        deactivate.assert_awaited_once()
        self.assertTrue(result["account_expired"])
        self.assertFalse(result["success"])

    async def test_other_failure_does_not_deactivate(self):
        result, deactivate = await self._place("주문가능금액 초과")
        deactivate.assert_not_awaited()
        self.assertNotIn("account_expired", result)

    async def test_real_account_never_deactivated(self):
        result, deactivate = await self._place(EXPIRED, sim=False)
        deactivate.assert_not_awaited()


class MappingSwingExpiredTest(unittest.IsolatedAsyncioTestCase):
    """스윙 목록 조회 — 만료 계좌는 500 이 아니라 목록 + ACCOUNT_EXPIRED 로 응답한다 (NameError 로 500 이 났던 경로)"""

    async def _run(self, balance):
        from app.domain.swing import service as svc_mod

        class FakeDB:
            async def commit(self): pass
            async def rollback(self): pass

        class FakePoolRepo:
            def __init__(self, db): pass
            async def find(self, account_no, market): return None

        class FakeRedis:
            def __init__(self): self.calls = []
            async def set(self, k, v): self.calls.append(("set", k))
            async def delete(self, k): self.calls.append(("delete", k))

        redis = FakeRedis()
        swings = [{"SWING_ID": 1, "ACCOUNT_NO": ACCOUNT, "MRKT_CODE": "J", "ST_CODE": "005930", "ST_NM": "삼성",
                   "USE_YN": "N", "SIGNAL": 0, "HOLD_QTY": 0}]
        service = svc_mod.SwingService(FakeDB())

        async def find_all(account_no, mrkt_code=None):
            return swings
        service.repo = type("R", (), {"find_all_by_account_no": staticmethod(find_all)})()
        with patch.object(svc_mod, "get_stock_balance", balance), \
                patch.object(svc_mod, "PoolRepository", FakePoolRepo), \
                patch.object(svc_mod.Redis, "get_connection", AsyncMock(return_value=redis)):
            return await service.mapping_swing("u", ACCOUNT, "J"), redis

    async def test_expired_returns_list_with_flag(self):
        result, redis = await self._run(AsyncMock(side_effect=AccountExpiredError(ACCOUNT)))
        self.assertTrue(result["ACCOUNT_EXPIRED"])
        self.assertEqual([r["ST_CODE"] for r in result["list"]], ["005930"])
        self.assertEqual(redis.calls[0][0], "set")

    async def test_expired_keeps_realized_pnl_from_history(self):
        """만료 계좌여도 DB 의 매매 이력(확정 손익)은 목록·요약에 남는다"""
        from decimal import Decimal
        from app.domain.swing import service as svc_mod

        class FakeHistoryRepo:
            def __init__(self, db): pass
            async def sum_realized_pnl(self, ids): return {1: Decimal("-35000")}

        with patch.object(svc_mod, "TradeHistoryRepository", FakeHistoryRepo):
            result, _ = await self._run(AsyncMock(side_effect=AccountExpiredError(ACCOUNT)))
        row = result["list"][0]
        self.assertEqual((row["REALIZED_PFLS_AMT"], row["EVLU_PFLS_AMT"]), (-35000, -35000))
        self.assertEqual(result["summary"]["TOTAL_PROFIT"], -35000)
        self.assertEqual(result["summary"]["TOTAL_VALUE"], 0)

    async def test_normal_clears_flag(self):
        balance = AsyncMock(return_value={"output1": [], "output2": {"tot_evlu_amt": "0"}})
        result, redis = await self._run(balance)
        self.assertFalse(result["ACCOUNT_EXPIRED"])
        self.assertEqual(redis.calls[0][0], "delete")

    async def test_activation_rejected_when_flagged(self):
        from app.domain.swing import service as svc_mod

        class R:
            async def exists(self, k): return 1
        with patch.object(svc_mod.Redis, "get_connection", AsyncMock(return_value=R())):
            with self.assertRaises(AccountExpiredError):
                await svc_mod.SwingService._reject_if_account_expired(ACCOUNT)


if __name__ == "__main__":
    unittest.main()
