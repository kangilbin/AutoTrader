"""일목(B0-X2) 이탈 확인 청산 4종 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_improve_2.md (결과를 보고 바꾸지 않는다)

E1 ADX≥20 · E2 후행스팬 확인 · E3 거래량≥20일 평균 · E4 이탈 후 리테스트(5일). 모두 공통 안전망(종가 < 구름 하단 − 1ATR)을 둔다.
훈련·검증·홀드아웃 절차와 판정은 ichimoku_improve 의 것을 그대로 쓰고, 후보 정의와 파일 경로만 바꾼다.

실행 (프로젝트 루트에서, 순서대로 한 번씩):
  PYTHONPATH=. uv run python scripts/research/ichimoku_improve2.py regress | train | validate | holdout-check | holdout --cand E1
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import talib  # noqa: E402

import ichimoku_improve as ii  # noqa: E402

HERE = Path(__file__).resolve().parent
SAFETY_ATR = 1.0        # 공통 안전망: 종가 < 구름 하단 − 이 배수 × ATR
ADX_MIN = 20.0          # E1
VOL_WINDOW = 20         # E3: 직전 20거래일 평균 거래량
CHIKOU_SHIFT = 26       # E2
RETEST_DAYS = 5         # E4: 이탈 다음 날부터 최대 5거래일


def _retest_exit(o: np.ndarray, h: np.ndarray, c: np.ndarray, bot: np.ndarray) -> np.ndarray:
    """E4 — 종가가 구름 하단 아래로 첫 마감한 날(이탈일) 이후의 상태 기계. 포지션과 무관하게 봉 열만으로 계산한다
    (진입은 구름 위 종가에서만 일어나므로 이탈 상태는 진입 뒤에야 시작된다)"""
    n = len(c)
    out = np.zeros(n, dtype=bool)
    breach = -1                                   # 이탈일 인덱스 (-1 = 이탈 상태 아님)
    for t in range(n):
        if np.isnan(bot[t]):
            breach = -1
            continue
        if c[t] >= bot[t]:                        # 하단 이상으로 회복 → 이탈 해제
            breach = -1
            continue
        if breach < 0:
            breach = t                            # 첫 이탈 마감 (이날은 안전망 외에는 청산하지 않는다)
            continue
        days = t - breach
        if (h[t] >= bot[t] and c[t] < o[t]) or days >= RETEST_DAYS:   # 반등 후 음봉 마감, 또는 5거래일째
            out[t] = True
    return out


def build_arrays(df: pd.DataFrame):
    base = _orig_build(df)
    d = df.sort_values("STCK_BSOP_DATE").reset_index(drop=True)
    h, lo, c = (d[k].astype(float).to_numpy() for k in ("STCK_HGPR", "STCK_LWPR", "STCK_CLPR"))
    vol = d["ACML_VOL"].astype(float)
    atr = talib.ATR(h, lo, c, ii.ATR_PERIOD)
    adx = talib.ADX(h, lo, c, ii.ADX_PERIOD)
    cs, bot = pd.Series(c), pd.Series(base["bot"])
    vol_avg = vol.shift(1).rolling(VOL_WINDOW).mean().to_numpy()      # 당일을 뺀 직전 20거래일 평균

    below = base["X2"]                                                # 종가 < 구름 하단
    with np.errstate(invalid="ignore"):
        safety = base["c"] < base["bot"] - SAFETY_ATR * atr
        e1 = below & (adx >= ADX_MIN)
        e2 = below & (c < cs.shift(CHIKOU_SHIFT).to_numpy()) & (c < bot.shift(CHIKOU_SHIFT).to_numpy())
        e3 = below & (vol.to_numpy() >= vol_avg)
    safety = np.asarray(safety, dtype=bool)
    e4 = _retest_exit(base["o"], h, base["c"], base["bot"]) | (below & safety)
    for name, x in (("E1", e1), ("E2", e2), ("E3", e3)):
        base[f"sig_{name}"] = base["B0"]
        base[f"x_{name}"] = np.asarray(x, dtype=bool) | safety
        base[f"line_{name}"] = base["bot"]                            # 사이징 손절선은 BASE 와 같다
    base["sig_E4"], base["x_E4"], base["line_E4"] = base["B0"], e4, base["bot"]
    return base


_orig_build = ii.build_arrays
ii.build_arrays = build_arrays
ii.VARIANTS = ["BASE", "E1", "E2", "E3", "E4"]
ii.CANDS = ii.VARIANTS[1:]
ii.SEL_JSON = HERE / "ichimoku_improve2_train.json"
ii.VALID_JSON = HERE / "ichimoku_improve2_valid.json"
ii.VALID_MARKER = HERE / ".valid_ichimoku_improve2_done"
ii.HOLDOUT_MARKER = HERE / ".holdout_ichimoku_improve2_done"

if __name__ == "__main__":
    ii.main()
