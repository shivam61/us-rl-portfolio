"""NYSE session calendar, month-end flags, and the ledger's own append-only price and dividend store.

The store lives at <root>/prices/ (gitignored). It is never data/raw.

Store contents (all append-only):
  spy.csv            SPY unadjusted close by session (split-adjusted by the source, not dividend-adjusted).
  spy_dividends.csv  one fact per ex-date: ex_date, dividend (cash per share), observed_on.
  irx.csv            ^IRX close (percent), by session.

Why not adjusted closes: yfinance rewrites every past adjusted close when a dividend is paid, so a stored
adjusted series mixes adjustment bases and silently drops dividends. Total return is therefore built from the
unadjusted close and the dividend facts:  ret_t = close_t / (close_{t-1} - dividend_t) - 1, which equals the
adjusted-close return of the same convention (dividend_t = 0 on non-ex dates).

Point-in-time rule. A dividend fact is credited on its ex-date only if it was observed on or before that date
(observed_on <= ex_date). A fact first observed after its ex-date is LATE:
  - it never changes any record dated before its observation day (those records are final);
  - it is credited on the first session on or after observed_on, as a cash receipt
        credit = H_prev * dividend / (close_{ex-1} - dividend)
    where H_prev is the SPY weight held on the session before the ex-date on that path;
  - the day record carries late_dividends = [{ex_date, dividend, credit}] and late_credit;
  - held weights are not re-levered for the credit (a documented approximation; the credit is cash).
Historical facts fetched on the first (empty-store) fetch are treated as known on their ex-date.
Revised values for an already-stored close or dividend are counted and ignored, never written.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import pandas as pd

from .paths import assert_root_ok, safe_path

SPY_FILE = "spy.csv"
DIV_FILE = "spy_dividends.csv"
IRX_FILE = "irx.csv"
SESSION_CLOSE_LAG = pd.Timedelta(minutes=30)  # a bar counts as complete 30 min after the NYSE close


def _calendar():
    import pandas_market_calendars as mcal  # project dependency

    return mcal.get_calendar("NYSE")


def sessions(start, end) -> pd.DatetimeIndex:
    sch = _calendar().schedule(start_date=pd.Timestamp(start).date(), end_date=pd.Timestamp(end).date())
    return pd.DatetimeIndex(sch.index).tz_localize(None).normalize()


def session_close_utc(start, end) -> pd.Series:
    sch = _calendar().schedule(start_date=pd.Timestamp(start).date(), end_date=pd.Timestamp(end).date())
    closes = pd.to_datetime(sch["market_close"], utc=True)
    closes.index = pd.DatetimeIndex(sch.index).tz_localize(None).normalize()
    return closes


def month_end_flags(index: pd.DatetimeIndex) -> pd.Series:
    """True where the session is the last NYSE session of its calendar month (public calendar, not prices)."""
    idx = pd.DatetimeIndex(index).normalize()
    if len(idx) == 0:
        return pd.Series([], dtype=bool)
    cal = sessions(idx.min(), idx.max() + pd.Timedelta(days=40))
    nxt = {d: cal[i + 1] for i, d in enumerate(cal[:-1])}
    out = []
    for d in idx:
        n = nxt.get(d)
        if n is None:
            raise ValueError(f"no following NYSE session known for {d.date()}; calendar window too short")
        out.append(n.month != d.month or n.year != d.year)
    return pd.Series(out, index=idx)


def completed_sessions(now: datetime, start, end) -> pd.DatetimeIndex:
    """NYSE sessions in [start, end] whose close plus 30 minutes is before `now`."""
    closes = session_close_utc(start, end)
    now_ts = pd.Timestamp(now)
    now_utc = now_ts.tz_convert("UTC") if now_ts.tzinfo else now_ts.tz_localize("UTC")
    done = closes[closes + SESSION_CLOSE_LAG <= now_utc]
    return pd.DatetimeIndex(done.index)


# ----------------------------------------------------------------------------- store

@dataclass
class Store:
    close: pd.Series        # SPY unadjusted close, index = session date
    irx: pd.Series          # ^IRX percent, index = date
    divs: pd.DataFrame      # index = ex_date; columns dividend, observed_on (Timestamp)


def _paths(root: str) -> dict:
    base = assert_root_ok(root) / "prices"
    return {k: safe_path(base / f, root) for k, f in
            (("spy", SPY_FILE), ("div", DIV_FILE), ("irx", IRX_FILE))}


def load_store(root) -> Store:
    p = _paths(root)
    if p["spy"].exists():
        close = pd.read_csv(p["spy"], parse_dates=["date"]).set_index("date")["close"].sort_index()
    else:
        close = pd.Series(dtype=float, index=pd.DatetimeIndex([], name="date"))
    if p["irx"].exists():
        irx = pd.read_csv(p["irx"], parse_dates=["date"]).set_index("date")["close"].sort_index()
    else:
        irx = pd.Series(dtype=float, index=pd.DatetimeIndex([], name="date"))
    if p["div"].exists():
        d = pd.read_csv(p["div"], parse_dates=["ex_date", "observed_on"]).set_index("ex_date").sort_index()
    else:
        d = pd.DataFrame(columns=["dividend", "observed_on"], index=pd.DatetimeIndex([], name="ex_date"))
    return Store(close=close.astype(float), irx=irx.astype(float), divs=d)


def _write(path, series_or_frame, index_name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = series_or_frame.copy()
    out.index.name = index_name
    out.to_csv(path, float_format="%.17g")


def merge_into_store(root, close_new: pd.Series, divs_new: pd.Series, irx_new: pd.Series,
                     observed_on: pd.Timestamp, history: bool) -> dict:
    """Append new closes, dividend facts and ^IRX values. Never overwrites a stored value.

    divs_new: nonzero cash dividends by ex-date. history=True (first fetch, store empty): facts count as known on
    their ex-date. Otherwise a new fact is observed on `observed_on` (late if that is after its ex-date).
    """
    p = _paths(root)
    cur = load_store(root)
    counts = {"close_added": 0, "close_revised_ignored": 0, "dividends_added": 0,
              "dividends_revised_ignored": 0, "irx_added": 0, "irx_revised_ignored": 0,
              "late_dividends_added": 0}

    def merge(existing: pd.Series, new: pd.Series, key: str) -> pd.Series:
        new = new.copy()
        new.index = pd.DatetimeIndex(new.index).normalize()
        new = new[~new.index.duplicated(keep="last")].dropna()
        common = new.index.intersection(existing.index)
        counts[f"{key}_revised_ignored"] = int(((new.loc[common] - existing.loc[common]).abs() > 1e-12).sum())
        add = new[~new.index.isin(existing.index)]
        counts[f"{key}_added"] = len(add)
        return pd.concat([existing, add]).sort_index()

    close_m = merge(cur.close, close_new, "close")
    irx_m = merge(cur.irx, irx_new, "irx")
    _write(p["spy"], close_m.to_frame("close"), "date")
    _write(p["irx"], irx_m.to_frame("close"), "date")

    divs = cur.divs.copy()
    for ex, amt in divs_new.items():
        ex = pd.Timestamp(ex).normalize()
        if ex in divs.index:
            if abs(float(divs.loc[ex, "dividend"]) - float(amt)) > 1e-12:
                counts["dividends_revised_ignored"] += 1
            continue
        obs = ex if history else pd.Timestamp(observed_on).normalize()
        divs.loc[ex] = {"dividend": float(amt), "observed_on": obs}
        counts["dividends_added"] += 1
        if obs > ex:
            counts["late_dividends_added"] += 1
    divs = divs.sort_index()
    divs.index.name = "ex_date"
    divs.to_csv(p["div"], float_format="%.17g")
    return counts


@dataclass
class TotalReturnInputs:
    close: pd.Series        # closes up to as_of
    ontime: pd.Series       # dividend credited on its own ex-date (0 elsewhere), index = close index
    spy_ret: pd.Series     # close_t / (close_{t-1} - ontime_t) - 1 (first value NaN)
    late: dict              # observation session -> list of late-dividend credit inputs
    unmatched: int          # facts whose ex-date has no stored close (not used)


def total_return_inputs(store: Store, as_of: pd.Timestamp) -> TotalReturnInputs:
    """Point-in-time SPY total-return inputs as they stand at `as_of`. Uses only facts observed by then."""
    c = store.close[store.close.index <= as_of]
    ontime = pd.Series(0.0, index=c.index)
    late: dict = {}
    unmatched = 0
    for ex, row in store.divs.iterrows():
        if ex > as_of:
            continue
        if ex not in c.index:
            unmatched += 1
            continue
        amt = float(row["dividend"])
        obs = pd.Timestamp(row["observed_on"])
        if obs <= ex:
            ontime.loc[ex] = amt
            continue
        pos = c.index.searchsorted(obs)  # first stored session on or after the observation day
        if pos >= len(c.index):
            continue  # observed after as_of: not known yet
        p = c.index.get_loc(ex)
        if p == 0:
            continue  # no previous close in the store: nothing can be held before it
        late.setdefault(c.index[pos], []).append({
            "ex_date": ex, "dividend": amt, "observed_on": obs,
            "prev_date": c.index[p - 1], "prev_close": float(c.iloc[p - 1]),
        })
    ret = c / (c.shift(1) - ontime) - 1.0
    return TotalReturnInputs(close=c, ontime=ontime, spy_ret=ret, late=late, unmatched=unmatched)


def fetch_yahoo(symbol: str, start, end, actions: bool = False) -> pd.DataFrame:
    """Daily bars from yfinance: unadjusted Close (and Dividends when actions=True). Imported lazily."""
    import yfinance as yf

    raw = yf.download(symbol, start=pd.Timestamp(start).date().isoformat(),
                      end=pd.Timestamp(end).date().isoformat(), auto_adjust=False, progress=False,
                      actions=actions)
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    cols = {"Close": "close"}
    if actions:
        cols["Dividends"] = "dividend"
    df = raw[list(cols)].rename(columns=cols)
    df.index = pd.DatetimeIndex(df.index).tz_localize(None).normalize()
    return df.dropna(subset=["close"])


def fetch_into_store(root, now: datetime, history_days: int = 800) -> dict:
    """Fetch SPY (close and dividends) and ^IRX into the ledger's store. Only completed sessions are stored."""
    now_ts = pd.Timestamp(now)
    now_naive = now_ts.tz_convert("UTC").tz_localize(None) if now_ts.tzinfo else now_ts
    start = now_naive - pd.Timedelta(days=history_days)
    store = load_store(root)
    history = len(store.close) == 0
    spy = fetch_yahoo("SPY", start, now_naive + pd.Timedelta(days=1), actions=True)
    irx = fetch_yahoo("^IRX", start, now_naive + pd.Timedelta(days=1))["close"]
    done = completed_sessions(now, start, now_naive)
    if len(done) == 0:
        raise ValueError("no completed session in the fetch window")
    asof = done.max()
    # a partial bar for today is never stored: the source may still be trading
    spy = spy[spy.index <= asof]
    irx = irx[irx.index <= asof]
    divs = spy["dividend"][spy["dividend"] > 0] if "dividend" in spy else pd.Series(dtype=float)
    return merge_into_store(root, spy["close"], divs, irx, asof, history)
