"""일목(B0-X2) 횡보장 진입 필터 · 눌림 청산 완화 검증 (연구용 — 실전 코드와 무관)

사전 등록: scripts/research/PREREG_ichimoku_improve.md (결과를 보고 바꾸지 않는다)

기준선 BASE = B0-X2 (실전 SWING_TYPE='I'). 후보 6개:
  진입 필터 H1 기준선 상승 · H2 구름 두께 ≥ 1.0ATR · H3 ADX ≥ 20(대조군)
  청산 완화 P1 2일 연속 이탈 · P2 구름 하단 − 0.5ATR · P3 기준선 청산(대조군)
지표 계산·체결·재생은 ichimoku_popular 의 것을 그대로 쓴다 (기준선 결과가 기존과 같아야 한다).

실행 (프로젝트 루트에서, 순서대로 한 번씩):
  PYTHONPATH=. uv run python scripts/research/ichimoku_improve.py regress
  PYTHONPATH=. uv run python scripts/research/ichimoku_improve.py train
  PYTHONPATH=. uv run python scripts/research/ichimoku_improve.py validate
  PYTHONPATH=. uv run python scripts/research/ichimoku_improve.py holdout-check
  PYTHONPATH=. uv run python scripts/research/ichimoku_improve.py holdout --cand H1
"""
import argparse
import json
import multiprocessing as mp
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import talib  # noqa: E402

import ichimoku_popular as ip  # noqa: E402
import portfolio_sim as ps  # noqa: E402
from regime_exposure import BASE_KW, index_deposit_cagr_at_mdd  # noqa: E402
from app.domain.swing.backtest.strategies.base_strategy import fill_buy, fill_sell, sell_tick  # noqa: E402

HERE = Path(__file__).resolve().parent
SEL_JSON = HERE / "ichimoku_improve_train.json"
VALID_JSON = HERE / "ichimoku_improve_valid.json"
VALID_MARKER = HERE / ".valid_ichimoku_improve_done"
HOLDOUT_MARKER = HERE / ".holdout_ichimoku_improve_done"

ATR_PERIOD, ADX_PERIOD = 14, 14        # 스윙(1~3주 보유)에 맞는 표준 기간
KIJUN_RISE_BARS = 5                    # H1: 1주 전 기준선과 비교
CLOUD_MIN_ATR = 1.0                    # H2: 구름 두께 하한 (ATR 배수)
ADX_MIN = 20.0                         # H3
EXIT_BUFFER_ATR = 0.5                  # P2: 구름 하단 아래 완충 (ATR 배수)

VARIANTS = ["BASE", "H1", "H2", "H3", "P1", "P2", "P3"]
CANDS = VARIANTS[1:]
N_ADVANCE = 2
MIN_CYC = {"train": 40, "valid": 30, "holdout": 60}
TOP_EXCLUDE = {"valid": 5, "holdout": 10}
K1_RATIO = 1.2
K1_ABS = 0.1                           # BASE MAR <= 0 일 때 BASE + 이만큼
C2_RUNS = ip.C2_RUNS
WINDOWS = ip.WINDOWS

_DATA: Dict[str, Dict[tuple, Dict[str, np.ndarray]]] = {}
_CLOSES: Dict[str, Dict[tuple, pd.Series]] = {}


# ==================== 지표 / 변형 신호 ====================

def build_arrays(df: pd.DataFrame) -> Dict[str, np.ndarray]:
    """ichimoku_popular.build_arrays 결과에 ATR·ADX·기준선과 변형별 (진입 신호, 청산, 사이징 손절선) 을 더한다"""
    base = ip.build_arrays(df)
    d = df.sort_values("STCK_BSOP_DATE").reset_index(drop=True)
    h, lo, c = (d[k].astype(float).to_numpy() for k in ("STCK_HGPR", "STCK_LWPR", "STCK_CLPR"))
    hs, ls = pd.Series(h), pd.Series(lo)
    kijun = ((hs.rolling(ip.KIJUN).max() + ls.rolling(ip.KIJUN).min()) / 2)
    atr = talib.ATR(h, lo, c, ATR_PERIOD)
    adx = talib.ADX(h, lo, c, ADX_PERIOD)

    top, bot, cl = base["top"], base["bot"], base["c"]
    b0, x2 = base["B0"], base["X2"]
    with np.errstate(invalid="ignore"):
        kijun_up = (kijun > kijun.shift(KIJUN_RISE_BARS)).to_numpy(dtype=bool)
        thick = (top - bot) >= CLOUD_MIN_ATR * atr
        adx_ok = adx >= ADX_MIN
        x2_prev = np.concatenate([[False], x2[:-1]])
        buf_line = bot - EXIT_BUFFER_ATR * atr
        p2 = cl < buf_line
        p3 = cl < kijun.to_numpy()
    base.update({
        "sig_BASE": b0, "x_BASE": x2, "line_BASE": bot,
        "sig_H1": b0 & kijun_up, "x_H1": x2, "line_H1": bot,
        "sig_H2": b0 & np.asarray(thick, dtype=bool), "x_H2": x2, "line_H2": bot,
        "sig_H3": b0 & np.asarray(adx_ok, dtype=bool), "x_H3": x2, "line_H3": bot,
        "sig_P1": b0, "x_P1": x2 & x2_prev, "line_P1": bot,
        "sig_P2": b0, "x_P2": np.asarray(p2, dtype=bool), "line_P2": buf_line,
        "sig_P3": b0, "x_P3": np.asarray(p3, dtype=bool), "line_P3": kijun.to_numpy(),
    })
    return base


def extract_trades(arr: Dict[str, np.ndarray], mrkt_code: str, code: str, var: str, start: str, end: str,
                   roll_seed: Optional[int] = None) -> List[ps.UnitTrade]:
    """구간 안의 단위 거래 기록 — ichimoku_popular.extract_trades 와 같은 체결 규칙 (신호 t 종가 → 체결 t+1 시가)"""
    rng = ip.window_range(arr, start, end)
    if rng is None:
        return []
    lo, hi, last = rng
    sig = arr[f"sig_{var}"][lo:hi + 1]
    if roll_seed is not None and len(sig) > 1:
        sig = np.roll(sig, random.Random(f"{roll_seed}:{code}").randrange(1, len(sig)))
    x, line = arr[f"x_{var}"], arr[f"line_{var}"]
    o, c, dates, adv = arr["o"], arr["c"], arr["dates"], arr["adv"]

    trades: List[ps.UnitTrade] = []
    cur: Optional[ps.UnitTrade] = None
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


# ==================== 실행 틀 ====================

def prepare(period: str) -> Dict[str, pd.Series]:
    """ichimoku_popular.prepare 와 같은 적재 — 배열만 이 모듈의 build_arrays 를 쓴다"""
    import asyncio
    from regime_exposure import SIGNAL_INDEX
    universe = asyncio.run(ps.load_universe())
    data = ps.tradable(universe)
    end = ps.PERIODS[period][1]
    closes = ps.closes_by_stock(data)
    for mk in ("KR", "US"):
        _DATA[mk], _CLOSES[mk] = {}, {}
        for (m, code), df in data.items():
            if ps.market_of(m) != mk or not ps.is_eligible(df, period):
                continue
            _DATA[mk][(m, code)] = build_arrays(df[df["STCK_BSOP_DATE"] <= end.replace("-", "")])
            _CLOSES[mk][(m, code)] = closes[(m, code)]
    return {mk: ps.closes_by_stock({k: universe[k]})[k] for mk, k in SIGNAL_INDEX.items()}


def run_one(mk: str, var: str, seed: Optional[int], win: str) -> Optional[Dict]:
    start, end = WINDOWS[win]
    ts: List[ps.UnitTrade] = []
    for (m, code), arr in _DATA[mk].items():
        ts.extend(extract_trades(arr, m, code, var, start, end, seed))
    if not ts:
        return None
    p = ps.SimParams(equity0=ps.EQUITY0[mk], **{**BASE_KW, "park_apy": ps.PARK_APY[mk]})

    def play(trades):
        keys = {(t.mrkt_code, t.code) for t in trades}
        return ps.simulate(trades, {k: v for k, v in _CLOSES[mk].items() if k in keys}, p, start, end)

    res = play(ts)
    m = ps.sim_metrics(res)
    if m.get("days") == 0:
        return None
    m["yearly"] = ip.yearly(res.curve["equity"], p.equity0)
    if seed is None:
        m["cycles"] = len(res.cycles)
        n_ex = TOP_EXCLUDE.get(win)
        if n_ex:
            drop = {(x["code"], x["entry_date"]) for x in sorted(res.cycles, key=lambda x: -x["pnl"])[:n_ex]}
            rest = [t for t in ts if (t.code, t.entry_date) not in drop]
            m["mar_ex_top"] = ps.sim_metrics(play(rest)).get("mar") if rest else None
    return m


def _job(args):
    mk, var, seed, win = args
    return mk, var, seed, win, run_one(mk, var, seed, win)


def run_jobs(jobs: List[tuple]) -> Dict[tuple, Optional[Dict]]:
    with mp.get_context("fork").Pool() as pool:
        return {(mk, v, seed, win): m for mk, v, seed, win, m in pool.map(_job, jobs, chunksize=2)}


fmt = ip.fmt


def judge(res: Dict[tuple, Optional[Dict]], idx_close: Dict[str, pd.Series], mk: str, var: str, win: str) -> Dict:
    """K1(BASE 대비 ×1.2)·K2(무작위 대조군 90분위)·K3(상위 사이클 제외)·표본 — 검증과 홀드아웃이 같은 함수"""
    m, base = res[(mk, var, None, win)], res[(mk, "BASE", None, win)]
    if m is None or base is None:
        return {"m": None, "ok": False}
    start, end = WINDOWS[win]
    base_mar = base["mar"] or 0.0
    k1_bar = base_mar * K1_RATIO if base_mar > 0 else base_mar + K1_ABS
    ref = index_deposit_cagr_at_mdd(idx_close[mk], ps.PARK_APY[mk], start, end, m["mdd"])
    thr = ps.control_threshold([(res[(mk, var, s, win)] or {}).get("mar") for s in range(C2_RUNS)])
    out = {"m": m, "base": base, "ref": ref, "thr": thr, "k1_bar": k1_bar,
           "k1": (m["mar"] or 0) >= k1_bar,
           "k2": thr is not None and (m["mar"] or 0) >= thr,
           "k3": m.get("mar_ex_top") is not None and m["mar_ex_top"] > 0,
           "sample": m["cycles"] >= MIN_CYC[win]}
    out["ok"] = all(out[k] for k in ("k1", "k2", "k3", "sample"))
    return out


def show(j: Dict, mk: str) -> None:
    if j["m"] is None:
        print(f"[{mk}] 거래 없음 → 불합격")
        return
    print(f"[{mk}] {fmt(j['m'])}\n      연도별 {j['m']['yearly']}"
          f"\n      BASE: {fmt(j['base'])}"
          f"\n      K1 기준 MAR {j['k1_bar']:.2f} · 대조군 90분위 MAR {None if j['thr'] is None else round(j['thr'], 2)}"
          f" · 상위 제외 MAR {j['m'].get('mar_ex_top')} · (보고용) 같은 MDD 지수+예금 CAGR "
          f"{'n/a' if j['ref'] is None else format(j['ref'], '+.1%')}"
          f"\n      K1 {'O' if j['k1'] else 'X'}  K2 {'O' if j['k2'] else 'X'}"
          f"  K3 {'O' if j['k3'] else 'X'}  표본 {'O' if j['sample'] else 'X'}")


# ==================== regress / train / validate / holdout ====================

def regress() -> None:
    """BASE 가 ichimoku_popular 훈련 결과(B0-X2)를 재현하는지 — 어긋나면 실험 전체를 신뢰할 수 없다"""
    anchor = json.loads((HERE / "ichimoku_popular_train.json").read_text())["all"]["B0-X2"]
    prepare("dev")
    res = run_jobs([(mk, "BASE", None, "train") for mk in ("KR", "US")])
    ok = True
    for mk in ("KR", "US"):
        got = res[(mk, "BASE", None, "train")]["mar"]
        match = abs(got - anchor[mk]) < 0.006
        ok = ok and match
        print(f"[{mk}] BASE MAR {got} · 기록 {anchor[mk]} → {'일치' if match else '불일치'}")
    print("회귀 " + ("통과" if ok else "실패 — 실험을 중단하고 원인을 고친다"))
    if not ok:
        raise SystemExit(1)


def train(force: bool) -> None:
    if SEL_JSON.exists() and not force:
        raise SystemExit(f"훈련 선택이 이미 동결됐다 ({SEL_JSON}). 결과를 보고 다시 고르지 않는다.")
    prepare("dev")
    start, end = WINDOWS["train"]
    res = run_jobs([(mk, v, None, "train") for mk in ("KR", "US") for v in VARIANTS])
    print(f"훈련 구간 {start} ~ {end}")
    base = {mk: res[(mk, "BASE", None, "train")] for mk in ("KR", "US")}
    print(f"\nBASE\n  [KR] {fmt(base['KR'])}\n  [US] {fmt(base['US'])}")
    rows = []
    for v in CANDS:
        kr, us = res[("KR", v, None, "train")], res[("US", v, None, "train")]
        if kr is None or us is None:
            print(f"\n{v}  거래 없음")
            continue
        d_kr, d_us = (kr["mar"] or 0) - (base["KR"]["mar"] or 0), (us["mar"] or 0) - (base["US"]["mar"] or 0)
        enough = kr["trades"] >= MIN_CYC["train"] and us["trades"] >= MIN_CYC["train"]
        adv = enough and d_kr > 0 and d_us > 0
        rows.append((v, min(d_kr, d_us), adv, kr, us))
        print(f"\n{v}  ΔMAR KR {d_kr:+.2f} · US {d_us:+.2f}  {'진출 가능' if adv else ('(표본 부족)' if not enough else '미진출')}"
              f"\n  [KR] {fmt(kr)}\n  [US] {fmt(us)}")
    chosen = sorted([r for r in rows if r[2]], key=lambda r: -r[1])[:N_ADVANCE]
    SEL_JSON.write_text(json.dumps({
        "at": datetime.now().isoformat(timespec="seconds"),
        "selected": [{"cand": v, "d_mar": d} for v, d, *_ in chosen],
        "all": {v: {"d_mar": d, "advance": a} for v, d, a, *_ in rows},
        "base_train_mar": {mk: base[mk]["mar"] for mk in ("KR", "US")}}, ensure_ascii=False, indent=1))
    print(f"\n동결된 진출 후보: {[v for v, *_ in chosen] or '없음'} → {SEL_JSON}")


def validate(force: bool) -> None:
    if not SEL_JSON.exists():
        raise SystemExit("먼저 train 을 실행해 선택을 동결해야 한다")
    if VALID_MARKER.exists() and not force:
        raise SystemExit(f"검증 구간은 이미 한 번 열었다 ({VALID_MARKER}).")
    sel = [s["cand"] for s in json.loads(SEL_JSON.read_text())["selected"]]
    if not sel:
        raise SystemExit("훈련에서 진출한 후보가 없어 검증하지 않는다 (사전 등록: 종결)")
    idx_close = prepare("dev")
    start, end = WINDOWS["valid"]
    jobs = [(mk, "BASE", None, "valid") for mk in ("KR", "US")]
    jobs += [(mk, v, seed, "valid") for v in sel for mk in ("KR", "US") for seed in [None, *range(C2_RUNS)]]
    print(f"검증 구간 {start} ~ {end} · 동결 후보 {sel} · 작업 {len(jobs)}개 (이 구간은 BASE 결과를 이미 본 약한 증거)")
    res = run_jobs(jobs)
    passed = []
    for v in sel:
        print(f"\n=== {v} ===")
        ok_all = True
        for mk in ("KR", "US"):
            j = judge(res, idx_close, mk, v, "valid")
            show(j, mk)
            ok_all = ok_all and j["ok"]
        if ok_all:
            passed.append(v)
    best = max(passed, key=lambda v: min(res[(mk, v, None, "valid")]["mar"] or -9 for mk in ("KR", "US"))) if passed else None
    VALID_MARKER.write_text(f"{datetime.now().isoformat()} passed={passed} best={best}\n")
    VALID_JSON.write_text(json.dumps({"passed": passed, "best": best}, ensure_ascii=False))
    print(f"\n검증 통과: {passed if passed else '없음'}" + (f" · 홀드아웃 후보 {best}" if best else ""))


def holdout_check() -> None:
    best = json.loads(VALID_JSON.read_text())["best"] if VALID_JSON.exists() else None
    if not best:
        raise SystemExit("검증 통과 후보가 없어 홀드아웃을 진행하지 않는다")
    prepare("holdout")
    start, end = WINDOWS["holdout"]
    print(f"홀드아웃 {start} ~ {end} 점검 (성과 계산 없음) · 후보 {best}")
    for mk in ("KR", "US"):
        n = sum(len(extract_trades(a, m, c, best, start, end)) for (m, c), a in _DATA[mk].items())
        print(f"[{mk}] 풀 {len(_DATA[mk])}종목 · 신호 기반 거래 기록 {n}건")


def holdout(cand: str, force: bool) -> None:
    best = json.loads(VALID_JSON.read_text())["best"] if VALID_JSON.exists() else None
    if cand != best:
        raise SystemExit(f"홀드아웃은 검증을 통과한 후보({best}) 하나만 평가한다 (받은 값: {cand})")
    if HOLDOUT_MARKER.exists() and not force:
        raise SystemExit(f"홀드아웃은 이미 한 번 실행했다 ({HOLDOUT_MARKER}).")
    idx_close = prepare("holdout")
    jobs = [(mk, "BASE", None, "holdout") for mk in ("KR", "US")]
    jobs += [(mk, cand, seed, "holdout") for mk in ("KR", "US") for seed in [None, *range(C2_RUNS)]]
    start, end = WINDOWS["holdout"]
    print(f"홀드아웃 {start} ~ {end} · 후보 {cand} · 작업 {len(jobs)}개")
    res = run_jobs(jobs)
    ok_all = True
    for mk in ("KR", "US"):
        j = judge(res, idx_close, mk, cand, "holdout")
        show(j, mk)
        ok_all = ok_all and j["ok"]
    label = "합격" if ok_all else "미합격"
    HOLDOUT_MARKER.write_text(f"{datetime.now().isoformat()} {cand} → {label}\n")
    print(f"\n홀드아웃 최종 판정: {label}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["regress", "train", "validate", "holdout-check", "holdout"])
    ap.add_argument("--cand")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    if a.command == "regress":
        return regress()
    if a.command == "train":
        return train(a.force)
    if a.command == "validate":
        return validate(a.force)
    if a.command == "holdout-check":
        return holdout_check()
    if not a.cand:
        raise SystemExit("--cand 가 필요하다")
    return holdout(a.cand, a.force)


if __name__ == "__main__":
    main()
