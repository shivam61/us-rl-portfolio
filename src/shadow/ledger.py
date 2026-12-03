"""Append-only, hash-chained epoch ledger for the forward shadow book.

Layout under <root>/ledger/:
  epochs.json          index of epochs (id, start date, config hash, status, supersession)
  epoch_NNN.jsonl      one epoch: header line, then one line per strategy per completed session

Every line carries prev_hash (the record_hash of the line before it; the header uses GENESIS) and record_hash
(sha256 of the canonical JSON of the line without record_hash). Deleting, reordering or editing any line breaks
the chain. The ledger is self-contained: each day record carries the SPY unadjusted close, the SPY dividend credited
that day, any late-dividend credit (with the original ex-date), the ^IRX percent and its observation date.
Records for a day never change after they are written; late dividends are credited on the day they are observed.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import prices as px
from .paths import assert_external_input_ok, assert_root_ok, safe_path
from .rules import MODEL_IDS, STRATEGY_IDS, canonical_json, sha256_text, simulate_all

GENESIS = "GENESIS"


class LedgerError(RuntimeError):
    """A refusal: the ledger will not write or accept the state as presented."""


# ----------------------------------------------------------------------------- hashing and JSON

def _plain(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: _plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    if x is None or isinstance(x, (str, bool)):
        return x
    if isinstance(x, (np.bool_,)):
        return bool(x)
    if isinstance(x, (pd.Timestamp, np.datetime64)):
        return pd.Timestamp(x).date().isoformat()
    if isinstance(x, (int, np.integer)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        f = float(x)
        return None if not math.isfinite(f) else f
    return x


def record_hash(line: dict) -> str:
    body = {k: v for k, v in line.items() if k != "record_hash"}
    return sha256_text(canonical_json(body))


def _chain(lines: list[dict]) -> list[dict]:
    prev = GENESIS
    out = []
    for ln in lines:
        ln = _plain(dict(ln))
        ln.pop("prev_hash", None)
        ln.pop("record_hash", None)
        ln = {**ln, "prev_hash": prev}
        ln["record_hash"] = record_hash(ln)
        prev = ln["record_hash"]
        out.append(ln)
    return out


def _roundtrip(line: dict) -> dict:
    return json.loads(canonical_json(_plain(line)))


# ----------------------------------------------------------------------------- files

def _ledger_dir(root: Path) -> Path:
    return safe_path(assert_root_ok(root) / "ledger", root)


def epoch_path(root: Path, epoch_id: int) -> Path:
    return safe_path(_ledger_dir(root) / f"epoch_{epoch_id:03d}.jsonl", root)


def load_index(root: Path) -> list[dict]:
    p = safe_path(_ledger_dir(root) / "epochs.json", root)
    if not p.exists():
        return []
    return json.loads(p.read_text(encoding="utf-8"))


def _save_index(root: Path, entries: list[dict]) -> None:
    p = safe_path(_ledger_dir(root) / "epochs.json", root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(s) for s in fh if s.strip()]


def active_epoch(index: list[dict]) -> dict | None:
    act = [e for e in index if e["status"] == "active"]
    if len(act) > 1:
        raise LedgerError("more than one active epoch in the index; repair epochs.json by hand")
    return act[0] if act else None


# ----------------------------------------------------------------------------- record construction

def _day_record(epoch_id: int, cfg_hash: str, sid: str, row: dict) -> dict:
    hd = row["headline"]
    rec = {
        "type": "day", "epoch": epoch_id, "date": pd.Timestamp(row["date"]).date().isoformat(),
        "strategy": sid, "status": "scored", "rule_set_version": 1, "config_hash": cfg_hash,
        "target_weight": hd["target"], "signal": hd["signal"], "fill_weight": hd["fill"],
        "traded_weight": hd["traded"], "held_pre_fill": hd["held_pre"], "held_weight": hd["held"],
        "gross_ret": hd["gross"], "cost": hd["cost"], "net_ret": hd["net"], "nav": hd["nav"],
        "spy_close": row["spy_close"], "spy_dividend": row["spy_dividend"],
        "spy_ret": row["spy_ret"], "irx_pct": row["irx_pct"], "irx_date": row["irx_date"],
        "cash_ret": row["cash_ret"], "late_credit": hd.get("late_credit", 0.0),
        "late_dividends": row["late_dividends"],
        "variants": {
            v: {k: row[v][k] for k in ("target", "signal", "fill", "traded", "held_pre", "held", "net", "nav")}
            for v in ("delay0", "cash0")
        },
    }
    return rec


def _unavailable_record(epoch_id: int, cfg_hash: str, date: str, book: dict | None) -> dict:
    if book is None:
        return {"type": "day", "epoch": epoch_id, "date": date, "strategy": "S4", "status": "unavailable",
                "reason": "no --book-allocations-dir supplied; never imputed", "rule_set_version": 1,
                "config_hash": cfg_hash}
    return {"type": "day", "epoch": epoch_id, "date": date, "strategy": "S4", "status": "not_scored",
            "reason": "allocation feed supplied, but stock-level scoring is not implemented in this tool",
            "feed_file": book["feed_file"], "feed_sha256": book["feed_sha256"], "rule_set_version": 1,
            "config_hash": cfg_hash}


def read_book_feed(book_dir: str | None) -> dict | None:
    """Optional S4 input. Only the feed's hash is recorded; its weights are not scored (see report)."""
    if book_dir is None:
        return None
    d = assert_external_input_ok(book_dir)
    feed = d / "latest.json"
    if not feed.exists():
        raise LedgerError(f"no latest.json in {d}")
    import hashlib

    return {"feed_file": feed.name, "feed_sha256": hashlib.sha256(feed.read_bytes()).hexdigest()}


def build_epoch_lines(entry: dict, cfg: dict, cfg_hash: str, store: px.Store, as_of: pd.Timestamp,
                      book: dict | None, header: dict | None = None) -> list[dict]:
    """Every line of the epoch from its start to `as_of`, chained. Pure function of (store, config, entry)."""
    t0 = pd.Timestamp(entry["start_date"])
    tr = px.total_return_inputs(store, as_of)
    if t0 not in tr.close.index:
        raise LedgerError(f"epoch start {t0.date()} is not a stored session")
    irx = store.irx[store.irx.index <= as_of]
    rebal = px.month_end_flags(tr.close.index)
    from .rules import build_days

    days_full = build_days(tr.close, tr.ontime, irx, rebal, cfg)
    sims = simulate_all(days_full, cfg, mode="cash_start", start=t0, late=tr.late)
    body: list[dict] = []
    first = sims[MODEL_IDS[0]]
    for i in range(len(first)):
        date = pd.Timestamp(first[i]["date"])
        for sid in STRATEGY_IDS:
            if sid == "S4":
                body.append(_unavailable_record(entry["epoch"], cfg_hash, date.date().isoformat(), book))
            else:
                body.append(_day_record(entry["epoch"], cfg_hash, sid, sims[sid][i]))
    hdr = header or {
        "type": "epoch_header", "epoch": entry["epoch"], "start_date": entry["start_date"],
        "config_hash": cfg_hash, "rule_set_version": 1, "created_utc": entry["created_utc"],
    }
    return _chain([hdr] + body)


# ----------------------------------------------------------------------------- commands

def _new_epoch_entry(root: Path, epoch_id: int, start: pd.Timestamp, cfg_hash: str, now: datetime) -> dict:
    return {
        "epoch": epoch_id, "start_date": start.date().isoformat(), "config_hash": cfg_hash,
        "rule_set_version": 1, "created_utc": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "status": "active", "file": epoch_path(root, epoch_id).name, "superseded_by": None,
        "supersede_reason": None,
    }


def last_completed_session(store: px.Store, now: datetime) -> pd.Timestamp:
    have = store.close.index
    if len(have) == 0:
        raise LedgerError("price store is empty: run fetch first")
    done = px.completed_sessions(now, have.min(), have.max())
    common = have.intersection(done)
    if len(common) == 0:
        raise LedgerError("no completed session with prices in the store")
    return common.max()


def init_epoch(root: Path, cfg: dict, cfg_hash: str, now: datetime, *, new_epoch: bool = False,
               book_dir: str | None = None) -> dict:
    root = assert_root_ok(root)
    index = load_index(root)
    act = active_epoch(index)
    reason = None
    if act is not None:
        if not new_epoch:
            raise LedgerError(
                f"epoch {act['epoch']} (config {act['config_hash'][:12]}, start {act['start_date']}) is active; "
                "refusing to init. Use update, or init --new-epoch to start a new epoch (NAV resets)."
            )
        reason = ("config hash changed" if act["config_hash"] != cfg_hash else "new epoch requested")
    store = px.load_store(root)
    as_of = last_completed_session(store, now)
    new_id = max([e["epoch"] for e in index], default=0) + 1
    entry = _new_epoch_entry(root, new_id, as_of, cfg_hash, now)
    path = epoch_path(root, new_id)
    if path.exists():
        raise LedgerError(f"{path.name} already exists; refusing to overwrite")
    lines = build_epoch_lines(entry, cfg, cfg_hash, store, as_of, read_book_feed(book_dir))
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8") as fh:
        for ln in lines:
            fh.write(canonical_json(ln) + "\n")
    if act is not None:
        act["status"] = "superseded"
        act["superseded_by"] = new_id
        act["supersede_reason"] = reason
    index.append(entry)
    _save_index(root, index)
    return {"epoch": new_id, "start_date": entry["start_date"], "lines": len(lines) - 1,
            "superseded": act["epoch"] if act else None, "reason": reason}


def update_epoch(root: Path, cfg: dict, cfg_hash: str, now: datetime, *, book_dir: str | None = None) -> dict:
    root = assert_root_ok(root)
    index = load_index(root)
    act = active_epoch(index)
    if act is None:
        raise LedgerError("no active epoch: run init first")
    if act["config_hash"] != cfg_hash:
        raise LedgerError(
            f"config hash differs from epoch {act['epoch']} ({act['config_hash'][:12]} vs {cfg_hash[:12]}): "
            "refusing to update. Run init --new-epoch (this resets NAV and labels the new epoch)."
        )
    store = px.load_store(root)
    as_of = last_completed_session(store, now)
    path = epoch_path(root, act["epoch"])
    existing = read_lines(path)
    header = existing[0] if existing else None
    expected = build_epoch_lines(act, cfg, cfg_hash, store, as_of, read_book_feed(book_dir), header=header)
    if len(existing) > len(expected):
        raise LedgerError("ledger holds records later than the current completed session; refusing")
    for k, old in enumerate(existing):
        if _roundtrip(old) != _roundtrip(expected[k]):
            raise LedgerError(
                f"line {k} of {path.name} is already recorded with different content "
                f"(date {old.get('date', 'header')}); refusing to rewrite history"
            )
    new = expected[len(existing):]
    if new:
        with open(path, "a", encoding="utf-8") as fh:
            for ln in new:
                fh.write(canonical_json(ln) + "\n")
    return {"as_of": as_of.date().isoformat(), "appended_lines": len(new), "already_recorded": len(existing)}


# ----------------------------------------------------------------------------- verification

def verify(root: Path, now: datetime) -> list[str]:
    """Return a list of problems. Empty list means the ledger passes."""
    root = assert_root_ok(root)
    problems: list[str] = []
    index = load_index(root)
    if not index:
        return ["no epochs in index"]
    store_ok = True
    try:
        store = px.load_store(root)
        last_done = last_completed_session(store, now) if len(store.close) else None
    except LedgerError as e:
        store_ok = False
        last_done = None
        problems.append(f"store: {e}")
    for entry in index:
        path = epoch_path(root, entry["epoch"])
        lines = read_lines(path)
        if not lines:
            problems.append(f"epoch {entry['epoch']}: file missing or empty")
            continue
        hdr = lines[0]
        for k in ("epoch", "start_date", "config_hash", "created_utc"):
            if hdr.get(k) != entry.get(k):
                problems.append(f"epoch {entry['epoch']}: header {k} does not match index")
        prev = GENESIS
        for n, ln in enumerate(lines):
            if ln.get("prev_hash") != prev:
                problems.append(f"epoch {entry['epoch']}: line {n} prev_hash broken (deleted, reordered or inserted)")
            if record_hash(ln) != ln.get("record_hash"):
                problems.append(f"epoch {entry['epoch']}: line {n} record_hash does not match its content")
            prev = ln.get("record_hash")
            if n > 0 and ln.get("config_hash") != entry["config_hash"]:
                problems.append(f"epoch {entry['epoch']}: line {n} config hash differs from the epoch's")
        days = [ln for ln in lines[1:]]
        seen = set()
        for ln in days:
            key = (ln["date"], ln["strategy"])
            if key in seen:
                problems.append(f"epoch {entry['epoch']}: duplicate record {key}")
            seen.add(key)
        dates = sorted({d for d, _ in seen})
        if store_ok and dates:
            expected_dates = list(px.sessions(dates[0], dates[-1]).strftime("%Y-%m-%d"))
            if dates != expected_dates:
                problems.append(f"epoch {entry['epoch']}: gap or extra date in the record sequence")
            if dates[0] != entry["start_date"]:
                problems.append(f"epoch {entry['epoch']}: first record is not the epoch start")
        if dates and last_done is not None and pd.Timestamp(dates[-1]) > last_done:
            problems.append(f"epoch {entry['epoch']}: record dated {dates[-1]} is after the last completed session")
        for d in dates:
            got = {s for dd, s in seen if dd == d}
            if got != set(STRATEGY_IDS):
                problems.append(f"epoch {entry['epoch']}: {d} has strategies {sorted(got)}")
        problems.extend(_nav_consistency(entry, days))
    return problems


def _nav_consistency(entry: dict, days: list[dict]) -> list[str]:
    out = []
    last: dict[str, float] = {}
    for ln in days:
        sid = ln["strategy"]
        if ln.get("status") != "scored":
            continue
        if ln["net_ret"] is None:
            if ln["date"] != entry["start_date"]:
                out.append(f"epoch {entry['epoch']}: {ln['date']} {sid} has no return")
            last[sid] = ln["nav"]
            continue
        if sid in last and abs(last[sid] * (1.0 + ln["net_ret"]) - ln["nav"]) > 1e-12:
            out.append(f"epoch {entry['epoch']}: {ln['date']} {sid} nav does not follow from net_ret")
        last[sid] = ln["nav"]
    return out
