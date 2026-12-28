"""일목(B0-X2) +1R 절반 익절 + 본절 스탑 PT1 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_improve_5.md (결과를 보고 바꾸지 않는다)
절차·판정은 ichimoku_improve 의 것을 그대로 쓴다.

  PYTHONPATH=. uv run python scripts/research/ichimoku_improve5.py train | validate | holdout-check | holdout --cand PT1
"""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import ichimoku_improve as ii  # noqa: E402
import portfolio_sim as ps  # noqa: E402
from app.domain.swing.backtest.strategies.base_strategy import fill_buy, fill_sell, sell_tick  # noqa: E402

HERE = Path(__file__).resolve().parent
TARGET_R = 1.0         # 절반 익절 트리거
PARTIAL_RATIO = 0.5

_orig_build = ii.build_arrays
_orig_extract = ii.extract_trades


def build_arrays(df: pd.DataFrame):
    base = _orig_build(df)
    d = df.sort_values("STCK_BSOP_DATE").reset_index(drop=True)
    base["h"] = d["STCK_HGPR"].astype(float).to_numpy()
    base["l"] = d["STCK_LWPR"].astype(float).to_numpy()
    return base


def extract_trades(arr, mrkt_code, code, var, start, end, roll_seed=None):
    """PT1 = BASE 진입 + 1R 절반 익절 + 절반 익절 다음 봉부터 본절 스탑. 그 외 청산(종가 < 구름 하단)은 BASE 와 같다"""
    if var != "PT1":
        return _orig_extract(arr, mrkt_code, code, var, start, end, roll_seed)
    rng = ii.ip.window_range(arr, start, end)
    if rng is None:
        return []
    lo, hi, last = rng
    sig = arr["sig_BASE"][lo:hi + 1]
    if roll_seed is not None and len(sig) > 1:
        sig = np.roll(sig, random.Random(f"{roll_seed}:{code}").randrange(1, len(sig)))
    x, line = arr["x_BASE"], arr["line_BASE"]
    o, h, l, c, dates, adv = arr["o"], arr["h"], arr["l"], arr["c"], arr["dates"], arr["adv"]

    trades, cur = [], None
    partial_bar = None          # 절반 익절이 일어난 봉 인덱스
    for t in range(lo, hi + 1):
        if cur is None:
            if not sig[t - lo] or np.isnan(line[t]):
                continue
            entry_px = fill_buy(float(o[t + 1]), mrkt_code)
            stop = sell_tick(float(line[t]), mrkt_code)
            if not (0 < stop < entry_px):
                continue
            cur = ps.UnitTrade(
                market=ps.market_of(mrkt_code), code=code, mrkt_code=mrkt_code,
                entry_date=pd.Timestamp(dates[t + 1]), entry_price=entry_px, initial_stop=stop, conviction=1.0,
                adv=float(adv[t + 1]) if not np.isnan(adv[t + 1]) else float("nan"))
            target = entry_px + TARGET_R * (entry_px - stop)
            partial_bar = None
            # 진입일 봉(t+1)의 일중 고가도 절반 익절 판정 대상이다 — 아래 루프는 다음 반복(t+1)에서 판정한다
            continue
        d_t = pd.Timestamp(dates[t])
        # 본절 스탑 — 절반 익절 다음 봉부터
        if partial_bar is not None and t > partial_bar and l[t] <= cur.entry_price:
            px = float(o[t]) if o[t] < cur.entry_price else cur.entry_price
            cur.events.append((d_t, ps.EVENT_EXIT, fill_sell(px, mrkt_code), 1.0 - PARTIAL_RATIO))
            cur.exit_lines[d_t] = cur.entry_price
            trades.append(cur)
            cur, partial_bar = None, None
            continue
        # 절반 익절 — 일중 고가가 목표를 넘으면
        if partial_bar is None and h[t] >= target:
            px = max(target, float(o[t]))
            cur.events.append((d_t, ps.EVENT_PARTIAL, fill_sell(px, mrkt_code), PARTIAL_RATIO))
            partial_bar = t
        if t > 0 and not np.isnan(line[t - 1]):
            cur.exit_lines[d_t] = cur.entry_price if partial_bar is not None else float(line[t - 1])
        if x[t]:
            ratio = (1.0 - PARTIAL_RATIO) if partial_bar is not None else 1.0
            cur.events.append((pd.Timestamp(dates[t + 1]), ps.EVENT_EXIT, fill_sell(float(o[t + 1]), mrkt_code), ratio))
            trades.append(cur)
            cur, partial_bar = None, None
    if cur is not None:
        ratio = (1.0 - PARTIAL_RATIO) if partial_bar is not None else 1.0
        cur.events.append((pd.Timestamp(dates[last]), ps.EVENT_FINAL, fill_sell(float(c[last]), mrkt_code), ratio))
        trades.append(cur)
    return trades


ii.build_arrays = build_arrays
ii.extract_trades = extract_trades
ii.VARIANTS = ["BASE", "PT1"]
ii.CANDS = ["PT1"]
ii.SEL_JSON = HERE / "ichimoku_improve5_train.json"
ii.VALID_JSON = HERE / "ichimoku_improve5_valid.json"
ii.VALID_MARKER = HERE / ".valid_ichimoku_improve5_done"
ii.HOLDOUT_MARKER = HERE / ".holdout_ichimoku_improve5_done"

if __name__ == "__main__":
    ii.main()
