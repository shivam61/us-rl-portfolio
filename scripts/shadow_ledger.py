#!/usr/bin/env python3
"""Forward shadow ledger CLI (docs/phases/shadow_ledger.md). Descriptive and append-only; no trading.

Usage (run from the repo root):
  python scripts/shadow_ledger.py init   [--new-epoch] [--book-allocations-dir DIR] [--root DIR] [--no-fetch]
  python scripts/shadow_ledger.py update [--book-allocations-dir DIR] [--root DIR] [--no-fetch]
  python scripts/shadow_ledger.py verify [--root DIR]
  python scripts/shadow_ledger.py report [--root DIR]

--root defaults to <repo>/shadow_ledger. Prices are fetched from yfinance into <root>/prices/ (never data/raw).
--no-fetch uses only the stored prices (tests and offline runs). --now sets the clock (tests only).
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from src.shadow import ledger, metrics, prices  # noqa: E402
from src.shadow.paths import DEFAULT_ROOT, PathGuardError, assert_root_ok  # noqa: E402
from src.shadow.rules import ConfigError, load_config  # noqa: E402


def _now(arg: str | None) -> datetime:
    if arg is None:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(arg)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("init", "update", "verify", "report"):
        sp = sub.add_parser(name)
        sp.add_argument("--root", type=Path, default=DEFAULT_ROOT)
        sp.add_argument("--now", default=None, help=argparse.SUPPRESS)
        if name in ("init", "update"):
            sp.add_argument("--no-fetch", action="store_true", help="use stored prices only")
            sp.add_argument("--book-allocations-dir", default=None,
                            help="optional S4 feed directory (must not be a forbidden production tree)")
        if name == "init":
            sp.add_argument("--new-epoch", action="store_true", help="start a new epoch (resets NAV)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    now = _now(args.now)
    try:
        root = assert_root_ok(args.root)
        if args.cmd == "verify":
            problems = ledger.verify(root, now)
            if problems:
                print("VERIFY FAILED")
                for pr in problems:
                    print(" -", pr)
                return 1
            print("VERIFY OK: hash chain, config hash, no gaps, no future dates")
            return 0
        if args.cmd == "report":
            print(metrics.report_text(root))
            return 0
        cfg, cfg_hash = load_config(root)
        if not args.no_fetch:
            added = prices.fetch_into_store(root, now)
            print(f"prices: {added}")
        if args.cmd == "init":
            res = ledger.init_epoch(root, cfg, cfg_hash, now, new_epoch=args.new_epoch,
                                    book_dir=args.book_allocations_dir)
            print(f"init: epoch {res['epoch']} starts at close {res['start_date']} with NAV 1.0 (cash)")
            if res["superseded"] is not None:
                print(f"init: epoch {res['superseded']} superseded ({res['reason']})")
        else:
            res = ledger.update_epoch(root, cfg, cfg_hash, now, book_dir=args.book_allocations_dir)
            print(f"update: as of {res['as_of']}, appended {res['appended_lines']} lines, "
                  f"{res['already_recorded']} already recorded")
        return 0
    except (PathGuardError, ConfigError, ledger.LedgerError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
