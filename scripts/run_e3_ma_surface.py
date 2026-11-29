"""E3: moving-average window surface for the V3 trend filter (research, separate from the pre-registered test).

Question (docs/phases/research_budget.md, section 3, E3): is V3's protection a plateau across neighbouring
MA windows or a spike at 200? Windows 150, 180, 200, 220, 250; exposure 1.0 when SPY close > SMA else 0.25;
checked at month-end closes. Nothing here changes the pre-registered 200-day rule.

Engine and metrics are the ones in src/eval/spycash.py (fill at close t+1, earns from t+2; delay0 earns from
t+1). Outputs go to runs_E3/ only. No data after CUTOFF enters any result (asserted).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.eval.spycash import (  # noqa: E402
    CUTOFF,
    TRADING_DAYS,
    assert_pre_cutoff,
    clean_price_frame,
    daily_cash_return,
    metrics,
    month_end_mask,
    run_candidate,
    trend_exposure,
)

OUT = ROOT / "runs_E3"
DATA = OUT / "data"
REF_CSV = Path("/Users/shivamgupta/github/us-rl-portfolio/.claude/worktrees/agent-a554d0a6b28e69cca/runs_spycash/primary_tables.csv")
MA_WINDOWS = [150, 180, 200, 220, 250]
REF_MA = 200
OFF = 0.25
N_BOOT = 5000
MEAN_BLOCK = 63.0
SEED = 0

SCEN = {
    "base": dict(cash="zero", cost_bps=10.0, delay=1),
    "tbill": dict(cash="tbill", cost_bps=10.0, delay=1),
    "cost25": dict(cash="zero", cost_bps=25.0, delay=1),
    "cost50": dict(cash="zero", cost_bps=50.0, delay=1),
    "delay0": dict(cash="zero", cost_bps=10.0, delay=0),
}
# (lower bound exclusive, upper bound inclusive); the full window uses the sample start instead
WB = {
    "holdout": (pd.Timestamp("2018-12-31"), CUTOFF),
    "2008-2018": (pd.Timestamp("2007-12-31"), pd.Timestamp("2018-12-31")),
    "2000-2002": (pd.Timestamp("1999-12-31"), pd.Timestamp("2002-12-31")),
    "2008-2009": (pd.Timestamp("2007-12-31"), pd.Timestamp("2009-12-31")),
}
WINDOW_ORDER = ["full", "holdout", "2008-2018", "2000-2002", "2008-2009"]
DD_SHALLOW = 0.20      # full-period MaxDD must be at least 20 points shallower than SPY
DD_SHALLOW_HOLD = 0.08  # holdout MaxDD at least 8 points shallower
PLATEAU_MIN = 4        # windows that must pass all three criteria


# ---------------------------------------------------------------- inputs and helpers

def load_inputs() -> tuple[pd.Series, pd.Series]:
    prices = clean_price_frame(pd.read_parquet(DATA / "spy_yf_full.parquet"), "adj_close")
    irx = clean_price_frame(pd.read_parquet(DATA / "irx_yf.parquet"), "close")
    assert_pre_cutoff(prices.index)
    assert_pre_cutoff(irx.index)
    return prices, irx


def sma_start(index: pd.DatetimeIndex, ma: int) -> pd.Timestamp:
    """First month-end close at which the SMA(ma) exists; returns are sampled after this date."""
    me = month_end_mask(index)
    pos = np.arange(len(index))
    ok = np.where(me & (pos >= ma - 1))[0]
    return pd.Timestamp(index[ok[0]])


def cut(s: pd.Series, lo: pd.Timestamp, hi: pd.Timestamp) -> pd.Series:
    return s[(s.index > lo) & (s.index <= hi)]


def run(prices: pd.Series, irx: pd.Series, sc: dict, kind: str, **params):
    cy = irx if sc["cash"] == "tbill" else None
    out = run_candidate(prices, kind, cash_yield=cy, cost_bps=sc["cost_bps"], delay=sc["delay"], **params)
    cash = pd.Series(daily_cash_return(cy, prices.index)[1:], index=prices.index[1:])
    assert_pre_cutoff(out["net"].index)
    assert out["expo"].between(-1e-12, 1 + 1e-12).all(), "exposure left [0,1]"
    return out, cash


def switches(prices: pd.Series, ma: int, lo: pd.Timestamp, hi: pd.Timestamp) -> int:
    """Number of month-end signal changes (1.0 <-> off) dated in (lo, hi]."""
    sig = pd.Series(trend_exposure(prices, ma, OFF), index=prices.index).dropna()
    s = sig[(sig.index > lo) & (sig.index <= hi)]
    return int((s.diff().abs() > 1e-12).sum())


def mrow(out: dict, cash: pd.Series, lo: pd.Timestamp, hi: pd.Timestamp) -> dict:
    net = cut(out["net"], lo, hi)
    m = metrics(net, cut(cash, lo, hi), cut(out["expo"], lo, hi), cut(out["turn"], lo, hi))
    m["n_days"] = int(len(net))
    m["first_return"] = str(net.index[0].date())
    m["last_day"] = str(net.index[-1].date())
    assert net.index.max() <= CUTOFF
    return m


def stationary_index_matrix(n: int, k: int, block: float, rng: np.random.Generator) -> np.ndarray:
    """k stationary-bootstrap resamples of length n (Politis-Romano, circular), vectorised.

    Same rule as src/eval/bootstrap.stationary_indices: restart with prob 1/block at each step, else step
    forward one day modulo n. Row 0 always starts a block.
    """
    p = 1.0 / block
    first = rng.integers(n, size=k)
    restart = rng.random((k, n)) < p
    restart[:, 0] = True
    starts = rng.integers(n, size=(k, n))
    starts[:, 0] = first
    pos = np.arange(n)
    last = np.maximum.accumulate(np.where(restart, pos, 0), axis=1)
    start_at = np.take_along_axis(starts, last, axis=1)
    return (start_at + (pos - last)) % n


def metric_matrix(R: np.ndarray) -> dict:
    """CAGR, Sharpe (CAGR/vol) and MaxDD per row of a (k, n) daily return matrix (252 periods)."""
    k, n = R.shape
    cagr = np.exp(np.log1p(R).sum(axis=1) * TRADING_DAYS / n) - 1.0
    vol = R.std(axis=1, ddof=1) * np.sqrt(TRADING_DAYS)
    nav = np.concatenate([np.ones((k, 1)), np.cumprod(1.0 + R, axis=1)], axis=1)
    maxdd = (nav / np.maximum.accumulate(nav, axis=1) - 1.0).min(axis=1)
    return {"cagr": cagr, "sharpe": cagr / vol, "maxdd": maxdd}


def paired_bootstrap(series: dict[str, np.ndarray], n_boot: int, block: float, seed: int, chunk: int = 250) -> dict:
    """Same resample indices for every series; returns per-draw metric arrays keyed by series name."""
    names = list(series)
    n = len(series[names[0]])
    rng = np.random.default_rng(seed)
    acc = {nm: {"cagr": [], "sharpe": [], "maxdd": []} for nm in names}
    done = 0
    while done < n_boot:
        k = min(chunk, n_boot - done)
        idx = stationary_index_matrix(n, k, block, rng)
        for nm in names:
            m = metric_matrix(series[nm][idx])
            for key in m:
                acc[nm][key].append(m[key])
        done += k
    return {nm: {key: np.concatenate(v) for key, v in d.items()} for nm, d in acc.items()}


# ---------------------------------------------------------------- lookahead tests (real data)

def lookahead_checks(prices: pd.Series) -> dict:
    rng = np.random.default_rng(1)
    me = np.where(month_end_mask(prices.index))[0]
    me = me[me >= 260]
    picks = rng.choice(me, size=8, replace=False)
    sig_ok = True
    for ma in MA_WINDOWS:
        full_sig = trend_exposure(prices, ma, OFF)
        for t in picks:
            trunc = trend_exposure(prices.iloc[: t + 1], ma, OFF)[t]
            if not (np.isclose(full_sig[t], trunc, rtol=0, atol=1e-12)):
                sig_ok = False
    eng_ok = True
    for T in picks[:4]:
        pert = prices.copy()
        pert.iloc[T + 1:] = prices.iloc[T + 1:].to_numpy() * np.exp(rng.normal(0.0, 0.05, len(prices) - T - 1))
        for ma in MA_WINDOWS:
            a = run_candidate(prices, "V3", cost_bps=10.0, delay=1, ma_window=ma, off=OFF)
            b = run_candidate(pert, "V3", cost_bps=10.0, delay=1, ma_window=ma, off=OFF)
            ex_a = a["expo"][a["expo"].index <= prices.index[T + 1]]
            ex_b = b["expo"][b["expo"].index <= prices.index[T + 1]]
            nt_a = a["net"][a["net"].index <= prices.index[T]]
            nt_b = b["net"][b["net"].index <= prices.index[T]]
            if not (np.allclose(ex_a, ex_b, rtol=0, atol=1e-12) and np.allclose(nt_a, nt_b, rtol=0, atol=1e-12)):
                eng_ok = False
    return {"signal_uses_only_past_closes": bool(sig_ok), "engine_no_future_leak": bool(eng_ok),
            "signal_test_dates": int(len(picks)), "engine_perturbation_dates": 4}


# ---------------------------------------------------------------- main

def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    prices, irx = load_inputs()
    checks: dict = {"cutoff": str(CUTOFF.date()), "prices_first": str(prices.index.min().date()),
                    "prices_last": str(prices.index.max().date()), "irx_last": str(irx.index.max().date())}
    log: list[str] = []

    def say(s: str = "") -> None:
        print(s)
        log.append(s)

    S_common = sma_start(prices.index, 250)
    S_own = {ma: sma_start(prices.index, ma) for ma in MA_WINDOWS}
    checks["common_sample_start_month_end"] = str(S_common.date())
    checks["own_start_month_end"] = {str(ma): str(S_own[ma].date()) for ma in MA_WINDOWS}

    runs: dict = {}
    for sname, sc in SCEN.items():
        runs[(sname, "SPY")] = run(prices, irx, sc, "V0")
        for ma in MA_WINDOWS:
            runs[(sname, ma)] = run(prices, irx, sc, "V3", ma_window=ma, off=OFF)

    # ------------------------------------------------------------ metric rows
    rows = []
    for sname in SCEN:
        for ma in MA_WINDOWS:
            for view in ["common", "own"]:
                start = S_common if view == "common" else S_own[ma]
                for w in WINDOW_ORDER:
                    lo, hi = (start, CUTOFF) if w == "full" else WB[w]
                    for cand, key in [("SPY", "SPY"), (f"V3 MA{ma}", ma)]:
                        out, cash = runs[(sname, key)]
                        m = mrow(out, cash, lo, hi)
                        sw = switches(prices, ma, lo, hi) if key != "SPY" else np.nan
                        rows.append({"scenario": sname, "view": view, "ref_ma": ma, "candidate": cand,
                                     "window": w, "anchor_excl": str(lo.date()), "switches": sw, **m})
    df = pd.DataFrame(rows)
    assert df["last_day"].max() <= str(CUTOFF.date())
    df.to_csv(OUT / "e3_metrics_all.csv", index=False, float_format="%.6f")

    def get(scen, view, cand, ma, w) -> pd.Series:
        s = df[(df.scenario == scen) & (df.view == view) & (df.ref_ma == ma) & (df.candidate == cand) &
               (df.window == w)]
        assert len(s) == 1
        return s.iloc[0]

    # ------------------------------------------------------------ answer rule
    def criteria(scen: str, view: str) -> pd.DataFrame:
        out = []
        for ma in MA_WINDOWS:
            sf = get(scen, view, "SPY", ma, "full")
            cf = get(scen, view, f"V3 MA{ma}", ma, "full")
            sh = get(scen, view, "SPY", ma, "holdout")
            ch = get(scen, view, f"V3 MA{ma}", ma, "holdout")
            d_full = cf.maxdd - sf.maxdd
            d_hold = ch.maxdd - sh.maxdd
            c1 = bool(d_full >= DD_SHALLOW - 1e-12)
            c2 = bool(d_hold >= DD_SHALLOW_HOLD - 1e-12)
            c3 = bool(cf.sharpe >= sf.sharpe - 1e-12)
            out.append({"ma": ma, "full_start": str(sf.first_return),
                        "maxdd_full_v3": cf.maxdd, "maxdd_full_spy": sf.maxdd, "d_full_pts": 100 * d_full, "c1": c1,
                        "maxdd_hold_v3": ch.maxdd, "maxdd_hold_spy": sh.maxdd, "d_hold_pts": 100 * d_hold, "c2": c2,
                        "sharpe_full_v3": cf.sharpe, "sharpe_full_spy": sf.sharpe, "c3": c3,
                        "all3": bool(c1 and c2 and c3)})
        t = pd.DataFrame(out)
        n = int(t.all3.sum())
        t.attrs["count"] = n
        t.attrs["verdict"] = "plateau supported" if n >= PLATEAU_MIN else "plateau not supported"
        return t

    crit_common = criteria("base", "common")
    crit_own = criteria("base", "own")
    crit_common.to_csv(OUT / "e3_criteria_common.csv", index=False, float_format="%.6f")
    crit_own.to_csv(OUT / "e3_criteria_own_start.csv", index=False, float_format="%.6f")

    # ------------------------------------------------------------ primary table (common sample, base)
    prim = df[(df.scenario == "base") & (df.view == "common") & (df.ref_ma.isin(MA_WINDOWS))]
    prim = prim[(prim.candidate != "SPY") | (prim.ref_ma == MA_WINDOWS[0])]
    cols = ["candidate", "window", "anchor_excl", "first_return", "n_days", "cagr", "vol", "sharpe", "sortino",
            "calmar", "maxdd", "maxdd_days", "turnover", "avg_exposure", "switches"]
    prim_out = prim[cols].copy()
    prim_out.to_csv(OUT / "e3_primary_common.csv", index=False, float_format="%.6f")
    own = df[(df.scenario == "base") & (df.view == "own") & (df.window == "full")]
    own[cols + ["ref_ma"]].to_csv(OUT / "e3_full_own_start.csv", index=False, float_format="%.6f")

    say(f"COMMON SAMPLE: first return after month-end {S_common.date()} (250-day SMA first exists); "
        f"full = {prim[prim.window=='full'].first_return.iloc[0]}..{CUTOFF.date()}")
    say("\nPRIMARY (common sample, base: cash 0%, 10 bps, fill t+1)")
    say(prim_out.to_string(index=False, float_format=lambda v: f"{v:.4f}"))

    say("\nANSWER RULE, common sample (base). Criteria per window:")
    say(crit_common.to_string(index=False, float_format=lambda v: f"{v:.4f}"))
    say(f"windows passing all 3: {crit_common.attrs['count']} of 5 -> {crit_common.attrs['verdict']}")
    say("\nANSWER RULE, second view (each window's own full-sample start; SPY on the same start):")
    say(crit_own.to_string(index=False, float_format=lambda v: f"{v:.4f}"))
    say(f"windows passing all 3: {crit_own.attrs['count']} of 5 -> {crit_own.attrs['verdict']}")

    # ------------------------------------------------------------ spread statistics (common, base)
    v3 = df[(df.scenario == "base") & (df.view == "common") & (df.candidate.str.startswith("V3"))]
    spread_rows = []
    for w in ["full", "holdout"]:
        s = v3[v3.window == w].drop_duplicates("ref_ma").sort_values("ref_ma")
        spread_rows.append({
            "window": w,
            "cagr_max_minus_min": float(s.cagr.max() - s.cagr.min()),
            "maxdd_max_minus_min": float(s.maxdd.max() - s.maxdd.min()),
            "sharpe_max_minus_min": float(s.sharpe.max() - s.sharpe.min()),
            "turnover_max_minus_min": float(s.turnover.max() - s.turnover.min()),
            "spearman_maxdd_vs_length": float(s.maxdd.corr(s.ref_ma.astype(float), method="spearman")),
            "spearman_absmaxdd_vs_length": float(s.maxdd.abs().corr(s.ref_ma.astype(float), method="spearman")),
        })
    spread = pd.DataFrame(spread_rows)
    spread.to_csv(OUT / "e3_spread.csv", index=False, float_format="%.6f")
    say("\nSPREAD across the five windows (common sample, base)")
    say(spread.to_string(index=False, float_format=lambda v: f"{v:.4f}"))
    say("(Spearman of MaxDD, a negative number, against window length; positive = longer window has shallower MaxDD)")

    # ------------------------------------------------------------ sensitivity
    sens_rows = []
    for sname in SCEN:
        verdict_c = criteria(sname, "common")
        for ma in MA_WINDOWS:
            r_f = get(sname, "common", f"V3 MA{ma}", ma, "full")
            r_h = get(sname, "common", f"V3 MA{ma}", ma, "holdout")
            s_f = get(sname, "common", "SPY", ma, "full")
            s_h = get(sname, "common", "SPY", ma, "holdout")
            sens_rows.append({"scenario": sname, "ma": ma,
                              "cagr_full": r_f.cagr, "maxdd_full": r_f.maxdd, "sharpe_full": r_f.sharpe,
                              "cagr_hold": r_h.cagr, "maxdd_hold": r_h.maxdd, "sharpe_hold": r_h.sharpe,
                              "spy_maxdd_full": s_f.maxdd, "spy_maxdd_hold": s_h.maxdd,
                              "spy_sharpe_full": s_f.sharpe, "spy_sharpe_hold": s_h.sharpe,
                              "rule_windows_passing": verdict_c.attrs["count"]})
    sens = pd.DataFrame(sens_rows)
    sens.to_csv(OUT / "e3_sensitivity.csv", index=False, float_format="%.6f")
    say("\nSENSITIVITY (common sample): tbill = secondary cash column; cost25/cost50 bps; delay0 = earns from t+1")
    say(sens.to_string(index=False, float_format=lambda v: f"{v:.4f}"))
    say("rule windows passing, per scenario: " + ", ".join(
        f"{sname}={criteria(sname, 'common').attrs['count']}" for sname in SCEN))

    # ------------------------------------------------------------ calendar years (common, base)
    cal = []
    for ma in ["SPY"] + MA_WINDOWS:
        key = ("base", "SPY") if ma == "SPY" else ("base", ma)
        net = cut(runs[key][0]["net"], S_common, CUTOFF)
        yr = (1.0 + net).groupby(net.index.year).prod() - 1.0
        for y, v in yr.items():
            cal.append({"candidate": "SPY" if ma == "SPY" else f"V3 MA{ma}", "year": int(y), "return": float(v),
                        "partial_year": bool(y in (int(S_common.year), 2026))})
    cal_df = pd.DataFrame(cal)
    cal_df.to_csv(OUT / "e3_calendar_years.csv", index=False, float_format="%.6f")
    say("\nCALENDAR-YEAR returns (common sample, base) written to e3_calendar_years.csv")

    # ------------------------------------------------------------ paired stationary bootstrap (daily)
    boot_rows = []
    for sample, lo, hi in [("full_common", S_common, CUTOFF), ("holdout", WB["holdout"][0], CUTOFF)]:
        series = {"SPY": cut(runs[("base", "SPY")][0]["net"], lo, hi).to_numpy()}
        point = {"SPY": metric_matrix(series["SPY"][None, :])}
        for ma in MA_WINDOWS:
            arr = cut(runs[("base", ma)][0]["net"], lo, hi).to_numpy()
            series[f"V3 MA{ma}"] = arr
            point[f"V3 MA{ma}"] = metric_matrix(arr[None, :])
        assert all(len(v) == len(series["SPY"]) for v in series.values())
        draws = paired_bootstrap(series, N_BOOT, MEAN_BLOCK, SEED)
        for ma in MA_WINDOWS:
            for comp in ["SPY", f"V3 MA{REF_MA}"]:
                if comp == f"V3 MA{ma}":
                    continue
                for metric in ["maxdd", "sharpe"]:
                    a = f"V3 MA{ma}"
                    diff_draws = draws[a][metric] - draws[comp][metric]
                    point_diff = float(point[a][metric][0] - point[comp][metric][0])
                    lo_q, hi_q = np.percentile(diff_draws, [2.5, 97.5])
                    boot_rows.append({"sample": sample, "window": a, "vs": comp, "metric": metric,
                                      "point_diff": point_diff, "ci95_low": float(lo_q), "ci95_high": float(hi_q),
                                      "p_positive": float((diff_draws > 0).mean()),
                                      "n_days": int(len(series["SPY"])), "mean_block_days": MEAN_BLOCK,
                                      "n_boot": N_BOOT, "seed": SEED})
    boot = pd.DataFrame(boot_rows)
    boot.to_csv(OUT / "e3_bootstrap.csv", index=False, float_format="%.6f")
    say("\nPAIRED STATIONARY BOOTSTRAP (daily, block 63, 5000 draws, seed 0). diff = window minus comparator;"
        " MaxDD diff > 0 means window is shallower")
    say(boot.to_string(index=False, float_format=lambda v: f"{v:.4f}"))

    # ------------------------------------------------------------ checks
    ref = pd.read_csv(REF_CSV) if REF_CSV.exists() else None
    v3_ref_hold = None
    if ref is not None:
        r = ref[(ref.candidate == "V3 MA200 off0.25") & (ref.window == "holdout")].iloc[0]
        v3_ref_hold = float(r.cagr)
    mine_hold = get("base", "common", f"V3 MA{REF_MA}", REF_MA, "holdout").cagr
    # primary-run V3 on its own full start, then sliced to the common dates (identical dates)
    pr_out, pr_cash = run(prices, irx, SCEN["base"], "V3", ma_window=REF_MA, off=OFF)
    pr_common = mrow(pr_out, pr_cash, S_common, CUTOFF)
    mine_full = get("base", "common", f"V3 MA{REF_MA}", REF_MA, "full").cagr
    checks["v3_200_common_vs_primary_same_dates"] = {
        "common_full_cagr_window200": mine_full, "primary_run_sliced_same_dates_cagr": pr_common["cagr"],
        "diff_pts": 100 * (mine_full - pr_common["cagr"]),
    }
    checks["v3_200_holdout_vs_reference_csv"] = {
        "common_holdout_cagr": mine_hold, "reference_primary_holdout_cagr": v3_ref_hold,
        "diff_pts": None if v3_ref_hold is None else 100 * (mine_hold - v3_ref_hold),
        "reference_path": str(REF_CSV),
    }
    checks["expo_range_all_runs"] = {
        "min": float(min(cut(o["expo"], S_common, CUTOFF).min() for (_, _k), (o, _c) in runs.items())),
        "max": float(max(cut(o["expo"], S_common, CUTOFF).max() for (_, _k), (o, _c) in runs.items())),
    }
    checks["v3_expo_on_off_levels_common"] = {
        "share_of_days_expo_exactly_1": float((cut(runs[("base", REF_MA)][0]["expo"], S_common, CUTOFF) == 1.0).mean()),
        "note": "exposure drifts between month-end rebalances (no drift band in V3)"}
    checks["lookahead"] = lookahead_checks(prices)
    checks["max_date_in_any_output"] = str(df["last_day"].max())
    (OUT / "e3_checks.json").write_text(json.dumps(checks, indent=2, default=str))
    say("\nCHECKS\n" + json.dumps(checks, indent=2, default=str))
    (OUT / "e3_run_log.txt").write_text("\n".join(log) + "\n")
    say(f"\nwrote {OUT}")


if __name__ == "__main__":
    main()
