"""Independent replication of V0-V3 SPY + cash candidates, written from docs/phases/spy_cash_validation_plan.md (sections 3-5) only.

Conventions are documented in runs_replication/method.md.
"""
import math
import os

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
YF_CSV = os.path.join(HERE, "raw", "spy_yf.csv")
OUT_CSV = os.path.join(HERE, "replication_tables.csv")
CUTOFF = pd.Timestamp("2026-04-24")
DATA_START = pd.Timestamp("1993-01-29")
COST = 0.0010  # 10 bps per unit of turnover
ANN = 252
DRIFT_TH = 0.05
E_GRID = [0.4, 0.5, 0.56, 0.6, 0.7, 0.8]
VOL_TARGET = 0.10
VOL_WIN = 63
MA_WIN = 200
TREND_LOW = 0.25

WINDOWS = [
    ("full", "1993-01-29", "2026-04-24"),
    ("2008-2018", "2008-01-01", "2018-12-31"),
    ("holdout", "2019-01-01", "2026-04-24"),
    ("2000-2002_maxdd", "2000-03-01", "2002-12-31"),
    ("2008-2009_maxdd", "2008-01-01", "2009-12-31"),
]


def load_close():
    s = pd.read_csv(YF_CSV, parse_dates=["date"], index_col="date")["adj_close"].astype(float)
    assert s.index.is_monotonic_increasing and s.index.is_unique
    assert s.index.max() <= CUTOFF, "data after 2026-04-24 must not enter any result"
    assert s.index.min() == DATA_START, s.index.min()
    assert s.notna().all() and (s > 0).all()
    return s


def month_end_flags(idx):
    """True on the last trading day of each calendar month present in the data.

    The final row of the data set is never flagged, because its month is treated as incomplete
    (the sample ends on 2026-04-24, which is not the calendar month end).
    """
    months = idx.to_period("M")
    nxt = np.r_[months[1:], [None]]
    flags = np.array([(nm is not None and nm != m) for m, nm in zip(months, nxt)])
    return flags


def build_signals(close):
    ret = close.pct_change()
    vol63 = ret.rolling(VOL_WIN).std(ddof=1) * math.sqrt(ANN)  # needs 63 returns through t
    sma200 = close.rolling(MA_WIN).mean()  # needs 200 closes through t
    me = month_end_flags(close.index)
    return ret, vol63, sma200, me


def common_start(close, vol63, sma200, me):
    """First month-end on which both the V2 (63-day vol) and V3 (200-day MA) signals exist."""
    ok = (me & vol63.notna().values & sma200.notna().values)
    idx = int(np.argmax(ok))
    assert ok[idx]
    return idx


def target_fn(name, param, t, w, close, vol63, sma200, me, S):
    """Decision taken at the close of day t, given drifted weight w at that close.

    Returns the target exposure to apply from day t+1, or None for no change.
    """
    if name == "V0":
        return 1.0 if t == S else None
    if name == "V1":
        e = param
        if me[t] or abs(w - e) > DRIFT_TH:
            return e
        return None
    if name == "V2":
        if me[t]:
            v = vol63.iloc[t]
            if not v > 0:
                return 1.0
            return float(min(1.0, max(0.0, VOL_TARGET / v)))
        return None
    if name == "V3":
        if me[t]:
            return 1.0 if close.iloc[t] > sma200.iloc[t] else TREND_LOW
        return None
    raise ValueError(name)


def simulate(name, param, close, vol63, sma200, me, S):
    """Daily simulation from base close S (NAV = 1, cash at S) to the end of the data.

    Arrays are indexed by trading-day position. Day d return uses the weight set at close d-1.
    """
    ret = close.pct_change().values
    n = len(close)
    net = np.zeros(n)     # net strategy return on day d (after cost)
    hold = np.zeros(n)    # risky weight held during day d (start of day, post-trade)
    turn = np.zeros(n)    # one-way turnover executed on day d
    w = 0.0               # drifted risky weight at the close of the previous day
    pending = target_fn(name, param, S, w, close, vol63, sma200, me, S)  # signal at base close
    for d in range(S + 1, n):
        if pending is not None:
            h = pending
            t_ = abs(h - w)
        else:
            h = w
            t_ = 0.0
        r = ret[d]
        gross = 1.0 + h * r
        net[d] = (1.0 - COST * t_) * gross - 1.0
        hold[d] = h
        turn[d] = t_
        w = h * (1.0 + r) / gross if gross != 0 else 0.0  # drifted weight at close d
        assert -1e-12 <= h <= 1.0 + 1e-12  # exposure bounds: no leverage, no shorting
        pending = target_fn(name, param, d, w, close, vol63, sma200, me, S)
    return pd.DataFrame({"net": net, "hold": hold, "turn": turn}, index=close.index)


def window_slice(sim, S, start, end):
    dates = sim.index
    mask = (dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))
    pos = np.where(mask)[0]
    pos = pos[pos > S]  # returns exist only after the base close
    assert len(pos) > 0
    base = pos[0] - 1
    assert base >= S
    assert dates[pos[-1]] <= CUTOFF
    return pos, base


def metrics(sim, S, start, end):
    pos, base = window_slice(sim, S, start, end)
    rr = sim["net"].values[pos]
    hold = sim["hold"].values[pos]
    turn = sim["turn"].values[pos]
    dates = sim.index
    navw = np.r_[1.0, np.cumprod(1.0 + rr)]
    years = (dates[pos[-1]] - dates[base]).days / 365.25
    cagr = navw[-1] ** (1.0 / years) - 1.0
    vol = rr.std(ddof=1) * math.sqrt(ANN)
    sharpe = cagr / vol
    dd_dev = math.sqrt(np.mean(np.minimum(rr, 0.0) ** 2)) * math.sqrt(ANN)
    sortino = cagr / dd_dev
    peak = np.maximum.accumulate(navw)
    maxdd = float(np.min(navw / peak - 1.0))
    calmar = cagr / abs(maxdd)
    turnover = float(np.sum(turn)) / years  # turn already restricted to window days via pos
    avg_exp = float(np.mean(hold))
    return {
        "cagr": 100 * cagr,
        "vol": 100 * vol,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "maxdd": 100 * maxdd,
        "turnover": turnover,
        "avg_exposure": avg_exp,
        "_base": dates[base].date().isoformat(),
        "_end": dates[pos[-1]].date().isoformat(),
        "_days": len(pos),
        "_years": years,
    }


def candidates():
    out = [("V0_SPY_buyhold", "V0", None)]
    out += [(f"V1_static_e{e:.2f}", "V1", e) for e in E_GRID]
    out += [("V2_voltarget_10pct", "V2", None), ("V3_trend200_0.25", "V3", None)]
    return out


def main():
    close = load_close()
    ret, vol63, sma200, me = build_signals(close)
    S = common_start(close, vol63, sma200, me)
    print("common start (base close, first month-end with V2 and V3 signals):", close.index[S].date())
    rows = []
    log = []
    for label, name, param in candidates():
        sim = simulate(name, param, close, vol63, sma200, me, S)
        for wname, a, b in WINDOWS:
            m = metrics(sim, S, a, b)
            rows.append({
                "candidate": label,
                "window": wname,
                "cagr": round(m["cagr"], 4),
                "vol": round(m["vol"], 4),
                "sharpe": round(m["sharpe"], 4),
                "sortino": round(m["sortino"], 4),
                "calmar": round(m["calmar"], 4),
                "maxdd": round(m["maxdd"], 4),
                "turnover": round(m["turnover"], 4),
                "avg_exposure": round(m["avg_exposure"], 4),
            })
            log.append((label, wname, m["_base"], m["_end"], m["_days"]))
    df = pd.DataFrame(rows)
    df.to_csv(OUT_CSV, index=False)
    for entry in log[:len(WINDOWS)]:
        print("window", entry[1], "base", entry[2], "end", entry[3], "days", entry[4])
    print(df.to_string(index=False))
    print("wrote", OUT_CSV)


if __name__ == "__main__":
    main()
