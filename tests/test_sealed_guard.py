"""Sealed-window guard (selection_improvement_plan.md section 4, F4)."""

import pandas as pd
import pytest

from src.data.guards import SEALED_CUTOFF, SealedWindowError, assert_not_sealed


def test_default_cutoff_is_2026_04_24():
    assert SEALED_CUTOFF == "2026-04-24"


def test_raises_for_date_after_cutoff():
    with pytest.raises(SealedWindowError):
        assert_not_sealed(pd.DatetimeIndex(["2026-04-23", "2026-04-27"]))


def test_raises_for_first_sealed_day():
    with pytest.raises(SealedWindowError):
        assert_not_sealed(pd.DatetimeIndex(["2026-05-01"]))


def test_cutoff_day_itself_is_allowed():
    assert_not_sealed(pd.DatetimeIndex(["2019-01-02", "2026-04-24"]))


def test_multiindex_uses_date_level():
    index = pd.MultiIndex.from_product([pd.to_datetime(["2026-04-24", "2026-06-01"]), ["AAA"]], names=["date", "ticker"])
    with pytest.raises(SealedWindowError):
        assert_not_sealed(index)
    assert_not_sealed(index[:1])


def test_multiindex_without_date_level_is_an_error():
    index = pd.MultiIndex.from_product([["x"], ["AAA"]], names=["a", "b"])
    with pytest.raises(ValueError):
        assert_not_sealed(index)


def test_accepts_plain_lists_series_and_empty_input():
    with pytest.raises(SealedWindowError):
        assert_not_sealed(["2026-05-04"])
    assert_not_sealed(["2020-01-01"])
    assert_not_sealed([])


def test_custom_cutoff():
    with pytest.raises(SealedWindowError):
        assert_not_sealed(pd.DatetimeIndex(["2020-01-02"]), cutoff="2020-01-01")
