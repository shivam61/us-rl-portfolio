import numpy as np
import pandas as pd

from src.eval.bootstrap import (
    align_monthly,
    cagr,
    minimum_detectable_effect,
    monthly_returns,
    paired_difference_bootstrap,
    sharpe,
    stationary_indices,
)


def test_block_resampling_preserves_length_and_range():
    rng = np.random.default_rng(1)
    for n in (1, 2, 17, 90):
        idx = stationary_indices(n, 6.0, rng)
        assert len(idx) == n
        assert idx.min() >= 0 and idx.max() < n


def test_block_resampling_has_expected_block_length():
    rng = np.random.default_rng(2)
    n = 20000
    idx = stationary_indices(n, 6.0, rng)
    # a block continues when the next index is the previous index + 1 (mod n)
    continues = (np.diff(idx) % n) == 1
    mean_block = 1.0 / (1.0 - continues.mean())
    assert abs(mean_block - 6.0) < 0.3


def test_identical_series_give_zero_difference_with_ci_containing_zero():
    rng = np.random.default_rng(3)
    r = rng.normal(0.008, 0.04, size=90)
    for metric in ("cagr", "sharpe", "calmar"):
        out = paired_difference_bootstrap(r, r.copy(), metric, n_boot=300, seed=7)
        assert out["point"] == 0.0
        assert out["se"] == 0.0
        assert out["ci_low"] <= 0.0 <= out["ci_high"]


def test_coverage_on_synthetic_known_sharpe_difference():
    # True Sharpe of each process from a very long simulation (same convention as the module)
    n_true = 2_000_000
    mu_a, mu_b, sd = 0.010, 0.004, 0.045
    big = np.random.default_rng(11)
    true_a = sharpe(big.normal(mu_a, sd, n_true))
    true_b = sharpe(big.normal(mu_b, sd, n_true))
    true_diff = true_a - true_b

    hits = 0
    reps = 200
    rho = 0.6  # correlated pair, same marginals as the simulated processes
    for k in range(reps):
        rng = np.random.default_rng(100 + k)
        z_a = rng.standard_normal(90)
        z_b = rho * z_a + np.sqrt(1 - rho**2) * rng.standard_normal(90)
        a = mu_a + sd * z_a
        b = mu_b + sd * z_b
        out = paired_difference_bootstrap(a, b, "sharpe", n_boot=200, mean_block=6.0, seed=k)
        hits += out["ci_low"] <= true_diff <= out["ci_high"]
    coverage = hits / reps
    assert 0.85 <= coverage <= 1.0, coverage


def test_cagr_difference_sign_and_size():
    rng = np.random.default_rng(5)
    a = rng.normal(0.02, 0.04, size=120)
    b = rng.normal(0.0, 0.04, size=120)
    out = paired_difference_bootstrap(a, b, "cagr", n_boot=500, seed=1)
    assert out["point"] > 0
    assert out["ci_low"] < out["point"] < out["ci_high"]


def test_mde_scales_with_se():
    assert abs(minimum_detectable_effect(1.0) - 2.8016) < 1e-3
    assert minimum_detectable_effect(0.5) == 0.5 * minimum_detectable_effect(1.0)


def test_monthly_compounding_and_alignment():
    idx = pd.bdate_range("2020-01-01", "2020-03-31")
    daily = pd.Series(0.001, index=idx)
    m = monthly_returns(daily)
    assert len(m) == 3
    expected = (1.001) ** (idx.to_series().groupby(idx.to_period("M")).size().iloc[0]) - 1
    assert abs(m.iloc[0] - expected) < 1e-12
    a, b = align_monthly(m, m.iloc[:2])
    assert len(a) == 2 and len(b) == 2
    assert cagr(np.array([0.01] * 12)) > 0.12
