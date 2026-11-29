"""Checks for scripts/run_e2_whipsaw.py (E2 whipsaw / regime check)."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import run_e2_whipsaw as e2  # noqa: E402
from src.eval.spycash import CUTOFF, run_candidate, simple_returns  # noqa: E402


def _prices() -> pd.Series:
    spy, _ = e2.load()
    return spy


def test_engine_reproduces_spycash_v2_v3():
    prices = _prices()
    cash = e2.daily_cash_return(None, prices.index)
    for cand in ["V2", "V3"]:
        ev = e2.candidate_events(prices, cand, 1)
        mine = e2.run_engine(simple_returns(prices), cash, e2.events_to_dict(ev))["net"]
        ref = run_candidate(prices, cand, cost_bps=10.0, delay=1)["net"].to_numpy()
        assert np.max(np.abs(mine - ref)) < 1e-12


def test_null_lag0_reproduces_actual_v3():
    prices = _prices()
    cash = e2.daily_cash_return(None, prices.index)
    ret = simple_returns(prices)
    ev = e2.candidate_events(prices, "V3", 1)
    actual = e2.run_engine(ret, cash, e2.events_to_dict(ev))["net"]
    lag0 = e2.run_engine(ret, cash, e2.events_to_dict(e2.null_events(ev, 0)))["net"]
    assert np.max(np.abs(actual - lag0)) < 1e-12


def test_null_preserves_event_count_and_bounds():
    prices = _prices()
    cash = e2.daily_cash_return(None, prices.index)
    ret = simple_returns(prices)
    ev = e2.candidate_events(prices, "V3", 1)
    shifted = e2.null_events(ev, 1000)
    assert np.sum(~np.isnan(shifted)) == np.sum(~np.isnan(ev))
    out = e2.run_engine(ret, cash, e2.events_to_dict(shifted))
    assert np.all(out["expo"] >= 0) and np.all(out["expo"] <= 1 + 1e-12)


def test_no_data_after_cutoff():
    prices = _prices()
    assert prices.index.max() <= CUTOFF


def test_no_lookahead_v3_v2():
    prices = _prices()
    rng = np.random.default_rng(11)
    T = 6000
    bad = prices.copy()
    bad.iloc[T + 1:] = bad.iloc[T + 1:].to_numpy() * rng.uniform(0.5, 1.5, size=len(bad) - T - 1)
    cash = e2.daily_cash_return(None, prices.index)
    for cand in ["V3", "V2"]:
        ea = e2.candidate_events(prices, cand, 1)
        eb = e2.candidate_events(bad, cand, 1)
        assert np.allclose(np.nan_to_num(ea[: T + 1], nan=-9), np.nan_to_num(eb[: T + 1], nan=-9))
        xa = e2.run_engine(simple_returns(prices), cash, e2.events_to_dict(ea))["expo"]
        xb = e2.run_engine(simple_returns(bad), cash, e2.events_to_dict(eb))["expo"]
        assert np.allclose(xa[:T], xb[:T])
