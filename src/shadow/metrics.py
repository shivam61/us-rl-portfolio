"""Descriptive running metrics for the active epoch. Printing these carries NO decision (spec section 4)."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd

from .ledger import active_epoch, epoch_path, load_index, read_lines
from .paths import assert_root_ok
from .rules import MODEL_IDS, TRADING_DAYS

DRAWDOWN_ALERT = 0.05
EXPOSURE_RULE_COST_BPS = 10.0


MIN_ANNUALISED_DAYS = TRADING_DAYS  # CAGR and Sharpe are shown only after one year of sessions


def _summ(nav: pd.Series, net: pd.Series) -> dict:
    n = int(net.count())
    total = float(nav.iloc[-1] - 1.0)
    annual_ok = n >= MIN_ANNUALISED_DAYS and total > -1
    cagr = (1.0 + total) ** (TRADING_DAYS / n) - 1.0 if annual_ok else float("nan")
    vol = float(net.std(ddof=1) * math.sqrt(TRADING_DAYS)) if n > 1 else float("nan")
    peak = np.maximum.accumulate(np.concatenate([[1.0], nav.to_numpy(dtype=float)]))
    path = np.concatenate([[1.0], nav.to_numpy(dtype=float)])
    dd = path / peak - 1.0
    return {
        "days": n, "total": total, "cagr": cagr, "vol": vol,
        "sharpe": cagr / vol if annual_ok and vol and vol > 0 else float("nan"),
        "maxdd": float(dd.min()), "current_dd": float(dd[-1]),
    }


def _pct(x: float, width: int, digits: int = 2) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return f"{'n/a':>{width}}"
    return f"{x:>{width}.{digits}%}"


def _num(x: float, width: int, digits: int = 2) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return f"{'n/a':>{width}}"
    return f"{x:>{width}.{digits}f}"


def _static_exposure_nav(spy_ret: pd.Series, cash_ret: pd.Series, e: float) -> tuple[pd.Series, pd.Series]:
    """Fixed-weight SPY + T-bill at the same average exposure, bought at the first close (entry cost), no rebalance."""
    gross = e * spy_ret.fillna(0.0) + (1.0 - e) * cash_ret.fillna(0.0)
    net = gross.copy()
    net.iloc[0] = gross.iloc[0] - EXPOSURE_RULE_COST_BPS / 1e4 * e
    nav = (1.0 + net).cumprod()
    return nav, net


def report_text(root: str | Path, cfg_rule_names: dict[str, str] | None = None) -> str:
    root = assert_root_ok(Path(root))
    index = load_index(root)
    act = active_epoch(index)
    if act is None:
        return "no active epoch: run init first"
    lines = read_lines(epoch_path(root, act["epoch"]))
    recs = [ln for ln in lines[1:] if ln.get("status") == "scored"]
    df = pd.DataFrame(recs)
    s0 = df[df.strategy == "S0"].set_index(pd.to_datetime(df[df.strategy == "S0"]["date"]))
    if len(s0) < 2:
        return "\n".join([
            f"SHADOW LEDGER REPORT, epoch {act['epoch']} (config {act['config_hash'][:12]}, rule set v1)",
            "DESCRIPTIVE ONLY. No decision is made from this report.",
            "no completed returns yet (the epoch has only its start close)",
        ])
    start = s0.index.min()
    last = s0.index.max()
    spy_ret = s0["spy_ret"].astype(float)
    cash_ret = s0["cash_ret"].astype(float)
    spy_nav = (1.0 + spy_ret.iloc[1:]).cumprod()  # SPY total return from the epoch start (point-in-time dividends)
    spy_net = spy_ret.copy()
    rows = []
    spy_m = _summ(spy_nav, spy_net.iloc[1:])
    rows.append(("SPY buy and hold", spy_m, float("nan")))
    spy_now = spy_m["current_dd"]
    alerts = []
    for sid in MODEL_IDS:
        d = df[df.strategy == sid].copy()
        d.index = pd.to_datetime(d["date"])
        d = d.sort_index()
        d = d.iloc[1:]  # the epoch-start row carries no return
        if d.empty:
            continue
        nav = d["nav"].astype(float)
        net = d["net_ret"].astype(float)
        m = _summ(nav, net)
        m["d0_total"] = float(d["variants"].iloc[-1]["delay0"]["nav"] - 1.0)
        m["c0_total"] = float(d["variants"].iloc[-1]["cash0"]["nav"] - 1.0)
        avg_e = float(d["held_weight"].astype(float).mean())
        m["avg_expo"] = avg_e
        rows.append((sid, m, avg_e))
        if m["current_dd"] < spy_now - DRAWDOWN_ALERT:
            alerts.append(f"{sid}: current drawdown {m['current_dd']:.1%} vs SPY {spy_now:.1%} "
                          f"(deeper by more than {DRAWDOWN_ALERT:.0%})")
        sr, sn = _static_exposure_nav(spy_ret.iloc[1:], cash_ret.iloc[1:], avg_e)
        sm = _summ(sr, sn)
        sm["avg_expo"] = avg_e
        rows.append((f"  static SPY+T-bill at e={avg_e:.3f} ({sid} exposure-matched)", sm, avg_e))

    out = [
        f"SHADOW LEDGER REPORT, epoch {act['epoch']} (config {act['config_hash'][:12]}, rule set v1)",
        f"start {start.date()}  as of {last.date()}  returns {len(spy_ret) - 1} sessions",
        "DESCRIPTIVE ONLY. No decision is made from this report. Decision points: epoch month 24 and 36,",
        "and never before 500 completed sessions (docs/phases/shadow_ledger.md section 4).",
        "",
        f"{'strategy':<52}{'total':>9}{'CAGR':>8}{'vol':>7}{'Sharpe':>8}{'maxDD':>8}{'curDD':>8}"
        f"{'avgExp':>8}{'d0 tot':>9}{'0%cash':>9}",
    ]
    for name, m, _ in rows:
        out.append(f"{name:<52}{_pct(m['total'], 9)}{_pct(m['cagr'], 8)}{_pct(m['vol'], 7)}{_num(m['sharpe'], 8)}"
                   f"{_pct(m['maxdd'], 8, 1)}{_pct(m['current_dd'], 8, 1)}{_num(m.get('avg_expo', float('nan')), 8)}"
                   f"{_pct(m.get('d0_total', float('nan')), 9)}{_pct(m.get('c0_total', float('nan')), 9)}")
    out.append("")
    out.append("S4 (current production book): unavailable or not scored; never imputed.")
    out.append("Cash: ^IRX daily accrual (yield/100/252). Costs 10 bps on traded weight.")
    out.append("Sharpe = CAGR / vol (repo convention). Exposure-matched static uses the strategy's mean exposure.")
    out.append("")
    out.append("Drawdown alerts (current drawdown from own peak vs SPY current drawdown, threshold 5 points):")
    out.extend(alerts or ["none"])
    return "\n".join(out)
