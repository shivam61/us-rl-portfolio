"""SPY + cash validation candidates (docs/phases/spy_cash_validation_plan.md, sections 3-5).

Conventions
- Signals use closes up to and including day t only. A target decided at close t is executed at
  close t + delay (delay=1 is the plan's "fill at close t+1"); the position then earns returns from
  day t + delay + 1 onward (delay=0 is a same-close fill, earning from t+1).
- Cost: cost_bps per unit of traded weight (|new - drifted old|), charged at the execution close.
- Holdings drift between rebalances. Cash earns 0% or a daily T-bill accrual (yield / 100 / 252).
- Metrics follow src/reporting/metrics.py (daily returns, 252 periods, CAGR from total return,
  Sortino on the std of negative returns only). Bootstrap inference is monthly (src/eval/bootstrap.py).
- Data after SEALED_CUTOFF is refused everywhere (assert_pre_cutoff).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.eval.bootstrap import monthly_returns

CUTOFF = pd.Timestamp("2026-04-24")
TRADING_DAYS = 252
DRIFT_BAND = 0.05

BOOK = {
    "holdout": {"cagr": 0.091, "sharpe": 0.74, "calmar": 0.43, "maxdd": -0.210},
    "2008-2018": {"cagr": 0.059, "sharpe": 0.49, "calmar": 0.29, "maxdd": -0.206},
    "3y": {"cagr": 0.116, "sharpe": 1.26, "calmar": 1.23, "maxdd": -0.094},
}

WINDOWS = {
    "full": ("1993-01-29", "2026-04-24"),
    "2000-2002": ("2000-01-01", "2002-12-31"),
    "2008-2009": ("2008-01-01", "2009-12-31"),
    "2008-2018": ("2008-01-01", "2018-12-31"),
    "holdout": ("2019-01-01", "2026-04-24"),
    "3y": ("2023-04-25", "2026-04-24"),
}

SUBPERIODS = {
    "1993-2002": ("1993-01-01", "2002-12-31"),
    "2003-2010": ("2003-01-01", "2010-12-31"),
    "2011-2018": ("2011-01-01", "2018-12-31"),
    "2019-2026-04": ("2019-01-01", "2026-04-24"),
}


def assert_pre_cutoff(index: pd.DatetimeIndex) -> None:
    """Refuse any data dated after the plan's data cutoff (sealed window 2026-05..11 included)."""
    if len(index) and pd.DatetimeIndex(index).max() > CUTOFF:
        raise ValueError(f"data after {CUTOFF.date()} must not enter any result: max {pd.DatetimeIndex(index).max().date()}")


def clean_price_frame(df: pd.DataFrame, col: str) -> pd.Series:
    """Return a sorted, de-duplicated daily series for one column, cut at CUTOFF, with cutoff asserted."""
    cols = {c.lower().replace(" ", "_"): c for c in df.columns}
    s = df[cols[col]].astype(float).copy()
    s.index = pd.to_datetime(s.index)
    s = s.sort_index()
    s = s[~s.index.duplicated()]
    assert_pre_cutoff(s.index)
    return s[s.index <= CUTOFF].dropna()


def daily_cash_return(yield_pct: pd.Series | None, index: pd.DatetimeIndex) -> np.ndarray:
    """Daily cash return on the given trading calendar: zeros, or T-bill yield (percent, annual) / 100 / 252."""
    if yield_pct is None:
        return np.zeros(len(index))
    assert_pre_cutoff(yield_pct.index)
    y = yield_pct.reindex(index).ffill().bfill()
    return (y.to_numpy(dtype=float) / 100.0) / TRADING_DAYS


def simple_returns(prices: pd.Series) -> np.ndarray:
    r = np.array(prices.pct_change().to_numpy(dtype=float), copy=True)
    r[0] = 0.0
    return r


def month_end_mask(index: pd.DatetimeIndex) -> np.ndarray:
    s = pd.Series(np.arange(len(index)), index=index)
    last = s.groupby(index.to_period("M")).transform("max").to_numpy()
    return last == np.arange(len(index))


# ---------------------------------------------------------------- signals (close t, using data <= t only)

def static_target(index: pd.DatetimeIndex, e: float) -> np.ndarray:
    """V1 target: e at every month-end close, NaN elsewhere."""
    t = np.full(len(index), np.nan)
    t[month_end_mask(index)] = e
    return t


def vol_target_exposure(prices: pd.Series, vol_window: int = 63, target_vol: float = 0.10,
                        floor: float = 0.0, cap: float = 1.0) -> np.ndarray:
    """V2 target at month-end closes: min(cap, target_vol / trailing annualised vol), floored at 0."""
    index = prices.index
    r = prices.pct_change()
    vol = r.rolling(vol_window, min_periods=vol_window).std(ddof=1) * np.sqrt(TRADING_DAYS)
    with np.errstate(divide="ignore", invalid="ignore"):
        raw = np.where(vol.to_numpy() > 0, target_vol / vol.to_numpy(), cap)
    expo = np.clip(raw, floor, cap)
    expo = np.where(np.isfinite(vol.to_numpy()), expo, np.nan)
    out = np.full(len(index), np.nan)
    me = month_end_mask(index)
    out[me] = expo[me]
    return out


def trend_exposure(prices: pd.Series, ma_window: int = 200, off: float = 0.25, on: float = 1.0) -> np.ndarray:
    """V3 target at month-end closes: on if close > trailing SMA(ma_window) (incl. today), else off."""
    index = prices.index
    sma = prices.rolling(ma_window, min_periods=ma_window).mean()
    sig = np.where(prices.to_numpy() > sma.to_numpy(), on, off).astype(float)
    sig = np.where(np.isfinite(sma.to_numpy()), sig, np.nan)
    out = np.full(len(index), np.nan)
    me = month_end_mask(index)
    out[me] = sig[me]
    return out


# ---------------------------------------------------------------- engine

def simulate(ret: np.ndarray, cash_ret: np.ndarray, target: np.ndarray, *,
             init_target: float | None = None, drift_target: float | None = None,
             drift_band: float = DRIFT_BAND, cost_bps: float = 10.0, delay: int = 1) -> dict:
    """Daily simulation of SPY-plus-cash weights.

    ret, cash_ret: daily simple returns (index 0 unused). target: target weight at each close (NaN = no
    signal). init_target: weight bought at close 0 (entry cost charged on day 1). drift_target: if set,
    also rebalance to it whenever the drifted weight is more than drift_band away (V1 rule).
    Returns daily net returns, held exposure (weight earning that day's return) and traded weight.
    """
    if delay < 0:
        raise ValueError("delay must be >= 0")
    n = len(ret)
    cost = cost_bps / 1e4
    net = np.zeros(n)
    expo = np.zeros(n)
    turn = np.zeros(n)
    h = 0.0
    pending: dict[int, float] = {}
    entry_cost = 0.0
    if init_target is not None:
        turn[0] = abs(init_target - h)
        entry_cost = cost * turn[0]
        h = float(init_target)
    for d in range(1, n):
        r = ret[d]
        c = cash_ret[d]
        gross = h * r + (1.0 - h) * c
        expo[d] = h
        h_post = h * (1.0 + r) / (1.0 + gross)
        if not np.isnan(target[d]):
            pending[d + delay] = float(target[d])
        if drift_target is not None and not any(k > d for k in pending) and abs(h_post - drift_target) > drift_band:
            pending[d + delay] = float(drift_target)
        cost_d = 0.0
        if d in pending:
            new = pending.pop(d)
            trade = abs(new - h_post)
            cost_d = cost * trade
            turn[d] = trade
            h = new
        else:
            h = h_post
        net[d] = gross - cost_d
        if d == 1:
            net[d] -= entry_cost
    if init_target is not None:
        turn[1] += turn[0]  # entry trade is booked on day 1 (day 0 has no return)
    if np.any(expo[1:] < -1e-12) or np.any(expo[1:] > 1.0 + 1e-12):
        raise ValueError("exposure left [0, 1]")
    return {"net": net[1:], "expo": expo[1:], "turn": turn[1:]}


def run_candidate(prices: pd.Series, candidate: str, *, cash_yield: pd.Series | None = None,
                  cost_bps: float = 10.0, delay: int = 1, **params) -> dict:
    """Run one candidate. candidate in {'V0', 'V1', 'V2', 'V3'}; returns series with dates index[1:]."""
    index = prices.index
    ret = simple_returns(prices)
    cash = daily_cash_return(cash_yield, index)
    if candidate == "V0":
        out = simulate(ret, cash, np.full(len(index), np.nan), init_target=1.0,
                       cost_bps=cost_bps, delay=delay)
    elif candidate == "V1":
        e = float(params["e"])
        out = simulate(ret, cash, static_target(index, e), init_target=e, drift_target=e,
                       cost_bps=cost_bps, delay=delay)
    elif candidate == "V2":
        tgt = vol_target_exposure(prices, params.get("vol_window", 63), params.get("target_vol", 0.10),
                                  0.0, 1.0)
        out = simulate(ret, cash, tgt, cost_bps=cost_bps, delay=delay)
    elif candidate == "V3":
        tgt = trend_exposure(prices, params.get("ma_window", 200), params.get("off", 0.25), 1.0)
        out = simulate(ret, cash, tgt, cost_bps=cost_bps, delay=delay)
    else:
        raise ValueError(f"unknown candidate {candidate!r}")
    idx = index[1:]
    return {"net": pd.Series(out["net"], index=idx), "expo": pd.Series(out["expo"], index=idx),
            "turn": pd.Series(out["turn"], index=idx)}


# ---------------------------------------------------------------- metrics

def _cagr(r: pd.Series) -> float:
    n = len(r)
    if n == 0:
        return float("nan")
    total = float(np.prod(1.0 + r.to_numpy()) - 1.0)
    return (1.0 + total) ** (TRADING_DAYS / n) - 1.0


def max_drawdown_info(r: pd.Series) -> tuple[float, float]:
    """Max drawdown and its duration in calendar days from the prior peak to recovery (or window end)."""
    nav = np.concatenate([[1.0], np.cumprod(1.0 + r.to_numpy())])
    dates = pd.DatetimeIndex([r.index[0] - pd.Timedelta(days=1)]).append(pd.DatetimeIndex(r.index))
    peak_idx = np.maximum.accumulate(nav)
    dd = nav / peak_idx - 1.0
    trough = int(np.argmin(dd))
    mdd = float(dd[trough])
    if mdd == 0.0:
        return 0.0, 0.0
    peak = int(np.argmax(nav[: trough + 1]))
    rec = np.where(nav[trough:] >= nav[peak])[0]
    end = len(nav) - 1
    rec_idx = trough + int(rec[0]) if len(rec) else end
    return mdd, float((dates[rec_idx] - dates[peak]).days)


def metrics(net: pd.Series, cash: pd.Series | None, expo: pd.Series | None, turn: pd.Series | None) -> dict:
    net = net.dropna()
    n = len(net)
    if n < 2:
        raise ValueError("window too short")
    years = n / TRADING_DAYS
    cagr = _cagr(net)
    vol = float(net.std(ddof=1) * np.sqrt(TRADING_DAYS))
    neg = net[net < 0]
    dvol = float(neg.std(ddof=1) * np.sqrt(TRADING_DAYS)) if len(neg) > 1 else float("nan")
    mdd, dur = max_drawdown_info(net)
    if cash is not None:
        c_cagr = _cagr(cash.reindex(net.index).fillna(0.0))
        sharpe_xs = (cagr - c_cagr) / vol if vol > 0 else float("nan")
    else:
        sharpe_xs = float("nan")
    monthly = (1.0 + net).groupby(net.index.to_period("M")).prod() - 1.0
    calendar = (1.0 + net).groupby(net.index.year).prod() - 1.0
    return {
        "cagr": cagr,
        "vol": vol,
        "sharpe": cagr / vol if vol > 0 else float("nan"),
        "sharpe_xs": sharpe_xs,
        "sortino": cagr / dvol if dvol and dvol > 0 else float("nan"),
        "calmar": cagr / abs(mdd) if mdd < 0 else float("nan"),
        "maxdd": mdd,
        "maxdd_days": dur,
        "worst_month": float(monthly.min()),
        "worst_year": float(calendar.min()),
        "turnover": float(turn.sum() / years) if turn is not None else float("nan"),
        "avg_exposure": float(expo.mean()) if expo is not None else float("nan"),
        "years": years,
    }


def window_slice(s: pd.Series | pd.DataFrame, window: str) -> pd.Series:
    start, end = WINDOWS[window] if window in WINDOWS else SUBPERIODS[window]
    assert_pre_cutoff(pd.DatetimeIndex([pd.Timestamp(end)]))
    return s.loc[pd.Timestamp(start): pd.Timestamp(end)]


def monthly_series(net: pd.Series) -> pd.Series:
    """Calendar-month compounding of daily net returns (bootstrap input)."""
    return monthly_returns(net)
