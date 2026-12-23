"""모의투자 계좌 만료 처리 — 계좌의 활성 스윙을 한 번에 멈춘다

만료는 계좌의 속성이라 한 스윙에서 확인되면 같은 계좌의 모든 스윙이 같은 이유로 실패한다.
스윙마다 따로 처리하면 사이클마다 KIS 호출·에러 로그가 스윙 수만큼 쌓이고, 도중에 끊기면 일부만 켜져 남는다.

- USE_YN='N' 만 바꾼다. 보유 수량·SIGNAL 은 보존 (만료 계좌는 청산도 못 하고, 지우면 포지션 기록이 사라진다).
- 같은 사이클의 남은 후보는 배치가 매 스윙 시작에 USE_YN 을 다시 읽어 건너뛴다 (process_single_swing·_pool_buy).
- 호출부는 모의 계좌(SIMULATION_YN='Y')에서만 부른다 — 실계좌 응답이 계좌 전체를 끄지 않게.
"""
import asyncio
import logging

from app.common.database import Database
from app.common.redis import Redis
from app.core.account_expiry import expired_key
from app.domain.notification.service import PushNotificationService
from app.domain.swing.repository import SwingRepository

logger = logging.getLogger(__name__)

# 같은 계좌를 동시에 처리하는 사이클 안의 중복 호출 방지 (두 번째부터는 대상이 없어 0건이 되지만 알림은 한 번만)
_locks: dict[str, asyncio.Lock] = {}


async def deactivate_expired_account(user_id: str, account_no: str, message: str) -> int:
    """계좌의 활성 스윙을 모두 끄고 만료 표식을 남긴다. 비활성화한 스윙 수를 돌려준다 (이미 처리됐으면 0)."""
    lock = _locks.setdefault(account_no, asyncio.Lock())
    async with lock:
        db = await Database.get_session()   # 호출자 트랜잭션(주문 실패 뒤 rollback)과 분리된 세션
        try:
            count = await SwingRepository(db).deactivate_by_account(account_no)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        finally:
            await db.close()

        try:
            redis_client = await Redis.get_connection()
            await redis_client.set(expired_key(account_no), "1")
        except Exception as e:
            logger.warning(f"[계좌 {account_no[-4:]}] 만료 표식 저장 실패(비활성화는 완료): {e}")

        if count:
            logger.warning(
                f"[계좌 {account_no[-4:]}] 모의투자 기간 만료 확인 → 활성 스윙 {count}개 비활성화 (KIS: {message})"
            )
            try:
                await PushNotificationService.send_notification(
                    user_id=user_id, noti_type="TRADE",
                    title="모의투자 기간 만료",
                    body=f"계좌 {account_no[-4:]}의 모의투자 기간이 끝나 스윙 {count}개를 비활성화했습니다.",
                    data={"type": "account_expired", "account_no": account_no},
                )
            except Exception as e:
                logger.warning(f"만료 푸시 전송 실패: {e}")
        return count
