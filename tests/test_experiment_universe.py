"""Checks for the Track A experiment universe (config/universes/sp500_pit_experiment.yaml).

The production universe must not change. The mask and merged cache are generated artifacts under
runs_trackA/ (gitignored), so tests that need them skip when they are absent.
"""
import hashlib
from pathlib import Path

import pandas as pd
import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
EXP_UNI = REPO / "config" / "universes" / "sp500_pit_experiment.yaml"
PROD_UNI = REPO / "config" / "universes" / "sp500.yaml"
MASK = REPO / "runs_trackA" / "mask_experiment.parquet"
WINDOWS = REPO / "artifacts" / "reports" / "tierb_usable_windows.csv"
# sha256 of config/universes/sp500.yaml at HEAD (33f54bb / exp/no-tlt); must not change in Track A.
PROD_SHA256 = "2c9b14e95f26fd4fe4bc0755dab9103f93239c03f931916e4766bdfc0bfdf88a"
TIER_A = ["BF.B", "VEEV", "FDXF", "FLEX", "HONA"]
NOT_VERIFIED = ["BK", "CTRA"]  # yfinance returns no rows; see docs/runbooks note in the Track A report


def _tier_b_windows() -> pd.DataFrame:
    w = pd.read_csv(WINDOWS, dtype=str).dropna(subset=["usable_start", "usable_end"])
    w["ticker"] = w["ticker"].str.strip()
    w["usable_start"] = pd.to_datetime(w["usable_start"])
    w["usable_end"] = pd.to_datetime(w["usable_end"])
    return w


def _uni() -> dict:
    return yaml.safe_load(EXP_UNI.read_text())


def test_experiment_universe_loads_and_has_expected_names():
    uni = _uni()
    assert uni["name"] == "sp500_pit_experiment"
    assert uni["is_static"] is False
    assert uni["benchmark"] == "SPY"
    assert uni["pit_mask_path"] == "runs_trackA/mask_experiment.parquet"
    tickers = uni["tickers"]
    tier_b = sorted(set(_tier_b_windows()["ticker"]))
    assert len(tier_b) == 62
    for t in TIER_A + tier_b:
        assert t in tickers, t
        if t in tier_b:
            assert tickers[t] == "Unknown", t
    assert len(tickers) == 501 + len(TIER_A) + len(tier_b) == 568


@pytest.mark.parametrize("ticker", NOT_VERIFIED)
def test_unverified_names_are_not_in_universe(ticker):
    # Added only if the price series passes verification. yfinance returned no rows, so they are out.
    assert ticker not in _uni()["tickers"]


def test_production_universe_unchanged():
    digest = hashlib.sha256(PROD_UNI.read_bytes()).hexdigest()
    assert digest == PROD_SHA256


def test_tier_b_active_only_inside_usable_window():
    if not MASK.exists():
        pytest.skip("runs_trackA/mask_experiment.parquet not built")
    mask = pd.read_parquet(MASK)
    mask.index = pd.to_datetime(mask.index)
    windows = _tier_b_windows()
    problems = []
    for ticker, grp in windows.groupby("ticker"):
        if ticker not in mask.columns:
            problems.append(f"{ticker}: missing column")
            continue
        col = mask[ticker].astype(bool)
        start = grp["usable_start"].min()
        end = grp["usable_end"].max()
        outside = col[(col.index < start) | (col.index > end)]
        if outside.any():
            problems.append(f"{ticker}: active outside [{start.date()}, {end.date()}]")
        inside = col[(col.index >= start) & (col.index <= end)]
        if inside.sum() == 0:
            problems.append(f"{ticker}: never active inside its window")
    assert not problems, problems


def test_mask_has_no_sealed_dates():
    if not MASK.exists():
        pytest.skip("runs_trackA/mask_experiment.parquet not built")
    idx = pd.to_datetime(pd.read_parquet(MASK).index)
    assert idx.max() <= pd.Timestamp("2026-04-24")
