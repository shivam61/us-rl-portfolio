"""Phase 1 controls for the stock-selection experiment (docs/phases/selection_improvement_plan.md, section 3).

Runs on the Track A experiment universe (config/universes/sp500_pit_experiment.yaml, corrected mask),
10 bps costs, evaluation ending 2026-04-24. Prices and volatility scores are truncated at 2026-04-24
immediately after loading, so no sealed-window rows reach any computation.

Steps: P1a sleeve split; P1b idle-cash tests; P1c random-pick null (A: fully invested drift; B: full book
machinery); P1d scaled SPY and basket controls; P1e bootstrap power. Outputs go to runs_phase1/out/.

Usage (worktree root):
    .venv/bin/python -I scripts/run_phase1_controls.py --n-random-a 500 --n-random-b 200
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import run_trackA_book as T  # noqa: E402
import run_phase_b5_final_gate as g  # noqa: E402
from run_phase_a7_trend_overlay import (  # noqa: E402
    NON_TRADABLE_ASSETS,
    TREND_ASSETS,
    build_trend_weight_paths,
    load_inputs,
    rebalance_dates,
)
from run_phase_a7_1_drawdown_control import TREND_NAME  # noqa: E402
from run_phase_a7_2_robustness import weight_frame  # noqa: E402
from run_phase_b1_simulator_reproduction import (  # noqa: E402
    CANDIDATE_BASE_TREND_WEIGHT,
    CANDIDATE_STRESS_K,
    CANDIDATE_TREND_CAP,
    clipped_evaluation_dates,
)
from run_phase_b2_turnover_control import (  # noqa: E402
    active_mask_frame,
    apply_execution_controls,
    build_vol_path_fast,
    combine_candidate_weights,
    signal_dates_for_frequency,
    volatility_score_matrix,
)
from run_phase_b3_exposure_control import rolling_beta_matrix  # noqa: E402
from run_phase_b4_risk_engine import (  # noqa: E402
    _NON_BENCHMARK_TREND,
    apply_b4_constraints,
    apply_trend_scaling,
    build_stress_series,
)
from src.eval.bootstrap import (  # noqa: E402
    align_monthly,
    minimum_detectable_effect,
    monthly_returns,
    paired_difference_bootstrap,
)

END = T.END
BASE = str(ROOT / "runs_phase1" / "base_experiment.yaml")
UNIVERSE = str(ROOT / "config" / "universes" / "sp500_pit_experiment.yaml")
OUT = ROOT / "runs_phase1" / "out"
BENCH = "SPY"
COST = 10.0
N_PICKS = 20
W = {k: T.WINDOWS[k] for k in ["holdout", "3y", "2008-2018"]}
METRIC_KEYS = ["cagr", "vol", "sharpe", "sortino", "calmar", "maxdd", "turnover_per_year", "avg_gross", "avg_beta", "mean_names"]
RANDOM_A_SEED0 = 10000
RANDOM_B_SEED0 = 20000
BOOT_SEED = 0
BOOT_N = 5000
BOOT_BLOCK = 6.0


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def assert_no_sealed(obj_index: pd.Index, label: str) -> None:
    mx = pd.Timestamp(obj_index.max())
    assert mx <= END, f"{label}: index extends past {END.date()} (max {mx.date()})"


def frame_from_dict(rows: dict, columns: pd.Index) -> pd.DataFrame:
    df = pd.DataFrame.from_dict(rows, orient="index").reindex(columns=columns).fillna(0.0)
    return df.sort_index()


def load_truncated() -> dict:
    inputs = load_inputs(BASE, UNIVERSE, TREND_ASSETS)
    n_before = len(inputs["prices"])
    prices = inputs["prices"]
    inputs["prices"] = prices[prices.index <= END]
    vs = inputs["vol_scores"]
    inputs["vol_scores"] = vs[vs.index.get_level_values(0) <= END]
    inputs["sealed_rows_dropped_prices"] = int(n_before - len(inputs["prices"]))
    assert_no_sealed(inputs["prices"].index, "prices")
    assert_no_sealed(inputs["vol_scores"].index.get_level_values(0), "vol_scores")
    return inputs


def stats_all(net: pd.Series, turnover=None, gross=None, beta=None, names=None) -> dict:
    return {w: T.window_stats(net, s, e, turnover, gross, beta, names) for w, (s, e) in W.items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n-random-a", type=int, default=500)
    ap.add_argument("--n-random-b", type=int, default=200)
    ap.add_argument("--skip-b", action="store_true")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    # ------------------------------------------------------------------ load and setup
    inputs = load_truncated()
    prices = inputs["prices"]
    dates = prices.index
    assert_no_sealed(dates, "dates")
    beta_frame = rolling_beta_matrix(prices, BENCH)
    stress = build_stress_series(inputs).reindex(dates).fillna(0.0)
    stress_df = pd.DataFrame({"stress_score": stress})
    trend_path = build_trend_weight_paths(inputs, target_vol=0.10, gross_cap=1.5, vol_window=63)[TREND_NAME]
    trend_w = weight_frame(trend_path, list(dates))
    eval_dates = clipped_evaluation_dates(inputs, END)
    rebal = [d for d in rebalance_dates(inputs["base_config"], prices) if d <= END]
    vol_real = build_vol_path_fast(inputs, None)
    sel_real = vol_real["selected"]
    P = g.B5_PROMOTED

    # pools: point-in-time active members with a valid score AND a price on that date (same gating as picks)
    score_mat = volatility_score_matrix(inputs).reindex(rebal, method="ffill")
    active = active_mask_frame(inputs, rebal, score_mat.columns)
    pools: dict = {}
    for d in rebal:
        s = score_mat.loc[d].where(active.loc[d]).dropna()
        names = s.index[prices.loc[d, s.index].notna()]
        pools[d] = np.array(names)
        assert len(names) >= N_PICKS, f"pool too small on {d.date()}"
        assert bool(active.loc[d, pools[d]].all()), f"inactive name in pool on {d.date()}"
        assert bool(prices.loc[d, pools[d]].notna().all()), f"unpriced name in pool on {d.date()}"
        assert not any(c in pools[d] for c in [BENCH]), "benchmark in stock pool"
    for d in rebal:
        assert set(sel_real[d]) <= set(pools[d]), f"real picks outside pool on {d.date()}"
    log(f"setup done in {time.time() - t0:.0f}s; rebal={len(rebal)} eval_dates={len(eval_dates)} "
        f"pool median={int(np.median([len(v) for v in pools.values()]))}")

    def base_from_vol(vol_path: dict) -> pd.DataFrame:
        raw = combine_candidate_weights(eval_dates, vol_path, trend_path, stress_df)
        sig = signal_dates_for_frequency(inputs, raw, END, "every_2_rebalances")
        return apply_execution_controls(raw, sig, trade_threshold=0.0, partial_rebalance=1.0)

    def promoted_from_base(base: pd.DataFrame):
        tt = base.diff().abs().sum(axis=1)
        tt.iloc[0] = base.iloc[0].abs().sum()
        cds = list(tt[tt > 1e-12].index)
        trend_tickers = [t for t in _NON_BENCHMARK_TREND if t in base.columns]
        scaled = apply_trend_scaling(base, stress, cds, trend_tickers, P.trend_stress_threshold, P.trend_stress_scale_max)
        cons, diag = apply_b4_constraints(scaled, beta_frame, stress, P, cds, BENCH)
        post = cons.drop(columns=[c for c in NON_TRADABLE_ASSETS if c in cons.columns])
        return cons, post, diag, cds

    def book_eval(post: pd.DataFrame, cost: float = COST):
        net, to, gross, exe = T.book_series(post, inputs, dates, cost)
        beta_s, _, _ = T.beta_book(exe, beta_frame)
        names = pd.Series((exe.abs() > 1e-12).sum(axis=1), index=dates)
        return net, stats_all(net, to, gross, beta_s, names), {"gross": gross, "beta": beta_s}

    def drift_eval(targets: pd.DataFrame, cost: float = COST):
        net, to, gross = T.drift_book(targets, inputs, dates, cost)
        return net, stats_all(net, to, gross), {"gross": gross}

    # ------------------------------------------------------------------ real book and reproduction
    base_real = base_from_vol(vol_real)
    cons_real, post_real, diag_real, cds = promoted_from_base(base_real)
    ref_cons, ref_diag, ref_cds = g.build_promoted_weights(inputs, END, beta_frame, stress)
    assert list(ref_cds) == list(cds), "control dates differ from the gate code"
    assert list(ref_cons.columns) == list(post_real.columns), "post-strip columns differ from gate code"
    assert np.allclose(ref_cons.values, post_real.values, atol=1e-12), "promoted weights differ from gate code"
    log(f"real book rebuilt; control dates={len(cds)}; matches gate code")
    cds = [d for d in cds if d <= END]
    assert_no_sealed(pd.DatetimeIndex(cds), "control dates")

    book_net, book_st, book_aux = book_eval(post_real)
    nostrip_net, nostrip_st, _ = book_eval(cons_real)
    picks_w4 = frame_from_dict({d: pd.Series(1.0 / len(h), index=h) for d, h in sel_real.items() if h}, prices.columns)
    picks_net, picks_st, picks_aux = drift_eval(picks_w4)
    log(f"holdout book {book_st['holdout']['cagr']:.4f} picks(drift) {picks_st['holdout']['cagr']:.4f}")

    # ------------------------------------------------------------------ P1a sleeve split
    rows = []
    for d in cds:
        s_val = float(stress.get(d, 0.0))
        t_alloc = min(CANDIDATE_BASE_TREND_WEIGHT + CANDIDATE_STRESS_K * s_val, CANDIDATE_TREND_CAP)
        v_alloc = 1.0 - t_alloc
        t_row = trend_w.loc[d]
        t_gross = float(t_row.abs().sum())
        base_gross = float(base_real.loc[d].abs().sum())
        assert abs(base_gross - (v_alloc + t_alloc * t_gross)) < 1e-6, f"sleeve identity broke on {d.date()}"
        assert abs(v_alloc + t_alloc - 1.0) < 1e-12
        cash_pre = 1.0 - v_alloc - t_alloc * t_gross
        post_stock = float(post_real.loc[d].abs().sum())
        rows.append({
            "date": d, "year": d.year, "stress_score": s_val,
            "vol_sleeve_alloc": v_alloc, "trend_sleeve_alloc": t_alloc,
            "trend_gross_row": t_gross, "trend_spy_exposure_pre_b4": t_alloc * float(t_row.get(BENCH, 0.0)),
            "cash_pre_b4": cash_pre,
            "stock_gross_post_b4_strip": post_stock, "cash_post_b4_strip": 1.0 - post_stock,
            "b4_spy_overlay_dropped": float(cons_real.loc[d].get(BENCH, 0.0)),
            "n_names_post": int((post_real.loc[d].abs() > 1e-12).sum()),
        })
    p1a = pd.DataFrame(rows).set_index("date")
    n_pre_lev = int((p1a["cash_pre_b4"] < -1e-9).sum())
    log(f"P1a: control dates with negative pre-B.4 cash (trend-path gross > 1): {n_pre_lev} of {len(p1a)}; min cash_pre {p1a['cash_pre_b4'].min():.3f}")
    p1a.to_csv(OUT / "p1a_control_dates.csv")
    cols_mean = ["vol_sleeve_alloc", "trend_sleeve_alloc", "trend_gross_row", "stock_gross_post_b4_strip",
                 "cash_post_b4_strip", "cash_pre_b4", "stress_score", "n_names_post"]
    by_year = p1a.groupby("year")[cols_mean].mean()
    by_year.loc["all"] = p1a[cols_mean].mean()
    hold = p1a[(p1a.index >= W["holdout"][0]) & (p1a.index <= END)][cols_mean].mean()
    by_year.loc["holdout"] = hold
    by_year.to_csv(OUT / "p1a_by_year.csv")
    overall = p1a[cols_mean].mean()
    p1a_text = [
        f"P1a control dates {len(p1a)} (2008-2026-04-24, every 2nd rebalance).",
        f"Pre-B.4 allocation: vol sleeve {overall['vol_sleeve_alloc']:.3f}, trend sleeve {overall['trend_sleeve_alloc']:.3f} (notional), "
        f"trend-path gross {overall['trend_gross_row']:.3f}, idle cash pre-B.4 {overall['cash_pre_b4']:.3f}.",
        f"After B.4 and equity-only strip: stock gross {overall['stock_gross_post_b4_strip']:.3f}, cash {overall['cash_post_b4_strip']:.3f}.",
        f"Holdout means: stock gross {hold['stock_gross_post_b4_strip']:.3f}, cash {hold['cash_post_b4_strip']:.3f}, "
        f"vol sleeve {hold['vol_sleeve_alloc']:.3f}, trend {hold['trend_sleeve_alloc']:.3f}.",
        f"Mean stress score {overall['stress_score']:.3f}; mean names held after strip {overall['n_names_post']:.1f}.",
    ]
    (OUT / "p1a_summary.txt").write_text("\n".join(p1a_text) + "\n")

    # ------------------------------------------------------------------ P1b idle-cash tests
    def fixed_targets(share: float, with_spy: bool) -> pd.DataFrame:
        rows_ = {}
        for d in cds:
            h = sel_real[d]
            w = pd.Series(share / len(h), index=h)
            if with_spy and share < 1.0:
                w = pd.concat([w, pd.Series([1.0 - share], index=[BENCH])])
            rows_[d] = w
        return frame_from_dict(rows_, prices.columns)

    p1b = {}
    p1b["book_control_strip"] = book_st
    p1b["book_no_equity_only_strip"] = nostrip_st
    p1b["picks_FI_4w_drift"] = picks_st
    fixed = {}
    for share in (1.0, 0.75, 0.5, 0.3):
        tag = int(share * 100)
        _, st_c, _ = drift_eval(fixed_targets(share, with_spy=False))
        _, st_s, _ = drift_eval(fixed_targets(share, with_spy=True))
        p1b[f"fixed_s{tag}_cash_cd"] = st_c
        p1b[f"fixed_s{tag}_spy_cd"] = st_s
        fixed[tag] = (st_c, st_s)
    rows_b = []
    for name, st in p1b.items():
        for w in W:
            r = {"variant": name, "window": w}
            r.update({k: st[w].get(k, np.nan) for k in METRIC_KEYS})
            rows_b.append(r)
    p1b_df = pd.DataFrame(rows_b)
    p1b_df.to_csv(OUT / "p1b_metrics.csv", index=False)

    # validation 1: fixed share 100% on the 4-week schedule must reproduce the picks result
    picks_repro_gap = abs(picks_st["holdout"]["cagr"] - 0.2178)
    fixed100_cd_gap = abs(fixed[100][0]["holdout"]["cagr"] - picks_st["holdout"]["cagr"])
    log(f"P1b done; s100 cd vs 4w picks holdout CAGR gap {fixed100_cd_gap:.4f}")

    # ------------------------------------------------------------------ P1c random null
    def draw_random_path(rng: np.random.Generator) -> dict:
        wts, selected = {}, {}
        for d in rebal:
            pick = rng.choice(pools[d], size=N_PICKS, replace=False)
            assert np.isin(pick, pools[d]).all(), f"draw outside pool on {d.date()}"
            wts[d] = pd.Series(1.0 / N_PICKS, index=list(pick))
            selected[d] = list(pick)
        return {"weights": wts, "selected": selected, "sleeve_type": "random"}

    def random_metric_rows(seed: int, st: dict, label: str) -> dict:
        out = {"draw": label, "seed": seed}
        for w in W:
            for k in ("cagr", "sharpe", "calmar", "maxdd"):
                out[f"{w}_{k}"] = st[w][k]
        return out

    # validation 3 inputs: each drawn name must be active and priced; tested inside draw_random_path
    rng_rows_a = []
    t_a = time.time()
    n_checked = 0
    for r in range(args.n_random_a):
        seed = RANDOM_A_SEED0 + r
        rng = np.random.default_rng(seed)
        rows_ = {}
        for d in rebal:
            pick = rng.choice(pools[d], size=N_PICKS, replace=False)
            assert np.isin(pick, pools[d]).all() and len(set(pick)) == N_PICKS
            n_checked += N_PICKS
            rows_[d] = pd.Series(1.0 / N_PICKS, index=list(pick))
        tg = frame_from_dict(rows_, prices.columns)
        _, st, _ = drift_eval(tg)
        rng_rows_a.append(random_metric_rows(seed, st, "A"))
        if (r + 1) % 100 == 0:
            log(f"random A {r + 1}/{args.n_random_a} ({time.time() - t_a:.0f}s)")
    null_a = pd.DataFrame(rng_rows_a)
    null_a.to_csv(OUT / "p1c_null_A.csv", index=False)

    rng_rows_b = []
    null_b_done = 0
    if not args.skip_b:
        t_b = time.time()
        for r in range(args.n_random_b):
            seed = RANDOM_B_SEED0 + r
            rng = np.random.default_rng(seed)
            path = draw_random_path(rng)
            base_r = base_from_vol(path)
            _, post_r, _, _ = promoted_from_base(base_r)
            _, st, _ = book_eval(post_r)
            rng_rows_b.append(random_metric_rows(seed, st, "B"))
            null_b_done += 1
            if (r + 1) % 10 == 0:
                log(f"random B {r + 1}/{args.n_random_b} ({(time.time() - t_b) / (r + 1):.1f}s per run)")
        null_b = pd.DataFrame(rng_rows_b)
        null_b.to_csv(OUT / "p1c_null_B.csv", index=False)
    else:
        null_b = pd.DataFrame()

    def dist_table(null: pd.DataFrame, real_st: dict, label: str) -> list[dict]:
        out = []
        for w in W:
            for k in ("cagr", "sharpe", "calmar", "maxdd"):
                col = null[f"{w}_{k}"].to_numpy()
                real = float(real_st[w][k])
                out.append({
                    "null": label, "window": w, "metric": k, "n": len(col),
                    "mean": float(col.mean()), "std": float(col.std(ddof=1)),
                    "p5": float(np.percentile(col, 5)), "p50": float(np.percentile(col, 50)),
                    "p90": float(np.percentile(col, 90)), "p95": float(np.percentile(col, 95)),
                    "min": float(col.min()), "max": float(col.max()),
                    "real": real, "real_percentile": float(100.0 * np.mean(col < real)),
                })
        return out

    p1c_rows = dist_table(null_a, picks_st, "A_fully_invested_drift")
    if len(null_b):
        p1c_rows += dist_table(null_b, book_st, "B_book_machinery")
    p1c_df = pd.DataFrame(p1c_rows)
    p1c_df.to_csv(OUT / "p1c_distributions.csv", index=False)

    # ------------------------------------------------------------------ P1d scaled controls
    spy_r = prices[BENCH].pct_change().reindex(dates).fillna(0.0)
    p1d_rows = []
    basket_cache: dict = {}
    for w, (s_, e_) in W.items():
        gross_w = book_st[w]["avg_gross"]
        beta_w = book_st[w]["avg_beta"]
        for label, expo in (("spy_at_book_gross", gross_w), ("spy_at_book_beta", beta_w)):
            net_c = expo * spy_r
            st = T.window_stats(net_c, s_, e_)
            p1d_rows.append({"control": label, "window": w, "exposure": expo, **{k: st.get(k, np.nan) for k in METRIC_KEYS}})
        # equal-weight basket of all PIT active priced members at the book's average gross (drift, 10 bps)
        rows_ = {d: pd.Series(gross_w / len(pools[d]), index=list(pools[d])) for d in rebal}
        tg = frame_from_dict(rows_, prices.columns)
        net_b, to_b, gr_b = T.drift_book(tg, inputs, dates, COST)
        st = T.window_stats(net_b, s_, e_, to_b, gr_b)
        p1d_rows.append({"control": "ew_members_at_book_gross", "window": w, "exposure": gross_w,
                         **{k: st.get(k, np.nan) for k in METRIC_KEYS}})
        basket_cache[w] = net_b
    # validation 5 reference: fully invested equal-weight member basket
    rows_full = {d: pd.Series(1.0 / len(pools[d]), index=list(pools[d])) for d in rebal}
    net_full, to_full, gr_full = T.drift_book(frame_from_dict(rows_full, prices.columns), inputs, dates, COST)
    full_basket_st = stats_all(net_full, to_full, gr_full)
    p1d_rows.append({"control": "ew_members_fully_invested", "window": "all", "exposure": 1.0,
                     **{k: full_basket_st["holdout"].get(k, np.nan) for k in METRIC_KEYS}})
    p1d_df = pd.DataFrame(p1d_rows)
    p1d_df.to_csv(OUT / "p1d_controls.csv", index=False)

    # ------------------------------------------------------------------ P1e bootstrap power
    p1e_rows = []
    book_gross_by_w = {w: book_st[w]["avg_gross"] for w in W}
    for w, (s_, e_) in W.items():
        series = {
            "book": book_net.loc[s_:e_],
            "spy": spy_r.loc[s_:e_],
            "picks_FI": picks_net.loc[s_:e_],
            "spy_at_book_gross": book_gross_by_w[w] * spy_r.loc[s_:e_],
        }
        m = {k: monthly_returns(v) for k, v in series.items()}
        pairs = [("book", "spy"), ("picks_FI", "spy_at_book_gross")]
        for a_name, b_name in pairs:
            a_arr, b_arr = align_monthly(m[a_name], m[b_name])
            for metric in ("sharpe", "calmar", "cagr"):
                res = paired_difference_bootstrap(a_arr, b_arr, metric, n_boot=BOOT_N, mean_block=BOOT_BLOCK, seed=BOOT_SEED)
                res.update({"window": w, "pair": f"{a_name} minus {b_name}",
                            "mde_80pct_5pct": minimum_detectable_effect(res["se"])})
                p1e_rows.append(res)
    p1e_df = pd.DataFrame(p1e_rows)
    p1e_df.to_csv(OUT / "p1e_bootstrap.csv", index=False)

    # ------------------------------------------------------------------ validation
    checks = {}
    checks["1_fixed100_picks_reproduction_holdout_cagr_gap_4w"] = picks_repro_gap
    checks["1b_fixed100_control_dates_vs_4w_picks_holdout_cagr_gap"] = fixed100_cd_gap
    checks["2_sleeve_identity_asserted_per_date"] = True
    checks["2_control_dates_with_negative_pre_b4_cash"] = n_pre_lev
    checks["2_min_pre_b4_cash"] = float(p1a["cash_pre_b4"].min())
    checks["3_random_draws_only_active_priced_names_checked_A"] = n_checked
    checks["3_random_draws_only_active_priced_names_checked_B"] = "asserted in draw_random_path"
    checks["4_no_evaluation_date_after_END"] = True
    for name, idx in [("book", book_net.index), ("picks", picks_net.index), ("spy_series", spy_r.index),
                      ("p1a_dates", p1a.index), ("p1c_dates", pd.DatetimeIndex(rebal))]:
        assert_no_sealed(idx, name)
    checks["5_random_A_mean_cagr_holdout"] = float(null_a["holdout_cagr"].mean())
    checks["5_ew_members_fully_invested_holdout_cagr"] = float(full_basket_st["holdout"]["cagr"])
    checks["5_gap_random_A_minus_basket_holdout"] = float(null_a["holdout_cagr"].mean() - full_basket_st["holdout"]["cagr"])
    checks["sealed_rows_dropped_from_prices"] = inputs["sealed_rows_dropped_prices"]
    checks["random_seeds_A"] = [RANDOM_A_SEED0, RANDOM_A_SEED0 + args.n_random_a - 1]
    checks["random_seeds_B"] = [RANDOM_B_SEED0, RANDOM_B_SEED0 + args.n_random_b - 1] if len(null_b) else None
    checks["bootstrap_seed"] = BOOT_SEED
    checks["bootstrap_draws"] = BOOT_N
    checks["n_random_b_completed"] = null_b_done

    # ------------------------------------------------------------------ decision rule
    def pct(df: pd.DataFrame, null_label: str, w: str, metric: str):
        r = df[(df["null"] == null_label) & (df["window"] == w) & (df["metric"] == metric)]
        return float(r["real_percentile"].iloc[0]) if len(r) else None

    decision = {}
    for w in ("holdout", "2008-2018", "3y"):
        pa_s, pa_c = pct(p1c_df, "A_fully_invested_drift", w, "sharpe"), pct(p1c_df, "A_fully_invested_drift", w, "calmar")
        pb_s, pb_c = pct(p1c_df, "B_book_machinery", w, "sharpe"), pct(p1c_df, "B_book_machinery", w, "calmar")
        decision[w] = {"A_pct_sharpe": pa_s, "A_pct_calmar": pa_c, "B_pct_sharpe": pb_s, "B_pct_calmar": pb_c,
                       "A_passes_p90": bool((pa_s or 0) > 90 or (pa_c or 0) > 90),
                       "B_passes_p90": bool((pb_s or 0) > 90 or (pb_c or 0) > 90)}
    decision["selection_adds_measurable_value_holdout"] = bool(decision["holdout"]["A_passes_p90"] and decision["holdout"]["B_passes_p90"])

    summary = {
        "reproduction_holdout": {k: picks_st["holdout"].get(k) for k in ("cagr", "sharpe", "calmar", "maxdd")},
        "book_holdout": {k: book_st["holdout"].get(k) for k in ("cagr", "sharpe", "calmar", "maxdd", "avg_gross", "avg_beta")},
        "spy_holdout": T.window_stats(spy_r, *W["holdout"]),
        "checks": checks,
        "decision": decision,
        "elapsed_s": round(time.time() - t0, 1),
    }
    (OUT / "phase1_summary.json").write_text(json.dumps(summary, indent=1, default=str))
    log(f"done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
