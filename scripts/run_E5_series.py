"""E5 input builder: daily net return series for the B.5 picks (fully invested, drift-correct),
the B.5+B.4 book (gate path, constant target weights) and the drift-correct book, per universe.

Reuses scripts/run_trackA_book.py helpers unchanged. Read-only on production code. Writes CSV to
runs_E5/series/<label>.csv, one row per trading date up to 2026-04-24 (asserted), 10 bps costs.

Usage (worktree root, after copying runs_trackA inputs):
    .venv/bin/python -I scripts/run_E5_series.py --label experiment --base runs_trackA/base_experiment.yaml \
        --universe config/universes/sp500_pit_experiment.yaml --pit-rank 0
"""
import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import run_phase_b5_final_gate as g  # noqa: E402
import run_trackA_book as tb  # noqa: E402
from run_phase_a7_trend_overlay import TREND_ASSETS, load_inputs  # noqa: E402
from run_phase_b2_turnover_control import build_vol_path_fast  # noqa: E402
from run_phase_b3_exposure_control import rolling_beta_matrix  # noqa: E402
from run_phase_b4_risk_engine import build_stress_series  # noqa: E402
from src.data.guards import assert_not_sealed  # noqa: E402

END = pd.Timestamp("2026-04-24")
COST = 10.0


def build(label: str, base: str, universe: str, pit_rank: bool) -> pd.DataFrame:
    inputs = load_inputs(
        base, universe, TREND_ASSETS, pit_rank=pit_rank, data_end=str(END.date()),
        exclude_non_stock_from_pool=True,
    )
    prices = inputs["prices"]
    validation_end = min(END, prices.index.max())
    dates = prices.index[prices.index <= validation_end]
    assert_not_sealed(dates)
    assert dates.max() <= END, "date after 2026-04-24 entered the series"
    bench = inputs["universe_config"].benchmark

    beta_frame = rolling_beta_matrix(prices, bench)
    stress = build_stress_series(inputs)
    constrained, _diag, control_dates = g.build_promoted_weights(inputs, validation_end, beta_frame, stress)
    assert_not_sealed(pd.DatetimeIndex(control_dates))

    # B.5+B.4 book, gate convention (target weights held between daily index, cost on turnover)
    book_net, _turn, _gross, _exe = tb.book_series(constrained, inputs, dates, COST)
    # B.5+B.4 book, buy-and-hold between control dates (drift-correct)
    b5_targets = constrained.loc[[d for d in control_dates if d <= validation_end]]
    book_drift, _, _ = tb.drift_book(b5_targets, inputs, dates, COST)

    # picks only: vol top-20 equal weight, fully invested, drift-correct (run_trackA_book convention)
    sel = build_vol_path_fast(inputs, None)["selected"]
    assert_not_sealed(pd.DatetimeIndex(list(sel.keys())))
    wrows = {d: pd.Series(1.0 / len(h), index=h) for d, h in sel.items() if d <= validation_end and h}
    tgt = pd.DataFrame.from_dict(wrows, orient="index")
    picks_drift, _, _ = tb.drift_book(tgt, inputs, dates, COST)

    spy = prices[bench].pct_change().reindex(dates).fillna(0.0)
    out = pd.DataFrame(
        {"picks": picks_drift.reindex(dates), "book": book_net.reindex(dates),
         "book_drift": book_drift.reindex(dates), "spy": spy}
    )
    out.index.name = "date"
    assert out.index.max() <= END
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--universe", required=True)
    ap.add_argument("--pit-rank", type=int, default=0)
    a = ap.parse_args()
    df = build(a.label, a.base, a.universe, bool(a.pit_rank))
    out_dir = ROOT / "runs_E5" / "series"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{a.label}.csv"
    df.to_csv(path, float_format="%.10g")
    ho = df.loc["2019-01-01":END]
    nav = {c: (1 + ho[c]).prod() ** (252 / len(ho)) - 1 for c in ["picks", "book", "book_drift", "spy"]}
    print(path, "rows", len(df), "last", df.index.max().date())
    print("holdout CAGR (10 bps):", {k: round(100 * v, 2) for k, v in nav.items()})


if __name__ == "__main__":
    main()
