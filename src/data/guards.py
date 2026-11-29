"""Guards that keep evaluation runs out of the sealed holdout window."""

from __future__ import annotations

from collections.abc import Iterable

import pandas as pd

SEALED_CUTOFF = "2026-04-24"


class SealedWindowError(ValueError):
    """Raised when an evaluation touches dates after the sealed-window cutoff."""


def assert_not_sealed(index_or_dates: Iterable | pd.Index, cutoff: str = SEALED_CUTOFF) -> None:
    """Raise SealedWindowError if any date in index_or_dates is after cutoff (inclusive).

    Accepts a DatetimeIndex, a MultiIndex with a 'date' level, a Series/DataFrame index, or any
    iterable of date-like values. Empty input passes.
    """
    if isinstance(index_or_dates, pd.MultiIndex):
        if "date" not in index_or_dates.names:
            raise ValueError("MultiIndex has no 'date' level to check")
        values = index_or_dates.get_level_values("date")
    else:
        values = index_or_dates
    dates = pd.to_datetime(pd.Index(list(values)) if not isinstance(values, pd.Index) else values)
    if len(dates) == 0:
        return
    limit = pd.Timestamp(cutoff)
    latest = pd.Timestamp(dates.max())
    if latest > limit:
        raise SealedWindowError(
            f"evaluation touches {latest.date()}, after the sealed-window cutoff {limit.date()}"
        )
