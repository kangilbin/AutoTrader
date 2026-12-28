# CLAUDE.md

이 파일은 Claude Code(claude.ai/code)가 이 저장소의 코드에서 작업할 때 참고할 지침을 제공합니다.

## 프로젝트 개요

Auto-Trader는 FastAPI로 구축된 한국 주식 자동매매 백엔드 서비스입니다. 사용자가 계좌를 등록하고 한국투자증권(KIS) API에 연결하여 기술 지표(EMA, RSI, ADX, OBV)를 기반으로 자동 스윙 매매 전략을 실행할 수 있습니다.

## 커맨드

### 개발
```bash
# 의존성 설치 (uv 패키지 매니저 사용)
uv sync

# 개발 서버 실행
uvicorn app.main:app --reload

# Docker로 실행
docker build -t auto-trader .
docker run -p 8000:auto-trader
```

### 환경 변수
`.env` 파일에 다음 항목이 필요합니다:
- `DATABASE_URL`: MySQL 비동기 연결 문자열 (aiomysql 드라이버)
- `JWT_SECRET_KEY`: JWT 토큰 서명 키
- `REDIS_URL`: Redis 연결 URL
- `REDIS_PASSWORD`: Redis 비밀번호
- `AES_SECRET_KEY`: AES 암호화 키 (Base64 인코딩된 16바이트)
- `BATCH_USER_ID`: 배치 잡이 KIS 시세를 조회할 때 사용할 인증키 소유자 USER_ID.
  **미설정 시 일별 데이터 수집(`day_collect_job`/`us_day_collect_job`)과 수정주가 재적재가
  에러 로그만 남기고 즉시 종료한다** — 서비스는 정상으로 보이지만 OHLCV가 비어간다.
  지정한 사용자는 `AUTH_KEY` 행을 최소 1개 가지고 있어야 한다 (로그인 상태는 불필요).
- `GEMINI_API_KEY`: AI 종목 분석용 서버 키 (무료 등급 — 모델별 하루 20회, 실패 요청도 셈)
- `FINNHUB_API_KEY`: 미국 종목 재무 지표 (무료 등급 분당 60회). 없으면 미국 분석은 재무 없이 진행된다
- `DART_API_KEY`: 국내 종목 재무 (DART OpenAPI, 무료·일 약 2만 건). **KIS 국내 재무 TR(손익·재무비율 등)은 2026-11-11 종료돼 404 로 막힌다.**
  없으면 국내 분석은 재무 없이(현재가 PER·EPS 로만) 진행된다. 운영 `.env` 에도 넣어야 한다
- `FRED_API_KEY`: 하이일드 스프레드(신용 게이트) 조회용 공식 API 키 (선택). 없으면 키 없는 CSV 엔드포인트로 받는다
- `MOMENTUM_ENABLED`(기본 false) / `MOMENTUM_ACCOUNT_NOS`(쉼표 구분 **모의투자 계좌번호**) / `MOMENTUM_ORDER_SPACING_SEC`(기본 2): 상대 모멘텀 월간 리밸런싱.
  꺼져 있으면 아무것도 하지 않고, 켜도 `SIMULATION_YN='Y'` 계좌만 주문한다 (실계좌는 코드가 거부)

## 아키텍처

### 아키텍처 패턴: DDD Lite + Layered Architecture

본 프로젝트는 **순수 DDD가 아닌 실용적인 하이브리드 아키텍처**를 채택합니다.

| 요소 | 현재 구조 | 순수 DDD |
|------|-----------|----------|
| Entity | ✅ 비즈니스 로직 포함 | ✅ |
| Repository | ✅ 단일 구현체 | Interface + 구현 분리 |
| Service | ✅ 트랜잭션 관리 | Application + Domain Service 분리 |
| Aggregate Root | ❌ 미적용 | ✅ 필수 |
| Domain Event | ❌ 미적용 | ✅ 이벤트 기반 |
| Value Object | ❌ 미적용 | ✅ 불변 객체 |

**선택 이유**: 중소규모 프로젝트에서 순수 DDD는 오버엔지니어링. 실용적인 계층 분리로 충분한 유지보수성 확보.

### 디렉토리 구조
```
app/
├── main.py                  # FastAPI 앱 진입점, 라우터 등록
├── common/                  # 공통 인프라
│   ├── database.py          # SQLAlchemy 비동기 설정, Database 싱글톤
│   ├── dependencies.py      # FastAPI 의존성 (get_db, get_current_user)
│   ├── redis.py             # Redis 연결 관리, 싱글톤
│   ├── scheduler.py         # APScheduler 크론 작업 설정 (국내/미국 잡 분리)
│   ├── middleware.py        # 디바이스 검증 등 미들웨어
│   └── email.py             # 메일 발송
├── exceptions/              # 예외 처리 (상세: exceptions/README.md)
│   ├── base.py              # AppError 베이스 클래스
│   ├── domain.py            # 도메인 예외 (4xx)
│   ├── infrastructure.py    # 인프라 예외 (5xx)
│   ├── auth.py              # 인증/인가 예외 (401, 403)
│   └── handlers.py          # 전역 예외 핸들러
├── core/                    # 앱 설정 + 계층 공용 유틸 (domain·external 양쪽에서 사용)
│   ├── config.py            # Pydantic Settings (환경변수, 크론 설정 포함)
│   ├── response.py          # 표준 API 응답 헬퍼
│   ├── security.py          # 암호화 유틸 (AES, 해싱, JWT)
│   ├── health.py            # 헬스체크 로직
│   ├── sentry.py            # Sentry 초기화
│   ├── market_code.py       # 시장 코드 판별/변환 (국내 vs NYS/NAS/AMS)
│   ├── bars.py              # 일봉 보정 (오류 봉·미보정 액면분할/병합 소급 보정) — 일목 캐시·모멘텀 순위가 쓴다
│   ├── price.py             # 가격 정밀도·호가 단위 (국내 정수 / 해외 소수점)
│   └── order.py             # 주문 파라미터 DTO + 주문번호 비교
├── external/                # 외부 API 통합
│   ├── kis_api.py           # KIS 국내 API (시세, 주문, 잔고, 체결, 투자자·뉴스)
│   ├── foreign_api.py       # KIS 해외 API (시세, 호가, 주문, 체결)
│   ├── http_client.py       # 범용 HTTP 클라이언트 (httpx 래퍼, 재시도)
│   ├── headers.py           # KIS API 헤더 생성
│   ├── gemini_api.py        # Gemini 호출 (서버 키, 무료 모델 대체·한도 소진 처리, JSON 스키마 응답)
│   ├── finnhub_api.py       # 미국 종목 재무 지표 (KIS 해외 TR 엔 재무제표가 없다)
│   ├── dart_api.py          # 국내 종목 재무 (DART — 고유번호 Redis 캐시, 주요계정·재무지표, 로그의 crtfc_key 마스킹)
│   ├── fred_api.py          # FRED 하이일드 스프레드(BAMLH0A0HYM2) — 신용 게이트용, 로그의 api_key 마스킹
│   └── expo_push.py         # Expo 푸시 알림 발송
├── domain/                  # 도메인별 모듈
│   ├── routers/             # 라우터 통합 + 비도메인 라우터
│   │   ├── __init__.py      # 전체 라우터 등록
│   │   ├── backtest_router.py   # 백테스팅 API
│   │   └── health_router.py     # 헬스체크 API
│   ├── swing/               # 스윙 매매 도메인
│   │   ├── entity.py        # SwingTrade 엔티티 (SIGNAL 상태 전이)
│   │   ├── schemas.py       # Request/Response DTO
│   │   ├── repository.py    # 데이터 접근 계층
│   │   ├── service.py       # 비즈니스 로직 + 지표 캐시 워밍업
│   │   ├── router.py        # API 엔드포인트
│   │   ├── indicators.py    # 지표 캐시 스키마/계산
│   │   ├── tech_analysis.py # 기술 지표 계산 (TA-Lib)
│   │   ├── trading/         # 실시간 매매 실행
│   │   │   ├── auto_swing_batch.py       # 정기 매매 배치 (오케스트레이터)
│   │   │   ├── order_executor.py         # 주문 실행(단일 주문)·체결 확인
│   │   │   ├── credit_gate.py            # Q3 신용 스프레드 진입 게이트
│   │   │   ├── loss_guard.py             # 연속 손실 가드 (2연속 손실 → 60일 진입 금지)
│   │   │   ├── recovery_reentry.py       # 회복 재진입 (장기 추세 복귀 시 쿨다운 생략)
│   │   │   ├── trading_strategy_factory.py
│   │   │   └── strategies/
│   │   │       ├── base_trading_strategy.py  # TradingStrategy 추상 클래스
│   │   │       ├── base_single_ema.py        # 단일 EMA 공통 로직/파라미터
│   │   │       ├── single_ema_strategy.py    # 실전 전략 S
│   │   │       ├── base_ichimoku.py          # 일목 공통 규칙 (실전·백테스트가 공유) + 지표 캐시용 snapshot
│   │   │       └── ichimoku_strategy.py      # 실전 전략 I (일목균형표)
│   │   └── backtest/        # 백테스팅 (실전 전략과 분리)
│   │       ├── backtest_service.py
│   │       ├── strategy_factory.py
│   │       └── strategies/
│   │           ├── base_strategy.py              # BacktestStrategy 추상 클래스
│   │           ├── ema_strategy.py               # A: 이평선
│   │           ├── ichimoku_strategy.py          # B: 예전 일목 규칙 (레거시, 실전과 무관)
│   │           ├── ichimoku_state_backtest_strategy.py  # I: 일목균형표 (실전과 같은 규칙)
│   │           └── single_ema_backtest_strategy.py  # S: 단일 20EMA
│   ├── stock/               # 종목 마스터 + 일별 데이터 수집 배치
│   │   ├── stock_data_batch.py       # 일별 OHLCV 수집
│   │   └── price_adjustment_batch.py # 액면분할 등 가격 보정
│   ├── trade_history/       # 체결 이력 (TRADE_HISTORY)
│   ├── stock_review/        # AI 종목 분석 (지금 가격이 합리적인가 + 전략 추천, 국내·미국)
│   │   ├── summary.py       # KIS·DART 원본 → 프롬프트용 요약 (DART 재무→분기·연간·지표, 뉴스 필터)
│   │   ├── prompt.py        # 시스템 지시문 (실전 전략 describe_all() 포함)
│   │   └── service.py       # 백그라운드 분석 + Redis 상태 (DB 미사용)
│   ├── momentum/            # 상대 모멘텀 월간 리밸런싱 (모의 전용 — 연구 근거 scripts/research/relative_momentum.py)
│   │   ├── ranking.py       # 순수 함수: 6-1 모멘텀 순위·교체 계획·수량 + 일봉 분할·병합 보정 (연구와 패리티 테스트)
│   │   ├── universe.json    # 순위 유니버스 고정 목록 (KR 102·US 102 — 연구와 같은 종목군)
│   │   ├── rebalance_batch.py  # 월간 리밸런서(Broker 주입, 상태는 Redis) + 잡 진입점
│   │   ├── kis_broker.py    # 실제 브로커: KIS 시세·잔고·주문(SwingOrderExecutor)·파킹 해제
│   │   └── repository.py    # 유니버스 일봉·계좌 소유자(모의 여부)·SWING_TYPE='M' 행
│   └── [domain]/            # user, account, auth, order, device,
│                            # notification, oauth
│       ├── entity.py        # 도메인 엔티티 (비즈니스 로직 포함)
│       ├── schemas.py       # Pydantic DTO (Request/Response)
│       ├── repository.py    # 데이터 접근 계층
│       ├── service.py       # 비즈니스 로직 + 트랜잭션 관리
│       └── router.py        # API 엔드포인트
```

### 계층별 책임

#### 1. Entity (entity.py)
도메인 객체. 비즈니스 규칙과 유효성 검증 로직 포함.
```python
class SwingTrade:
    """스윙 매매 도메인 엔티티"""

    @classmethod
    def create(cls, account_no: str, st_code: str, init_amount: Decimal, ...) -> "SwingTrade":
        """팩토리 메서드 - 비즈니스 규칙 검증"""
        if init_amount < 0:
            raise ValueError("초기 금액은 0 이상이어야 합니다")
        # ...

    def validate(self):
        """불변 조건 검증"""
        if self.buy_ratio + self.sell_ratio > 100:
            raise ValueError("매수/매도 비율 합이 100을 초과할 수 없습니다")
```

#### 2. Schemas (schemas.py)
API 요청/응답 DTO. SQLAlchemy 모델과 분리.
```python
class SwingCreateRequest(BaseModel):
    """스윙 생성 요청"""
    ACCOUNT_NO: str
    ST_CODE: str
    INIT_AMOUNT: int
    SWING_TYPE: str = 'A'

class SwingResponse(BaseModel):
    """스윙 응답"""
    SWING_ID: int
    ST_CODE: str
    USE_YN: str

    model_config = ConfigDict(from_attributes=True)
```

#### 3. Repository (repository.py)
데이터 접근 계층. 순수 DB 쿼리만 담당. 트랜잭션 관리 안함.
```python
class SwingRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def save(self, swing: SwingTrade) -> SwingTrade:
        """저장 (flush만, commit 안함)"""
        self.db.add(swing)
        await self.db.flush()
        return swing

    async def find_by_id(self, swing_id: int) -> SwingTrade | None:
        result = await self.db.execute(
            select(SwingTrade).where(SwingTrade.SWING_ID == swing_id)
        )
        return result.scalar_one_or_none()
```

#### 4. Service (service.py)
비즈니스 로직 조합 + 트랜잭션 경계 관리.
```python
class SwingService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = SwingRepository(db)

    async def create_swing(self, user_id: str, request: SwingCreateRequest) -> dict:
        try:
            # 도메인 엔티티 생성 (비즈니스 검증)
            swing = SwingTrade.create(...)
            db_swing = await self.repo.save(swing)
            await self.db.commit()
            return SwingResponse.model_validate(db_swing).model_dump()
        except IntegrityError:
            await self.db.rollback()
            raise DuplicateException("스윙 전략", request.ST_CODE)
```

#### 5. Router (router.py)
HTTP 요청/응답 처리만. 비즈니스 로직 금지.
```python
router = APIRouter(prefix="/swing", tags=["Swing"])

@router.post("")
async def create_swing(
    request: SwingCreateRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    user_id: Annotated[str, Depends(get_current_user)]
):
    service = SwingService(db)
    result = await service.create_swing(user_id, request)
    return success_response("스윙 등록 완료", result)
```

### 핵심 패턴

1. **데이터베이스**: MySQL + 비동기 SQLAlchemy(aiomysql). `Database` 클래스에서 엔진/세션 싱글톤 패턴.

2. **인증**: JWT 토큰 기반. 사용자 자격증명 + KIS API 키는 AES 암호화.

3. **정기 매매**: APScheduler가 `trade_job`을 1시간 단위로(평일 9AM-3PM) 실행. `day_collect_job`은 3:31PM에 일일 데이터 수집.

4. **매매 전략**: 전략 패턴. **실전과 백테스트가 별도 계층으로 분리**되어 있다.
   실전 전략은 `check_entry_signal`/`check_exit_signal`(비동기, Redis 상태 사용)을,
   백테스트 전략은 과거 봉 배열 기반 판정을 제공하므로 인터페이스가 다르다.

   **실전 매매** — `trading/trading_strategy_factory.py` → `TradingStrategy` 상속

   | SWING_TYPE | 전략 |
   |------------|------|
   | `S` | `SingleEMAStrategy` — 단일 20EMA + 단일 청산선 |
   | `I` | `IchimokuStrategy` — 일목균형표: 구름 위 + 전환선>기준선 상태가 최근 5일 내 성립하면 진입, 종가가 구름 하단 아래로 **2거래일 연속** 마감하면 청산 (쿨다운·부분익절 없음, 사이징 손절선 = 구름 하단. `BaseIchimokuStrategy.EXIT_CONFIRM_DAYS`, 1 이면 예전 하루 이탈 규칙) |
   | 그 외 | `SingleEMAStrategy` 폴백 (warning 로그) |

   **백테스트** — `backtest/strategy_factory.py` → `BacktestStrategy` 상속

   | 타입 | 전략 |
   |------|------|
   | `A` | `EMAStrategy` — EMA 골든크로스 (단기/중기/장기) |
   | `B` | `IchimokuStrategy` — 일목균형표 신호 |
   | `S` | `SingleEMABacktestStrategy` — 단일 20EMA (실전과 동일 정의) |
   | `I` | `IchimokuBacktestStrategy` — 일목균형표 (실전과 동일 규칙 — `BaseIchimokuStrategy` 공유, 신호와 체결 시점까지 같다) |

   `EMAStrategy`·`IchimokuStrategy`(B, 레거시)는 백테스트에만 등록되어 있어 실전 매매에서는
   호출되지 않는다. 실전 전략 추가 시 `TradingStrategyFactory._strategies`에 등록해야 한다.

   **실전 전략은 `describe()`를 구현해야 한다** — AI 종목 분석(`domain/stock_review`)이
   `TradingStrategyFactory.describe_all()`을 Gemini에 넘겨 종목에 맞는 전략을 고르게 한다.
   설명 속 수치는 판정 로직과 같은 클래스 상수로 조립할 것 (손으로 쓴 설명은 실제 동작과 어긋났었다).
   누락은 `tests/test_strategy_description.py`가 잡는다.

   **전략 훅 (오케스트레이터가 읽는 `TradingStrategy` 클래스 속성 — 기본값은 단일 EMA 동작)**: `ENRICH_REALTIME_INDICATORS`(EMA/OBV 실시간 증분 지표 보강),
   `COOLDOWN_AFTER_EXIT`(전량 매도 뒤 SIGNAL 3→4→0, 끄면 바로 0 — `reset_cycle(cooldown=)`), `USES_ENTRY_FILTERS`(종가 확인 재진입·연속 손실 가드·신용 게이트·회복 재진입),
   `initial_stop`/`position_stop`(풀 사이징 1R 손절선·열린 리스크 — `EntryCandidate.initial_stop`, `PoolPosition.stop`, 없으면 EMA 청산선 공식).
   새 전략은 오케스트레이터에서 타입으로 분기하지 말고 이 속성으로 EMA 전용 단계를 끈다 (기본값이 바뀌면 EMA 회귀 테스트가 잡는다).
   일목(`I`)은 전부 끈다. **일목 신호는 전일 완성봉 기준**이다 — 지표 캐시(`indicators:{code}`, 종목 단위 하나라 EMA 페이로드에 `ichi_*` 값을 얹는다)를 하루 내내 읽고,
   전일 종가로 판정해 오늘 장 시작 뒤 첫 배치에서 주문한다 (백테스트의 t 종가 판정·t+1 시가 체결과 같다). 진입 신호는 상태가 성립한 날부터 5일간 켜져 있어 첫날 못 사도 재시도된다.
   **일목 근거와 한계**: 워크포워드(`scripts/research/ichimoku_popular.py`, 후보 B0-X2) 검증 구간에서 한국·미국 모두 플러스였지만 같은 낙폭의 "지수+예금" 선에 못 미쳤다(사전 기준 미통과).
   **청산 2일 연속 확인**(2026-12-05): 같은 무작위 우선순위 시드 30개로 기준선(B0-X2)과 짝지어 비교(`scripts/research/ichimoku_improve.py` 후보 P1, `ichimoku_p1_holdout.py`)했을 때 훈련·검증·홀드아웃(2015~2019) 모두 ΔMAR>0 이었다 (홀드아웃 한국 +0.16·미국 +0.19). 단 홀드아웃에서도 절대 성과는 낮고(기준선 한국 CAGR 1.1%→6.3%) 지수+예금 선과는 비교하지 않았으며, 청산이 하루 늦어 갭하락 때 손실이 1R 을 넘을 수 있고 풀이 작아(한국 81·미국 87) 생존 편향이 있다. 같은 기준선에 대한 변형 15개(진입 필터·청산 확인·부분익절·성과 게이트·우선순위) 중 홀드아웃까지 통과한 것은 이것 하나다. **백테스트 비교 주의**: 한도(10종목)가 찬 구조라 같은 신호에서도 선택 순서만 달라져 MAR 표준편차가 0.13~0.22 흔들린다 — 변형 효과는 단일 기준선이 아니라 같은 시드 짝지은 비교나 잡음 밴드로 판단할 것.
   AI 종목 분석은 등록된 모든 전략을 추천 후보로 삼으므로 `describe()` 에 이 한계를 적어 두었다 — 설명을 고칠 때 근거 없는 낙관을 넣지 말 것.
   **API**: `GET /swing/strategies` 가 선택 가능한 전략 목록(SWING_TYPE·설명·백테스트 가능 여부)을 준다. `PUT /swing/{id}/settings` 의 `SWING_TYPE` 변경은 실전 등록 타입만 허용하고,
   보유 중이거나 SIGNAL≠0 이면 거부한다(전략마다 사이클 상태가 달라 넘겨받을 수 없다). 같은 `SWING_TYPE` 으로 `POST /backtesting` 을 돌리면 그 전략의 규칙으로 백테스트된다.
   **차트 (앱 TradingView)**: `GET /trade-history/{swing_id}` 는 `swing_type` 에 맞는 오버레이를 준다 — `S` 는 `ema20_history`, `I` 는 `ichimoku_history`(날짜별 전환선·기준선·선행스팬 A/B·구름 상/하단·후행스팬)와
   `ichimoku_future`(마지막 봉 뒤 26봉 구름, **날짜는 영업일 추정**이라 `estimated=true`)이고 쓰지 않는 쪽은 빈 목록이다(일목 스윙의 `ema20_history` 는 비어 있다). 값은 모두 **그 날짜에 그려지는 위치** 기준이라
   (선행스팬은 26봉 전 계산값, 후행스팬은 26봉 뒤 종가, 마지막 26봉의 후행스팬은 None) 프론트는 날짜만 맞춰 선을 이으면 된다. 일목은 구름 워밍업 때문에 조회 시작 9개월 전 일봉부터 계산한다.
   백테스트 응답(`ichimoku_history`·`ichimoku_future`)도 같은 페이로드(`BaseIchimokuStrategy.chart_payload`)이고, 차트의 구름은 매매 판정에 쓰는 구름과 같다(테스트로 고정). 과거 구간만 조회하면 미래 구름은 비어 있다.

5. **신호 흐름**: SWING_TRADE.SIGNAL 컬럼으로 상태 추적

   | SIGNAL | 의미 |
   |--------|------|
   | 0 | 매수 대기 |
   | 1 | 포지션 보유 (부분익절 전) |
   | 2 | 포지션 보유 (부분익절 후 잔여) |
   | 3 | 수급 이탈 대기 (매도 직후 쿨다운 1단계) |
   | 4 | 수급 재유입 대기 (쿨다운 2단계) |

   **상태 전이** (`domain/swing/entity.py`)

   | 전이 | 메서드 | 조건 |
   |------|--------|------|
   | 0 → 1 | `transition_to_buy` | 매수 체결 (진입은 1회뿐, 2차 매수 없음) |
   | 0 → 1 | `adopt_position` | 기존 보유 포지션 편입 (체결 이력·자금 차감 없음) |
   | 1 → 2 | `transition_to_partial` | 부분익절 50% 매도 (SIGNAL 1에서 1회만) |
   | 1/2 → 3 | `reset_cycle` | 청산선 이탈 전량 매도 → **0이 아니라 3으로 진입** |
   | 3 → 4 | `transition_to_reentry_waiting` | OBV z < `COOLDOWN_OBV_EXIT` (수급 이탈 확인) |
   | 4 → 0 | `transition_to_waiting` | OBV z > `COOLDOWN_OBV_REENTRY` (수급 재유입 확인) |

   매도는 차수가 아니라 **종류**로 구분한다 — `부분 매도`(1→2)와 `전량 매도`(1/2→3).
   전량 매도는 부분익절을 거치지 않아도 발생하므로 매도 횟수는 사이클당 1~2회다.
   매도 직후 SIGNAL 0으로 바로 돌아가지 않는 이유는 잔존 수급으로 진입 조건이
   즉시 재충족되는 것을 막기 위함이다 (`reset_cycle` docstring 참고).

### 데이터베이스 테이블

테이블 정의는 각 도메인의 `entity.py`에 있다 (중앙 `tables.py` 없음).

| 테이블 | 엔티티 | 정의 위치 | 용도 |
|--------|--------|-----------|------|
| `USER` | `User` | `domain/user/entity.py` | 사용자 |
| `USER_ID_SEQUENCE` | `UserIdSequence` | `domain/user/entity.py` | USER_ID 자동 생성 시퀀스 |
| `ACCOUNT` | `Account` | `domain/account/entity.py` | 증권 계좌 |
| `AUTH_KEY` | `Auth` | `domain/auth/entity.py` | KIS 인증키 (AES 암호화 저장) |
| `DEVICE` | `Device` | `domain/device/entity.py` | 디바이스 화이트리스트 |
| `USER_NOTI_SETTING` | `UserNotiSetting` | `domain/notification/entity.py` | 알림 설정 (유형별 1행) |
| `USER_PUSH_TOKEN` | `UserPushToken` | `domain/notification/entity.py` | Expo 푸시 토큰 |
| `STOCK_INFO` | `Stock` | `domain/stock/entity.py` | 종목 마스터 (국내/NYS/NAS/AMS) |
| `STOCK_DAY_HISTORY` | `StockHistory` | `domain/stock/entity.py` | 일별 OHLCV — **완성봉만 적재** |
| `SWING_TRADE` | `SwingTrade` | `domain/swing/entity.py` | 스윙 매매 설정 + SIGNAL 상태 |
| `EMA_OPT` | `EmaOption` | `domain/swing/entity.py` | 3-EMA 기간 설정 (아래 주의 참고) |
| `TRADE_HISTORY` | `TradeHistory` | `domain/trade_history/entity.py` | 체결 내역 + 실현손익 |

**주의사항**

- `STOCK_DAY_HISTORY`에는 **완성된 일봉만** 넣는다. 실시간 지표가 이 값을 전일 기준으로
  참조하므로, 장중/프리마켓 미완성 봉이 섞이면 지표가 당일 값을 선견(look-ahead)한다.
- `EMA_OPT`은 `SWING_TYPE='A'` 등록 시에만 저장되고(`swing/service.py`) **읽는 코드가 없다.**
  실전 전략이 `SingleEMAStrategy` 하나로 통합되면서 자체 상수를 쓰기 때문이다.
  3-EMA 전략을 실전에 다시 등록할 때까지는 사실상 미사용 테이블이다.
- `TRADE_HISTORY`는 `order_executor`만 저장한다. 배치는 매매 사유(`reasons`)만 넘기고
  체결 수량·단가를 아는 executor가 단독으로 기록한다 (저장 지점 단일화).
  예외: 배치의 실보유 대조(`_record_recovered_fills`)가 기록 누락 체결을 `"체결 복구"` 사유로 남긴다.
- **신규 주문 POST는 결과를 모르는 실패를 재시도하지 않는다** (`fetch(order=True)`).
  유량초과·ReadTimeout·5xx는 `OrderOutcomeUnknownError` → `place_order`가 주문번호 없는
  체결 미확인(`pending_order`)으로 넘기고, 다음 사이클 `resolve_pending_order`가 체결내역
  (종목·구분·수량·주문시각)으로 찾는다. 재시도는 중복 주문이, 실패 확정은 체결된 주문의
  기록 유실이 된다 (2026-09-29: 500 후 재시도가 '잔고내역 없음'으로 거부 → 매도 이력 누락).
- **주문은 신호 1회당 한 번만 낸다** (TWAP 분할은 2026-10-24 제거). 청산 지연·백테스트 괴리가
  슬리피지 절감보다 컸다. 유동성은 진입 시 `MAX_ADV_RATIO`(일평균 거래대금 5%)로 거른다.
- **주문을 취소하면 성공해도 체결을 재조회한다.** 확인~취소 사이 체결이 기록에서 빠진다
  (2026-10-23 모의투자: 1주 누락 — 모의는 시장가도 나눠 체결된다). 현재 취소 지점은
  `confirm_and_settle`(잔량 취소)·배치의 보유 중 미확인 주문 취소·확인 한도 초과 취소이며,
  뒤의 둘은 `settle_after_cancel`을 거친다. 새 취소 지점도 같은 경로를 써야 한다.
- **실보유 대조**: 매도가 거부되면 실보유와 대조해 누락 매도를 복구하고, 매수 직전에는
  실보유가 있으면 신규 매수 대신 편입한다 (중복 매수 방지). 누락 판정 기준은 `MOD_DT` 이후
  체결이다 — 정상 기록은 `MOD_DT`를 체결 뒤로 갱신하므로, 상태를 바꾸는 코드는 `MOD_DT`를 갱신해야 한다.
- **종가 확인 매매** (`trading/close_confirm.py`, 2026-11-10): 손절은 청산선 터치만으로 팔지 않는다.
  **마지막 배치 = 마지막 두 번 실행**(미국 15:50·15:55 ET, 국내 15:10·15:15 KST — 국내 15:20은 종가 동시호가라 제외)에서
  이탈이 확인되면(구간의 마지막 값이 최종) 다음 거래일 배치에 팔고, 장중에는 청산선 − 1×ATR 이하(안전망)만 즉시 판다.
  재진입(직전 전량 청산 후 30일 이내)은 마지막 배치 구간에서만 산다 (첫 진입은 실시간).
  상태는 Redis `pending_exit:{swing_id}`(이탈 확인일, TTL 10일)·`last_exit:{swing_id}`(청산일)이며
  **읽고 쓰기는 `close_confirm` 헬퍼로만** 한다. 전량 청산 경로(즉시 체결·지연 체결·실보유 대조 복구)는 모두
  `record_full_exit` 를 불러야 한다 — 빠지면 예약이 남아 다음 포지션을 첫 배치에 잘못 팔고 재진입 판정이 빠진다.
  만기가 된 예약은 ATR 이 비어도 실행한다. 휴장·조기폐장 캘린더는 없다 (`is_market_open` 과 같은 한계).
  포지션이 없는 사이클(SIGNAL 0·3·4)은 낡은 예약을 매번 지운다 — 새 포지션이 물려받지 않게 하는 단일 방어선이다.
  알려진 한계: ① 마지막 두 실행이 모두 밀리면(APScheduler `max_instances=1`·`misfire_grace_time=1`) 그날 확인이 빠진다
  ② Redis 기록이 DB 커밋보다 먼저라 커밋 실패 시 일시 불일치가 생긴다 (다음 사이클 거부 후 대조로 복구)
  ③ 체결 미확인 주문이 남아 있는 사이클은 청산 평가를 건너뛰어 그날 확인이 빠질 수 있다
  ④ 모드를 껐다 켜면 보유 중 남은 예약(최대 10일)이 첫 배치에 실행된다.
  `CLOSE_CONFIRM_ENABLED=false` 면 예전 동작(터치 즉시 매도)이고, `ALLOW_OFFHOURS_TRADING=true` 에서는 자동으로 꺼진다.
  스케줄러의 마지막 실행 시각을 바꾸면 `close_confirm._FINAL_BATCH` 도 함께 바꿀 것.
  근거(일봉 백테스트 189종목)와 한계(손실 꼬리 증가, 이득이 강한 추세 해에 집중, 홀드아웃 미검증)는 모듈 docstring 참고.

- **신규 진입 필터 3종** (2026-11-14, 백테스트 근거·한계는 각 모듈 docstring). 우선순위 **연속 손실 가드 > Q3 > 회복 재진입**이며
  공통 판정은 `auto_swing_batch._entry_blocked`. 청산·실보유 편입 경로에는 영향이 없다.
  - **Q3 신용 게이트** (`credit_gate.py`, `HY_OAS_GATE_ENABLED`): FRED 하이일드 스프레드가 5관측치 전보다 낮고 2.9% 이상일 때만 신규 매수(국내·미국 공통).
    값은 하루 한 번(09:00 ET)+앱 시작 시 `hy_oas_refresh_job` 이 Redis `credit_gate:hy_oas` 에 저장하고, 매수 판단은 캐시만 읽는다.
    데이터 없음·낡음(7일 초과)·Redis 오류는 **허용(fail-open)**. 3년 한 사이클 결과라 과신 금지.
  - **연속 손실 가드** (`loss_guard.py`, `REENTRY_GUARD_ENABLED`): 같은 종목 전량 청산이 연속 2번 손실(청산가 < 평단)이면 60일간 신규 진입 금지.
    상태는 Redis `exit_streak:{swing_id}`, **기록은 `close_confirm.record_full_exit(entry_price, exit_price)` 한 곳**이므로
    전량 청산 경로는 평단·청산가를 함께 넘겨야 한다(모르면 생략 — 연속 횟수 유지). 첫 손실은 막지 못한다.
  - **회복 재진입** (`recovery_reentry.py`, `RECOVERY_REENTRY_ENABLED`): 청산 60일 이내, 전일 종가 > SMA200(상승 중) · > EMA20 · ≥ 마지막 청산가이면
    신호·OBV 쿨다운(SIGNAL 3/4) 없이 마지막 배치에서 재매수. 마지막 청산가는 Redis `last_exit_price:{id}`, SMA200 은 지표 캐시
    `sma200`·`sma200_prev20`(**전략 캐시 로더 `get_cached_indicators` 의 통과 키**). 쿨다운은 체결 때만 풀린다(`_pool_buy`, `EntryCandidate.recovery`).

- **모의투자 기간 만료** (`core/account_expiry.py`, `swing/trading/account_expiry.py`, 2026-12-23): 만료는 계좌의 속성이다. 모의 계좌 주문이 `모의투자 주문이 불가한 계좌` 로 거절되면
  `deactivate_expired_account` 가 그 계좌의 활성 스윙을 **USE_YN='N' 만** 일괄 비활성화한다(HOLD_QTY·SIGNAL 보존, `SWING_TYPE='M'` 제외) + Redis `account_expired:{계좌}` 표식 + 푸시 1회.
  같은 사이클의 남은 후보는 `process_single_swing`·`_pool_buy` 가 USE_YN 을 다시 읽어 건너뛴다. 실계좌(SIMULATION_YN='N')는 이 경로를 타지 않는다.
  잔고 조회(`get_stock_balance` 국내·해외)는 만료면 `AccountExpiredError`(409 ACCOUNT_EXPIRED)를 올리고, `GET /swing/list` 는 스윙 목록 + `ACCOUNT_EXPIRED: true` 를 준다(보유·잔고는 0).
  표식이 있으면 `PUT /swing/{id}/settings` 의 활성화(N→Y)를 같은 코드로 거부한다 — 표식은 목록 조회가 만료 해제까지 갱신한다.
  **만료 문구는 조회·주문마다 다르다** (2026-12-28 실측): 주문 `모의투자 주문이 불가한 계좌입니다.` / 잔고 조회 `모의투자 신청내역을 확인하세요.` — `core/account_expiry.EXPIRED_PHRASES` 에 모아 두었고,
  새 문구가 보이면(다른 TR 이 만료를 다르게 말할 수 있다) 거기에 추가한다. 매칭에 실패하면 목록은 502 + KIS 메시지로 나온다.
  **미처리**: 모멘텀 배치(M)는 만료 계좌를 처리하지 않는다.

- **상대 모멘텀 월간 리밸런싱** (`domain/momentum`, 2026-11-26, **모의 계좌 전용**): 시장별(KR/US) 고정 유니버스(`universe.json`)를 6-1 모멘텀
  (종가(t−21봉) ÷ 종가(t−126봉) − 1)으로 순위 매겨 상위 10종목을 보유한다. 그 달 첫 실행이 계획을 만들고(전일까지 완성봉 기준 — 연구의 "월말 종가 판정, 다음 날 시가 체결"과 같은 의미),
  이탈 종목만 전량 매도 → 신규 편입을 총자산 9.5%씩 매수한다 (현금이 모자라면 목표의 50% 이상일 때 살 수 있는 만큼, 거래대금 한도는 수량 축소, 영구히 못 사는 종목은 차순위로 대체).
  **기본 꺼짐**(`MOMENTUM_ENABLED`), 켜도 `MOMENTUM_ACCOUNT_NOS` 의 `SIMULATION_YN='Y'` 계좌만 — 코드가 실계좌를 거부한다. 무손절·집중 보유라 백테스트 MDD 23~50%.
  **근거와 한계**: 개발 2020~2026 M2 KR CAGR 45%·MDD 48% / US 24%·44%, 홀드아웃 2015~2019 KR 13.6%·40% / US 29.2%·23%. 유니버스가 DB 에 남은 종목이라 **생존 편향으로 절대 수치가 낙관적**이고,
  사전 기준(양 시장 P1~P3)은 홀드아웃 KR 의 P3(상위 10 사이클 제외 후 양) 한 칸으로 **미합격**이었다 — 모의에서 전방 검증하려는 구현이다 (실계좌 적용은 별도 결정).
  **구조**: 포지션은 `SWING_TRADE.SWING_TYPE='M'` 행이고 신호 기반 배치·풀 계산의 조회는 이 타입을 제외한다(`swing/repository.py` — **새 SWING_TRADE 조회를 만들면 같이 제외할 것**).
  진실은 KIS 잔고라 매 실행이 DB 행을 잔고에 맞추고, 체결 미확인 주문은 월 완료 후에도 매 실행에서 정리한다. 월 상태는 Redis `momentum:state:{계좌}:{시장}:{YYYYMM}`
  (일시적 실패는 최대 7일 재시도, 차순위 대체는 영구 실패에만). 모멘텀 종목은 EMA 풀 한도·열린 리스크에 들어가지 않으므로 같은 계좌·시장에서 EMA 풀과 함께 돌리지 말 것.
  **순위용 일봉은 분할·병합 보정(`ranking.clean_bars`)이 필수** — DB 일봉에 미보정 분할이 있어 빼면 병합 종목이 가짜 1등이 된다.
  유니버스 종목은 매일 수집돼야(`STOCK_INFO.DATA_YN='Y'`) 순위가 최신이다 → `scripts/momentum_seed_universe.py`(기본 점검만, `--apply` 로 플래그). 주문 없는 확인: `scripts/momentum_dry_run.py`.
  백테스트 엔진 옵션 `SimParams.partial_fill_min_ratio`(현금 부족 시 부분 매수)·`exposure_scale` 은 기본값에서 기존 결과를 바꾸지 않는다(회귀 검증 `regime_exposure.py regress`).

### 외부 의존성
- **KIS Open API**: 실시간 시세 및 주문 체결
- **Redis**: 토큰 캐싱
- **MySQL**: 데이터 영속성
- **TA-Lib**: 기술 지표 계산

## 개발 원칙

### 1. 계층 간 의존성 규칙
```
Router → Service → Repository → Entity
           ↓
        Schemas (DTO)
```
- 상위 계층만 하위 계층 참조 가능
- Entity는 어떤 계층도 참조하지 않음 (순수 도메인)
- Schemas는 계층 간 데이터 전달용

### 2. 트랜잭션 관리
```python
# Repository: flush만 (commit 안함)
async def save(self, entity):
    self.db.add(entity)
    await self.db.flush()
    return entity

# Service: 트랜잭션 경계 관리
async def create(self, data):
    try:
        result = await self.repo.save(entity)
        await self.db.commit()  # 여기서만 commit
        return result
    except Exception:
        await self.db.rollback()
        raise
```

### 3. 예외 처리 표준화

**📚 상세 가이드**: [`app/exceptions/README.md`](app/exceptions/README.md) 참고

#### HTTP 비의존 예외 체계

모든 예외는 `AppError` 베이스 상속 (HTTP 의존성 없음):

```python
# Service/Repository/Entity에서 사용
from app.exceptions import NotFoundError, DuplicateError, ValidationError

async def get_swing(self, swing_id: int):
    swing = await self.repo.find_by_id(swing_id)
    if not swing:
        raise NotFoundError("스윙 전략", swing_id)  # HTTP 비의존
    return swing
```

#### 예외 분류

**도메인 예외** (`exceptions/domain.py`) - Service에서 사용:
- `ValidationError` (422) - Entity/Request 검증 실패
- `NotFoundError` (404) - 리소스 없음
- `DuplicateError` (409) - 중복 리소스
- `BusinessRuleError` (400) - 비즈니스 규칙 위반
- `PermissionDeniedError` (403) - 소유권 검증 실패

**인프라 예외** (`exceptions/infrastructure.py`) - 외부 연동:
- `ExternalServiceError` (502/504) - 외부 API 오류
- `DatabaseError` (500) - DB 오류
- `CacheError` (500) - Redis 오류
- `ConfigurationError` (500) - 설정 오류

**인증/인가 예외** (`exceptions/auth.py`) - Router/Middleware:
- `AuthenticationError` (401) - 인증 실패
- `TokenExpiredError` (401) - 토큰 만료
- `AuthorizationError` (403) - 권한 부족

#### 전역 핸들러

```python
# main.py
from app.exceptions.handlers import register_exception_handlers

register_exception_handlers(app)  # 자동으로 모든 AppError → HTTP 응답 변환
```

#### 응답 형식

```json
{
  "success": false,
  "error_code": "NOT_FOUND",
  "message": "스윙 전략을(를) 찾을 수 없습니다: 123",
  "detail": {"resource": "스윙 전략", "identifier": "123"}
}
```

### 4. 의존성 주입
```python
# common/dependencies.py
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    db = await Database.get_session()
    try:
        yield db
    finally:
        await db.close()

def get_current_user(token: str = Depends(oauth2_scheme)) -> str:
    # JWT 검증 후 user_id 반환
    ...

# Router에서 사용
@router.get("/{id}")
async def get_item(
    id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    user_id: Annotated[str, Depends(get_current_user)]
):
    service = ItemService(db)
    return await service.get(id)
```

### 5. 응답 형식 통일
```python
# core/response.py
def success_response(message: str, data: Any = None) -> dict:
    return {"success": True, "message": message, "data": data}

def error_response(message: str, error_code: str = None) -> dict:
    return {"success": False, "message": message, "error_code": error_code}
```


### 6. 비동기 일관성
- 모든 DB 작업은 `async/await` 사용
- 동기 라이브러리는 `run_in_executor`로 감싸기
- `asyncio.run()` 중첩 호출 금지

### 7. 네이밍 컨벤션
- **파일명**: 소문자 + 언더스코어 (`swing_service.py`)
- **클래스**: PascalCase (`SwingService`)
- **함수/변수**: snake_case (`get_active_swings`)
- **상수**: UPPER_SNAKE_CASE (`MAX_RETRY_COUNT`)
- **DB 컬럼**: UPPER_SNAKE_CASE (`SWING_ID`, `ST_CODE`)


## 작업 방식
1. 복잡한 작업 시 반드시 계획 먼저 수립
- 코드 작성 전에 계획을 먼저 보여줄 것
- 사용자 확인 후 실행

2. 계획 수립 시 포함 사항
- 파일 구조 (어떤 파일을 만들지)
- 구현 순서 (Schema → Model → Repository → Service → Endpoint)

3. 작업 우선순위
- 정확성 > 계회성 > 일관성 > 간결성

4. 코드 변경 진행 방식 (설명-동반 수정)
- (1) 먼저 구현 방향성을 제시하고 사용자 동의를 받는다.
- (2) 동의 후 곧장 적용하지 말고, 각 코드 수정(diff)마다 "이 변경이 무엇을/왜 하는지"를
      해당 변경에 붙여 설명한다. 사용자는 설명과 diff를 비교하며 이해한 뒤 accept한다.
- (3) 여러 파일·큰 변경은 한 번에 몰지 말고 이해 가능한 덩어리로 쪼개
      (설명 → diff → accept)를 반복한다.
- 자명한 변경(오타/포맷)은 생략 가능.