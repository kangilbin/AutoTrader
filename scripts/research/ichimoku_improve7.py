"""일목(B0-X2) 신호 선택 우선순위 S1(6-1 모멘텀) 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_improve_7.md (결과를 보고 바꾸지 않는다)
같은 날 진입 후보가 한도를 넘으면 6-1 모멘텀이 큰 종목부터 처리한다. 신호·청산·사이징은 BASE 와 같다.

  PYTHONPATH=. uv run python scripts/research/ichimoku_improve7.py train | validate | holdout-check | holdout --cand S1
  PYTHONPATH=. uv run python scripts/research/ichimoku_improve7.py control      # 무작위 순서 대조군(보고용)
"""
import random
import sys
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import ichimoku_improve as ii  # noqa: E402
import portfolio_sim as ps  # noqa: E402
from regime_exposure import BASE_KW  # noqa: E402
from app.domain.swing.backtest.strategies.base_strategy import fill_buy, fill_sell, sell_tick  # noqa: E402

HERE = Path(__file__).resolve().parent
MOM_SKIP, MOM_LOOKBACK = 21, 126          # 종가[t-21] / 종가[t-126] - 1
PRIORITY = {"BASE": "narrow_stop", "S1": "conviction", "RND": "random"}

_orig_build = ii.build_arrays
_orig_extract = ii.extract_trades


def build_arrays(df: pd.DataFrame):
    base = _orig_build(df)
    c = pd.Series(base["c"])
    base["mom"] = (c.shift(MOM_SKIP) / c.shift(MOM_LOOKBACK) - 1.0).to_numpy()
    return base


def extract_trades(arr, mrkt_code, code, var, start, end, roll_seed=None):
    """S1·RND = BASE 와 같은 거래 기록. S1 은 conviction 에 진입 판단 봉의 모멘텀을 넣는다 (RND 는 BASE 그대로)"""
    ts = _orig_extract(arr, mrkt_code, code, "BASE", start, end, roll_seed)
    if var != "S1":
        return ts
    dates = pd.to_datetime(arr["dates"])
    pos = {d: i for i, d in enumerate(dates)}
    for t in ts:
        i = pos.get(t.entry_date)                    # 진입일(t+1) 인덱스 → 판단 봉은 i-1
        m = arr["mom"][i - 1] if i is not None and i >= 1 else np.nan
        t.conviction = float(m) if not np.isnan(m) else -9.0
    return ts


def run_one(mk: str, var: str, seed: Optional[int], win: str) -> Optional[Dict]:
    """ichimoku_improve.run_one 과 같되 변형별 priority 를 쓴다"""
    start, end = ii.WINDOWS[win]
    ts: List[ps.UnitTrade] = []
    for (m, code), arr in ii._DATA[mk].items():
        ts.extend(extract_trades(arr, m, code, var, start, end, seed))
    if not ts:
        return None
    p = ps.SimParams(equity0=ps.EQUITY0[mk], **{**BASE_KW, "priority": PRIORITY[var], "park_apy": ps.PARK_APY[mk]})

    def play(trades):
        keys = {(t.mrkt_code, t.code) for t in trades}
        return ps.simulate(trades, {k: v for k, v in ii._CLOSES[mk].items() if k in keys}, p, start, end)

    res = play(ts)
    m = ps.sim_metrics(res)
    if m.get("days") == 0:
        return None
    m["yearly"] = ii.ip.yearly(res.curve["equity"], p.equity0)
    if seed is None:
        m["cycles"] = len(res.cycles)
        n_ex = ii.TOP_EXCLUDE.get(win)
        if n_ex:
            drop = {(x["code"], x["entry_date"]) for x in sorted(res.cycles, key=lambda x: -x["pnl"])[:n_ex]}
            rest = [t for t in ts if (t.code, t.entry_date) not in drop]
            m["mar_ex_top"] = ps.sim_metrics(play(rest)).get("mar") if rest else None
    return m


def control() -> None:
    """RND(무작위 순서) 대조군 — 훈련·검증 구간, 판정 없이 보고만"""
    ii.VARIANTS = ["BASE", "S1", "RND"]
    ii.prepare("dev")
    jobs = [(mk, v, None, w) for mk in ("KR", "US") for v in ("BASE", "S1", "RND") for w in ("train", "valid")]
    res = ii.run_jobs(jobs)
    for w in ("train", "valid"):
        print(f"\n[{w}] {ii.WINDOWS[w]}")
        for mk in ("KR", "US"):
            for v in ("BASE", "S1", "RND"):
                print(f"  {mk} {v:5s} {ii.fmt(res[(mk, v, None, w)])}")


ii.build_arrays = build_arrays
ii.extract_trades = extract_trades
ii.run_one = run_one
ii.VARIANTS = ["BASE", "S1"]
ii.CANDS = ["S1"]
ii.SEL_JSON = HERE / "ichimoku_improve7_train.json"
ii.VALID_JSON = HERE / "ichimoku_improve7_valid.json"
ii.VALID_MARKER = HERE / ".valid_ichimoku_improve7_done"
ii.HOLDOUT_MARKER = HERE / ".holdout_ichimoku_improve7_done"

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "control":
        control()
    else:
        ii.main()
