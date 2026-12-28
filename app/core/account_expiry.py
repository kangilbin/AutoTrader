"""모의투자 계좌 기간 만료 판별 + 만료 상태 표식

모의투자 계좌는 기간이 끝나면 KIS 가 주문·잔고 조회를 `rt_cd != "0"` 과 아래 문구로 거절한다.
만료는 스윙이 아니라 **계좌**의 속성이라, 한 번 확인되면 그 계좌의 스윙을 모두 멈춘다.

오탐 방어: 계좌 전체를 끄는 판정이라 문구는 정확한 구절로만 매칭하고, 호출부가 모의 계좌
(SIMULATION_YN='Y')일 때만 이 판정을 쓴다. 실계좌 응답은 이 경로에 들어오지 않는다.
KIS 가 문구를 바꾸면 매칭이 빗나가 '일반 주문 실패'로 남는다 (오탐보다 놓침이 안전).
"""
from typing import Optional

# 조회·주문마다 문구가 다르다 (2026-12-28 실측: 주문 = 앞 문구, 잔고 조회 = 뒤 문구)
EXPIRED_PHRASES = (
    "모의투자 주문이 불가한 계좌",
    "모의투자 신청내역을 확인하세요",
)

# 만료 확인된 계좌 표식 (Redis). 목록 조회가 갱신하고, 활성화 차단이 읽는다.
_KEY_PREFIX = "account_expired:"


def is_account_expired_message(msg: Optional[str]) -> bool:
    return bool(msg) and any(p in msg for p in EXPIRED_PHRASES)


def expired_key(account_no: str) -> str:
    return f"{_KEY_PREFIX}{account_no}"
