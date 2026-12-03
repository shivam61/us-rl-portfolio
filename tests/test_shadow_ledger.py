"""Tests for the forward shadow ledger (docs/phases/shadow_ledger.md).

Synthetic prices come from a seeded random walk on real NYSE sessions. The reference equivalence test loads
the read-only reference implementation from the git tag evidence/2026-12-03/spycash-primary and the cached
historical SPY/^IRX files; it is skipped if either is unavailable. Nothing here touches the network.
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

REF_TAG_PATH = "src/eval/spycash.py"
REF_TAG = "evidence/2026-12-03/spycash-primary"
REF_DATA = Path(os.environ.get(
    "SHADOW_REF_DATA",
    "/Users/shivamgupta/github/us-rl-portfolio/.claude/worktrees/agent-a554d0a6b28e69cca/runs_spycash/data",
))
CUTOFF = pd.Timestamp("2026-04-24")
TOL = 1e-9


# ----------------------------------------------------------------------------- fixtures and helpers

def _utc(*a) -> datetime:
    return datetime(*a, tzinfo=timezone.utc)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "ledger_root"
    (r / "config").mkdir(parents=True)
    shutil.copy(REPO / "shadow_ledger" / "config" / "shadow_ledger.yaml", r / "config" / "shadow_ledger.yaml")
    return r


def synth_prices(start="2024-01-02", end="2025-12-31", seed=7) -> tuple[pd.DataFrame, pd.Series]:
    sess = px.sessions(start, end)
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0004, 0.011, len(sess))
    adj = 100.0 * np.exp(np.cumsum(r))
    spy = pd.DataFrame({"adj_close": adj, "close": adj}, index=sess)
    irx = pd.Series(4.0 + 0.2 * np.sin(np.arange(len(sess)) / 20.0), index=sess)
    return spy, irx


def fill_store(root: Path, spy: pd.DataFrame, irx: pd.Series) -> None:
    px.merge_into_store(root, spy, irx)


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
    """A clock value 1 hour after the NYSE close of `session` (so that session is complete)."""
    close = px.session_close_utc(session, session).iloc[0]
    return (close + pd.Timedelta(hours=1)).to_pydatetime()


# ----------------------------------------------------------------------------- config, units, costs

def test_config_is_frozen_v1_and_tamper_is_refused(root: Path) -> None:
    cfg, h = rules.load_config(root)
    assert cfg == rules.FROZEN_V1
    assert len(h) == 64
    text = (root / "config" / "shadow_ledger.yaml").read_text()
    (root / "config" / "shadow_ledger.yaml").write_text(text.replace("exposure: 0.56", "exposure: 0.57"))
    with pytest.raises(rules.ConfigError):
        rules.load_config(root)


def test_irx_is_percent_annual_simple_daily() -> None:
    cash = rules.simulate_strategy(_tiny_days(irx=5.04), "S0", rules.FROZEN_V1["strategies"]["S0"], 10.0)
    assert cash[1]["cash_ret"] == pytest.approx(5.04 / 100.0 / 252.0, abs=1e-15)


def _tiny_days(irx: float = 4.0, n: int = 6) -> pd.DataFrame:
    idx = pd.bdate_range("2025-03-03", periods=n)
    spy = np.linspace(100.0, 101.0, n)
    df = pd.DataFrame({"spy": spy, "irx": irx, "irx_date": idx, "rebal": False, "series": np.nan}, index=idx)
    return df


def test_costs_only_on_traded_weight() -> None:
    cfg = rules.FROZEN_V1
    days = rules.with_series(_tiny_days(), cfg, "S0")
    recs = rules.simulate_strategy(days, "S0", cfg["strategies"]["S0"], 10.0)
    # S0 buys 1.0 at the first close; the fill is at close t0+1, cost 10 bps on the 1.0 traded.
    assert recs[1]["headline"]["traded"] == pytest.approx(1.0)
    assert recs[1]["headline"]["cost"] == pytest.approx(0.001)
    assert recs[2]["headline"]["traded"] == pytest.approx(0.0)
    assert recs[2]["headline"]["cost"] == pytest.approx(0.0)


def test_cost_equals_bps_times_traded_on_every_fill() -> None:
    spy, irx = synth_prices()
    days = rules.build_days(spy["adj_close"], irx, px.month_end_flags(spy.index), rules.FROZEN_V1)
    for sid in rules.MODEL_IDS:
        recs = rules.simulate_strategy(rules.with_series(days.loc["2025-01-02":], rules.FROZEN_V1, sid), sid,
                                       rules.FROZEN_V1["strategies"][sid], 10.0)
        for r in recs[1:]:
            h = r["headline"]
            assert h["cost"] == pytest.approx(10.0 / 1e4 * h["traded"], abs=1e-15)
            if h["fill"] is None:
                assert h["traded"] == 0.0


def test_epoch_start_is_nav_one_in_cash_and_no_backfill(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy, irx)
    now = after_close("2025-12-31")
    res = run_init(root, now, book_dir=None)
    assert res["start_date"] == "2025-12-31"
    lines = read(epoch_file(root))
    recs = [ln for ln in lines[1:]]
    assert {ln["date"] for ln in recs} == {"2025-12-31"}
    s0 = [ln for ln in recs if ln["strategy"] == "S0"][0]
    assert s0["nav"] == 1.0 and s0["held_weight"] == 0.0 and s0["net_ret"] is None
    assert s0["signal"] == 1.0  # signal at the start close, fill at the next close


# ----------------------------------------------------------------------------- ledger mechanics

def test_init_update_idempotent_and_verify(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    assert ledger.verify(root, after_close("2025-06-30")) == []
    fill_store(root, spy, irx)
    now = after_close("2025-12-31")
    first = run_update(root, now)
    assert first["appended_lines"] > 0
    again = run_update(root, now)
    assert again["appended_lines"] == 0
    assert ledger.verify(root, now) == []


def test_hash_chain_detects_edit(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, spy, irx)
    now = after_close("2025-12-31")
    run_update(root, now)
    path = epoch_file(root)
    lines = read(path)
    k = 30
    lines[k]["nav"] = lines[k]["nav"] + 1e-6
    write(path, lines)  # record_hash not recomputed
    probs = ledger.verify(root, now)
    assert any("record_hash does not match" in p for p in probs)


def test_verify_detects_deleted_and_reordered_records(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, spy, irx)
    now = after_close("2025-12-31")
    run_update(root, now)
    path = epoch_file(root)
    original = read(path)
    assert ledger.verify(root, now) == []

    deleted = original[:20] + original[21:]
    write(path, deleted)
    assert any("prev_hash broken" in p for p in ledger.verify(root, now))

    swapped = list(original)
    swapped[20], swapped[21] = swapped[21], swapped[20]
    write(path, swapped)
    assert any("prev_hash broken" in p for p in ledger.verify(root, now))

    write(path, original)
    assert ledger.verify(root, now) == []


def test_refuses_to_rewrite_recorded_date(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, spy, irx)
    now = after_close("2025-12-31")
    run_update(root, now)
    # a later revision of an already-recorded close (the store is append-only, so edit the file directly)
    csv = root / "prices" / "spy.csv"
    df = pd.read_csv(csv, parse_dates=["date"], index_col="date")
    d = pd.Timestamp("2025-08-15")  # inside the epoch (epoch starts 2025-06-30)
    df.loc[d, "adj_close"] = df.loc[d, "adj_close"] * 1.01
    df.to_csv(csv, float_format="%.17g")
    with pytest.raises(ledger.LedgerError, match="already recorded with different content"):
        run_update(root, now)


def test_refuses_when_config_hash_changes_until_new_epoch(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy, irx)
    now = after_close("2025-12-31")
    run_init(root, now)
    idx_path = root / "ledger" / "epochs.json"
    idx = json.loads(idx_path.read_text())
    idx[0]["config_hash"] = "0" * 64  # epoch recorded under a different rule-set hash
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
    # epoch 1 was edited above only to simulate a hash change; its header problem is expected, epoch 2 must be clean
    assert [p for p in ledger.verify(root, now) if "epoch 2" in p] == []


def test_new_epoch_resets_nav_and_labels_superseded(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, spy, irx)
    run_update(root, after_close("2025-12-31"))
    res = run_init(root, after_close("2025-12-31"), new_epoch=True)
    assert res["reason"] == "new epoch requested"
    assert res["start_date"] == "2025-12-31"
    assert ledger.verify(root, after_close("2025-12-31")) == []


def test_no_lookahead_corrupting_later_prices_leaves_earlier_records_unchanged() -> None:
    spy, irx = synth_prices()
    t = pd.Timestamp("2025-03-14")
    cfg = rules.FROZEN_V1
    base = rules.build_days(spy["adj_close"], irx, px.month_end_flags(spy.index), cfg)
    bad_adj = spy["adj_close"].copy()
    rng = np.random.default_rng(1)
    bad_adj[bad_adj.index > t] = rng.uniform(1.0, 500.0, int((bad_adj.index > t).sum()))
    corrupt = rules.build_days(bad_adj, irx, px.month_end_flags(spy.index), cfg)
    for sid in rules.MODEL_IDS:
        # series are computed on the FULL corrupted/clean frames, then cut at t: any lookahead would show here
        a = rules.simulate_strategy(rules.with_series(base, cfg, sid).loc[:t], sid, cfg["strategies"][sid], 10.0)
        b = rules.simulate_strategy(rules.with_series(corrupt, cfg, sid).loc[:t], sid, cfg["strategies"][sid], 10.0)
        assert [r["headline"] for r in a] == [r["headline"] for r in b]
        assert [r["delay0"] for r in a] == [r["delay0"] for r in b]
        assert [r["cash0"] for r in a] == [r["cash0"] for r in b]
    for sid in ("S2", "S3"):
        s = rules.with_series(base, cfg, sid)["series"].loc[t]
        s_bad = rules.with_series(corrupt, cfg, sid)["series"].loc[t]
        assert s == s_bad and not np.isnan(s)


def test_s4_unavailable_is_recorded_never_imputed(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy, irx)
    now = after_close("2025-12-31")
    run_init(root, now)
    s4 = [ln for ln in read(epoch_file(root)) if ln.get("strategy") == "S4"]
    assert len(s4) == 1
    assert s4[0]["status"] == "unavailable"
    assert "nav" not in s4[0] and "net_ret" not in s4[0]
    assert ledger.verify(root, now) == []


def test_s4_feed_outside_forbidden_tree_only(root: Path) -> None:
    with pytest.raises(PathGuardError):
        ledger.read_book_feed(str(REPO / "data" / "allocations"))


def test_verify_flags_future_records(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy, irx)
    now = after_close("2025-12-31")
    run_init(root, now)
    early = after_close("2025-12-26")
    assert any("after the last completed session" in p for p in ledger.verify(root, early))


def test_completed_session_needs_thirty_minutes_after_close() -> None:
    too_early = datetime(2026, 6, 15, 20, 10, tzinfo=timezone.utc)
    ok = datetime(2026, 6, 15, 20, 40, tzinfo=timezone.utc)
    assert len(px.completed_sessions(too_early, "2026-06-15", "2026-06-15")) == 0
    assert len(px.completed_sessions(ok, "2026-06-15", "2026-06-15")) == 1


def test_month_end_flags_use_the_calendar() -> None:
    idx = px.sessions("2026-05-01", "2026-06-30")
    flags = px.month_end_flags(idx)
    assert bool(flags.loc["2026-05-29"]) is True
    assert bool(flags.loc["2026-05-28"]) is False
    assert bool(flags.loc["2026-06-30"]) is True


# ----------------------------------------------------------------------------- path guard and CLI

def test_path_guard_refuses_production_trees_and_outside_root(root: Path) -> None:
    with pytest.raises(PathGuardError):
        assert_root_ok(REPO / "data" / "raw")
    with pytest.raises(PathGuardError):
        assert_root_ok(REPO / "data")
    with pytest.raises(PathGuardError):
        assert_root_ok(REPO / "artifacts" / "production")
    with pytest.raises(PathGuardError):
        assert_root_ok(REPO / "config")
    with pytest.raises(PathGuardError):
        safe_path(REPO / "data" / "raw" / "SPY.parquet", root)
    with pytest.raises(PathGuardError):
        safe_path(root.parent / "elsewhere.csv", root)
    assert safe_path(root / "prices" / "spy.csv", root) == (root / "prices" / "spy.csv").resolve()
    assert assert_root_ok(DEFAULT_ROOT) == DEFAULT_ROOT.resolve()


def test_cli_refuses_init_twice_and_verify_passes(root: Path, capsys) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy, irx)
    now_arg = after_close("2025-12-31").isoformat()
    assert cli.main(["init", "--root", str(root), "--now", now_arg, "--no-fetch"]) == 0
    assert cli.main(["init", "--root", str(root), "--now", now_arg, "--no-fetch"]) == 2
    assert cli.main(["verify", "--root", str(root), "--now", now_arg]) == 0
    assert cli.main(["init", "--root", str(REPO / "data" / "raw"), "--no-fetch"]) == 2
    assert cli.main(["report", "--root", str(root), "--now", now_arg]) == 0
    assert "DESCRIPTIVE ONLY" in capsys.readouterr().out


def test_cli_fetch_path_writes_only_the_ledger_store(root: Path, monkeypatch, capsys) -> None:
    """The CLI fetches through prices.fetch_yahoo (mocked here, no network) and writes only under the root."""
    spy, irx = synth_prices()
    calls = []

    def fake_fetch(symbol, start, end):
        calls.append(symbol)
        if symbol == "SPY":
            return pd.DataFrame({"close": spy["close"], "adj_close": spy["adj_close"]})
        return pd.DataFrame({"close": irx})

    monkeypatch.setattr(px, "fetch_yahoo", fake_fetch)
    now_arg = after_close("2025-12-31").isoformat()
    assert cli.main(["init", "--root", str(root), "--now", now_arg]) == 0
    assert calls == ["SPY", "^IRX"]
    assert (root / "prices" / "spy.csv").exists() and (root / "prices" / "irx.csv").exists()
    assert "prices:" in capsys.readouterr().out
    assert cli.main(["verify", "--root", str(root), "--now", now_arg]) == 0


def test_report_is_descriptive_and_flags_no_decision(root: Path) -> None:
    spy, irx = synth_prices()
    fill_store(root, spy.loc[:"2025-06-30"], irx.loc[:"2025-06-30"])
    run_init(root, after_close("2025-06-30"))
    fill_store(root, spy, irx)
    run_update(root, after_close("2025-12-31"))
    text = metrics.report_text(root)
    assert "DESCRIPTIVE ONLY" in text
    assert "S1b" in text and "S4" in text and "static SPY+T-bill" in text
    assert "no completed returns yet" not in text


# ----------------------------------------------------------------------------- reference equivalence

def _load_reference(monkeypatch, tmp_path: Path) -> types.ModuleType:
    if not REF_DATA.exists():
        pytest.skip(f"reference data not found at {REF_DATA}")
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


def _historical() -> tuple[pd.Series, pd.Series]:
    spy_df = pd.read_parquet(REF_DATA / "spy_yf_full.parquet")
    irx_df = pd.read_parquet(REF_DATA / "irx_yf.parquet")
    adj = spy_df["Adj Close"].astype(float)
    adj.index = pd.to_datetime(adj.index)
    adj = adj[~adj.index.duplicated()].sort_index()
    adj = adj[adj.index <= CUTOFF].dropna()
    irx = irx_df["Close"].astype(float)
    irx.index = pd.to_datetime(irx.index)
    irx = irx[~irx.index.duplicated()].sort_index()
    irx = irx[irx.index <= CUTOFF]
    return adj, irx


def _ours(recs: list[dict], key: str) -> pd.Series:
    return pd.Series([r[key]["net"] for r in recs], index=[pd.Timestamp(r["date"]) for r in recs]).dropna()


@pytest.mark.parametrize("sid,ref_kind,params,e", [("S0", "V0", {}, 1.0), ("S1b", "V1", {"e": 0.56}, 0.56)])
def test_equivalence_v0_v1_headline_and_zero_cash(monkeypatch, tmp_path, sid, ref_kind, params, e) -> None:
    ref = _load_reference(monkeypatch, tmp_path)
    adj, irx = _historical()
    cfg = rules.FROZEN_V1
    days = rules.build_days(adj, irx, px.month_end_flags(adj.index), cfg)
    entry = 10.0 / 1e4 * e
    # Reference convention: the book is held from close 0 and the entry cost is charged on day 1. The ledger
    # starts in cash, so the equivalence harness seeds the book at close 0 (mode 'seeded') and removes the
    # entry cost from day 1 in the reference-side comparison (see docs/phases/shadow_ledger.md notes).
    d = rules.with_series(days, cfg, sid)
    recs = rules.simulate_strategy(d, sid, cfg["strategies"][sid], 10.0, mode="seeded", seed_held=e)
    head = _ours(recs, "headline")
    r_ref = ref.run_candidate(adj, ref_kind, cash_yield=irx, cost_bps=10.0, delay=1, **params)["net"]
    head.iloc[0] = head.iloc[0] - entry
    common = r_ref.index.intersection(head.index)
    assert len(common) > 8000
    assert float((head.loc[common] - r_ref.loc[common]).abs().max()) <= TOL
    z = _ours(recs, "cash0")
    z.iloc[0] = z.iloc[0] - entry
    r_zero = ref.run_candidate(adj, ref_kind, cash_yield=None, cost_bps=10.0, delay=1, **params)["net"]
    assert float((z.loc[common] - r_zero.loc[common]).abs().max()) <= TOL


@pytest.mark.parametrize("sid,ref_kind", [("S2", "V2"), ("S3", "V3")])
def test_equivalence_v2_v3_from_a_month_end_inside_the_reference(monkeypatch, tmp_path, sid, ref_kind) -> None:
    ref = _load_reference(monkeypatch, tmp_path)
    adj, irx = _historical()
    cfg = rules.FROZEN_V1
    days = rules.build_days(adj, irx, px.month_end_flags(adj.index), cfg)
    t0 = pd.Timestamp("1995-01-31")  # a month-end at which the reference is already invested
    for cash_on, key, ref_cash in [(True, "headline", irx), (False, "cash0", None)]:
        r = ref.run_candidate(adj, ref_kind, cash_yield=ref_cash, cost_bps=10.0, delay=1)
        seed = float(r["expo"].loc[r["expo"].index[r["expo"].index.get_loc(t0) + 1]])
        d = rules.with_series(days, cfg, sid).loc[t0:]
        recs = rules.simulate_strategy(d, sid, cfg["strategies"][sid], 10.0, mode="seeded_pending", seed_held=seed)
        ours = _ours(recs, key)
        ours = ours[ours.index > t0]
        rn = r["net"][r["net"].index > t0]
        common = rn.index.intersection(ours.index)
        assert len(common) > 7000
        assert float((ours.loc[common] - rn.loc[common]).abs().max()) <= TOL, (sid, key, cash_on)
