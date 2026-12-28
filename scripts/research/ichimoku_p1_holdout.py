"""P1 홀드아웃 짝지은 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_p1_holdout.md (결과를 보고 바꾸지 않는다)

  PYTHONPATH=. uv run python scripts/research/ichimoku_p1_holdout.py check   # 신호 수만 (성과 계산 없음)
  PYTHONPATH=. uv run python scripts/research/ichimoku_p1_holdout.py run     # 단 1회
"""
import json
import multiprocessing as mp
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import ichimoku_improve as ii  # noqa: E402
import portfolio_sim as ps  # noqa: E402
from regime_exposure import BASE_KW  # noqa: E402

HERE = Path(__file__).resolve().parent
MARKER = HERE / ".holdout_p1_paired_done"
SEEDS = range(30)
WIN = "holdout"
MIN_CYCLES, MIN_POS_RATIO = 60, 0.70


def job(args):
    mk, var, seed = args
    start, end = ii.WINDOWS[WIN]
    ts = [t for (m, c), a in ii._DATA[mk].items() for t in ii.extract_trades(a, m, c, var, start, end)]
    p = ps.SimParams(equity0=ps.EQUITY0[mk], **{**BASE_KW, "priority": "random", "seed": seed, "park_apy": ps.PARK_APY[mk]})
    keys = {(t.mrkt_code, t.code) for t in ts}
    res = ps.simulate(ts, {k: v for k, v in ii._CLOSES[mk].items() if k in keys}, p, start, end)
    m = ps.sim_metrics(res)
    return mk, var, seed, m["cagr"], m["mar"], m["mdd"], len(res.cycles), m.get("win_rate")


def check() -> None:
    ii.prepare(WIN)
    start, end = ii.WINDOWS[WIN]
    print(f"홀드아웃 {start} ~ {end} 점검 (성과 계산 없음)")
    for mk in ("KR", "US"):
        n = {v: sum(len(ii.extract_trades(a, m, c, v, start, end)) for (m, c), a in ii._DATA[mk].items()) for v in ("BASE", "P1")}
        print(f"[{mk}] 풀 {len(ii._DATA[mk])}종목 · 신호 기반 거래 기록 BASE {n['BASE']}건 · P1 {n['P1']}건")


def run() -> None:
    if MARKER.exists():
        raise SystemExit(f"홀드아웃은 이미 한 번 실행했다 ({MARKER}).")
    ii.prepare(WIN)
    jobs = [(mk, v, s) for mk in ("KR", "US") for v in ("BASE", "P1") for s in SEEDS]
    with mp.get_context("fork").Pool() as pool:
        out = pool.map(job, jobs, chunksize=4)
    df = pd.DataFrame(out, columns=["mk", "var", "seed", "cagr", "mar", "mdd", "cycles", "win"])
    df.to_csv(HERE / "ichimoku_p1_holdout.csv", index=False)
    start, end = ii.WINDOWS[WIN]
    print(f"홀드아웃 {start} ~ {end} · 짝지은 비교(같은 시드 30개)")
    ok_all = True
    for mk in ("KR", "US"):
        b = df[(df.mk == mk) & (df["var"] == "BASE")].set_index("seed")
        c = df[(df.mk == mk) & (df["var"] == "P1")].set_index("seed")
        d = (c.mar - b.mar).dropna()
        pos = float((d > 0).mean())
        ok = bool(d.mean() > 0 and pos >= MIN_POS_RATIO and c.cycles.mean() >= MIN_CYCLES and b.cycles.mean() >= MIN_CYCLES)
        ok_all = ok_all and ok
        print(f"[{mk}] BASE MAR {b.mar.mean():+.2f} (CAGR {b.cagr.mean():+.1%}, MDD {b.mdd.mean():.1%}, 사이클 {b.cycles.mean():.0f}, 승률 {b.win.mean():.2f})"
              f"\n     P1   MAR {c.mar.mean():+.2f} (CAGR {c.cagr.mean():+.1%}, MDD {c.mdd.mean():.1%}, 사이클 {c.cycles.mean():.0f}, 승률 {c.win.mean():.2f})"
              f"\n     ΔMAR 평균 {d.mean():+.2f} (표준오차 {d.std() / np.sqrt(len(d)):.2f}) · Δ>0 시드 {pos:.0%} · ΔCAGR {(c.cagr - b.cagr).mean():+.1%} · ΔMDD {(c.mdd - b.mdd).mean():+.1%}"
              f"\n     판정: {'통과' if ok else '미통과'}")
    label = "통과" if ok_all else "미통과"
    MARKER.write_text(f"{datetime.now().isoformat()} P1 → {label}\n")
    print(f"\n홀드아웃 최종 판정: {label}")


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("check", "run"):
        raise SystemExit("usage: check | run")
    check() if sys.argv[1] == "check" else run()
