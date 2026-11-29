"""E1 helper: regenerate the B.5+B.4 book daily net return series (10 bps, headline timing) for runs_E1.

The book's daily series is not stored in the Track A experiment outputs (only summary JSON), so this
re-runs the same gate code path as scripts/run_trackA_book.py (book_series, build_promoted_weights) on the
experiment universe copied to runs_E1/book/ (same mask, same caches via symlinks). It checks that the
holdout and full metrics reproduce the stored result.json numbers before anything is written.

Adds a T-bill column: the book's own cash earns 0% in its backtest, so the cash share (1 - gross) is
credited with the ^IRX daily yield as an APPROXIMATION (gross = sum of |executable weights| per day).

Outputs: runs_E1/book/book_daily.csv, runs_E1/book/book_checks.json
Run from the worktree root: .venv/bin/python -I scripts/run_E1_book.py
"""

from __future__ import annotations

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
from run_phase_b3_exposure_control import rolling_beta_matrix  # noqa: E402
from run_phase_b4_risk_engine import build_stress_series  # noqa: E402

END = pd.Timestamp("2026-04-24")
BOOK = ROOT / "runs_E1" / "book"
IRX = ROOT / "runs_E1" / "inputs" / "irx_yf.parquet"
COST_BPS = 10.0
TRADING_DAYS = 252


def book_series(weights: pd.DataFrame, prices: pd.DataFrame, dates: pd.DatetimeIndex, cost_bps: float):
    """Same convention as scripts/run_trackA_book.py::book_series (weights executed the next day)."""
    w = weights.reindex(dates).ffill().fillna(0.0)
    executable = w.shift(1).fillna(0.0)
    rets = prices.pct_change().fillna(0.0).reindex(index=dates, columns=w.columns).fillna(0.0)
    turnover = executable.diff().abs().sum(axis=1)
    turnover.iloc[0] = executable.iloc[0].abs().sum()
    raw = (executable * rets).sum(axis=1)
    net = (1.0 - turnover * cost_bps / 10000.0).clip(lower=0.0) * (1.0 + raw) - 1.0
    gross = executable.abs().sum(axis=1)
    return net, turnover, gross, raw


def cagr(r: pd.Series) -> float:
    return float(np.prod(1.0 + r.to_numpy()) ** (TRADING_DAYS / len(r)) - 1.0)


def main() -> None:
    checks: dict = {}
    inputs = load_inputs(str(BOOK / "base.yaml"), str(BOOK / "universe.yaml"), TREND_ASSETS)
    prices = inputs["prices"]
    validation_end = min(END, prices.index.max())
    dates = prices.index[prices.index <= validation_end]
    bench = inputs["universe_config"].benchmark
    beta_frame = rolling_beta_matrix(prices, bench)
    stress = build_stress_series(inputs)
    constrained, diagnostics, control_dates = g.build_promoted_weights(inputs, validation_end, beta_frame, stress)

    net10, turnover, gross, raw = book_series(constrained, prices, dates, COST_BPS)
    assert dates.max() <= END, "book dates after cutoff"
    assert (gross <= 1.0 + 1e-9).all() and (gross >= -1e-12).all(), "book gross outside [0,1]"

    # reproduce stored Track A numbers (result.json b5b4 "10")
    stored_holdout = 0.09113222061887338
    stored_2008 = 0.05888352642309069
    stored_full = 0.07186512585754867
    # The series must reproduce the stored numbers under the repo's own metric (calculate_metrics on the
    # NAV, which drops the first return of a window). E1 metrics use full-window compounding instead
    # (as src/eval/spycash.py); the difference is reported, not used for the stored check.
    from src.reporting.metrics import calculate_metrics  # noqa: E402

    repro = {}
    for name, (s, e), ref in [("holdout", ("2019-01-01", END), stored_holdout),
                              ("2008-2018", ("2008-01-01", "2018-12-31"), stored_2008),
                              ("full", ("2008-01-01", END), stored_full)]:
        sl = net10[(net10.index >= s) & (net10.index <= e)]
        repo_cagr = calculate_metrics((1 + sl).cumprod())["CAGR"]
        repro[name] = {"repo_metric_cagr": repo_cagr, "stored": ref, "abs_diff": abs(repo_cagr - ref),
                       "e1_full_window_cagr": cagr(sl)}
    checks["repro_vs_stored_result_json"] = repro
    for name, v in repro.items():
        assert v["abs_diff"] < 1e-6, f"book does not reproduce stored {name} CAGR: {v}"

    # T-bill on the book's average cash share (1 - gross), approximation
    from src.eval.spycash import assert_pre_cutoff, clean_price_frame  # noqa: E402

    irx = clean_price_frame(pd.read_parquet(IRX), "close")
    assert_pre_cutoff(irx.index)
    cash_daily = (irx.reindex(dates).ffill().bfill() / 100.0 / TRADING_DAYS).reindex(dates).fillna(0.0)
    cash_share = (1.0 - gross).clip(lower=0.0, upper=1.0)
    raw_tb = raw + cash_share * cash_daily
    net_tb = (1.0 - turnover * COST_BPS / 10000.0).clip(lower=0.0) * (1.0 + raw_tb) - 1.0

    out = pd.DataFrame({"net_zero": net10, "net_tbill": net_tb, "gross": gross,
                        "cash_share": cash_share, "turnover": turnover, "irx_daily": cash_daily})
    out.index.name = "date"
    assert out.index.max() <= END
    out.to_csv(BOOK / "book_daily.csv", float_format="%.10g")
    checks.update({
        "book_first": str(out.index.min().date()), "book_last": str(out.index.max().date()),
        "rows": int(len(out)), "control_dates": int(len(control_dates)),
        "mean_gross_full": float(gross.mean()), "max_gross": float(gross.max()),
        "min_gross": float(gross.min()),
        "book_irx_missing_days": int(irx.reindex(dates).isna().sum()),
        "max_date_in_series": str(out.index.max().date()),
        "tbill_convention": "net_tbill = (1 - turnover*cost) * (1 + raw + (1-gross)*irx_daily) - 1; approximation",
    })
    (BOOK / "book_checks.json").write_text(json.dumps(checks, indent=1, default=str))
    print(json.dumps(checks, indent=1, default=str))


if __name__ == "__main__":
    main()
