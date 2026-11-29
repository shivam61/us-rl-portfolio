"""Phase 2 (selection_improvement_plan.md section 4): point-in-time rank pool, top-N, data_end.

Covers F1 (members mask in compute_volatility_score_frame), F2 (membership pool for
liquidity_rank and sector medians), F3 (top_n in build_vol_path_fast) and the data_end option of
load_inputs.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

_scripts = Path(__file__).resolve().parents[1] / "scripts"
if str(_scripts) not in sys.path:
    sys.path.insert(0, str(_scripts))

from src.alpha import compute_volatility_score_frame  # noqa: E402
from src.alpha.volatility_score import VOL_FEATURES_ASCENDING, VOL_FEATURES_DESCENDING  # noqa: E402
from src.data.membership import member_flags  # noqa: E402
from src.features.stock_features import StockFeatureGenerator  # noqa: E402

import run_phase_a7_trend_overlay as a7  # noqa: E402
from run_phase_b2_turnover_control import build_vol_path_fast  # noqa: E402

STOCKS = ["S1", "S2", "S3", "S4", "S5", "S6"]
NON_STOCK = ["ETF1", "ETF2", "VIXP"]
MEMBER_SCHEDULE = {
    # mask rows: membership from that date until the next row (ffill)
    "2020-01-01": ["S1", "S2", "S3", "S4"],
    "2020-01-08": ["S2", "S3", "S4", "S5", "S6"],
}


def _legacy_compute_volatility_score_frame(panel: pd.DataFrame) -> pd.DataFrame:
    """Verbatim copy of the pre-Phase-2 function, the reference for the byte-identical check."""
    avail_vol_asc = [c for c in VOL_FEATURES_ASCENDING if c in panel.columns]
    avail_vol_dsc = [c for c in VOL_FEATURES_DESCENDING if c in panel.columns]
    rank_frames = []
    for col in avail_vol_asc:
        rank_frames.append(panel.groupby(level="date")[col].rank(ascending=True, pct=True).rename(f"rank_{col}"))
    for col in avail_vol_dsc:
        rank_frames.append(panel.groupby(level="date")[col].rank(ascending=False, pct=True).rename(f"rank_{col}"))
    result = pd.DataFrame(index=panel.index)
    result["volatility_score"] = pd.concat(rank_frames, axis=1).mean(axis=1)
    result["volatility_score_rank"] = result.groupby(level="date")["volatility_score"].rank(pct=True)
    return result


def _panel(tickers, dates, seed=0):
    rng = np.random.default_rng(seed)
    index = pd.MultiIndex.from_product([dates, tickers], names=["date", "ticker"])
    n = len(index)
    return pd.DataFrame(
        {
            "volatility_63d": rng.uniform(0.1, 0.6, n),
            "downside_vol_63d": rng.uniform(0.1, 0.6, n),
            "beta_to_spy_63d": rng.uniform(0.3, 1.8, n),
            "max_drawdown_63d": -rng.uniform(0.05, 0.5, n),
        },
        index=index,
    )


def _members(dates):
    rows = {}
    for start, names in MEMBER_SCHEDULE.items():
        rows[pd.Timestamp(start)] = {t: (t in names) for t in STOCKS}
    return pd.DataFrame.from_dict(rows, orient="index").reindex(columns=STOCKS).fillna(False).astype(bool)


DATES = pd.bdate_range("2020-01-01", periods=10)


def test_members_none_is_byte_identical_to_legacy_function():
    panel = _panel(STOCKS + NON_STOCK, DATES, seed=1)
    new = compute_volatility_score_frame(panel)
    old = _legacy_compute_volatility_score_frame(panel)
    pd.testing.assert_frame_equal(new, old, check_exact=True)
    assert new.to_numpy().tobytes() == old.to_numpy().tobytes()


def test_member_flags_use_ffill_and_default_to_false():
    members = _members(DATES)
    index = pd.MultiIndex.from_product([DATES, STOCKS], names=["date", "ticker"])
    flags = member_flags(members, index)
    # 2020-01-03 (after first row, before second) uses the first row: S1 member, S5 not
    assert flags.loc[(pd.Timestamp("2020-01-03"), "S1")]
    assert not flags.loc[(pd.Timestamp("2020-01-03"), "S5")]
    # 2020-01-08 onwards uses the second row: S1 out, S5 in
    assert not flags.loc[(pd.Timestamp("2020-01-08"), "S1")]
    assert flags.loc[(pd.Timestamp("2020-01-08"), "S5")]


def test_non_member_and_non_stock_columns_do_not_change_scores():
    members = _members(DATES)
    full_panel = _panel(STOCKS + NON_STOCK, DATES, seed=2)
    stock_panel = full_panel[full_panel.index.get_level_values("ticker").isin(STOCKS)]
    # members restricted to the stock universe: ETFs/VIX are never members
    base = compute_volatility_score_frame(stock_panel, members=members)
    with_extra = compute_volatility_score_frame(full_panel, members=members)
    stock_rows = with_extra.index.get_level_values("ticker").isin(STOCKS)
    pd.testing.assert_frame_equal(with_extra[stock_rows], base, check_exact=True)
    # non-member stock rows and non-stock rows are NaN, so they cannot enter any rank
    flags = member_flags(members, with_extra.index).to_numpy()
    assert with_extra.loc[~stock_rows, "volatility_score"].isna().all()
    assert with_extra.loc[~flags, "volatility_score_rank"].isna().all()


def test_rank_denominator_equals_active_member_count_each_date():
    members = _members(DATES)
    panel = _panel(STOCKS + NON_STOCK, DATES, seed=3)
    scores = compute_volatility_score_frame(panel, members=members)
    flags = member_flags(members, scores.index)
    for date in DATES:
        n_members = int(members.reindex([date], method="ffill").iloc[0].sum())
        ranks = scores.loc[date, "volatility_score_rank"].dropna()
        assert len(ranks) == n_members
        assert int(flags.xs(date, level="date").sum()) == n_members
        assert ranks.max() == pytest.approx(1.0)
        assert ranks.min() == pytest.approx(1.0 / n_members)


def test_members_scores_equal_scores_of_member_only_panel():
    members = _members(DATES)
    full_panel = _panel(STOCKS + NON_STOCK, DATES, seed=4)
    member_only = full_panel.loc[
        [(d, t) for d in DATES for t in STOCKS if members.reindex([d], method="ffill").iloc[0][t]]
    ]
    pooled = compute_volatility_score_frame(full_panel, members=members)
    reference = compute_volatility_score_frame(member_only)
    flags = member_flags(members, pooled.index)
    pd.testing.assert_frame_equal(pooled[flags.to_numpy()], reference, check_exact=False, rtol=0, atol=1e-12)


def test_unpooled_score_depends_on_non_members():
    """Documents the bug the fix removes: without members the extra columns move every percentile."""
    full_panel = _panel(STOCKS + NON_STOCK, DATES, seed=5)
    stock_panel = full_panel[full_panel.index.get_level_values("ticker").isin(STOCKS)]
    base = compute_volatility_score_frame(stock_panel)
    polluted = compute_volatility_score_frame(full_panel)
    stock_rows = polluted.index.get_level_values("ticker").isin(STOCKS)
    assert not np.allclose(polluted[stock_rows]["volatility_score"].to_numpy(), base["volatility_score"].to_numpy())


# ---- F3: top_n ----------------------------------------------------------------------------------

def _inputs_for_picks(stock_panel_scores, members, prices, start="2020-01-01"):
    config = SimpleNamespace(
        backtest=SimpleNamespace(start_date=start, warmup_years=0, end_date=None, rebalance_frequency="B")
    )
    return {
        "base_config": config,
        "prices": prices,
        "vol_scores": stock_panel_scores,
        "pit_mask": members,
    }


def _prices(columns, dates, seed=6):
    rng = np.random.default_rng(seed)
    return pd.DataFrame(100 * np.cumprod(1 + rng.normal(0, 0.01, (len(dates), len(columns))), axis=0),
                        index=dates, columns=columns)


def test_build_vol_path_top_n_default_is_20_and_matches_ranking():
    tickers = [f"T{i:02d}" for i in range(30)]
    dates = pd.bdate_range("2020-01-01", periods=5)
    panel = _panel(tickers, dates, seed=7)
    members = pd.DataFrame(True, index=dates, columns=tickers)
    scores = compute_volatility_score_frame(panel, members=members)
    inputs = _inputs_for_picks(scores, members, _prices(tickers, dates))
    default = build_vol_path_fast(inputs, None)
    explicit = build_vol_path_fast(inputs, None, top_n=20)
    assert default["selected"] == explicit["selected"]
    for d, held in default["selected"].items():
        assert len(held) == 20
        ranked = scores.loc[d, "volatility_score"].sort_values(ascending=False).head(20).index.tolist()
        assert held == ranked
    ten = build_vol_path_fast(inputs, None, top_n=10)
    for d, held in ten["selected"].items():
        assert held == default["selected"][d][:10]
        assert len(held) == 10


def test_pool_restricted_picks_ignore_unrelated_columns():
    stock_dates = pd.bdate_range("2020-01-01", periods=10)
    members = _members(stock_dates)
    prices_full = _prices(STOCKS + NON_STOCK, stock_dates, seed=8)
    panel_full = _panel(STOCKS + NON_STOCK, stock_dates, seed=9)
    panel_stock = panel_full[panel_full.index.get_level_values("ticker").isin(STOCKS)]
    scores_full = compute_volatility_score_frame(panel_full, members=members.reindex(columns=STOCKS + NON_STOCK, fill_value=False))
    scores_stock = compute_volatility_score_frame(panel_stock, members=members)
    inputs_full = _inputs_for_picks(scores_full, members, prices_full)
    inputs_stock = _inputs_for_picks(scores_stock, members, prices_full[STOCKS])
    a = build_vol_path_fast(inputs_full, None, top_n=3)["selected"]
    b = build_vol_path_fast(inputs_stock, None, top_n=3)["selected"]
    assert a == b


def test_persistence_branch_respects_top_n():
    tickers = [f"T{i:02d}" for i in range(30)]
    dates = pd.bdate_range("2020-01-01", periods=6)
    panel = _panel(tickers, dates, seed=10)
    members = pd.DataFrame(True, index=dates, columns=tickers)
    scores = compute_volatility_score_frame(panel, members=members)
    inputs = _inputs_for_picks(scores, members, _prices(tickers, dates))
    out = build_vol_path_fast(inputs, 5, top_n=7)
    for held in out["selected"].values():
        assert len(held) == 7


# ---- F2: membership pool for liquidity_rank and sector medians -----------------------------------

def _stock_data(tickers, dates, seed):
    rng = np.random.default_rng(seed)
    data = {}
    for i, t in enumerate(tickers):
        close = 50 + np.cumsum(rng.normal(0, 1, len(dates))) + 100
        close = np.abs(close)
        volume = rng.integers(1_000, 100_000, len(dates)).astype(float)
        data[t] = pd.DataFrame(
            {"adj_close": close, "open": close * (1 + rng.normal(0, 0.005, len(dates))), "volume": volume},
            index=dates,
        )
    return data


F2_DATES = pd.bdate_range("2019-06-01", periods=120)
F2_SECTORS = {"S1": "XLK", "S2": "XLK", "S3": "XLF", "S4": "XLF", "S5": "XLK"}


def _features(data_dict, members=None, sectors=None):
    return StockFeatureGenerator(
        data_dict, benchmark_ticker="SPY", sector_mapping=sectors or F2_SECTORS, members=members
    ).generate()


def test_liquidity_and_sector_medians_ignore_non_members_when_pooled():
    names = list(F2_SECTORS)
    data = _stock_data(names, F2_DATES, seed=11)
    data["SPY"] = _stock_data(["SPY"], F2_DATES, seed=12)["SPY"]
    base_members = pd.DataFrame(True, index=F2_DATES[:1], columns=names)
    base = _features(data, members=base_members)

    # extra non-stock columns: a huge-volume ETF and a non-member stock in XLK with extreme momentum
    extra = _stock_data(["ETF1", "X1"], F2_DATES, seed=13)
    extra["ETF1"]["volume"] = 1e9
    extra["X1"]["adj_close"] = extra["X1"]["adj_close"] * np.linspace(1, 5, len(F2_DATES))
    polluted_data = {**data, **extra}
    members_extra = pd.DataFrame(True, index=F2_DATES[:1], columns=names + ["ETF1", "X1"])
    members_extra[["ETF1", "X1"]] = False
    pooled = _features(polluted_data, members=members_extra, sectors={**F2_SECTORS, "X1": "XLK"})

    cols = ["liquidity_rank", "sector_rel_momentum_3m", "sector_rel_momentum_6m"]
    member_rows = pooled.index.get_level_values("ticker").isin(names)
    pd.testing.assert_frame_equal(
        pooled.loc[member_rows, cols], base.loc[base.index.get_level_values("ticker").isin(names), cols],
        check_exact=False, rtol=0, atol=1e-12,
    )


def test_liquidity_and_sector_medians_depend_on_pool_without_members():
    """Documents the remaining dependence: with members=None (the old behaviour) extra columns move
    liquidity_rank and the sector medians. Not a failure; the pool is opt-in via members."""
    names = list(F2_SECTORS)
    data = _stock_data(names, F2_DATES, seed=11)
    data["SPY"] = _stock_data(["SPY"], F2_DATES, seed=12)["SPY"]
    base = _features(data)
    extra = _stock_data(["ETF1", "X1"], F2_DATES, seed=13)
    extra["ETF1"]["volume"] = 1e9
    extra["X1"]["adj_close"] = extra["X1"]["adj_close"] * np.linspace(1, 5, len(F2_DATES))
    polluted = _features({**data, **extra}, sectors={**F2_SECTORS, "X1": "XLK"})
    member_rows = base.index.get_level_values("ticker").isin(names)
    assert not np.allclose(
        base.loc[member_rows, "liquidity_rank"].to_numpy(),
        polluted.loc[polluted.index.get_level_values("ticker").isin(names), "liquidity_rank"].to_numpy(),
    )


# ---- data_end option of load_inputs -------------------------------------------------------------

class _FakeIngestion:
    store: dict = {}

    def __init__(self, **kwargs):
        pass

    def fetch_universe_data(self, tickers, start_date, **kwargs):
        return {t: _FakeIngestion.store[t] for t in tickers if t in _FakeIngestion.store}

    def build_all_matrices(self, data_dict):
        close = pd.DataFrame({t: df["adj_close"] for t, df in data_dict.items()}).sort_index()
        return {"adj_close": close}


def _fake_config(tickers):
    base = SimpleNamespace(
        data=SimpleNamespace(cache_dir="unused"),
        fundamentals=SimpleNamespace(provider="simulated", path="unused"),
        backtest=SimpleNamespace(start_date="2019-01-01"),
    )
    universe = SimpleNamespace(
        is_static=True,
        pit_mask_path=None,
        tickers={t: "XLK" for t in tickers},
        sector_etfs=[],
        macro_etfs=[],
        benchmark="SPY",
        vix_proxy="^VIX",
    )
    return base, universe


def test_load_inputs_data_end_truncates_prices_and_features(monkeypatch):
    names = ["S1", "S2", "S3"]
    dates = pd.bdate_range("2019-01-01", periods=300)
    _FakeIngestion.store = {**_stock_data(names, dates, seed=20), "SPY": _stock_data(["SPY"], dates, seed=21)["SPY"]}
    base, universe = _fake_config(names)
    monkeypatch.setattr(a7, "DataIngestion", _FakeIngestion)
    monkeypatch.setattr(a7, "load_config", lambda *_: (base, universe))

    full = a7.load_inputs("x", "y", [], pit_rank=False)
    cut = a7.load_inputs("x", "y", [], pit_rank=False, data_end="2019-06-28")
    assert full["prices"].index.max() > pd.Timestamp("2019-06-28")
    assert cut["prices"].index.max() <= pd.Timestamp("2019-06-28")
    assert cut["stock_features"].index.get_level_values("date").max() <= pd.Timestamp("2019-06-28")
    assert cut["vol_scores"].index.get_level_values("date").max() <= pd.Timestamp("2019-06-28")
    # rows up to the cutoff are unchanged (features are backward-looking)
    common = cut["stock_features"].index
    pd.testing.assert_frame_equal(
        cut["stock_features"], full["stock_features"].loc[common], check_exact=False, rtol=0, atol=1e-12
    )


def test_load_inputs_pit_rank_false_is_default(monkeypatch):
    names = ["S1", "S2", "S3"]
    dates = pd.bdate_range("2019-01-01", periods=120)
    _FakeIngestion.store = {**_stock_data(names, dates, seed=22), "SPY": _stock_data(["SPY"], dates, seed=23)["SPY"]}
    base, universe = _fake_config(names)
    monkeypatch.setattr(a7, "DataIngestion", _FakeIngestion)
    monkeypatch.setattr(a7, "load_config", lambda *_: (base, universe))
    default = a7.load_inputs("x", "y", [])
    explicit = a7.load_inputs("x", "y", [], pit_rank=False)
    pd.testing.assert_frame_equal(default["vol_scores"], explicit["vol_scores"], check_exact=True)
    assert default["pit_rank"] is False
