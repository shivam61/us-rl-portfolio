"""Tests for the independent SPY + cash replication (runs_replication/replicate_spycash.py)."""

import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "runs_replication")))

import replicate_spycash as rs  # noqa: E402


@pytest.fixture(scope="module")
def setup():
    close = rs.load_close()
    ret, vol63, sma200, me = rs.build_signals(close)
    S = rs.common_start(close, vol63, sma200, me)
    return close, vol63, sma200, me, S


@pytest.fixture(scope="module")
def sims(setup):
    close, vol63, sma200, me, S = setup
    out = {}
    for label, name, param in rs.candidates():
        out[label] = rs.simulate(name, param, close, vol63, sma200, me, S)
    return out


def test_exposure_bounds(setup, sims):
    close, vol63, sma200, me, S = setup
    for label, sim in sims.items():
        held = sim["hold"].values[S + 1:]
        assert held.min() >= -1e-12, label
        assert held.max() <= 1.0 + 1e-12, label
    # Target exposures of V2 and V3 are bounded in [0, 1] at every month end.
    for t in np.where(me)[0]:
        if t < S:
            continue
        t2 = rs.target_fn("V2", None, t, 0.0, close, vol63, sma200, me, S)
        t3 = rs.target_fn("V3", None, t, 0.0, close, vol63, sma200, me, S)
        assert 0.0 <= t2 <= 1.0
        assert 0.0 <= t3 <= 1.0


def test_v1_full_exposure_equals_v0_less_entry_cost(setup, sims):
    close = setup[0]
    S = setup[4]
    v0 = sims["V0_SPY_buyhold"]
    v1 = rs.simulate("V1", 1.0, close, setup[1], setup[2], setup[3], S)
    r = close.pct_change().values
    # The only cost is the entry trade on day S+1 (10 bps on a full position).
    assert v1["net"].values[S + 1] == pytest.approx((1 - rs.COST) * (1 + r[S + 1]) - 1, abs=1e-15)
    assert v0["net"].values[S + 1] == pytest.approx((1 - rs.COST) * (1 + r[S + 1]) - 1, abs=1e-15)
    # Afterwards neither strategy trades, so the daily returns coincide exactly.
    np.testing.assert_allclose(v1["net"].values[S + 2:], v0["net"].values[S + 2:], rtol=0, atol=1e-15)
    assert v1["turn"].values[S + 2:].sum() == 0.0


def test_no_data_after_cutoff(setup):
    close = setup[0]
    assert close.index.max() <= rs.CUTOFF
