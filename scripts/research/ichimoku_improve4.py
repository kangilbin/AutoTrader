"""일목(B0-X2) 손절 거리 진입 필터 F1 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_improve_4.md (결과를 보고 바꾸지 않는다)
THR[시장] = 훈련 구간 BASE 거래의 손절 거리 중앙값 — 훈련 구간 데이터에서만 계산해 동결한다.
절차·판정은 ichimoku_improve 의 것을 그대로 쓴다.

  PYTHONPATH=. uv run python scripts/research/ichimoku_improve4.py train | validate | holdout-check | holdout --cand F1
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import ichimoku_improve as ii  # noqa: E402
import portfolio_sim as ps  # noqa: E402
from app.domain.swing.backtest.strategies.base_strategy import fill_buy, fill_sell, sell_tick  # noqa: E402

HERE = Path(__file__).resolve().parent
THR_JSON = HERE / "ichimoku_improve4_thr.json"
THR: dict = {}

_orig_prepare = ii.prepare
_orig_extract = ii.extract_trades


def dist_of(t: "ps.UnitTrade") -> float:
    return (t.entry_price - t.initial_stop) / t.entry_price


def prepare(period: str):
    """적재 후 THR 를 읽거나(동결) 처음이면 훈련 구간 BASE 거래의 손절 거리 중앙값으로 만들어 저장한다"""
    idx = _orig_prepare(period)
    if THR_JSON.exists():
        THR.update(json.loads(THR_JSON.read_text()))
    elif period == "dev":
        start, end = ii.WINDOWS["train"]
        for mk in ("KR", "US"):
            d = [dist_of(t) for (m, c), a in ii._DATA[mk].items() for t in _orig_extract(a, m, c, "BASE", start, end)]
            THR[mk] = float(np.median(d))
            print(f"THR[{mk}] = {THR[mk]:.2%}  (훈련 BASE 거래 {len(d)}건 손절 거리 중앙값)")
        THR_JSON.write_text(json.dumps(THR))
    else:
        raise SystemExit("THR 가 동결되지 않았다 — 먼저 train 을 실행해야 한다")
    return idx


def extract_trades(arr, mrkt_code, code, var, start, end, roll_seed=None):
    """F1 = BASE 와 같되 진입 시 손절 거리가 THR[시장] 미만이면 그 진입을 건너뛴다 (체결 규칙은 ichimoku_improve 와 같다)"""
    if var != "F1":
        return _orig_extract(arr, mrkt_code, code, var, start, end, roll_seed)
    import random
    rng = ii.ip.window_range(arr, start, end)
    if rng is None:
        return []
    lo, hi, last = rng
    sig = arr["sig_BASE"][lo:hi + 1]
    if roll_seed is not None and len(sig) > 1:
        sig = np.roll(sig, random.Random(f"{roll_seed}:{code}").randrange(1, len(sig)))
    x, line = arr["x_BASE"], arr["line_BASE"]
    o, c, dates, adv = arr["o"], arr["c"], arr["dates"], arr["adv"]
    thr = THR[ps.market_of(mrkt_code)]
    trades, cur = [], None
    for t in range(lo, hi + 1):
        if cur is None:
            if not sig[t - lo] or np.isnan(line[t]):
                continue
            entry_px = fill_buy(float(o[t + 1]), mrkt_code)
            stop = sell_tick(float(line[t]), mrkt_code)
            if not (0 < stop < entry_px) or (entry_px - stop) / entry_px < thr:
                continue
            cur = ps.UnitTrade(
                market=ps.market_of(mrkt_code), code=code, mrkt_code=mrkt_code,
                entry_date=pd.Timestamp(dates[t + 1]), entry_price=entry_px, initial_stop=stop, conviction=1.0,
                adv=float(adv[t + 1]) if not np.isnan(adv[t + 1]) else float("nan"))
            continue
        if t > 0 and not np.isnan(line[t - 1]):
            cur.exit_lines[pd.Timestamp(dates[t])] = float(line[t - 1])
        if x[t]:
            cur.events.append((pd.Timestamp(dates[t + 1]), ps.EVENT_EXIT, fill_sell(float(o[t + 1]), mrkt_code), 1.0))
            trades.append(cur)
            cur = None
    if cur is not None:
        cur.events.append((pd.Timestamp(dates[last]), ps.EVENT_FINAL, fill_sell(float(c[last]), mrkt_code), 1.0))
        trades.append(cur)
    return trades


ii.prepare = prepare
ii.extract_trades = extract_trades
ii.VARIANTS = ["BASE", "F1"]
ii.CANDS = ["F1"]
ii.SEL_JSON = HERE / "ichimoku_improve4_train.json"
ii.VALID_JSON = HERE / "ichimoku_improve4_valid.json"
ii.VALID_MARKER = HERE / ".valid_ichimoku_improve4_done"
ii.HOLDOUT_MARKER = HERE / ".holdout_ichimoku_improve4_done"

if __name__ == "__main__":
    ii.main()
