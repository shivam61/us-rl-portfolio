import numpy as np
import pandas as pd
import pytest

from src.eval.spycash import (
    CUTOFF,
    assert_pre_cutoff,
    max_drawdown_info,
    metrics,
    month_end_mask,
    run_candidate,
    simple_returns,
    simulate,
    static_target,
    trend_exposure,
    vol_target_exposure,
)


def _prices(n=900, seed=0, start="2015-01-02", drift=0.0004, vol=0.01):
    idx = pd.bdate_range(start, periods=n)
    rng = np.random.default_rng(seed)
    r = drift + vol * rng.standard_normal(n)
    return pd.Series(100.0 * np.exp(np.cumsum(r)), index=idx)


def test_sealed_guard_refuses_data_after_cutoff():
    ok = pd.DatetimeIndex([CUTOFF])
    assert_pre_cutoff(ok)
    with pytest.raises(ValueError):
        assert_pre_cutoff(pd.DatetimeIndex([pd.Timestamp("2026-05-01")]))
    with pytest.raises(ValueError):
        assert_pre_cutoff(pd.DatetimeIndex([pd.Timestamp("2026-11-24")]))


def test_exposures_stay_in_unit_interval():
    p = _prices(seed=1)
    for kind, params in [("V1", {"e": 0.56}), ("V1", {"e": 1.0}), ("V2", {}), ("V3", {}), ("V0", {})]:
        out = run_candidate(p, kind, cost_bps=25.0, **params)
        assert out["expo"].between(0.0, 1.0).all(), (kind, params)
        assert np.isfinite(out["net"]).all()


def test_v2_and_v3_exposure_ranges():
    p = _prices(seed=2)
    v2 = vol_target_exposure(p, 63, 0.10, 0.0, 1.0)
    v3 = trend_exposure(p, 200, 0.25, 1.0)
    finite2 = v2[np.isfinite(v2)]
    finite3 = v3[np.isfinite(v3)]
    assert ((finite2 >= 0) & (finite2 <= 1)).all()
    assert set(np.unique(finite3)).issubset({0.25, 1.0})
    # signals only on month-end closes
    me = month_end_mask(p.index)
    assert np.isnan(v2[~me]).all() and np.isnan(v3[~me]).all()


def test_vol_target_matches_formula_on_constant_vol_path():
    idx = pd.bdate_range("2010-01-01", periods=300)
    r = np.where(np.arange(300) % 2 == 0, 0.02, -0.02)  # annualised vol ~ 0.02*sqrt(252)
    p = pd.Series(100 * np.cumprod(1 + r), index=idx)
    tgt = vol_target_exposure(p, 63, 0.10, 0.0, 1.0)
    last_me = np.where(np.isfinite(tgt))[0][-1]
    window = p.pct_change().iloc[last_me - 62 : last_me + 1]
    expected = min(1.0, 0.10 / (window.std(ddof=1) * np.sqrt(252)))
    assert abs(tgt[last_me] - expected) < 1e-12


def test_trend_filter_uses_sma_including_today():
    idx = pd.bdate_range("2010-01-01", periods=260)
    p = pd.Series(np.linspace(100, 200, 260), index=idx)  # rising: close above SMA at month ends
    t = trend_exposure(p, 200, 0.25, 1.0)
    finite = t[np.isfinite(t)]
    assert finite.size > 0 and (finite == 1.0).all()


@pytest.mark.parametrize("kind,params", [("V1", {"e": 0.56}), ("V2", {}), ("V3", {})])
def test_no_lookahead_future_corruption_leaves_past_exposure_unchanged(kind, params):
    p = _prices(n=900, seed=3)
    t0 = 600
    corrupted = p.copy()
    rng = np.random.default_rng(99)
    corrupted.iloc[t0 + 1 :] = corrupted.iloc[t0 + 1 :] * np.exp(rng.standard_normal(len(p) - t0 - 1) * 0.5)
    a = run_candidate(p, kind, cost_bps=10.0, **params)["expo"]
    b = run_candidate(corrupted, kind, cost_bps=10.0, **params)["expo"]
    assert np.array_equal(a.loc[: p.index[t0]].to_numpy(), b.loc[: p.index[t0]].to_numpy())
    # the raw targets computed from closes up to t0 must also not move
    if kind == "V2":
        ta, tb = vol_target_exposure(p), vol_target_exposure(corrupted)
    elif kind == "V3":
        ta, tb = trend_exposure(p), trend_exposure(corrupted)
    else:
        ta, tb = static_target(p.index, 0.56), static_target(corrupted.index, 0.56)
    assert np.array_equal(np.nan_to_num(ta[: t0 + 1], nan=-9), np.nan_to_num(tb[: t0 + 1], nan=-9))


def test_v1_at_full_exposure_equals_v0_to_1e9():
    p = _prices(seed=4)
    v0 = run_candidate(p, "V0", cost_bps=10.0)["net"]
    v1 = run_candidate(p, "V1", e=1.0, cost_bps=10.0)["net"]
    assert np.max(np.abs(v0.to_numpy() - v1.to_numpy())) < 1e-9


def test_v0_without_cost_is_spy_returns_and_cost_is_entry_only():
    p = _prices(seed=5)
    r = p.pct_change().dropna()
    v0_free = run_candidate(p, "V0", cost_bps=0.0)["net"]
    assert np.max(np.abs(v0_free.to_numpy() - r.to_numpy())) < 1e-12
    v0_cost = run_candidate(p, "V0", cost_bps=10.0)["net"]
    diff = (v0_free - v0_cost).to_numpy()
    assert abs(diff[0] - 0.001) < 1e-12  # 10 bps entry on day 1
    assert np.max(np.abs(diff[1:])) < 1e-15


def test_cost_is_linear_in_turnover():
    p = _prices(seed=6)
    ret = simple_returns(p)
    cash = np.zeros(len(p))
    tgt = np.full(len(p), np.nan)
    tgt[np.where(month_end_mask(p.index))[0]] = 0.3
    a = simulate(ret, cash, tgt, cost_bps=0.0, delay=1)
    b = simulate(ret, cash, tgt, cost_bps=25.0, delay=1)
    assert np.allclose(a["turn"], b["turn"])
    assert np.allclose((a["net"] - b["net"]), 0.0025 * b["turn"], atol=1e-12)


def test_delay_moves_exposure_two_closes_after_signal():
    p = _prices(seed=7)
    tgt = np.full(len(p), np.nan)
    me = np.where(month_end_mask(p.index))[0]
    k = me[5]
    tgt[k] = 0.0  # go to cash at this month-end
    ret = simple_returns(p)
    cash = np.zeros(len(p))
    # simulate() returns arrays starting at price day 1: exposure for price day D is arr[D - 1]
    d1 = simulate(ret, cash, tgt, init_target=1.0, cost_bps=0.0, delay=1)["expo"]
    # signal at close k, fill at close k+1: day k+1 still earns the old weight, day k+2 earns the new one
    assert d1[k - 1] == 1.0 and d1[k] == 1.0
    assert d1[k + 1] == 0.0
    d0 = simulate(ret, cash, tgt, init_target=1.0, cost_bps=0.0, delay=0)["expo"]
    # same-close fill: day k+1 already earns the new weight
    assert d0[k - 1] == 1.0 and d0[k] == 0.0


def test_drift_rule_rebalances_when_weight_moves_more_than_band():
    idx = pd.bdate_range("2010-01-01", periods=120)
    p = pd.Series(100 * np.exp(np.linspace(0, 0.6, 120)), index=idx)  # strong one-way rally
    out = run_candidate(p, "V1", e=0.5, cost_bps=0.0, delay=0)
    assert out["turn"].sum() > 0
    expo = out["expo"]
    assert expo.between(0.0, 1.0).all()


def test_max_drawdown_info_and_duration():
    idx = pd.bdate_range("2020-01-01", periods=5)
    r = pd.Series([0.1, -0.5, 0.0, 0.0, 1.0], index=idx)  # peak after day1, trough day2, recovers on day 5
    mdd, dur = max_drawdown_info(r)
    assert abs(mdd - (-0.5)) < 1e-12
    assert dur == (idx[4] - idx[0]).days


def test_metrics_constant_returns():
    idx = pd.bdate_range("2019-01-01", periods=252)
    r = pd.Series(0.0004, index=idx)
    m = metrics(r, None, None, None)
    assert abs(m["cagr"] - ((1.0004) ** 252 - 1)) < 1e-9
    assert m["maxdd"] == 0.0
    assert np.isnan(m["calmar"])


def test_monthly_end_mask():
    idx = pd.bdate_range("2020-01-01", "2020-03-31")
    m = month_end_mask(idx)
    assert m.sum() == 3
    assert idx[m][0] == pd.Timestamp("2020-01-31")
