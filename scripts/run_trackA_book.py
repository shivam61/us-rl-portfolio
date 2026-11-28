"""Track A driver: B.5+B.4 gate book and picks-only book on one universe config.

Reuses the committed gate functions unchanged (scripts/run_phase_b5_final_gate.py). Only the universe,
base config (cache_dir) and the evaluation end are passed in. Writes JSON under runs_phase2/out/<label>/ (--out-root).

Phase 2 (selection_improvement_plan.md section 4): the volatility rank pool is restricted to
point-in-time members (pit_rank, default on), data is truncated at END before any computation
(load_inputs data_end), and every evaluation date is checked with assert_not_sealed.

Usage (worktree root):
    .venv/bin/python -I scripts/run_trackA_book.py --label control_pit --base runs_phase2/base_control.yaml \
        --universe config/universes/sp500.yaml
    add --no-pit-rank to reproduce the pre-Phase-2 score; --keep-non-stock-in-pool for the F1-only ablation.
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import run_phase_b5_final_gate as g  # noqa: E402
from run_phase_a7_trend_overlay import TREND_ASSETS, load_inputs  # noqa: E402
from run_phase_b2_turnover_control import build_vol_path_fast  # noqa: E402
from run_phase_b3_exposure_control import rolling_beta_matrix  # noqa: E402
from run_phase_b4_risk_engine import build_stress_series  # noqa: E402
from src.data.guards import assert_not_sealed  # noqa: E402
from src.reporting.metrics import calculate_metrics  # noqa: E402

END = pd.Timestamp("2026-04-24")  # sealed window starts 2026-05-01; never evaluate past this
WINDOWS = {
    "holdout": (pd.Timestamp("2019-01-01"), END),
    "3y": (pd.Timestamp("2023-04-25"), END),
    "2008-2018": (pd.Timestamp("2008-01-01"), pd.Timestamp("2018-12-31")),
    "full": (pd.Timestamp("2008-01-01"), END),
    "2020": (pd.Timestamp("2020-01-01"), pd.Timestamp("2020-12-31")),
    "2022": (pd.Timestamp("2022-01-01"), pd.Timestamp("2022-12-31")),
}
COSTS = [10.0, 25.0, 50.0]
ROBUST_DROP = ["BWA", "BBWI", "JEF"]


def mdd_of(net: pd.Series) -> float:
    nav = pd.concat([pd.Series([1.0]), (1 + net).cumprod().reset_index(drop=True)], ignore_index=True)
    return float((nav / nav.cummax() - 1.0).min())


def window_stats(net: pd.Series, start, end, turnover=None, gross=None, beta=None, names=None) -> dict:
    sl = net[(net.index >= start) & (net.index <= end)].dropna()
    if len(sl) < 21:
        return {"n_days": len(sl)}
    nav = (1 + sl).cumprod()
    m = calculate_metrics(nav)
    out = {
        "n_days": len(sl),
        "cagr": m["CAGR"],
        "vol": m["Volatility"],
        "sharpe": m["Sharpe"],
        "sortino": m["Sortino"],
        "calmar": m["Calmar"],
        "maxdd": mdd_of(sl),
    }
    years = len(sl) / 252.0
    if turnover is not None:
        t = turnover[(turnover.index >= start) & (turnover.index <= end)]
        out["turnover_per_year"] = float(t.sum() / years)
    if gross is not None:
        out["avg_gross"] = float(gross[(gross.index >= start) & (gross.index <= end)].mean())
    if beta is not None:
        b = beta[(beta.index >= start) & (beta.index <= end)]
        out["avg_beta"] = float(b.mean())
    if names is not None:
        n = names[(names.index >= start) & (names.index <= end)]
        out["mean_names"] = float(n.mean())
    return out


def book_series(weights: pd.DataFrame, inputs: dict, dates: pd.DatetimeIndex, cost_bps: float):
    """Net returns, turnover and gross for a daily-indexed weight frame, same convention as the gate."""
    w = weights.reindex(dates).ffill().fillna(0.0)
    executable = w.shift(1).fillna(0.0)
    rets = inputs["prices"].pct_change().fillna(0.0).reindex(index=dates, columns=w.columns).fillna(0.0)
    turnover = executable.diff().abs().sum(axis=1)
    turnover.iloc[0] = executable.iloc[0].abs().sum()
    raw = (executable * rets).sum(axis=1)
    net = (1.0 - turnover * cost_bps / 10000.0).clip(lower=0.0) * (1.0 + raw) - 1.0
    gross = executable.abs().sum(axis=1)
    return net, turnover, gross, executable


def drift_book(targets: pd.DataFrame, inputs: dict, dates: pd.DatetimeIndex, cost_bps: float):
    """Buy-and-hold between target dates (weights drift with prices); cost on turnover at each target date.

    Differs from book_series, which holds target weights constant every day (implicit daily rebalance,
    no cost for that drift). Used for the drift-correct check and to match the picks tracker convention.
    """
    cols = list(targets.columns)
    tgt_rows = targets.reindex(columns=cols).fillna(0.0)
    rets = inputs["prices"].pct_change().reindex(index=dates, columns=cols).fillna(0.0).to_numpy()
    tgt_dates = set(d for d in tgt_rows.index if d in set(dates))
    w = np.zeros(len(cols))
    net, turn, gross = [], [], []
    for i, d in enumerate(dates):
        r = rets[i]
        port = float(w @ r) if i > 0 else 0.0
        gross.append(float(np.abs(w).sum()))
        if i > 0 and abs(1 + port) > 1e-12:
            w = w * (1 + r) / (1 + port)
        t = 0.0
        if d in tgt_dates:
            tgt = tgt_rows.loc[d].to_numpy()
            t = float(np.abs(tgt - w).sum())
            w = tgt.copy()
        turn.append(t)
        net.append((1 + port) * (1 - t * cost_bps / 10000.0) - 1.0)
    idx = pd.DatetimeIndex(dates)
    return pd.Series(net, index=idx), pd.Series(turn, index=idx), pd.Series(gross, index=idx)


def beta_book(executable: pd.DataFrame, beta_frame: pd.DataFrame) -> tuple[pd.Series, int, int]:
    """Weighted beta of the held book per day, NaN betas of held names counted (not filled)."""
    b = beta_frame.reindex(index=executable.index, columns=executable.columns)
    held = executable.abs() > 1e-12
    n_held_total = int(held.values.sum())
    n_nan = int((held & b.isna()).values.sum())
    book = (executable.where(held, 0.0) * b.fillna(0.0)).sum(axis=1)
    return book, n_held_total, n_nan


def run(
    label: str,
    base: str,
    universe: str,
    out_dir: Path,
    pit_rank: bool = True,
    exclude_non_stock_from_pool: bool = True,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    inputs = load_inputs(
        base,
        universe,
        TREND_ASSETS,
        pit_rank=pit_rank,
        data_end=str(END.date()),
        exclude_non_stock_from_pool=exclude_non_stock_from_pool,
    )
    prices = inputs["prices"]
    validation_end = min(END, prices.index.max())
    dates = prices.index[(prices.index <= validation_end)]
    assert_not_sealed(prices.index)
    assert_not_sealed(dates)
    bench = inputs["universe_config"].benchmark
    spy_net = prices[bench].pct_change().reindex(dates).fillna(0.0)
    res = {"label": label, "universe": universe, "pit_rank": pit_rank,
           "exclude_non_stock_from_pool": exclude_non_stock_from_pool, "n_tickers": len(inputs["universe_config"].tickers),
           "n_price_cols": int(prices.shape[1]), "validation_end": str(validation_end.date()),
           "last_price_date_loaded": str(prices.index.max().date())}

    # ---- B.5 + B.4 book (gate code path) ----
    beta_frame = rolling_beta_matrix(prices, bench)
    stress = build_stress_series(inputs)
    constrained, diagnostics, control_dates = g.build_promoted_weights(inputs, validation_end, beta_frame, stress)
    assert_not_sealed(pd.DatetimeIndex(control_dates))
    cons = constrained.reindex(dates).ffill().fillna(0.0)
    res["b5b4_index_daily"] = bool(constrained.index.equals(constrained.index.normalize()) and len(constrained) > len(control_dates))
    names = pd.Series((cons.abs() > 1e-12).sum(axis=1), index=dates)
    ctl_names = pd.Series(
        [int((constrained.loc[d].abs() > 1e-12).sum()) for d in control_dates], index=pd.DatetimeIndex(control_dates)
    )
    b5_out = {}
    for cost in COSTS:
        net, turnover, gross, exe = book_series(constrained, inputs, dates, cost)
        beta_s, n_held, n_nan = beta_book(exe, beta_frame)
        b5_out[str(int(cost))] = {
            wname: window_stats(net, s, e, turnover, gross, beta_s, names)
            for wname, (s, e) in WINDOWS.items()
        }
        if cost == 10.0:
            b5_out["_beta_nan_held_pairs"] = n_nan
            b5_out["_held_pairs"] = n_held
            b5_out["_control_dates"] = len(control_dates)
            b5_out["_mean_names_control_dates_holdout"] = float(
                ctl_names[(ctl_names.index >= WINDOWS["holdout"][0]) & (ctl_names.index <= END)].mean()
            )
            # Gate code's own simulator (headline full-period numbers in the gate report)
            sim = g.run_execution_simulator(
                inputs, constrained, validation_end,
                g.Variant("b4_stress_cap_trend_boost", update_frequency="every_2_rebalances", cost_bps=g.B1_COST_BPS),
            )
            b5_out["_gate_simulator_full"] = {k: float(sim[k]) for k in ("cagr", "sharpe", "max_dd") if k in sim}
            b5_out["_max_gross_computed"] = float(gross.max())
            b5_out["_turnover_sum_computed"] = float(turnover.sum())
            b5_out["_avg_beta_diag_holdout"] = float(
                diagnostics.loc[diagnostics["is_control_date"] & diagnostics["date"].between(*WINDOWS["holdout"]), "beta_after"].mean()
            ) if {"is_control_date", "date", "beta_after"}.issubset(diagnostics.columns) else None
    res["b5b4"] = b5_out
    res["_stress_series"] = {"n": int(stress.dropna().shape[0]), "first": str(stress.dropna().index.min().date()),
                             "last": str(stress.dropna().index.max().date()), "sum": float(stress.dropna().sum())}
    # Beta NaN check for held names at control dates (B.4 machinery)
    cd = pd.DatetimeIndex([d for d in control_dates if d <= validation_end])
    held_cd = constrained.loc[cd]
    bf = beta_frame.reindex(cd)
    nan_pairs = int(((held_cd.abs() > 1e-12) & bf.reindex(columns=held_cd.columns).isna()).values.sum())
    res["beta_nan_held_at_control_dates"] = nan_pairs
    res["beta_frame_cols"] = int(beta_frame.shape[1])

    # ---- picks only: vol top-20 equal weight, fully invested (run_pit_corrected convention) ----
    sel = build_vol_path_fast(inputs, None)["selected"]
    assert_not_sealed(pd.DatetimeIndex(list(sel.keys())))
    wrows = {}
    for d, held in sel.items():
        if d > validation_end or not held:
            continue
        wrows[d] = pd.Series(1.0 / len(held), index=held)
    picks_w = pd.DataFrame.from_dict(wrows, orient="index").reindex(columns=prices.columns).fillna(0.0)
    picks_w = picks_w.reindex(dates.union(picks_w.index)).ffill().reindex(dates).fillna(0.0)
    pk_names = pd.Series((picks_w.abs() > 1e-12).sum(axis=1), index=dates)
    picks_out = {}
    for cost in COSTS:
        net, turnover, gross, exe = book_series(picks_w, inputs, dates, cost)
        beta_s, n_held, n_nan = beta_book(exe, beta_frame)
        picks_out[str(int(cost))] = {
            wname: window_stats(net, s, e, turnover, gross, beta_s, pk_names)
            for wname, (s, e) in WINDOWS.items()
        }
        if cost == 10.0:
            picks_out["_beta_nan_held_pairs"] = n_nan
            picks_out["_distinct_names"] = int(len({t for h in sel.values() for t in h}))
    res["picks"] = picks_out

    # ---- drift-correct (buy-and-hold between targets) for picks and B.5+B.4; cost sweep incl. 0 ----
    b5_targets = constrained.loc[[d for d in control_dates if d <= validation_end]]
    drift = {"picks": {}, "b5b4": {}}
    for name, tg in [("picks", pd.DataFrame.from_dict(wrows, orient="index")), ("b5b4", b5_targets)]:
        for cost in [0.0] + COSTS:
            net, turnover, gross = drift_book(tg, inputs, dates, cost)
            drift[name][str(int(cost))] = {
                wname: window_stats(net, s, e, turnover, gross, None, None) for wname, (s, e) in WINDOWS.items()
            }
    res["drift"] = drift

    # ---- SPY, same windows, no cost ----
    res["spy"] = {wname: window_stats(spy_net, s, e) for wname, (s, e) in WINDOWS.items()}
    (out_dir / "result.json").write_text(json.dumps(res, indent=1, default=str))
    print(label, "holdout b5b4 10bps", {k: round(v, 4) for k, v in b5_out["10"]["holdout"].items() if isinstance(v, float)})
    print(label, "holdout picks 10bps", {k: round(v, 4) for k, v in picks_out["10"]["holdout"].items() if isinstance(v, float)})
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--universe", required=True)
    ap.add_argument("--out-root", default="runs_phase2/out")
    ap.add_argument("--no-pit-rank", action="store_true", help="rank over every panel column (pre-Phase-2 score)")
    ap.add_argument("--keep-non-stock-in-pool", action="store_true", help="ablation: ETF/VIX columns stay in the rank pool")
    a = ap.parse_args()
    run(
        a.label,
        a.base,
        a.universe,
        ROOT / a.out_root / a.label,
        pit_rank=not a.no_pit_rank,
        exclude_non_stock_from_pool=not a.keep_non_stock_in_pool,
    )


if __name__ == "__main__":
    main()
