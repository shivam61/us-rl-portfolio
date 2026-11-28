"""run_j2_backfill must only process NYSE trading days (no weekends, no NYSE holidays)."""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "run_j2_backfill.py"


def _load_backfill_module():
    spec = importlib.util.spec_from_file_location("run_j2_backfill", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResult:
    returncode = 0
    stderr = ""


def _run_backfill(monkeypatch, argv):
    module = _load_backfill_module()
    dates = []

    def fake_run(cmd, **kwargs):
        dates.append(cmd[cmd.index("--date") + 1])
        return _FakeResult()

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["run_j2_backfill.py", *argv])
    module.main()
    return dates


@pytest.mark.parametrize("holiday", ["2026-07-03", "2026-01-19"])
def test_nyse_holiday_not_produced(monkeypatch, holiday):
    start = "2026-07-01" if holiday == "2026-07-03" else "2026-01-16"
    end = "2026-07-06" if holiday == "2026-07-03" else "2026-01-23"
    dates = _run_backfill(monkeypatch, ["--start", start, "--end", end])
    assert holiday not in dates


def test_weekends_and_holidays_excluded_and_trading_days_kept(monkeypatch):
    dates = _run_backfill(monkeypatch, ["--start", "2026-07-01", "--end", "2026-07-06"])
    # 07-01 Wed, 07-02 Thu are trading days; 07-03 (Independence Day observed) is closed;
    # 07-04/05 weekend; 07-06 Mon is a trading day.
    assert dates == ["2026-07-01", "2026-07-02", "2026-07-06"]
