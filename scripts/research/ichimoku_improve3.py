"""일목(B0-X2) TTM 스퀴즈 확인 청산 E5 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_improve_3.md (결과를 보고 바꾸지 않는다)
절차·판정은 ichimoku_improve 의 것을 그대로 쓰고 후보 정의와 파일 경로만 바꾼다.

  PYTHONPATH=. uv run python scripts/research/ichimoku_improve3.py train | validate | holdout-check | holdout --cand E5
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import talib  # noqa: E402

import ichimoku_improve as ii  # noqa: E402

HERE = Path(__file__).resolve().parent
SAFETY_ATR = 1.0       # 공통 안전망 (improve2 와 같다)
BB_PERIOD, BB_STD = 20, 2.0
KC_PERIOD, KC_MULT = 20, 1.5
SQUEEZE_LOOKBACK = 5   # 직전 5거래일 안에 스퀴즈 ON


def squeeze_fire(h: np.ndarray, lo: np.ndarray, c: np.ndarray) -> np.ndarray:
    """직전 SQUEEZE_LOOKBACK 일 안에 스퀴즈 ON 이 있었고 당일 BB 하단 < KC 하단 (밴드가 채널을 뚫고 확장)"""
    bb_up, mid, bb_lo = talib.BBANDS(c, BB_PERIOD, BB_STD, BB_STD)
    atr = talib.ATR(h, lo, c, KC_PERIOD)
    sma = pd.Series(c).rolling(KC_PERIOD).mean().to_numpy()
    kc_up, kc_lo = sma + KC_MULT * atr, sma - KC_MULT * atr
    with np.errstate(invalid="ignore"):
        on = (bb_up < kc_up) & (bb_lo > kc_lo)
        recent_on = pd.Series(on.astype(float)).shift(1).rolling(SQUEEZE_LOOKBACK).max().to_numpy() > 0
        fire = recent_on & (bb_lo < kc_lo)
    return np.asarray(fire, dtype=bool)


def build_arrays(df: pd.DataFrame):
    base = _orig_build(df)
    d = df.sort_values("STCK_BSOP_DATE").reset_index(drop=True)
    h, lo, c = (d[k].astype(float).to_numpy() for k in ("STCK_HGPR", "STCK_LWPR", "STCK_CLPR"))
    atr14 = talib.ATR(h, lo, c, ii.ATR_PERIOD)
    with np.errstate(invalid="ignore"):
        safety = np.asarray(base["c"] < base["bot"] - SAFETY_ATR * atr14, dtype=bool)
    base["sig_E5"] = base["B0"]
    base["x_E5"] = (base["X2"] & squeeze_fire(h, lo, c)) | safety
    base["line_E5"] = base["bot"]
    return base


_orig_build = ii.build_arrays
ii.build_arrays = build_arrays
ii.VARIANTS = ["BASE", "E5"]
ii.CANDS = ["E5"]
ii.SEL_JSON = HERE / "ichimoku_improve3_train.json"
ii.VALID_JSON = HERE / "ichimoku_improve3_valid.json"
ii.VALID_MARKER = HERE / ".valid_ichimoku_improve3_done"
ii.HOLDOUT_MARKER = HERE / ".holdout_ichimoku_improve3_done"

if __name__ == "__main__":
    ii.main()
