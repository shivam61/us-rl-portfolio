"""Point-in-time membership helpers shared by feature and score code."""

from __future__ import annotations

import pandas as pd


def member_flags(members: pd.DataFrame, panel_index: pd.MultiIndex) -> pd.Series:
    """Boolean flag per (date, ticker) row of panel_index: True if the ticker is an active member.

    members is a date x ticker boolean frame. Each panel date takes the latest membership row on or
    before it (ffill), the same convention as the B.2 active mask. Dates before the first membership
    row, and tickers missing from members, are not members.
    """
    dates = pd.DatetimeIndex(panel_index.get_level_values("date").unique()).sort_values()
    m = members.astype(bool).copy()
    m.index = pd.DatetimeIndex(m.index)
    m = m.sort_index()
    aligned = m.reindex(dates, method="ffill")
    stacked = aligned.stack(future_stack=True)
    stacked.index.names = ["date", "ticker"]
    return stacked.reindex(panel_index).fillna(False).astype(bool)
