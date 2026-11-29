"""Checks for the E5 survivorship-split analysis (scripts/analyze_E5.py)."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import analyze_E5 as a  # noqa: E402

END = pd.Timestamp("2026-04-24")


def test_stationary_bootstrap_indices_in_range_and_seeded():
    i1 = a.sb_index(300, 50, 63, np.random.default_rng(1))
    i2 = a.sb_index(300, 50, 63, np.random.default_rng(1))
    assert i1.shape == (50, 300)
    assert i1.min() >= 0 and i1.max() < 300
    assert np.array_equal(i1, i2)


def test_spy_on_spy_has_beta_one_and_zero_alpha():
    rng = np.random.default_rng(2)
    x = rng.normal(0.0004, 0.01, 500)
    a_hat, b_hat = a.ols_alpha_beta(x, x)
    assert abs(float(b_hat) - 1.0) < 1e-12
    assert abs(float(a_hat)) < 1e-12


def test_residual_mean_is_zero_with_intercept():
    rng = np.random.default_rng(3)
    x = rng.normal(0, 0.01, 400)
    y = 0.0002 + 0.5 * x + rng.normal(0, 0.005, 400)
    _, _, _, e = a.newey_west_alpha(y, x)
    assert abs(e.mean()) < 1e-12


def test_sharpe_convention_matches_cagr_over_vol_when_cash_zero():
    r = np.array([0.01, -0.005, 0.002, 0.004] * 100)
    m = a.metrics(r, np.zeros(len(r)))
    nav = np.prod(1 + r) ** (a.TD / len(r)) - 1
    vol = r.std(ddof=1) * np.sqrt(a.TD)
    assert m["sharpe"][0] == pytest.approx(nav / vol)


@pytest.mark.parametrize("label", ["experiment", "control"])
def test_no_date_after_validation_end_in_series(label):
    path = ROOT / "runs_E5" / "series" / f"{label}.csv"
    if not path.exists():
        pytest.skip("series not generated")
    df = pd.read_csv(path, index_col="date", parse_dates=True)
    assert df.index.max() <= END
