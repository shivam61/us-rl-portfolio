"""Download full SPY history and ^IRX (13-week T-bill yield) into runs_spycash/data via yfinance.

Downloads stop at 2026-04-24 (inclusive) so nothing after the plan's data cutoff is written.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import yfinance as yf

OUT = Path(__file__).resolve().parents[1] / "runs_spycash" / "data"
CUTOFF = pd.Timestamp("2026-04-24")


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df.index = pd.to_datetime(df.index).tz_localize(None)
    df.index.name = "date"
    return df[df.index <= CUTOFF]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    spy = yf.download("SPY", start="1993-01-01", end="2026-04-25", auto_adjust=False,
                      progress=False, threads=False)
    spy = _clean(spy)
    spy.to_parquet(OUT / "spy_yf_full.parquet")
    irx = yf.download("^IRX", start="1993-01-01", end="2026-04-25", auto_adjust=False,
                      progress=False, threads=False)
    irx = _clean(irx)
    irx.to_parquet(OUT / "irx_yf.parquet")
    print("SPY", spy.shape, spy.index.min().date(), spy.index.max().date())
    print("IRX", irx.shape, irx.index.min().date(), irx.index.max().date())


if __name__ == "__main__":
    main()
