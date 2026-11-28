"""WP6 idempotency: decision and slippage writers upsert on (journey, as_of).

All file I/O goes to pytest tmp_path. Nothing is written under data/.
"""
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from src.rl.audit_trail import append_decision, migrate_add_journey, query_decisions

_LOG_FILLS_PATH = Path(__file__).resolve().parents[1] / "scripts" / "log_paper_fills.py"


def _load_log_paper_fills():
    spec = importlib.util.spec_from_file_location("log_paper_fills", _LOG_FILLS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _allocation(as_of: str, equity_frac: float = 0.6) -> dict:
    return {
        "as_of_date": as_of,
        "mode": "b5_only",
        "is_rebalance": True,
        "equity_frac": equity_frac,
        "trend_frac": 0.2,
        "cash_frac": 1.0 - equity_frac - 0.2,
        "stress_score": 0.1,
        "spy_trend_positive": True,
        "nav": 100000.0,
        "model_id": "test",
        "rl_raw_action": [0.1, 0.2, 0.3],
        "rl_state_vector": [0.5] * 42,
        "stock_weights": {"AAA": 0.3, "BBB": 0.3},
        "trend_weights": {"TTT": 0.2},
    }


def _fills(signal_date: str = "2026-05-10", fill_date: str = "2026-05-11",
           slip: float = 3.5) -> pd.DataFrame:
    return pd.DataFrame([
        {"date": fill_date, "signal_date": signal_date, "ticker": "AAA", "sleeve": "equity",
         "action": "BUY", "actual_slippage_bps": slip, "slippage_flagged": False,
         "notional_usd": 3000.0},
        {"date": fill_date, "signal_date": signal_date, "ticker": "BBB", "sleeve": "equity",
         "action": "SELL", "actual_slippage_bps": -1.25, "slippage_flagged": False,
         "notional_usd": 1500.0},
    ])


def test_dual_run_same_as_of_no_duplicates(tmp_path):
    path = tmp_path / "decisions.parquet"
    alloc = _allocation("2026-05-11")

    append_decision(alloc, audit_path=path, journey="j2")
    first_bytes = path.read_bytes()
    append_decision(alloc, audit_path=path, journey="j2")

    df = pd.read_parquet(path)
    assert len(df) == 1
    assert path.read_bytes() == first_bytes

    # slippage writer: same dual run
    cfg = {"paths": {"paper_trading_dir": "unused"}}
    lpf = _load_log_paper_fills()
    summary = tmp_path / "slippage_summary.csv"
    lpf.append_slippage_summary(_fills(), cfg, journey="j2", summary_path=summary)
    summary_bytes = summary.read_bytes()
    lpf.append_slippage_summary(_fills(), cfg, journey="j2", summary_path=summary)
    assert summary.read_bytes() == summary_bytes
    assert len(pd.read_csv(summary)) == 2


def test_upsert_replaces_not_appends(tmp_path):
    path = tmp_path / "decisions.parquet"

    append_decision(_allocation("2026-05-11", equity_frac=0.6), audit_path=path, journey="j2")
    append_decision(_allocation("2026-05-11", equity_frac=0.7), audit_path=path, journey="j2")

    df = pd.read_parquet(path)
    assert len(df) == 1
    assert df["equity_frac"].iloc[0] == pytest.approx(0.7)

    # same as_of under another journey is a separate key, so it is appended
    append_decision(_allocation("2026-05-11", equity_frac=0.6), audit_path=path, journey="j1")
    df = pd.read_parquet(path)
    assert len(df) == 2
    assert sorted(df["journey"].tolist()) == ["j1", "j2"]

    # slippage: re-running with different fills replaces that date's rows
    lpf = _load_log_paper_fills()
    cfg = {"paths": {"paper_trading_dir": "unused"}}
    summary = tmp_path / "slippage_summary.csv"
    lpf.append_slippage_summary(_fills(slip=3.5), cfg, journey="j2", summary_path=summary)
    lpf.append_slippage_summary(_fills(slip=9.0), cfg, journey="j2", summary_path=summary)
    out = pd.read_csv(summary, dtype=str, keep_default_na=False)
    assert len(out) == 2
    assert set(out["actual_slippage_bps"]) == {"9.0", "-1.25"}


def test_migration_backs_up_and_tags(tmp_path):
    path = tmp_path / "decisions.parquet"
    append_decision(_allocation("2026-05-11"), audit_path=path, journey="j2")
    append_decision(_allocation("2026-05-12"), audit_path=path, journey="j2")

    # Make a legacy file: same rows, no journey column.
    legacy = pd.read_parquet(path).drop(columns=["journey"])
    legacy.to_parquet(path, index=False)
    original = pd.read_parquet(path)

    now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    backup = migrate_add_journey(path, now=now)

    assert backup == tmp_path / "decisions.parquet.bak_20261128T120000Z"
    assert backup.exists()
    assert pd.read_parquet(backup).equals(original)

    migrated = pd.read_parquet(path)
    assert "journey" in migrated.columns
    assert migrated["journey"].tolist() == ["j2", "j2"]
    assert migrated["as_of_date"].tolist() == original["as_of_date"].tolist()

    # already migrated: no second backup, no change
    assert migrate_add_journey(path, now=now) is None
    assert len(list(tmp_path.glob("decisions.parquet.bak_*"))) == 1

    # the migrated file still works with the writer and the reader
    append_decision(_allocation("2026-05-12", equity_frac=0.65), audit_path=path, journey="j2")
    assert len(pd.read_parquet(path)) == 2
    assert len(query_decisions(audit_path=path)) == 2
