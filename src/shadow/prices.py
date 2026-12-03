"""NYSE session calendar, month-end flags, and the ledger's own append-only price store.

The store lives at <root>/prices/ (gitignored). It is never data/raw. Prices already stored are never
overwritten: yfinance adjusted closes are revised after dividends, and a revision must not silently change
history that a record already used. Revisions are counted and reported instead.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from .paths import assert_root_ok, safe_path

SPY_FILE = "spy.csv"   # date, adj_close, close
IRX_FILE = "irx.csv"   # date, close (percent)
SESSION_CLOSE_LAG = timedelta(minutes=30)  # a bar counts as complete 30 min after the NYSE close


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
    """True where the session is the last NYSE session of its calendar month (uses the public calendar, not prices)."""
    idx = pd.DatetimeIndex(index).normalize()
    if len(idx) == 0:
        return pd.Series([], dtype=bool)
    cal = sessions(idx.min(), idx.max() + pd.Timedelta(days=40))
    nxt = {}
    for i, d in enumerate(cal[:-1]):
        nxt[d] = cal[i + 1]
    out = []
    for d in idx:
        n = nxt.get(d)
        if n is None:
            raise ValueError(f"no following NYSE session known for {d.date()}; calendar window too short")
        out.append(n.month != d.month or n.year != d.year)
    return pd.Series(out, index=idx)


def completed_sessions(now: datetime, start, end) -> pd.DatetimeIndex:
    """NYSE sessions in [start, end] whose close plus 30 minutes is before `now` (UTC-aware)."""
    closes = session_close_utc(start, end)
    now_utc = pd.Timestamp(now).tz_convert("UTC") if pd.Timestamp(now).tzinfo else pd.Timestamp(now).tz_localize("UTC")
    done = closes[closes + SESSION_CLOSE_LAG <= now_utc]
    return pd.DatetimeIndex(done.index)


# ----------------------------------------------------------------------------- store

@dataclass
class Store:
    spy: pd.DataFrame   # index date; columns adj_close, close
    irx: pd.Series      # index date; percent

    @property
    def spy_adj(self) -> pd.Series:
        return self.spy["adj_close"].astype(float)


def _store_paths(root: Path) -> tuple[Path, Path]:
    base = assert_root_ok(root) / "prices"
    return safe_path(base / SPY_FILE, root), safe_path(base / IRX_FILE, root)


def load_store(root: str | Path) -> Store:
    spy_p, irx_p = _store_paths(Path(root))
    if spy_p.exists():
        spy = pd.read_csv(spy_p, parse_dates=["date"]).set_index("date").sort_index()
    else:
        spy = pd.DataFrame(columns=["adj_close", "close"], index=pd.DatetimeIndex([], name="date"), dtype=float)
    if irx_p.exists():
        irx_df = pd.read_csv(irx_p, parse_dates=["date"]).set_index("date").sort_index()
        irx = irx_df["close"].astype(float)
    else:
        irx = pd.Series(dtype=float, index=pd.DatetimeIndex([], name="date"))
    return Store(spy=spy, irx=irx)


def _merge(existing: pd.DataFrame, new: pd.DataFrame) -> tuple[pd.DataFrame, int, int]:
    """Append-only merge of two frames with the same columns. Returns (merged, n_added, n_revised_ignored)."""
    new = new.copy()
    new.index = pd.DatetimeIndex(new.index).normalize()
    new = new[~new.index.duplicated(keep="last")]
    if len(existing) == 0:
        return new.sort_index(), len(new), 0
    add = new.loc[~new.index.isin(existing.index)]
    common = new.index.intersection(existing.index)
    diff = (new.loc[common].astype(float) - existing.loc[common].astype(float)).abs().max(axis=1) if len(common) else None
    revised = int((diff > 1e-12).sum()) if diff is not None else 0
    merged = pd.concat([existing, add]).sort_index()
    return merged, len(add), revised


def merge_into_store(root: str | Path, spy_new: pd.DataFrame, irx_new: pd.Series) -> dict:
    """Write new SPY and ^IRX rows into <root>/prices. Existing dates are never overwritten."""
    root = Path(root)
    spy_p, irx_p = _store_paths(root)
    cur = load_store(root)
    irx_cur = cur.irx.to_frame("close")
    irx_new_f = irx_new.to_frame("close") if isinstance(irx_new, pd.Series) else irx_new[["close"]]
    spy_m, spy_add, spy_rev = _merge(cur.spy[["adj_close", "close"]], spy_new[["adj_close", "close"]])
    irx_m, irx_add, irx_rev = _merge(irx_cur, irx_new_f)
    spy_p.parent.mkdir(parents=True, exist_ok=True)
    spy_m.index.name = "date"
    spy_m.to_csv(spy_p, float_format="%.17g")
    irx_m.index.name = "date"
    irx_m.to_csv(irx_p, float_format="%.17g")
    return {"spy_added": spy_add, "irx_added": irx_add,
            "spy_revised_ignored": spy_rev, "irx_revised_ignored": irx_rev}


def fetch_yahoo(symbol: str, start, end) -> pd.DataFrame:
    """Daily bars from yfinance with unadjusted close and adjusted close. Imported lazily."""
    import yfinance as yf

    raw = yf.download(symbol, start=pd.Timestamp(start).date().isoformat(),
                      end=pd.Timestamp(end).date().isoformat(), auto_adjust=False, progress=False, actions=False)
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    df = raw[["Close", "Adj Close"]].rename(columns={"Close": "close", "Adj Close": "adj_close"}) \
        if "Adj Close" in raw.columns else raw[["Close"]].rename(columns={"Close": "close"})
    df.index = pd.DatetimeIndex(df.index).tz_localize(None).normalize()
    return df.dropna(subset=["close"])


def fetch_into_store(root: str | Path, now: datetime, history_days: int = 800) -> dict:
    """Fetch SPY and ^IRX (yfinance) and append into the ledger's own store."""
    end = pd.Timestamp(now).tz_convert("UTC").tz_localize(None) if pd.Timestamp(now).tzinfo else pd.Timestamp(now)
    start = end - pd.Timedelta(days=history_days)
    spy = fetch_yahoo("SPY", start, end + pd.Timedelta(days=1))
    irx = fetch_yahoo("^IRX", start, end + pd.Timedelta(days=1))["close"]
    return merge_into_store(root, spy, irx)
