"""WP0: the live path builds B.5 weights up to as_of; the gate keeps the research clip.

The heavy signal producers (vol/trend paths, stress frames) are stubbed so these tests
run on a small synthetic price panel without the data cache or network. The clip and
signal-date logic under test is the real code in build_b2_candidate.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

REPO = Path(__file__).resolve().parents[1]
for _p in (REPO, REPO / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import run_phase_b2_turnover_control as b2  # noqa: E402
import run_phase_b3_exposure_control as b3  # noqa: E402
from run_phase_b1_simulator_reproduction import clipped_evaluation_dates  # noqa: E402

RESEARCH_END = pd.Timestamp("2026-04-24")  # recommended_validation_end for sp500_dynamic
AS_OF = pd.Timestamp("2026-11-27")


def _synthetic_inputs() -> dict:
    idx = pd.bdate_range("2020-01-01", AS_OF)
    rng = np.random.default_rng(0)
    prices = pd.DataFrame(
        100 * np.cumprod(1 + rng.normal(0, 0.01, size=(len(idx), 2)), axis=0),
        index=idx,
        columns=["AAA", "SPY"],
    )
    universe_config = SimpleNamespace(benchmark="SPY", vix_proxy="VIX")
    base_config = SimpleNamespace(backtest=SimpleNamespace(start_date="2020-01-01", warmup_years=0, end_date=None))
    return {"prices": prices, "universe_config": universe_config, "base_config": base_config}


@pytest.fixture
def stubbed(monkeypatch):
    """Replace the heavy producers with cheap deterministic stand-ins."""

    def fake_candidate(dates, vol_path, trend_path, stress):
        return pd.DataFrame({"AAA": 0.5, "SPY": 0.0}, index=pd.Index(dates))

    monkeypatch.setattr(b3, "build_trend_weight_paths", lambda inputs, **kw: {b3.TREND_NAME: {}})
    monkeypatch.setattr(b3, "build_vol_path_fast", lambda inputs, _x: {})
    monkeypatch.setattr(b3, "stress_frame", lambda prices, vix_col, spy_col: pd.DataFrame(index=prices.index))
    monkeypatch.setattr(b3, "stress_variant_frame", lambda base, name, a, b: base)
    monkeypatch.setattr(b3, "candidate_weights_with_persistence", fake_candidate)
    monkeypatch.setattr(
        b2,
        "rebalance_dates",
        lambda config, prices: list(prices.groupby(prices.index.to_period("M")).apply(lambda g: g.index[-1])),
    )
    return monkeypatch


def test_live_snapshot_reaches_as_of(stubbed):
    inputs = _synthetic_inputs()
    research = b3.build_b2_candidate(inputs, RESEARCH_END)
    live = b3.build_b2_candidate(inputs, RESEARCH_END, live_end=AS_OF)

    # Research clip stops at validation_end; live path reaches as_of.
    assert research.index.max() == RESEARCH_END
    assert live.index.max() == AS_OF
    assert live.index.max() > research.index.max()
    # Live weights use the same signal schedule, extended, so the April prefix matches.
    common = research.index
    pd.testing.assert_frame_equal(live.loc[common], research)


def test_research_clip_unchanged_for_gate(stubbed):
    inputs = _synthetic_inputs()
    default = b3.build_b2_candidate(inputs, RESEARCH_END)
    explicit_none = b3.build_b2_candidate(inputs, RESEARCH_END, live_end=None)

    # Default and live_end=None are byte-identical (the gate path).
    pd.testing.assert_frame_equal(default, explicit_none)
    # The gate's dates are exactly the research clip; nothing after validation_end.
    expected_dates = clipped_evaluation_dates(inputs, RESEARCH_END)
    assert list(default.index) == expected_dates
    assert default.index.max() <= RESEARCH_END
