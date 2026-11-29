"""Tests for the E3 MA-window surface helpers (scripts/run_e3_ma_surface.py)."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import run_e3_ma_surface as e3  # noqa: E402
from src.eval.spycash import run_candidate, trend_exposure  # noqa: E402


def _synthetic_prices(n: int = 900, seed: int = 3) -> pd.Series:
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0004, 0.012, n)
    idx = pd.bdate_range("2010-01-01", periods=n)
    return pd.Series(100.0 * np.exp(np.cumsum(r)), index=idx)


def test_stationary_indices_are_circular_blocks_with_expected_length():
    rng = np.random.default_rng(0)
    n, k, block = 2000, 50, 63.0
    idx = e3.stationary_index_matrix(n, k, block, rng)
    assert idx.shape == (k, n)
    assert idx.min() >= 0 and idx.max() < n
    steps = (np.diff(idx, axis=1) - 1) % n  # 0 where the block continues
    restart_rate = (steps != 0).mean()
    assert abs(restart_rate - 1.0 / block) < 0.003


def test_trend_signal_uses_only_past_closes_and_engine_does_not_leak():
    prices = _synthetic_prices()
    rng = np.random.default_rng(7)
    me = np.where(e3.month_end_mask(prices.index))[0]
    me = me[me >= 260]
    for t in rng.choice(me, size=5, replace=False):
        full = trend_exposure(prices, 200, 0.25)[t]
        trunc = trend_exposure(prices.iloc[: t + 1], 200, 0.25)[t]
        assert np.isclose(full, trunc, rtol=0, atol=1e-12)

    T = int(me[len(me) // 2])
    pert = prices.copy()
    pert.iloc[T + 1:] = prices.iloc[T + 1:].to_numpy() * np.exp(rng.normal(0, 0.05, len(prices) - T - 1))
    a = run_candidate(prices, "V3", cost_bps=10.0, delay=1, ma_window=200, off=0.25)
    b = run_candidate(pert, "V3", cost_bps=10.0, delay=1, ma_window=200, off=0.25)
    assert np.allclose(a["expo"][a["expo"].index <= prices.index[T + 1]],
                       b["expo"][b["expo"].index <= prices.index[T + 1]], atol=1e-12)
    assert np.allclose(a["net"][a["net"].index <= prices.index[T]],
                       b["net"][b["net"].index <= prices.index[T]], atol=1e-12)


def test_sma_start_is_first_month_end_with_full_window_and_exposure_bounded():
    prices = _synthetic_prices()
    start = e3.sma_start(prices.index, 150)
    pos = prices.index.get_loc(start)
    assert pos >= 149
    assert e3.month_end_mask(prices.index)[pos]
    out = run_candidate(prices, "V3", cost_bps=10.0, delay=1, ma_window=150, off=0.25)
    assert out["expo"].between(0.0, 1.0).all()


def test_metric_matrix_matches_point_metric_on_identity_resample():
    prices = _synthetic_prices()
    rs = prices.pct_change().dropna()
    m = e3.metric_matrix(rs.to_numpy()[None, :])
    from src.eval.spycash import _cagr, max_drawdown_info
    assert np.isclose(m["cagr"][0], _cagr(rs), rtol=1e-10)
    assert np.isclose(m["maxdd"][0], max_drawdown_info(rs)[0], rtol=1e-10)
