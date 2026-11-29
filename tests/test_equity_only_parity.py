"""Equity-only parity, invariants, and the 3-dim golden guard.

Covers: finalize invariant under random actions; non-tradables in the B.5 snapshot cannot absorb the
equity share; env rollout keeps sum(weights) == equity_frac on every step (2-dim); the shared
2-dim path used by env and production; the 3-dim overlay-to-cash behaviour (documented, not fixed);
3-dim outputs pinned to values recorded from the pre-change code.
"""
import ast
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

from src.rl.exposure_mix import (  # noqa: E402
    NON_TRADABLE_ASSETS,
    apply_exposure_mix,
    equity_only_fallback_weights,
    finalize_equity_only,
    is_equity_only,
)


# ---------------------------------------------------------------- finalize / mix invariants
def test_finalize_sum_equals_share_for_random_actions_and_drops_non_tradables():
    w = pd.Series({"AAA": 0.5, "BBB": 0.3, "CCC": 0.2, "SPY": 0.0, "TLT": 0.0, "GLD": 0.0, "UUP": 0.0})
    rng = np.random.default_rng(1)
    for _ in range(300):
        mixed, info = apply_exposure_mix(w, [], rng.uniform(-1, 1, 2))
        final = finalize_equity_only(mixed, info["equity_frac"])
        assert abs(float(final.abs().sum()) - info["equity_frac"]) < 1e-6
        assert not set(final.index) & set(NON_TRADABLE_ASSETS)


def test_nonzero_non_tradables_in_snapshot_cannot_absorb_equity_share():
    b5 = pd.Series({"AAA": 0.4, "BBB": 0.2, "SPY": 0.3, "TLT": 0.25, "GLD": 0.05, "UUP": 0.1})
    rng = np.random.default_rng(2)
    for _ in range(100):
        mixed, info = apply_exposure_mix(b5, [], rng.uniform(-1, 1, 2))
        final = finalize_equity_only(mixed, info["equity_frac"])
        assert abs(float(final.abs().sum()) - info["equity_frac"]) < 1e-6
        assert set(final.index) == {"AAA", "BBB"}


def test_equity_only_fallback_weights_hits_requested_share():
    b5 = pd.Series({"AAA": 0.3, "BBB": 0.3, "SPY": 0.2, "TLT": 0.2})
    for share in (0.25, 0.6, 1.0):
        w = equity_only_fallback_weights(b5, share)
        assert abs(float(w.abs().sum()) - share) < 1e-9
        assert not set(w.index) & set(NON_TRADABLE_ASSETS)


def test_mix_is_identical_for_float32_and_float64_actions():
    # Prod's single mix call receives a float32 action from SB3; the value must match a float64 call.
    b5 = pd.Series({"AAA": 0.5, "BBB": 0.5})
    raw32 = np.array([0.37, -0.81], dtype=np.float32)
    a, ia = apply_exposure_mix(b5, [], raw32)
    b, ib = apply_exposure_mix(b5, [], np.array([float(x) for x in raw32]))
    pd.testing.assert_series_equal(a, b)
    assert ia == ib


# ---------------------------------------------------------------- helper
@pytest.mark.parametrize("arg, expected", [
    (2, True), (3, False), (np.int64(2), True), ((2,), True), ((3,), False),
])
def test_is_equity_only_accepts_dim_and_shape(arg, expected):
    assert is_equity_only(arg) is expected


def test_is_equity_only_on_gym_space():
    from gymnasium import spaces
    assert is_equity_only(spaces.Box(-1.0, 1.0, (2,), dtype=np.float32)) is True
    assert is_equity_only(spaces.Box(-1.0, 1.0, (3,), dtype=np.float32)) is False


# ---------------------------------------------------------------- env rollout (2-dim)
def _synthetic_inputs(n_days=240, seed=0):
    idx = pd.bdate_range("2020-01-01", periods=n_days)
    rng = np.random.default_rng(seed)
    stocks = ["AAA", "BBB", "CCC", "DDD"]
    cols = stocks + ["SPY", "TLT", "GLD", "UUP", "^VIX"]
    rets = rng.normal(0.0004, 0.01, (n_days, len(cols)))
    prices = pd.DataFrame(100 * np.exp(np.cumsum(rets, axis=0)), index=idx, columns=cols)
    uc = SimpleNamespace(benchmark="SPY", vix_proxy="^VIX",
                         tickers=[(t, "Tech") for t in stocks], name="synthetic")
    return {"prices": prices, "universe_config": uc}, idx, stocks


def _empty_sector_features():
    # MultiIndex(date, ticker) with the expected columns; empty means sector lookups return 0.0.
    mi = pd.MultiIndex.from_tuples([], names=["date", "ticker"])
    return pd.DataFrame(columns=["sector_ret_3m", "sector_volatility_63d"], index=mi, dtype=float)


def _b5_frame(idx, stocks, every=21):
    rd = list(idx[30::every])
    rows = []
    for _ in rd:
        r = {t: 0.2 for t in stocks}
        r.update({"SPY": 0.0, "TLT": 0.1, "GLD": 0.0, "UUP": 0.0})  # nonzero TLT: gap-2 exposure
        rows.append(r)
    return pd.DataFrame(rows, index=pd.DatetimeIndex(rd)), rd


def test_env_rollout_sum_equals_equity_frac_every_step_2dim(monkeypatch):
    import src.rl.environment_v2 as env_mod
    monkeypatch.setattr(env_mod, "DEFAULT_ACTION_DIM", 2)
    inputs, idx, stocks = _synthetic_inputs()
    b5, rd = _b5_frame(idx, stocks)
    env = env_mod.PortfolioEnvV2(inputs, b5, start_date=str(idx[0].date()), end_date=str(idx[-1].date()),
                                 rebalance_dates=rd, cost_bps=0.0, sector_features_df=_empty_sector_features())
    assert env.action_space.shape == (2,)
    obs, _ = env.reset(seed=0)
    rng = np.random.default_rng(3)
    steps = 0
    done = False
    while not done:
        obs, _r, done, _t, info = env.step(rng.uniform(-1, 1, 2).astype(np.float32))
        w = env._current_weights
        assert abs(float(w.abs().sum()) - info["equity_frac"]) < 1e-6, info
        assert not set(w.index) & set(NON_TRADABLE_ASSETS)
        steps += 1
    assert steps >= 2


def test_env_and_prod_share_the_same_2dim_path_as_documented():
    """Parity by construction: env and prod both route the 2-dim action through the same helpers.

    The full prod run needs live inputs and config, so this pins the call sites instead.
    """
    env_src = (REPO / "src/rl/environment_v2.py").read_text()
    prod_src = (REPO / "scripts/run_prod_signal.py").read_text()
    assert "is_equity_only(self.action_space)" in env_src
    assert "finalize_equity_only(mixed_weights, exposure_info[\"equity_frac\"])" in env_src
    assert "is_equity_only(model.action_space)" in prod_src
    assert "finalize_equity_only(mixed_weights, exposure_info[\"equity_frac\"])" in prod_src
    # Prod calls apply_exposure_mix once per rebalance (the reuse guard for gap 5).
    tree = ast.parse(prod_src)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "apply_exposure_mix"]
    assert len(calls) == 1, f"expected one apply_exposure_mix call in prod, found {len(calls)}"


# ---------------------------------------------------------------- 3-dim: frozen behaviour
# Values recorded from the pre-change code (exp/no-tlt @ fe1e30e). Must not move.
_GOLDEN_3D = {
    "0": ([0.3, -0.2, 0.5], {"AAA": 0.24380165389, "BBB": 0.146280992334, "CCC": 0.097520661556},
          {"equity_frac": 0.48760330778, "trend_frac": 0.264462808411, "cash_frac": 0.247933883809}),
    "1": ([-1, 1, -1], {"AAA": 0.125, "BBB": 0.075, "CCC": 0.05},
          {"equity_frac": 0.25, "trend_frac": 0.75, "cash_frac": 0.0}),
    "2": ([0.9, 0.1, -0.4], {"AAA": 0.289473683208, "BBB": 0.173684209925, "CCC": 0.115789473283},
          {"equity_frac": 0.578947366416, "trend_frac": 0.330827070045, "cash_frac": 0.090225563539}),
    "3": ([0.0, 0.0, 0.0], {"AAA": 0.227272727273, "BBB": 0.136363636364, "CCC": 0.090909090909},
          {"equity_frac": 0.454545454545, "trend_frac": 0.363636363636, "cash_frac": 0.181818181818}),
}


@pytest.mark.parametrize("key", sorted(_GOLDEN_3D))
def test_3dim_apply_exposure_mix_unchanged_vs_pre_change_golden(key):
    raw, weights, info = _GOLDEN_3D[key]
    w = pd.Series({"AAA": 0.5, "BBB": 0.3, "CCC": 0.2, "SPY": 0.0, "TLT": 0.0, "GLD": 0.0, "UUP": 0.0})
    res, got = apply_exposure_mix(w, [], np.array(raw, dtype=np.float32))
    for t, v in weights.items():
        assert abs(float(res[t]) - v) < 1e-9
    for k, v in info.items():
        assert abs(got[k] - v) < 1e-9


def test_3dim_overlay_to_cash_leak_is_current_behaviour():
    """Documents the open 3-dim leak (not fixed here). The B.4/B.3 projection adds an SPY overlay
    to hold beta; production drops SPY, so that overlay is not held as stocks and becomes cash.
    """
    from scripts.run_phase_b3_exposure_control import ExposureVariant, project_weights
    ww = pd.Series({"AAA": 0.6, "BBB": 0.6, "SPY": 0.0})
    beta = pd.Series({"AAA": 0.5, "BBB": 0.5, "SPY": 1.0})
    var = ExposureVariant("t", beta_min=0.9, beta_max=1.1, allow_spy_floor=True)
    proj, _scale, overlay, reason = project_weights(ww, beta, "SPY", var)
    assert overlay > 0.29 and "spy_beta_floor" in reason
    assert abs(float(proj["SPY"]) - 0.30) < 1e-9
    stock_sum_after_prod_drop = float(proj.drop("SPY").abs().sum())
    assert abs(stock_sum_after_prod_drop - 1.2) < 1e-9
    # Equity share requested by the 3-dim policy would be 1.2 + overlay; the held stock sum is 1.2.
    assert stock_sum_after_prod_drop < 1.2 + overlay - 1e-6


# ---------------------------------------------------------------- backtest --policy static (tiny window)
@pytest.mark.parametrize("share", [0.5, 0.7, 1.0])
def test_static_policy_realises_requested_equity_share_every_step(monkeypatch, share):
    import src.rl.environment_v2 as env_mod
    import run_rl_backtest_v2 as bt
    inputs, idx, stocks = _synthetic_inputs()
    b5, rd = _b5_frame(idx, stocks)
    res = bt.run_static_policy_v2(
        inputs, b5, _empty_sector_features(), share, action_dim=2,
        rebalance_dates=rd, start=str(idx[0].date()), end=str(idx[-1].date()),
    )
    assert res["policy"].startswith("Static equity")
    assert abs(res["avg_equity_frac"] - share) < 1e-6
    assert abs(res["avg_cash_frac"] - (1.0 - share)) < 1e-6
    assert env_mod.DEFAULT_ACTION_DIM == 3  # module default restored after the run


def test_static_policy_rejects_share_outside_cash_cap():
    import run_rl_backtest_v2 as bt
    inputs, idx, stocks = _synthetic_inputs()
    b5, rd = _b5_frame(idx, stocks)
    with pytest.raises(ValueError):
        bt.run_static_policy_v2(inputs, b5, _empty_sector_features(), 0.4, rebalance_dates=rd,
                                start=str(idx[0].date()), end=str(idx[-1].date()))


def test_compute_rl_nav_exposes_reports_dir_flag():
    import subprocess
    out = subprocess.run(
        [sys.executable, str(REPO / "scripts/compute_rl_nav_for_g4.py"), "--help"],
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0 and "--reports-dir" in out.stdout
