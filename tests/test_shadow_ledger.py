"""Tests for the forward shadow ledger (docs/phases/shadow_ledger.md).

SPY total return is built from the unadjusted close and point-in-time dividend facts (see src/shadow/prices.py).
Historical checks use the cached reference SPY/^IRX files (runs_spycash, read-only). Dividends for those checks are
implied from the reference adjusted series: d_t = close_{t-1} - close_t * adj_{t-1} / adj_t on ex-dates. The
'exact oracle' is the total-return series close_t / (close_{t-1} - d_t) - 1 that those dividends define; the
reference's own adjusted series carries ~1e-6 rounding per day, which is measured and reported separately.
The reference implementation is loaded from the git tag evidence/2026-12-03/spycash-primary; tests skip if the tag
or the data are missing. Nothing touches the network.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

REPO = Path(__file__).resolve().parents[1]
for _p in (REPO, REPO / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from src.shadow import ledger, metrics, prices as px, rules  # noqa: E402
from src.shadow.paths import DEFAULT_ROOT, PathGuardError, assert_root_ok, safe_path  # noqa: E402
import shadow_ledger as cli  # noqa: E402

REF_TAG = "evidence/2026-12-03/spycash-primary"
REF_TAG_PATH = "src/eval/spycash.py"
REF_DATA = Path(os.environ.get(
    "SHADOW_REF_DATA",
    "/Users/shivamgupta/github/us-rl-portfolio/.claude/worktrees/agent-a554d0a6b28e69cca/runs_spycash/data",
))
CUTOFF = pd.Timestamp("2026-04-24")
TOL = 1e-9
RAW_SOURCE_TOL = 1e-5  # the reference's raw adjusted series is rounded; see test_raw_source_gap_is_rounding_only


def _utc(*a) -> datetime:
    return datetime(*a, tzinfo=timezone.utc)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "ledger_root"
    (r / "config").mkdir(parents=True)
    shutil.copy(REPO / "shadow_ledger" / "config" / "shadow_ledger.yaml", r / "config" / "shadow_ledger.yaml")
    return r


def synth_prices(start="2024-01-02", end="2025-12-31", seed=7) -> tuple[pd.Series, pd.Series]:
    sess = px.sessions(start, end)
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0004, 0.011, len(sess))
    close = pd.Series(100.0 * np.exp(np.cumsum(r)), index=sess, name="close")
    irx = pd.Series(4.0 + 0.2 * np.sin(np.arange(len(sess)) / 20.0), index=sess)
    return close, irx


def fill_store(root: Path, close: pd.Series, irx: pd.Series, divs: pd.Series | None = None,
               observed_on=None, history: bool = True) -> dict:
    divs = pd.Series(dtype=float) if divs is None else divs
    obs = pd.Timestamp(observed_on) if observed_on is not None else close.index.max()
    return px.merge_into_store(root, close, divs, irx, obs, history)


def run_init(root: Path, now: datetime, **kw) -> dict:
    cfg, h = rules.load_config(root)
    return ledger.init_epoch(root, cfg, h, now, **kw)


def run_update(root: Path, now: datetime) -> dict:
    cfg, h = rules.load_config(root)
    return ledger.update_epoch(root, cfg, h, now)


def epoch_file(root: Path, n: int = 1) -> Path:
    return root / "ledger" / f"epoch_{n:03d}.jsonl"


def read(path: Path) -> list[dict]:
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]


def write(path: Path, lines: list[dict]) -> None:
    path.write_text("".join(json.dumps(x, sort_keys=True, separators=(",", ":")) + "\n" for x in lines),
                    encoding="utf-8")


def after_close(session: str) -> datetime:
    close = px.session_close_utc(session, session).iloc[0]
    return (close + pd.Timedelta(hours=1)).to_pydatetime()


def _days_from(close: pd.Series, irx: pd.Series, divs: pd.Series | None = None) -> pd.DataFrame:
    cfg = rules.FROZEN_V1
    div_full = pd.Series(0.0, index=close.index) if divs is None else divs.reindex(close.index).fillna(0.0)
    return rules.build_days(close, div_full, irx, px.month_end_flags(close.index), cfg)


def _tiny_days(irx: float = 4.0, n: int = 6) -> pd.DataFrame:
    idx = pd.bdate_range("2025-03-03", periods=n)
    close = pd.Series(np.linspace(100.0, 101.0, n), index=idx)
    days = _days_from(close, pd.Series(irx, index=idx))
    days["series"] = np.nan
    return days


# ----------------------------------------------------------------------------- historical data

def _historical():
    """Reference close, implied ex-date dividends, ^IRX, exact total-return oracle, raw adjusted series."""
    if not REF_DATA.exists():
        pytest.skip(f"reference data not found at {REF_DATA}")
    spy_df = pd.read_parquet(REF_DATA / "spy_yf_full.parquet")
    irx_df = pd.read_parquet(REF_DATA / "irx_yf.parquet")

    def clean(s):
        s = s.astype(float)
        s.index = pd.to_datetime(s.index)
        s = s[~s.index.duplicated()].sort_index()
        return s[s.index <= CUTOFF]

    close = clean(spy_df["Close"]).dropna()
    raw = clean(spy_df["Adj Close"]).reindex(close.index)
    irx = clean(irx_df["Close"])
    d = close.shift(1) - close * raw.shift(1) / raw
    divs = d[d > 0.01].dropna()  # SPY cash dividends; non-ex noise is ~1e-4 dollars
    div_full = divs.reindex(close.index).fillna(0.0)
    oracle_ret = close / (close.shift(1) - div_full) - 1.0
    adj_exact = (1.0 + oracle_ret.fillna(0.0)).cumprod()
    return close, divs, irx, adj_exact, raw


def _ref_module(monkeypatch, tmp_path: Path):
    proc = subprocess.run(["git", "-C", str(REPO), "show", f"{REF_TAG}:{REF_TAG_PATH}"],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        pytest.skip(f"reference tag {REF_TAG} not available")
    boot = types.ModuleType("src.eval.bootstrap")
    boot.monthly_returns = lambda s: s
    monkeypatch.setitem(sys.modules, "src.eval.bootstrap", boot)
    path = tmp_path / "spycash_reference.py"
    path.write_text(proc.stdout, encoding="utf-8")
    import importlib.util

    spec = importlib.util.spec_from_file_location("shadow_test_reference_spycash", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ours(recs: list[dict], key: str) -> pd.Series:
    return pd.Series([r[key]["net"] for r in recs], index=[pd.Timestamp(r["date"]) for r in recs]).dropna()


# ----------------------------------------------------------------------------- config, units, costs

def test_config_is_frozen_v1_and_tamper_is_refused(root: Path) -> None:
    cfg, h = rules.load_config(root)
    assert cfg == rules.FROZEN_V1 and len(h) == 64
    p = root / "config" / "shadow_ledger.yaml"
    p.write_text(p.read_text().replace("exposure: 0.56", "exposure: 0.57"))
    with pytest.raises(rules.ConfigError):
        rules.load_config(root)


def test_irx_is_percent_annual_simple_daily() -> None:
    days = _tiny_days(irx=5.04)
    recs = rules.simulate_strategy(days, "S0", rules.FROZEN_V1["strategies"]["S0"], 10.0)
    assert recs[1]["cash_ret"] == pytest.approx(5.04 / 100.0 / 252.0, abs=1e-15)


def test_costs_only_on_traded_weight() -> None:
    cfg = rules.FROZEN_V1
    recs = rules.simulate_strategy(rules.with_series(_tiny_days(), cfg, "S0"), "S0",
                                   cfg["strategies"]["S0"], 10.0)
    assert recs[1]["headline"]["traded"] == pytest.approx(1.0)
    assert recs[1]["headline"]["cost"] == pytest.approx(0.001)
    assert recs[2]["headline"]["traded"] == pytest.approx(0.0)
    assert recs[2]["headline"]["cost"] == pytest.approx(0.0)


def test_cost_equals_bps_times_traded_on_every_fill() -> None:
    close, irx = synth_prices()
    days = _days_from(close, irx)
    for sid in rules.MODEL_IDS:
        recs = rules.simulate_strategy(rules.with_series(days.loc["2025-01-02":], rules.FROZEN_V1, sid), sid,
                                       rules.FROZEN_V1["strategies"][sid], 10.0)
        for r in recs[1:]:
            h = r["headline"]
            assert h["cost"] == pytest.approx(10.0 / 1e4 * h["traded"], abs=1e-15)
            if h["fill"] is None:
                assert h["traded"] == 0.0


def test_epoch_start_is_nav_one_in_cash_and_no_backfill(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close, irx)
    res = run_init(root, after_close("2025-12-31"))
    assert res["start_date"] == "2025-12-31"
    recs = read(epoch_file(root))[1:]
    assert {ln["date"] for ln in recs} == {"2025-12-31"}
    s0 = [ln for ln in recs if ln["strategy"] == "S0"][0]
    assert s0["nav"] == 1.0 and s0["held_weight"] == 0.0 and s0["net_ret"] is None
    assert s0["signal"] == 1.0
    assert "spy_adj_close" not in s0 and s0["spy_close"] == pytest.approx(float(close.iloc[-1]))


# ----------------------------------------------------------------------------- ledger mechanics

def test_init_update_idempotent_and_verify(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    assert ledger.verify(root, after_close("2025-06-30")) == []
    fill_store(root, close, irx)
    now = after_close("2025-12-31")
    assert run_update(root, now)["appended_lines"] > 0
    assert run_update(root, now)["appended_lines"] == 0
    assert ledger.verify(root, now) == []


def test_hash_chain_detects_edit(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, close, irx)
    now = after_close("2025-12-31")
    run_update(root, now)
    lines = read(epoch_file(root))
    lines[30]["nav"] = lines[30]["nav"] + 1e-6
    write(epoch_file(root), lines)
    assert any("record_hash does not match" in p for p in ledger.verify(root, now))


def test_verify_detects_deleted_and_reordered_records(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, close, irx)
    now = after_close("2025-12-31")
    run_update(root, now)
    path = epoch_file(root)
    original = read(path)
    assert ledger.verify(root, now) == []
    write(path, original[:20] + original[21:])
    assert any("prev_hash broken" in p for p in ledger.verify(root, now))
    swapped = list(original)
    swapped[20], swapped[21] = swapped[21], swapped[20]
    write(path, swapped)
    assert any("prev_hash broken" in p for p in ledger.verify(root, now))
    write(path, original)
    assert ledger.verify(root, now) == []


def test_refuses_to_rewrite_recorded_date(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, close, irx)
    run_update(root, after_close("2025-12-31"))
    csv = root / "prices" / "spy.csv"
    df = pd.read_csv(csv, parse_dates=["date"], index_col="date")
    d = pd.Timestamp("2025-08-15")  # inside the epoch
    df.loc[d, "close"] = df.loc[d, "close"] * 1.01
    df.to_csv(csv, float_format="%.17g")
    with pytest.raises(ledger.LedgerError, match="already recorded with different content"):
        run_update(root, after_close("2025-12-31"))


def test_refuses_when_config_hash_changes_until_new_epoch(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close, irx)
    now = after_close("2025-12-31")
    run_init(root, now)
    idx_path = root / "ledger" / "epochs.json"
    idx = json.loads(idx_path.read_text())
    idx[0]["config_hash"] = "0" * 64
    idx_path.write_text(json.dumps(idx))
    with pytest.raises(ledger.LedgerError, match="config hash differs"):
        run_update(root, now)
    with pytest.raises(ledger.LedgerError, match="is active"):
        run_init(root, now)
    res = run_init(root, now, new_epoch=True)
    assert res["epoch"] == 2 and res["superseded"] == 1 and res["reason"] == "config hash changed"
    idx = json.loads(idx_path.read_text())
    assert [e["status"] for e in idx] == ["superseded", "active"]
    assert idx[1]["start_date"] == "2025-12-31"
    new_s0 = [ln for ln in read(epoch_file(root, 2)) if ln.get("strategy") == "S0"][0]
    assert new_s0["nav"] == 1.0
    # epoch 1's header was edited above to simulate the hash change; epoch 2 must be clean
    assert [p for p in ledger.verify(root, now) if "epoch 2" in p] == []


def test_new_epoch_resets_nav_and_labels_superseded(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, close, irx)
    run_update(root, after_close("2025-12-31"))
    res = run_init(root, after_close("2025-12-31"), new_epoch=True)
    assert res["reason"] == "new epoch requested" and res["start_date"] == "2025-12-31"
    assert ledger.verify(root, after_close("2025-12-31")) == []


def test_no_lookahead_corrupting_later_prices_leaves_earlier_records_unchanged() -> None:
    close, irx = synth_prices()
    t = pd.Timestamp("2025-03-14")
    cfg = rules.FROZEN_V1
    base = _days_from(close, irx)
    bad = close.copy()
    rng = np.random.default_rng(1)
    bad[bad.index > t] = rng.uniform(1.0, 500.0, int((bad.index > t).sum()))
    corrupt = _days_from(bad, irx)
    for sid in rules.MODEL_IDS:
        a = rules.simulate_strategy(rules.with_series(base, cfg, sid).loc[:t], sid, cfg["strategies"][sid], 10.0)
        b = rules.simulate_strategy(rules.with_series(corrupt, cfg, sid).loc[:t], sid, cfg["strategies"][sid], 10.0)
        assert [r["headline"] for r in a] == [r["headline"] for r in b]
        assert [r["delay0"] for r in a] == [r["delay0"] for r in b]
        assert [r["cash0"] for r in a] == [r["cash0"] for r in b]
    for sid in ("S2", "S3"):
        s = rules.with_series(base, cfg, sid)["series"].loc[t]
        assert s == rules.with_series(corrupt, cfg, sid)["series"].loc[t] and not np.isnan(s)


def test_s4_unavailable_is_recorded_never_imputed(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close, irx)
    now = after_close("2025-12-31")
    run_init(root, now)
    s4 = [ln for ln in read(epoch_file(root)) if ln.get("strategy") == "S4"]
    assert len(s4) == 1 and s4[0]["status"] == "unavailable"
    assert "nav" not in s4[0] and "net_ret" not in s4[0]
    assert ledger.verify(root, now) == []


def test_s4_feed_outside_forbidden_tree_only() -> None:
    with pytest.raises(PathGuardError):
        ledger.read_book_feed(str(REPO / "data" / "allocations"))


def test_verify_flags_future_records(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close, irx)
    now = after_close("2025-12-31")
    run_init(root, now)
    assert any("after the last completed session" in p for p in ledger.verify(root, after_close("2025-12-26")))


def test_completed_session_needs_thirty_minutes_after_close() -> None:
    too_early = datetime(2026, 6, 15, 20, 10, tzinfo=timezone.utc)
    ok = datetime(2026, 6, 15, 20, 40, tzinfo=timezone.utc)
    assert len(px.completed_sessions(too_early, "2026-06-15", "2026-06-15")) == 0
    assert len(px.completed_sessions(ok, "2026-06-15", "2026-06-15")) == 1


def test_month_end_flags_use_the_calendar() -> None:
    flags = px.month_end_flags(px.sessions("2026-05-01", "2026-06-30"))
    assert bool(flags.loc["2026-05-29"]) is True
    assert bool(flags.loc["2026-05-28"]) is False
    assert bool(flags.loc["2026-06-30"]) is True


# ----------------------------------------------------------------------------- dividends

def _yf_style_adj(close: pd.Series, known: dict, asof: pd.Timestamp) -> pd.Series:
    """What a yfinance-style adjusted close shows at `asof`: every earlier close scaled by the dividends known by then."""
    c = close[close.index <= asof]
    factor = pd.Series(1.0, index=c.index)
    for ex, amt in known.items():
        if ex > asof or ex not in c.index:
            continue
        p = c.index.get_loc(ex)
        factor.iloc[:p] *= 1.0 - amt / c.iloc[p - 1]
    return c * factor


def _assert_total_return(got: pd.Series, oracle: pd.Series, ex_days: list, label: str) -> float:
    common = got.index.intersection(oracle.index)
    assert len(common) > 0
    diff = (got.loc[common] - oracle.loc[common]).abs()
    assert float(diff.max()) <= TOL, f"{label}: max abs diff {diff.max():.3e}"
    ex_in = [d for d in ex_days if d in common]
    if ex_in:
        assert float(diff.loc[ex_in].max()) <= TOL, f"{label}: ex-day diff {diff.loc[ex_in].max():.3e}"
    return float(diff.max())


def test_replay_growing_store_total_return_matches_oracle_every_step(tmp_path: Path) -> None:
    """Store grows one session at a time through 2019 (quarterly ex-dates). After every step the point-in-time
    total return of every stored day must equal the exact oracle, including on each ex-dividend day."""
    close, divs, irx, oracle_adj, _ = _historical()
    oracle_ret = oracle_adj.pct_change()
    root = tmp_path / "replay"
    pre = close.loc[:"2018-12-31"]
    fill_store(root, pre, irx.loc[:"2018-12-31"], divs.loc[:"2018-12-31"])
    sess = close.loc["2019-01-02":"2019-12-31"].index
    ex_in_2019 = [d for d in divs.index if pd.Timestamp("2019-01-01") <= d <= pd.Timestamp("2019-12-31")]
    assert len(ex_in_2019) >= 3
    seen_ex = 0
    for day in sess:
        fill_store(root, close.loc[[day]], irx.loc[[day]],
                   divs.loc[[day]] if day in divs.index else None, observed_on=day, history=False)
        seen_ex += day in divs.index
        tr = px.total_return_inputs(px.load_store(root), day)
        got = tr.spy_ret.loc[pd.Timestamp("2019-01-02"):day]
        _assert_total_return(got, oracle_ret, ex_in_2019, f"replay@{day.date()}")
    assert seen_ex == len(ex_in_2019)


def test_frozen_adjusted_close_fails_the_replay(tmp_path: Path) -> None:
    """The old behaviour (store the adjusted close as first seen, never revised) must fail the same check."""
    close, divs, irx, oracle_adj, _ = _historical()
    oracle_ret = oracle_adj.pct_change()
    sess = close.loc["2019-01-02":"2019-12-31"].index
    ex_in_2019 = [d for d in divs.index if pd.Timestamp("2019-01-01") <= d <= pd.Timestamp("2019-12-31")]
    frozen = {}
    base_day = close.index[close.index.get_loc(sess[0]) - 1]
    frozen[base_day] = _yf_style_adj(close, {e: divs[e] for e in divs.index if e <= base_day}, base_day).iloc[-1]
    for day in sess:
        known = {e: divs[e] for e in divs.index if e <= day}
        frozen[day] = _yf_style_adj(close, known, day).iloc[-1]  # stored once, never revised
    stored = pd.Series(frozen).sort_index()
    frozen_ret = stored.pct_change().loc[sess]
    with pytest.raises(AssertionError):
        _assert_total_return(frozen_ret, oracle_ret, ex_in_2019, "frozen adj_close")
    # the diagnostic that the bug is what we think: frozen returns lose the dividend on each ex-day
    lost = (oracle_ret.loc[ex_in_2019] - frozen_ret.loc[ex_in_2019]).abs()
    assert float(lost.min()) > 1e-3


def test_late_dividend_is_credited_on_observation_day_and_never_rewrites(root: Path) -> None:
    close, divs, irx, _, _ = _historical()
    ex = next(d for d in divs.index if pd.Timestamp("2019-03-01") <= d <= pd.Timestamp("2019-03-31"))
    amt = float(divs.loc[ex])
    p = close.index.get_loc(ex)
    prev = close.index[p - 1]
    obs = close.index[p + 3]  # fact published three sessions after the ex-date
    start = close.index[p - 8]
    cfg, h = rules.load_config(root)
    fill_store(root, close.loc[:start], irx.loc[:start], history=True)
    run_init(root, after_close(start.strftime("%Y-%m-%d")))
    fill_store(root, close.loc[close.index[p - 7]:ex], irx.loc[close.index[p - 7]:ex],
               None, observed_on=ex, history=False)
    run_update(root, after_close(ex.strftime("%Y-%m-%d")))
    before = read(epoch_file(root))
    fill_store(root, close.loc[close.index[p + 1]:obs], irx.loc[close.index[p + 1]:obs],
               divs.loc[[ex]], observed_on=obs, history=False)
    res = run_update(root, after_close(obs.strftime("%Y-%m-%d")))
    assert res["appended_lines"] > 0
    after = read(epoch_file(root))
    # 1. no earlier line was rewritten: the old file is a prefix of the new one
    assert after[: len(before)] == before
    # 2. the ex-date return stayed price-only (the dividend was not known that day)
    ex_s0 = [ln for ln in after if ln.get("strategy") == "S0" and ln.get("date") == ex.date().isoformat()][0]
    assert ex_s0["spy_dividend"] == 0.0
    assert ex_s0["spy_ret"] == pytest.approx(float(close.loc[ex] / close.loc[prev] - 1.0), abs=1e-15)
    # 3. the credit lands on the observation day, flagged with the original ex-date, and is priced correctly
    obs_s0 = [ln for ln in after if ln.get("strategy") == "S0" and ln.get("date") == obs.date().isoformat()][0]
    assert len(obs_s0["late_dividends"]) == 1
    assert obs_s0["late_dividends"][0]["ex_date"] == ex.date().isoformat()
    assert obs_s0["late_dividends"][0]["dividend"] == pytest.approx(amt, abs=1e-15)
    held_prev = [ln for ln in after if ln.get("strategy") == "S0" and ln.get("date") == prev.date().isoformat()][0]
    assert held_prev["held_weight"] == pytest.approx(1.0)
    assert obs_s0["late_credit"] == pytest.approx(held_prev["held_weight"] * amt / (float(close.loc[prev]) - amt))
    assert obs_s0["net_ret"] == pytest.approx(obs_s0["gross_ret"] + obs_s0["late_credit"] - obs_s0["cost"], abs=1e-15)
    assert ledger.verify(root, after_close(obs.strftime("%Y-%m-%d"))) == []
    # 4. updating again with nothing new is a no-op
    assert run_update(root, after_close(obs.strftime("%Y-%m-%d")))["appended_lines"] == 0


def test_raw_source_gap_is_rounding_only() -> None:
    """The reference's raw adjusted series differs from the exact oracle only by rounding (documented, not a tolerance
    loosening of the exact checks). The max daily gap is reported; it must stay at rounding scale."""
    close, divs, irx, oracle_adj, raw = _historical()
    gap = (raw.pct_change() - oracle_adj.pct_change()).abs().dropna()
    ex = divs.index
    assert float(gap.loc[ex].max()) < RAW_SOURCE_TOL
    assert float(gap.max()) < RAW_SOURCE_TOL, f"raw source gap {gap.max():.3e}"


# ----------------------------------------------------------------------------- path guard and CLI

def test_path_guard_refuses_production_trees_and_outside_root(root: Path) -> None:
    for bad in (REPO / "data" / "raw", REPO / "data", REPO / "artifacts" / "production", REPO / "config"):
        with pytest.raises(PathGuardError):
            assert_root_ok(bad)
    with pytest.raises(PathGuardError):
        safe_path(REPO / "data" / "raw" / "SPY.parquet", root)
    with pytest.raises(PathGuardError):
        safe_path(root.parent / "elsewhere.csv", root)
    assert safe_path(root / "prices" / "spy.csv", root) == (root / "prices" / "spy.csv").resolve()
    assert assert_root_ok(DEFAULT_ROOT) == DEFAULT_ROOT.resolve()


def test_cli_refuses_init_twice_and_verify_passes(root: Path, capsys) -> None:
    close, irx = synth_prices()
    fill_store(root, close, irx)
    now_arg = after_close("2025-12-31").isoformat()
    assert cli.main(["init", "--root", str(root), "--now", now_arg, "--no-fetch"]) == 0
    assert cli.main(["init", "--root", str(root), "--now", now_arg, "--no-fetch"]) == 2
    assert cli.main(["verify", "--root", str(root), "--now", now_arg]) == 0
    assert cli.main(["init", "--root", str(REPO / "data" / "raw"), "--no-fetch"]) == 2
    assert cli.main(["report", "--root", str(root), "--now", now_arg]) == 0
    assert "DESCRIPTIVE ONLY" in capsys.readouterr().out


def test_cli_fetch_path_writes_only_the_ledger_store(root: Path, monkeypatch, capsys) -> None:
    """The CLI fetches through prices.fetch_yahoo (mocked, no network) and writes only under the root."""
    close, irx = synth_prices()
    calls = []

    def fake_fetch(symbol, start, end, actions=False):
        calls.append((symbol, actions))
        if symbol == "SPY":
            return pd.DataFrame({"close": close, "dividend": 0.0})
        return pd.DataFrame({"close": irx})

    monkeypatch.setattr(px, "fetch_yahoo", fake_fetch)
    now_arg = after_close("2025-12-31").isoformat()
    assert cli.main(["init", "--root", str(root), "--now", now_arg]) == 0
    assert calls == [("SPY", True), ("^IRX", False)]
    assert (root / "prices" / "spy.csv").exists() and (root / "prices" / "spy_dividends.csv").exists()
    assert "prices:" in capsys.readouterr().out
    assert cli.main(["verify", "--root", str(root), "--now", now_arg]) == 0


def test_fetch_drops_partial_bar_for_today(root: Path, monkeypatch) -> None:
    """At 15:00 UTC on 2026-01-06 the NYSE session is still open: its bar must not be stored (append-only store)."""
    close, irx = synth_prices("2025-12-01", "2026-01-06")
    assert pd.Timestamp("2026-01-06") in close.index

    def fake_fetch(symbol, start, end, actions=False):
        if symbol == "SPY":
            return pd.DataFrame({"close": close, "dividend": 0.0})
        return pd.DataFrame({"close": irx})

    monkeypatch.setattr(px, "fetch_yahoo", fake_fetch)
    px.fetch_into_store(root, datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc))
    assert px.load_store(root).close.index.max() == pd.Timestamp("2026-01-05")


def test_report_is_descriptive_and_flags_no_decision(root: Path) -> None:
    close, irx = synth_prices()
    fill_store(root, close.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, close, irx)
    run_update(root, after_close("2025-12-31"))
    text = metrics.report_text(root)
    assert "DESCRIPTIVE ONLY" in text
    assert "S1b" in text and "S4" in text and "static SPY+T-bill" in text
    assert "no completed returns yet" not in text


# ----------------------------------------------------------------------------- reference equivalence

def _seed_at(ref_run: dict, t0: pd.Timestamp, delay: int, cash_r: pd.Series | None) -> float:
    """Reference SPY weight on the path just before the start fill at close t0 (the state the ledger's
    start-signal logic needs). delay1: weight after the t0 close (no fill at t0). delay0: pre-fill drifted weight."""
    expo = ref_run["expo"]
    nxt = expo.index[expo.index.get_loc(t0) + 1]
    if delay == 1:
        return float(expo.loc[nxt])
    H = float(expo.loc[t0])
    r = float(ref_run["_ret"].loc[t0])
    c = float(cash_r.loc[t0]) if cash_r is not None else 0.0
    gross = H * r + (1.0 - H) * c
    return H * (1.0 + r) / (1.0 + gross)


@pytest.mark.parametrize("sid,ref_kind,params,e", [("S0", "V0", {}, 1.0), ("S1b", "V1", {"e": 0.56}, 0.56)])
def test_equivalence_v0_v1_headline_and_zero_cash(monkeypatch, tmp_path, sid, ref_kind, params, e) -> None:
    ref = _ref_module(monkeypatch, tmp_path)
    close, divs, irx, adj_exact, _ = _historical()
    cfg = rules.FROZEN_V1
    div_full = divs.reindex(close.index).fillna(0.0)
    days = rules.build_days(close, div_full, irx, px.month_end_flags(close.index), cfg)
    entry = 10.0 / 1e4 * e
    recs = rules.simulate_strategy(rules.with_series(days, cfg, sid), sid, cfg["strategies"][sid], 10.0,
                                   mode="seeded", seed_held=e)
    head = _ours(recs, "headline")
    head.iloc[0] = head.iloc[0] - entry  # reference charges the entry cost on day 1; ours at the first fill
    r_ref = ref.run_candidate(adj_exact, ref_kind, cash_yield=irx, cost_bps=10.0, delay=1, **params)["net"]
    common = r_ref.index.intersection(head.index)
    assert len(common) > 8000
    assert float((head.loc[common] - r_ref.loc[common]).abs().max()) <= TOL
    z = _ours(recs, "cash0")
    z.iloc[0] = z.iloc[0] - entry
    r_zero = ref.run_candidate(adj_exact, ref_kind, cash_yield=None, cost_bps=10.0, delay=1, **params)["net"]
    assert float((z.loc[common] - r_zero.loc[common]).abs().max()) <= TOL


@pytest.mark.parametrize("sid,ref_kind", [("S2", "V2"), ("S3", "V3")])
def test_equivalence_v2_v3_headline_zero_cash_and_delay0(monkeypatch, tmp_path, sid, ref_kind) -> None:
    ref = _ref_module(monkeypatch, tmp_path)
    close, divs, irx, adj_exact, _ = _historical()
    cfg = rules.FROZEN_V1
    div_full = divs.reindex(close.index).fillna(0.0)
    days = rules.build_days(close, div_full, irx, px.month_end_flags(close.index), cfg)
    t0 = pd.Timestamp("1995-01-31")  # a month-end at which the reference is already invested
    ds = rules.with_series(days, cfg, sid).loc[t0:]
    cash_r = pd.Series(ref.daily_cash_return(irx, adj_exact.index), index=adj_exact.index)
    for key, delay, cash_ref in [("headline", 1, irx), ("cash0", 1, None), ("delay0", 0, irx)]:
        r = ref.run_candidate(adj_exact, ref_kind, cash_yield=cash_ref, cost_bps=10.0, delay=delay)
        r["_ret"] = adj_exact.pct_change().fillna(0.0)
        seed = _seed_at(r, t0, delay, cash_r if cash_ref is not None else None)
        recs = rules.simulate_strategy(ds, sid, cfg["strategies"][sid], 10.0, mode="seeded_pending", seed_held=seed)
        ours = _ours(recs, key)
        ours = ours[ours.index > t0]
        rn = r["net"][r["net"].index > t0]
        if key == "delay0":
            # ARTIFACT: the reference marks its last data row (2026-04-24) as a month-end and fills it at that close;
            # the calendar does not (the next session is after the cutoff). Compare up to the day before.
            cut = pd.Timestamp("2026-04-23")
            ours, rn = ours[ours.index <= cut], rn[rn.index <= cut]
        common = rn.index.intersection(ours.index)
        assert len(common) > 7000
        assert float((ours.loc[common] - rn.loc[common]).abs().max()) <= TOL, (sid, key)
