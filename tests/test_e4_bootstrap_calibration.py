"""Calibration of the E4 paired stationary bootstrap (src/eval/e4_stats.py).

Synthetic two-strategy return series with a known true difference (or none). Truth is taken as the metric
difference on a very long sample from the same process (population proxy). Coverage of the 95% percentile
interval must lie within 90-99% over 200 repetitions.
"""

from __future__ import annotations

import numpy as np
import pytest

from src.eval.e4_stats import (
    metric_point,
    metric_rows,
    paired_bootstrap,
    stationary_index_matrix,
    ci95,
)

PERIODS = 252


def _dgp(n: int, rng: np.random.Generator, mu_a: float, mu_b: float, sig: float = 0.01, rho: float = 0.8):
    """Two daily series with common shocks (correlation rho), iid over time."""
    z = rng.standard_normal(n)
    e = rng.standard_normal(n)
    a = mu_a + sig * z
    b = mu_b + sig * (rho * z + np.sqrt(1 - rho**2) * e)
    return a, b


def _truth(mu_a: float, mu_b: float, metric: str) -> float:
    rng = np.random.default_rng(12345)
    a, b = _dgp(2_000_000, rng, mu_a, mu_b)
    pa = metric_point(a, PERIODS)[metric]
    pb = metric_point(b, PERIODS)[metric]
    return pa - pb


def test_index_matrix_is_valid_stationary_bootstrap():
    rng = np.random.default_rng(0)
    idx = stationary_index_matrix(500, 20.0, 200, rng)
    assert idx.shape == (200, 500)
    assert idx.min() >= 0 and idx.max() < 500
    # consecutive indices step by +1 (mod n) except at restarts; restart rate ~ 1/mean_block
    step = (np.diff(idx, axis=1) - 1) % 500
    restart_rate = float((step != 0).mean())
    assert abs(restart_rate - 1 / 20.0) < 0.01


def test_metric_rows_match_point_definition():
    rng = np.random.default_rng(1)
    r = 0.0004 + 0.01 * rng.standard_normal(1000)
    rows = metric_rows(r[None, :], PERIODS)
    pt = metric_point(r, PERIODS)
    for k in pt:
        assert rows[k][0] == pytest.approx(pt[k])
    # CAGR and MaxDD agree with the spycash conventions on the same path
    from src.eval.spycash import _cagr, max_drawdown_info
    import pandas as pd

    s = pd.Series(r, index=pd.bdate_range("2000-01-03", periods=len(r)))
    assert pt["cagr"] == pytest.approx(_cagr(s))
    assert pt["maxdd"] == pytest.approx(max_drawdown_info(s)[0])


@pytest.mark.parametrize("name,mu_a,mu_b", [("true_difference", 0.0006, 0.0002), ("no_difference", 0.0004, 0.0004)])
def test_percentile_ci_coverage_within_90_99(name, mu_a, mu_b):
    n, reps, draws, block = 1500, 200, 500, 63.0
    # identical marginals give an exact population difference of 0; otherwise use the long-sample proxy
    truth = {m: (_truth(mu_a, mu_b, m) if mu_a != mu_b else 0.0) for m in ("cagr", "sharpe")}
    covered = {m: 0 for m in truth}
    for rep in range(reps):
        rng = np.random.default_rng(1000 + rep)
        a, b = _dgp(n, rng, mu_a, mu_b)
        out = paired_bootstrap({"A": a, "B": b}, base="B", mean_block=block, periods=PERIODS,
                               n_draws=draws, seed=rep)
        for m in truth:
            lo, hi = ci95(out["diffs"]["A"][m])
            covered[m] += int(lo <= truth[m] <= hi)
    for m in truth:
        cov = covered[m] / reps
        assert 0.90 <= cov <= 0.99, f"{name} {m}: coverage {cov:.3f} outside 90-99%"
