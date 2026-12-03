"""Reporting-only held-book fields in the production allocation JSON.

The new keys describe what is actually held (final stock_weights). They must never
change any pre-existing output field, nor the persisted portfolio-state expressions.
"""
import ast
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _p in (REPO, REPO / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import run_prod_signal as rps  # noqa: E402

NEW_KEYS = {
    "held_stock_weight_sum", "held_cash_frac", "reported_vs_held_gap",
    "book_path", "model_action_dim", "held_equity_note",
}
REGRESSION_DATES = ["2026-11-24", "2026-11-25", "2026-11-26"]
BASE_REF = os.environ.get("PROD_REPORT_BASE_REF", "origin/exp/no-tlt")
BASE_DIR_ENV = os.environ.get("PROD_REPORT_BASE_DIR")


# ── (a) + (b): pure reporting function ────────────────────────────────────────

def test_held_report_keys_and_stock_sum():
    weights = {"AAPL": 0.1, "MSFT": 0.15, "XOM": 0.05}
    rep = rps._held_book_report(0.4, weights, "b4_beta_band_3dim", 3)
    assert set(rep) == NEW_KEYS
    assert rep["held_stock_weight_sum"] == pytest.approx(0.3)
    assert rep["held_stock_weight_sum"] == round(sum(weights.values()), 6)
    assert rep["book_path"] == "b4_beta_band_3dim"
    assert rep["model_action_dim"] == 3
    assert rep["held_equity_note"] == rps.HELD_EQUITY_NOTE


def test_held_report_gap_and_cash_arithmetic():
    rep = rps._held_book_report(0.72, {"A": 0.2, "B": 0.1}, "equity_only_2dim", 2)
    assert rep["reported_vs_held_gap"] == pytest.approx(0.72 - 0.3)
    assert rep["held_cash_frac"] == pytest.approx(0.7)


def test_held_cash_floored_at_zero_when_overweight():
    rep = rps._held_book_report(0.5, {"A": 0.6, "B": 0.5}, "b5_only", None)
    assert rep["held_cash_frac"] == 0.0
    assert rep["model_action_dim"] is None


def test_gap_warning_logged_above_threshold_only(caplog):
    with caplog.at_level(logging.WARNING, logger=rps.logger.name):
        rps._held_book_report(0.72, {"A": 0.3}, "b4_beta_band_3dim", 3)
    assert any("REPORTED_VS_HELD_GAP" in r.getMessage() for r in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=rps.logger.name):
        rps._held_book_report(0.34, {"A": 0.30}, "b4_beta_band_3dim", 3)  # gap 0.04
    assert not any("REPORTED_VS_HELD_GAP" in r.getMessage() for r in caplog.records)


# ── (d): persisted state expressions unchanged ────────────────────────────────

def _state_expressions(src: str) -> dict:
    """Source text of every expression that feeds the persisted state or state features."""
    tree = ast.parse(src)
    out = {}
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "compute_allocation")
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in {"equity_frac", "trend_frac", "cash_frac", "carried_weights"}:
                out.setdefault(name, []).append(ast.get_source_segment(src, node.value))
        if isinstance(node, ast.Dict):
            keys = [k.value if isinstance(k, ast.Constant) else None for k in node.keys]
            if "last_rebalance_date" in keys and "nav_series" in keys:  # updated_state
                for k, v in zip(keys, node.values):
                    out[f"updated_state.{k}"] = ast.get_source_segment(src, v)
    save = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "save_portfolio_state")
    for node in ast.walk(save):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant):
                    out[f"saved.{k.value}"] = ast.get_source_segment(src, v)
    return out


def _git_show(ref: str, path: str) -> str:
    res = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=REPO, capture_output=True, text=True)
    if res.returncode != 0:
        pytest.skip(f"cannot read {ref}:{path}: {res.stderr.strip()}")
    return res.stdout


def test_persisted_state_expressions_unchanged_vs_base():
    base_src = _git_show(BASE_REF, "scripts/run_prod_signal.py")
    cur_src = Path(rps.__file__).read_text()
    base_expr = _state_expressions(base_src)
    cur_expr = _state_expressions(cur_src)
    assert base_expr  # sanity: extraction found the state expressions
    assert cur_expr == base_expr
    for required in ("equity_frac", "trend_frac", "cash_frac", "updated_state.last_weights",
                     "saved.equity_frac", "saved.last_weights"):
        assert required in cur_expr


# ── (a) on real output + (c) regression vs base ───────────────────────────────

def _data_available() -> bool:
    return (REPO / "data" / "raw").exists() and (REPO / "artifacts" / "production").exists()


def _run_dry(repo_dir: Path, as_of: str) -> dict:
    res = subprocess.run(
        [sys.executable, "scripts/run_prod_signal.py", "--dry-run", "--as-of", as_of, "--force-rebalance"],
        cwd=repo_dir, capture_output=True, text=True, timeout=1800,
    )
    assert res.returncode == 0, res.stderr[-2000:]
    return json.loads(res.stdout)


@pytest.fixture(scope="module")
def base_dir(tmp_path_factory):
    if BASE_DIR_ENV:
        return Path(BASE_DIR_ENV)
    if not _data_available():
        pytest.skip("data/ not available")
    dest = tmp_path_factory.mktemp("prod_base")
    archive = subprocess.run(
        ["git", "archive", BASE_REF], cwd=REPO, capture_output=True,
    )
    if archive.returncode != 0:
        pytest.skip(f"cannot archive {BASE_REF}")
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
    (dest / "data").symlink_to(REPO / "data")
    return dest


@pytest.mark.skipif(not _data_available(), reason="data/ not available")
@pytest.mark.parametrize("as_of", REGRESSION_DATES)
def test_pre_existing_output_identical_to_base(base_dir, as_of):
    branch = _run_dry(REPO, as_of)
    base = _run_dry(Path(base_dir), as_of)

    # (a) new keys exist and are consistent with emitted stock_weights
    assert NEW_KEYS <= set(branch)
    assert branch["held_stock_weight_sum"] == round(sum(branch["stock_weights"].values()), 6)
    assert branch["reported_vs_held_gap"] == round(branch["equity_frac"] - branch["held_stock_weight_sum"], 6)

    # (c) every pre-existing key identical to base
    assert NEW_KEYS.isdisjoint(base)
    stripped = {k: v for k, v in branch.items() if k not in NEW_KEYS}
    assert json.dumps(stripped, indent=2) == json.dumps(base, indent=2)
