"""일목 P1 + 승자 한정 추적 청산 T1/T2 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_trail.md (결과를 보고 바꾸지 않는다)
  PYTHONPATH=. uv run python scripts/research/ichimoku_trail.py train | valid | holdout --cand T1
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
from app.domain.swing.backtest.strategies.base_strategy import fill_buy, fill_sell, sell_tick  # noqa: E402
from regime_exposure import BASE_KW  # noqa: E402

HERE = Path(__file__).resolve().parent
KIJUN_N = 26
THRESH = {"T1": 0.30, "T2": 0.60}
SEEDS = range(30)
MIN_CYC = {"train": 40, "valid": 30, "holdout": 60}
MIN_POS, MIN_TRAIL = 0.70, 20
_orig_build = ii.build_arrays


def build_arrays(df):
    base = _orig_build(df)
    d = df.sort_values("STCK_BSOP_DATE").reset_index(drop=True)
    hs, ls = d["STCK_HGPR"].astype(float), d["STCK_LWPR"].astype(float)
    base["kij"] = ((hs.rolling(KIJUN_N).max() + ls.rolling(KIJUN_N).min()) / 2).to_numpy()
    return base


def extract(arr, mrkt_code, code, var, start, end):
    """P1 이 기준. T1/T2 는 종가가 진입가×(1+임계) 이상이 된 뒤 종가<기준선이면 다음 날 시가 청산. 추적 진입 건수를 trade.trailed 로 센다"""
    rng = ii.ip.window_range(arr, start, end)
    if rng is None:
        return []
    lo, hi, last = rng
    sig, x, line = arr["sig_P1"], arr["x_P1"], arr["line_P1"]
    kij, o, c, dates, adv = arr["kij"], arr["o"], arr["c"], arr["dates"], arr["adv"]
    thr = THRESH.get(var)
    trades, cur, trail = [], None, False
    for t in range(lo, hi + 1):
        if cur is None:
            if not sig[t] or np.isnan(line[t]):
                continue
            entry_px = fill_buy(float(o[t + 1]), mrkt_code)
            stop = sell_tick(float(line[t]), mrkt_code)
            if not (0 < stop < entry_px):
                continue
            cur = ps.UnitTrade(market=ps.market_of(mrkt_code), code=code, mrkt_code=mrkt_code,
                               entry_date=pd.Timestamp(dates[t + 1]), entry_price=entry_px, initial_stop=stop, conviction=1.0,
                               adv=float(adv[t + 1]) if not np.isnan(adv[t + 1]) else float("nan"))
            cur.trailed = False
            trail = False
            continue
        if thr is not None and not trail and t > 0 and c[t] >= cur.entry_price * (1 + thr):
            trail = cur.trailed = True
        if t > 0 and not np.isnan(line[t - 1]):
            ln = float(line[t - 1])
            if trail and not np.isnan(kij[t - 1]):
                ln = max(ln, float(kij[t - 1]))
            cur.exit_lines[pd.Timestamp(dates[t])] = ln
        hit = bool(x[t]) or (trail and not np.isnan(kij[t]) and c[t] < kij[t])
        if hit:
            cur.events.append((pd.Timestamp(dates[t + 1]), ps.EVENT_EXIT, fill_sell(float(o[t + 1]), mrkt_code), 1.0))
            trades.append(cur)
            cur = None
    if cur is not None:
        cur.events.append((pd.Timestamp(dates[last]), ps.EVENT_FINAL, fill_sell(float(c[last]), mrkt_code), 1.0))
        trades.append(cur)
    return trades


ii.build_arrays = build_arrays


def job(args):
    mk, var, seed, win = args
    start, end = ii.WINDOWS[win]
    ts = [t for (m, cd), a in ii._DATA[mk].items() for t in extract(a, m, cd, var, start, end)]
    p = ps.SimParams(equity0=ps.EQUITY0[mk], **{**BASE_KW, "priority": "random", "seed": seed, "park_apy": ps.PARK_APY[mk]})
    keys = {(t.mrkt_code, t.code) for t in ts}
    res = ps.simulate(ts, {k: v for k, v in ii._CLOSES[mk].items() if k in keys}, p, start, end)
    m = ps.sim_metrics(res)
    ntr = sum(1 for t in ts if getattr(t, "trailed", False))
    return mk, var, seed, m["cagr"], m["mar"], m["mdd"], len(res.cycles), m.get("win_rate"), ntr, len(ts)


def evaluate(win, cands):
    ii.prepare("holdout" if win == "holdout" else "dev")
    jobs = [(mk, v, s, win) for mk in ("KR", "US") for v in ["P1", *cands] for s in SEEDS]
    with mp.get_context("fork").Pool() as pool:
        out = pool.map(job, jobs, chunksize=4)
    df = pd.DataFrame(out, columns=["mk", "var", "seed", "cagr", "mar", "mdd", "cycles", "win", "ntrail", "ntr"])
    df.to_csv(HERE / f"ichimoku_trail_{win}.csv", index=False)
    start, end = ii.WINDOWS[win]
    print(f"{win} {start} ~ {end} · 같은 시드 30개 짝지은 비교 (기준 P1)")
    verdict = {}
    for v in cands:
        ok_all, mins = True, []
        for mk in ("KR", "US"):
            b = df[(df.mk == mk) & (df["var"] == "P1")].set_index("seed")
            c = df[(df.mk == mk) & (df["var"] == v)].set_index("seed")
            d = (c.mar - b.mar).dropna()
            pos = float((d > 0).mean())
            ok = bool(d.mean() > 0 and pos >= MIN_POS and c.cycles.mean() >= MIN_CYC[win] and c.ntrail.mean() >= MIN_TRAIL)
            ok_all = ok_all and ok
            mins.append(float(d.mean()))
            print(f"[{mk}] {v}: P1 MAR {b.mar.mean():+.2f} (CAGR {b.cagr.mean():+.1%}, MDD {b.mdd.mean():.1%}) → {v} MAR {c.mar.mean():+.2f} "
                  f"(CAGR {c.cagr.mean():+.1%}, MDD {c.mdd.mean():.1%}, 승률 {c.win.mean():.2f}) | ΔMAR {d.mean():+.3f} (SE {d.std()/np.sqrt(len(d)):.3f}) "
                  f"· Δ>0 시드 {pos:.0%} · ΔCAGR {(c.cagr-b.cagr).mean():+.1%} · 사이클 {c.cycles.mean():.0f} · 추적거래 {c.ntrail.mean():.0f}/{c.ntr.mean():.0f} → {'통과' if ok else '미통과'}")
        verdict[v] = (ok_all, min(mins))
        print(f"  ⇒ {v} {win} 판정: {'통과' if ok_all else '미통과'}\n")
    return verdict


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("train", "valid", "holdout"):
        raise SystemExit("usage: train | valid | holdout --cand T1")
    mode = sys.argv[1]
    sel = HERE / "ichimoku_trail_train.json"
    if mode == "train":
        v = evaluate("train", ["T1", "T2"])
        passed = {k: m for k, (ok, m) in v.items() if ok}
        pick = max(passed, key=passed.get) if passed else None
        sel.write_text(json.dumps({"at": datetime.now().isoformat(), "selected": pick, "all": {k: [ok, m] for k, (ok, m) in v.items()}}))
        print("훈련 진출:", pick or "없음 → 종결")
        return
    s = json.loads(sel.read_text())
    marker = HERE / f".{mode}_ichimoku_trail_done"
    if marker.exists():
        raise SystemExit(f"{mode} 은 이미 1회 실행했다")
    cand = s["selected"]
    if not cand:
        raise SystemExit("훈련 진출 후보 없음")
    v = evaluate(mode, [cand])
    marker.write_text(f"{datetime.now().isoformat()} {cand} → {'통과' if v[cand][0] else '미통과'}\n")


if __name__ == "__main__":
    main()
