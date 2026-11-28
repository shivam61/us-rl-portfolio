"""WP1 mode lock: production paths cannot reach the RL mode.

Covers the prod signal entry point (argparse), the daily ops orchestrator
(model_path rejection), the switching engine (allow_rl=False), and the
missing-state guard (no silent cold start without --initial).
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

REPO = Path(__file__).resolve().parents[1]
for _p in (REPO, REPO / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import run_prod_signal  # noqa: E402
import run_daily_paper_ops  # noqa: E402
from src.rl.switching_rule import SwitchingRuleEngine  # noqa: E402


def test_argparse_rejects_rl_mode(capsys):
    parser = run_prod_signal.build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["--mode", "rl_e7"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--mode-override", "rl_e7"])
    capsys.readouterr()

    args = parser.parse_args([])
    assert args.mode == "b5_only"
    assert parser.parse_args(["--mode", "b5_only"]).mode == "b5_only"


def _scenario():
    """Audit history long enough for the switching rule, quiescent drift flags,
    and identical B.5 and RL backtests (RL 'recovered' by construction)."""
    dates = pd.bdate_range(end="2026-06-01", periods=120)
    rng = np.random.default_rng(0)
    nav = pd.Series(1.0 + np.cumsum(rng.normal(0.001, 0.01, len(dates))), index=dates)
    audit_df = pd.DataFrame({"as_of_date": dates, "nav": nav.values})
    drift_flags_df = pd.DataFrame({
        "as_of_date": dates,
        "flag_sharpe_degradation": False,
        "flag_drawdown_excess": False,
        "flag_cash_trap": False,
        "flag_feature_psi": False,
        "flag_stress_breach": False,
    })
    return audit_df, drift_flags_df, nav, nav.copy()


def test_engine_never_returns_rl_in_prod():
    audit_df, flags_df, nav_b5, nav_rl = _scenario()

    # Research default: the recovery path does switch to rl_e7 (unchanged behaviour).
    research = SwitchingRuleEngine()
    mode, _ = research.evaluate(audit_df, flags_df, mode="b5_only",
                                nav_b5_backtest=nav_b5, nav_rl_backtest=nav_rl)
    assert mode == "rl_e7"

    prod = SwitchingRuleEngine(allow_rl=False)
    mode, reason = prod.evaluate(audit_df, flags_df, mode="b5_only",
                                 nav_b5_backtest=nav_b5, nav_rl_backtest=nav_rl)
    assert mode == "b5_only"
    assert "rl_blocked_by_mode_lock" in reason

    # Manual override to rl_e7 is also blocked in prod.
    mode, _ = prod.evaluate(audit_df, flags_df, mode="b5_only", manual_override="rl_e7")
    assert mode == "b5_only"

    # Current mode rl_e7 with no trigger stays rl_e7 for research, b5_only in prod.
    mode, _ = research.evaluate(audit_df, flags_df, mode="rl_e7")
    assert mode == "rl_e7"
    mode, _ = prod.evaluate(audit_df, flags_df, mode="rl_e7")
    assert mode == "b5_only"


def test_daily_ops_rejects_model_path(monkeypatch):
    cfg = {
        "version": "test",
        "capital": {"initial_nav": 1.0},
        "model_path": "artifacts/some_rl_model.zip",
    }
    steps = []

    monkeypatch.setattr(run_daily_paper_ops, "load_config", lambda journey="j1": cfg)
    monkeypatch.setattr(run_daily_paper_ops, "run_step",
                        lambda name, cmd: steps.append(name) or (True, None))
    monkeypatch.setattr(sys, "argv", ["run_daily_paper_ops.py", "--date", "2026-06-01"])

    with pytest.raises(SystemExit, match="mode lock"):
        run_daily_paper_ops.main()
    assert steps == [], "no pipeline step may run when model_path is set"


def test_missing_state_fails(monkeypatch, tmp_path):
    missing = tmp_path / "current_state.json"
    monkeypatch.setattr(run_prod_signal, "CURRENT_STATE_FILE", missing)

    as_of = pd.Timestamp("2026-06-01")
    empty_weights = pd.DataFrame()
    with pytest.raises(FileNotFoundError, match="--initial"):
        run_prod_signal.load_portfolio_state(as_of, empty_weights)
    with pytest.raises(FileNotFoundError):
        run_prod_signal.load_portfolio_state(as_of, empty_weights, initial=False)
