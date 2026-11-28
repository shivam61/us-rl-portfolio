"""Phase G.2 — Append-only audit trail for production allocation decisions.

Each allocation run appends one record to data/audit/decisions.parquet.
Records are never modified in-place — this is a write-once log.

Schema (one row per journey and as_of_date; upserted, never duplicated)
------------------------
journey             : str  (journey ID, e.g. "j2"; part of the upsert key)
as_of_date          : datetime64[ns]  (part of the upsert key)
run_timestamp       : datetime64[ns] (UTC)
mode                : str  ("rl_e7" | "b5_only")
is_rebalance        : bool
equity_frac         : float64
trend_frac          : float64
cash_frac           : float64
stress_score        : float64
spy_trend_positive  : bool
nav                 : float64
model_id            : str
rl_action_0         : float64  (raw_action[0] or NaN)
rl_action_1         : float64
rl_action_2         : float64
state_0 … state_41  : float64  (42 RL state features)
stock_weights_json  : str  (JSON-encoded dict)
trend_weights_json  : str
override_flag       : bool  (True if any constraint was manually overridden)
override_note       : str
"""
import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

REPO_ROOT   = Path(__file__).resolve().parents[2]
AUDIT_DIR   = REPO_ROOT / "data" / "audit"
AUDIT_FILE  = AUDIT_DIR / "decisions.parquet"

_STATE_COLS = [f"state_{i}" for i in range(42)]

# The only journey in use. Used to tag legacy rows (no journey column) on migration.
DEFAULT_JOURNEY = "j2"
# Excluded from the identity check: a re-run of the same decision differs only here.
_NON_IDENTITY_COLS = ("run_timestamp",)


def _write_parquet_atomic(df: pd.DataFrame, path: Path) -> None:
    tmp = path.with_name(path.name + ".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)


def migrate_add_journey(
    path: Path,
    journey: str = DEFAULT_JOURNEY,
    now: datetime | None = None,
) -> Path | None:
    """Tag a legacy audit file (no ``journey`` column) with ``journey``, once.

    The original file is copied to ``<name>.bak_<UTC timestamp>`` before the
    rewrite. Files that already have a journey column, or do not exist, are
    left untouched.

    Returns:
        Path of the backup file if a migration ran, else None.
    """
    path = Path(path)
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    if "journey" in df.columns:
        return None
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.bak_{stamp}")
    shutil.copy2(path, backup)
    df.insert(0, "journey", journey)
    _write_parquet_atomic(df, path)
    logger.info("Migrated %s: backup at %s, journey=%s on %d rows",
                path, backup, journey, len(df))
    return backup


def append_decision(
    allocation: dict,
    override_flag: bool = False,
    override_note: str = "",
    audit_path: Path | None = None,
    journey: str = DEFAULT_JOURNEY,
) -> None:
    """Record one allocation decision, upserting on (journey, as_of_date).

    If a row for the same journey and as_of_date exists with identical content
    (run_timestamp excluded), the file is not rewritten. If it exists with
    different content, that row is replaced. Otherwise a row is appended.

    Args:
        allocation:   Output dict from compute_allocation in run_prod_signal.py.
        override_flag: True if any constraint was manually overridden this run.
        override_note: Human-readable description of any override.
        audit_path:   Override the default AUDIT_FILE path (for journey namespacing).
        journey:      Journey ID written to the ``journey`` column.
    """
    target_file = Path(audit_path) if audit_path else AUDIT_FILE
    target_file.parent.mkdir(parents=True, exist_ok=True)
    migrate_add_journey(target_file)

    rl_action = list(allocation.get("rl_raw_action") or [])
    rl_action = (rl_action + [np.nan] * 3)[:3]
    rl_state  = allocation.get("rl_state_vector", [np.nan] * 42)

    row: dict = {
        "journey":            str(journey),
        "as_of_date":         pd.Timestamp(allocation["as_of_date"]),
        "run_timestamp":      pd.Timestamp(datetime.now(timezone.utc)),
        "mode":               allocation["mode"],
        "is_rebalance":       bool(allocation["is_rebalance"]),
        "equity_frac":        float(allocation["equity_frac"]),
        "trend_frac":         float(allocation["trend_frac"]),
        "cash_frac":          float(allocation["cash_frac"]),
        "stress_score":       float(allocation["stress_score"]),
        "spy_trend_positive": bool(allocation["spy_trend_positive"]),
        "nav":                float(allocation["nav"]),
        "model_id":           str(allocation.get("model_id", "")),
        "rl_action_0":        float(rl_action[0]) if rl_action[0] is not None else np.nan,
        "rl_action_1":        float(rl_action[1]) if rl_action[1] is not None else np.nan,
        "rl_action_2":        float(rl_action[2]) if rl_action[2] is not None else np.nan,
        "stock_weights_json": json.dumps(allocation.get("stock_weights", {})),
        "trend_weights_json": json.dumps(allocation.get("trend_weights", {})),
        "override_flag":      bool(override_flag),
        "override_note":      str(override_note),
    }

    for i, col in enumerate(_STATE_COLS):
        row[col] = float(rl_state[i]) if i < len(rl_state) else np.nan

    new_row = pd.DataFrame([row])

    if not target_file.exists():
        _write_parquet_atomic(new_row, target_file)
        logger.info("Audit record written: journey=%s as_of=%s mode=%s is_rebalance=%s",
                    journey, allocation["as_of_date"], allocation["mode"],
                    allocation["is_rebalance"])
        return

    existing = pd.read_parquet(target_file)
    key_mask = (existing["journey"] == row["journey"]) & \
               (existing["as_of_date"] == row["as_of_date"])
    if key_mask.any():
        identity_cols = [c for c in new_row.columns if c not in _NON_IDENTITY_COLS]
        old = existing.loc[key_mask, identity_cols].reset_index(drop=True)
        new = new_row[identity_cols].reset_index(drop=True)
        if len(old) == 1 and old.equals(new):
            logger.info("Audit record unchanged, not rewritten: journey=%s as_of=%s",
                        journey, allocation["as_of_date"])
            return
        logger.info("Audit record replaced: journey=%s as_of=%s", journey, allocation["as_of_date"])
        existing = existing.loc[~key_mask]
    else:
        logger.info("Audit record appended: journey=%s as_of=%s mode=%s is_rebalance=%s",
                    journey, allocation["as_of_date"], allocation["mode"],
                    allocation["is_rebalance"])

    combined = pd.concat([existing, new_row], ignore_index=True)
    _write_parquet_atomic(combined, target_file)


def query_decisions(
    start: str | None = None,
    end: str | None = None,
    mode: str | None = None,
    audit_path: Path | None = None,
) -> pd.DataFrame:
    """Query the audit log by date range and/or mode.

    Args:
        start:      ISO date string (inclusive). None = no lower bound.
        end:        ISO date string (inclusive). None = no upper bound.
        mode:       "rl_e7" | "b5_only" | None = all.
        audit_path: Override the default AUDIT_FILE path (for journey namespacing).

    Returns:
        DataFrame of matching records (columns: see module docstring).
    """
    target_file = Path(audit_path) if audit_path else AUDIT_FILE
    if not target_file.exists():
        return pd.DataFrame()

    df = pd.read_parquet(target_file)
    if start:
        df = df[df["as_of_date"] >= pd.Timestamp(start)]
    if end:
        df = df[df["as_of_date"] <= pd.Timestamp(end)]
    if mode:
        df = df[df["mode"] == mode]
    return df.reset_index(drop=True)


def summarize_audit(n_recent: int = 10) -> None:
    """Print a summary of the most recent audit records."""
    df = query_decisions()
    if df.empty:
        print("Audit log is empty.")
        return
    print(f"Audit log: {len(df)} total records, {df['as_of_date'].min().date()} → {df['as_of_date'].max().date()}")
    display_cols = ["as_of_date", "mode", "is_rebalance", "equity_frac",
                    "trend_frac", "cash_frac", "stress_score", "nav"]
    print(df[display_cols].tail(n_recent).to_string(index=False))
