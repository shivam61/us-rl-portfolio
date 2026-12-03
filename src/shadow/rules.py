"""Frozen rule set (version 1), signals and the daily path engine for the forward shadow ledger.

Definitions follow docs/phases/shadow_ledger.md section 1 and the reference implementation
(src/eval/spycash.py at tag evidence/2026-12-03/spycash-primary). FROZEN_V1 pins every convention;
any other config is refused.

Per model strategy there are three paths, all started at the epoch start with NAV 1.0 in cash:
  headline : signal at close t, fill at close t+1, earns from t+2, cash earns ^IRX.
  delay0   : signal at close t, fill at close t, earns from t+1, cash earns ^IRX.
  cash0    : as headline, cash earns 0%.
Cost: cost_bps times the traded weight |fill - drifted pre-fill SPY weight|.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from .paths import assert_root_ok, safe_path

TRADING_DAYS = 252

FROZEN_V1: dict[str, Any] = {
    "rule_set_version": 1,
    "cost_bps": 10.0,
    "cash": {
        "series": "^IRX",
        "units": "percent_annual",
        "daily_return": "yield / 100 / 252",
        "alt_zero_cash": True,
    },
    "timing": {
        "headline_fill": "close_t_plus_1",
        "delay0_fill": "close_t",
        "epoch_start": "rebalance",
    },
    "strategies": {
        "S0": {"kind": "spy_buy_hold"},
        "S1a": {"kind": "static_exposure", "exposure": 0.40, "rebalance": "month_end_or_drift", "drift_band": 0.05},
        "S1b": {"kind": "static_exposure", "exposure": 0.56, "rebalance": "month_end_or_drift", "drift_band": 0.05},
        "S1c": {"kind": "static_exposure", "exposure": 0.80, "rebalance": "month_end_or_drift", "drift_band": 0.05},
        "S2": {"kind": "vol_target", "vol_window": 63, "target_vol": 0.10, "cap": 1.0, "floor": 0.0,
               "rebalance": "month_end"},
        "S3": {"kind": "trend", "ma_window": 200, "exposure_on": 1.0, "exposure_off": 0.25,
               "rebalance": "month_end"},
        "S4": {"kind": "external_book"},
    },
}

STRATEGY_IDS = tuple(FROZEN_V1["strategies"].keys())
MODEL_IDS = tuple(s for s in STRATEGY_IDS if s != "S4")
VARIANTS = ("headline", "delay0", "cash0")
_DELAY1 = {"headline": True, "delay0": False, "cash0": True}
_CASH_ON = {"headline": True, "delay0": True, "cash0": False}


class ConfigError(ValueError):
    pass


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def config_hash(cfg: dict) -> str:
    return sha256_text(canonical_json(cfg))


def load_config(root: str | Path) -> tuple[dict, str]:
    """Load <root>/config/shadow_ledger.yaml (the ledger's own config only) and check it is frozen v1."""
    root_p = assert_root_ok(root)
    path = safe_path(root_p / "config" / "shadow_ledger.yaml", root_p)
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if cfg != FROZEN_V1:
        raise ConfigError(f"{path} differs from the frozen rule set v1 (docs/phases/shadow_ledger.md section 1)")
    return cfg, config_hash(cfg)


# ----------------------------------------------------------------------------- causal rule series

def vol_exposure_series(adj: pd.Series, window: int, target_vol: float, floor: float, cap: float) -> pd.Series:
    """min(cap, target / trailing annualised vol), floored; NaN until `window` daily returns exist."""
    r = adj.pct_change()
    vol = (r.rolling(window, min_periods=window).std(ddof=1) * math.sqrt(TRADING_DAYS)).to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        raw = np.where(vol > 0, target_vol / vol, cap)
    expo = np.clip(raw, floor, cap)
    expo = np.where(np.isfinite(vol), expo, np.nan)
    return pd.Series(expo, index=adj.index)


def trend_exposure_series(adj: pd.Series, ma_window: int, exposure_on: float, exposure_off: float) -> pd.Series:
    """`exposure_on` if close > trailing SMA(ma_window) including today, else `exposure_off`; NaN until the SMA exists."""
    sma = adj.rolling(ma_window, min_periods=ma_window).mean().to_numpy(dtype=float)
    sig = np.where(adj.to_numpy(dtype=float) > sma, exposure_on, exposure_off).astype(float)
    sig = np.where(np.isfinite(sma), sig, np.nan)
    return pd.Series(sig, index=adj.index)


def rule_series(rule: dict, adj: pd.Series) -> pd.Series | None:
    if rule["kind"] == "vol_target":
        return vol_exposure_series(adj, rule["vol_window"], rule["target_vol"], rule["floor"], rule["cap"])
    if rule["kind"] == "trend":
        return trend_exposure_series(adj, rule["ma_window"], rule["exposure_on"], rule["exposure_off"])
    return None


# ----------------------------------------------------------------------------- signals and paths

def signal(rule: dict, h_pre: float, rebalance_close: bool, series_value: float | None,
           is_start: bool) -> float | None:
    """Target SPY weight decided at this close, or None when the rule does not fire.

    rebalance_close: last session of the calendar month (or the epoch start, which is a rebalance date).
    h_pre: SPY weight on this path after today's drift and BEFORE any fill at this close.
    """
    kind = rule["kind"]
    if kind == "spy_buy_hold":
        return 1.0 if is_start else None
    if kind == "static_exposure":
        e = float(rule["exposure"])
        if is_start or rebalance_close:
            return e
        return e if abs(h_pre - e) > float(rule["drift_band"]) else None
    if kind in ("vol_target", "trend"):
        if is_start or rebalance_close:
            if series_value is None or not math.isfinite(series_value):
                return None
            return float(series_value)
        return None
    raise ConfigError(f"no signal for kind {kind!r}")


def _execute(h_pre: float, fill: float | None, cost_rate: float) -> tuple[float, float, float]:
    """(held_after, traded, cost) for a fill at this close."""
    if fill is None:
        return h_pre, 0.0, 0.0
    traded = abs(fill - h_pre)
    return float(fill), traded, cost_rate * traded


def seed_weight(rule: dict) -> float:
    """Reference-equivalence seed: the book already held at the first close (V0 = 1.0, V1 = e)."""
    if rule["kind"] == "spy_buy_hold":
        return 1.0
    if rule["kind"] == "static_exposure":
        return float(rule["exposure"])
    raise ConfigError("only V0 and V1 rules have a seed weight")


def simulate_strategy(days: pd.DataFrame, sid: str, rule: dict, cost_bps: float, *,
                      mode: str = "cash_start", seed_held: float | None = None,
                      late: dict | None = None) -> list[dict]:
    """Daily path records for one strategy. `days` rows are sessions; row 0 is the epoch start.

    days columns: spy (total-return index used by the rule series), spy_close, spy_div, spy_ret, irx (percent,
    forward-filled), irx_date, rebal (bool, last session of month), series (rule series value, NaN when undefined).
    late: observation session -> late-dividend inputs (see prices.py).

    mode 'cash_start': the ledger convention. NAV 1.0 in cash at row 0; the start signal is decided at row 0.
    mode 'seeded' / 'seeded_pending': reference-equivalence harness only. Never used by a live epoch.
      'seeded': the book is already at seed_held at row 0 and no start signal is made (reference V0/V1).
      'seeded_pending': the book is at seed_held at row 0 and the start signal is made as in cash_start
      (reference V2/V3 at a month-end where the reference is already invested).
    """
    if mode not in ("cash_start", "seeded", "seeded_pending"):
        raise ValueError(f"unknown mode {mode!r}")
    cost_rate = cost_bps / 1e4
    close = days["spy_close"].to_numpy(dtype=float)
    spy_div = days["spy_div"].to_numpy(dtype=float)
    spy_ret_all = days["spy_ret"].to_numpy(dtype=float)
    irx = days["irx"].to_numpy(dtype=float)
    irx_date = days["irx_date"].astype(str).to_numpy()
    rebal = days["rebal"].to_numpy(dtype=bool)
    ser = days["series"].to_numpy(dtype=float)
    late = late or {}
    if mode == "cash_start":
        seed = None
    elif mode == "seeded":
        seed = float(seed_held) if seed_held is not None else seed_weight(rule)
    else:
        if seed_held is None:
            raise ValueError("seeded_pending needs seed_held")
        seed = float(seed_held)

    st: dict[str, dict[str, Any]] = {}
    for v in VARIANTS:
        st[v] = {"held": seed if seed is not None else 0.0, "nav": 1.0, "pending": None,
                 "target": seed if mode == "seeded" else None, "hist": {}}

    out: list[dict] = []
    for i in range(len(days)):
        ret = float(spy_ret_all[i]) if i > 0 else None
        cash_r = irx[i] / 100.0 / TRADING_DAYS if i > 0 else None
        sv = None if math.isnan(ser[i]) else float(ser[i])
        date = days.index[i]
        late_items = late.get(pd.Timestamp(date), []) if i > 0 else []
        rec: dict[str, Any] = {
            "date": date, "strategy": sid, "spy_close": float(close[i]), "spy_dividend": float(spy_div[i]),
            "late_dividends": [],
            "irx_pct": float(irx[i]), "irx_date": irx_date[i],
            "spy_ret": ret, "cash_ret": cash_r,
        }
        for v in VARIANTS:
            s = st[v]
            if i == 0:
                s["hist"][pd.Timestamp(date)] = s["held"]
                if mode == "seeded":
                    rec[v] = {"signal": None, "fill": None, "traded": 0.0, "held_pre": s["held"],
                              "held": s["held"], "gross": None, "cost": 0.0, "net": None,
                              "nav": s["nav"], "target": s["target"]}
                    continue
                # cash_start / seeded_pending: the start signal is decided at row 0 from the book held there.
                h0 = s["held"]
                sig = signal(rule, h0, bool(rebal[i]), sv, is_start=True)
                if _DELAY1[v]:
                    s["pending"] = sig
                    fill, held, traded, cost = None, h0, 0.0, 0.0
                else:
                    fill = sig
                    held, traded, cost = _execute(h0, sig, cost_rate)
                    s["nav"] = 1.0 - cost
                s["held"] = held
                s["hist"][pd.Timestamp(date)] = held
                if sig is not None:
                    s["target"] = sig
                rec[v] = {"signal": sig, "fill": fill, "traded": traded, "held_pre": h0,
                          "held": held, "gross": None, "cost": cost, "net": None,
                          "nav": s["nav"], "target": s["target"]}
                continue
            c = cash_r if _CASH_ON[v] else 0.0
            H = s["held"]
            gross = H * ret + (1.0 - H) * c
            h_pre = H * (1.0 + ret) / (1.0 + gross)
            # late dividends observed today: cash receipt on the weight that held the stock through the ex-date
            credit = 0.0
            credit_lines = []
            for item in late_items:
                h_ex = s["hist"].get(pd.Timestamp(item["prev_date"]))
                if h_ex is None:
                    continue
                amt = h_ex * item["dividend"] / (item["prev_close"] - item["dividend"])
                credit += amt
                credit_lines.append({"ex_date": pd.Timestamp(item["ex_date"]).date().isoformat(),
                                     "dividend": float(item["dividend"]), "credit": amt})
            sig = signal(rule, h_pre, bool(rebal[i]), sv, is_start=False)
            if _DELAY1[v]:
                fill = s["pending"]
                s["pending"] = sig
            else:
                fill = sig
            held, traded, cost = _execute(h_pre, fill, cost_rate)
            net = gross + credit - cost
            s["nav"] = s["nav"] * (1.0 + net)
            s["held"] = held
            s["hist"][pd.Timestamp(date)] = held
            if sig is not None:
                s["target"] = sig
            rec[v] = {"signal": sig, "fill": fill, "traded": traded, "held_pre": h_pre, "held": held,
                      "gross": gross, "cost": cost, "net": net, "nav": s["nav"], "target": s["target"],
                      "late_credit": credit}
            if v == "headline":
                rec["late_dividends"] = credit_lines
        out.append(rec)
    return out


def simulate_all(days: pd.DataFrame, cfg: dict, *, mode: str = "cash_start", start: pd.Timestamp | None = None,
                 only: tuple[str, ...] | None = None, late: dict | None = None,
                 seed_held: dict | None = None) -> dict[str, list[dict]]:
    """Run every model strategy (S4 is never simulated here, see ledger.py).

    `days` may start before the epoch so that trailing series (63-day vol, 200-day SMA) are defined at `start`.
    The path itself starts at `start` (the epoch start, row 0 of the simulation). `late`: see prices.py.
    """
    res: dict[str, list[dict]] = {}
    for sid in MODEL_IDS:
        if only is not None and sid not in only:
            continue
        d = with_series(days, cfg, sid)
        if start is not None:
            d = d.loc[pd.Timestamp(start):]
        res[sid] = simulate_strategy(d, sid, cfg["strategies"][sid], cfg["cost_bps"], mode=mode, late=late,
                                     seed_held=(seed_held or {}).get(sid))
    return res


def build_days(close: pd.Series, ontime_div: pd.Series, irx_pct: pd.Series, rebal: pd.Series,
               cfg: dict) -> pd.DataFrame:
    """Per-session input frame. Every column at session t uses data dated <= t only.

    close: SPY unadjusted close. ontime_div: dividend credited on its ex-date (0 elsewhere). spy_ret uses the
    convention ret_t = close_t / (close_{t-1} - div_t) - 1 (see prices.py). irx_pct: ^IRX percent by date.
    rebal: True on the last session of each month.
    """
    idx = close.index
    union = idx.union(irx_pct.index)
    irx_full = irx_pct.reindex(union).ffill()
    date_src = pd.Series(irx_pct.index, index=irx_pct.index).reindex(union).ffill()
    df = pd.DataFrame(index=idx)
    df["spy_close"] = close.astype(float)
    df["spy_div"] = ontime_div.reindex(idx).fillna(0.0).astype(float)
    df["spy_ret"] = (df["spy_close"] / (df["spy_close"].shift(1) - df["spy_div"]) - 1.0)
    # total-return index (starts at 1.0): the price series the trend and volatility signals use, as in the reference
    df["spy"] = (1.0 + df["spy_ret"].fillna(0.0)).cumprod()
    df["irx"] = irx_full.reindex(idx).astype(float)
    df["irx_date"] = date_src.reindex(idx)
    df["rebal"] = rebal.reindex(idx).fillna(False).astype(bool)
    return df


def with_series(days: pd.DataFrame, cfg: dict, sid: str) -> pd.DataFrame:
    """Copy of `days` with the causal series for sid in column 'series' (NaN when the rule has none)."""
    out = days.copy()
    s = rule_series(cfg["strategies"][sid], days["spy"])
    out["series"] = s.to_numpy(dtype=float) if s is not None else np.nan
    return out
