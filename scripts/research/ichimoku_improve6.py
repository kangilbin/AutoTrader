"""일목(B0-X2) 전략 성과 게이트 G1 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_improve_6.md (결과를 보고 바꾸지 않는다)
진입 시점에 직전 N=60개 청산 거래(BASE 가상 성과)의 평균 수익률 < 0 이면 신규 진입을 건너뛴다.

  PYTHONPATH=. uv run python scripts/research/ichimoku_improve6.py train | validate | holdout-check | holdout --cand G1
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
N_RECENT = 60
SPAN = {"dev": ("2020-05-01", "2026-10-23"), "holdout": ps.PERIODS["holdout"]}

_orig_prepare = ii.prepare
_orig_extract = ii.extract_trades
_GATE: dict = {}     # 시장 → (청산일 배열, 직전 N개 평균 수익률 배열 — i 번째 값은 i 번째 거래까지 포함)


def trade_ret(t: "ps.UnitTrade") -> float:
    return sum(p * r for _, _, p, r in t.events) / t.entry_price - 1.0


def prepare(period: str):
    """적재 후 시장별 BASE 가상 성과를 만든다 (필터 없는 거래의 청산일순 직전 N개 평균 수익률)"""
    idx = _orig_prepare(period)
    start, end = SPAN[period]
    for mk in ("KR", "US"):
        ts = [t for (m, c), a in ii._DATA[mk].items() for t in _orig_extract(a, m, c, "BASE", start, end)]
        ts.sort(key=lambda t: t.exit_date)
        ex = np.array([np.datetime64(t.exit_date) for t in ts])
        r = np.array([trade_ret(t) for t in ts])
        cs = np.concatenate([[0.0], np.cumsum(r)])
        roll = np.full(len(r), np.nan)
        for i in range(N_RECENT - 1, len(r)):
            roll[i] = (cs[i + 1] - cs[i + 1 - N_RECENT]) / N_RECENT
        _GATE[mk] = (ex, roll)
    return idx


def blocked(mk: str, entry_date: pd.Timestamp) -> bool:
    ex, roll = _GATE[mk]
    n = int(np.searchsorted(ex, np.datetime64(entry_date), side="left"))   # 청산일 < 진입일 인 거래 수
    return n >= N_RECENT and roll[n - 1] < 0


def extract_trades(arr, mrkt_code, code, var, start, end, roll_seed=None):
    """G1 = BASE 와 같되 진입일 직전 성과 게이트가 막으면 그 진입을 건너뛴다"""
    if var != "G1":
        return _orig_extract(arr, mrkt_code, code, var, start, end, roll_seed)
    rng = ii.ip.window_range(arr, start, end)
    if rng is None:
        return []
    lo, hi, last = rng
    sig = arr["sig_BASE"][lo:hi + 1]
    if roll_seed is not None and len(sig) > 1:
        sig = np.roll(sig, random.Random(f"{roll_seed}:{code}").randrange(1, len(sig)))
    x, line = arr["x_BASE"], arr["line_BASE"]
    o, c, dates, adv = arr["o"], arr["c"], arr["dates"], arr["adv"]
    mk = ps.market_of(mrkt_code)
    trades, cur = [], None
    for t in range(lo, hi + 1):
        if cur is None:
            if not sig[t - lo] or np.isnan(line[t]):
                continue
            entry_px = fill_buy(float(o[t + 1]), mrkt_code)
            stop = sell_tick(float(line[t]), mrkt_code)
            if not (0 < stop < entry_px) or blocked(mk, pd.Timestamp(dates[t + 1])):
                continue
            cur = ps.UnitTrade(
                market=mk, code=code, mrkt_code=mrkt_code,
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


def report_block_rate(window: str) -> None:
    """보고용 — BASE 진입 신호 중 게이트가 막는 비율 (판정에 쓰지 않음)"""
    start, end = ii.WINDOWS[window]
    for mk in ("KR", "US"):
        allt = [t for (m, c), a in ii._DATA[mk].items() for t in _orig_extract(a, m, c, "BASE", start, end)]
        nb = sum(blocked(mk, t.entry_date) for t in allt)
        print(f"[{mk}] {window} BASE 진입 {len(allt)}건 중 게이트 차단 {nb}건 ({nb / max(len(allt), 1):.0%})")


def _prepare_and_report(period: str):
    idx = prepare(period)
    for w in (("train", "valid") if period == "dev" else ("holdout",)):
        report_block_rate(w)
    return idx


ii.prepare = _prepare_and_report
ii.extract_trades = extract_trades
ii.VARIANTS = ["BASE", "G1"]
ii.CANDS = ["G1"]
ii.SEL_JSON = HERE / "ichimoku_improve6_train.json"
ii.VALID_JSON = HERE / "ichimoku_improve6_valid.json"
ii.VALID_MARKER = HERE / ".valid_ichimoku_improve6_done"
ii.HOLDOUT_MARKER = HERE / ".holdout_ichimoku_improve6_done"

if __name__ == "__main__":
    ii.main()
