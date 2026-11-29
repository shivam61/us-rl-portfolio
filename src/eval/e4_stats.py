"""E4 statistical evidence: vectorised paired stationary block bootstrap for SPY + cash candidates.

Pre-registered in docs/phases/research_budget.md (E4). Resampling uses the same date indices for every
strategy (paired). Metrics follow src/eval/spycash.metrics: CAGR from the total return, Sharpe = CAGR / vol,
MaxDD on the NAV path that starts at 1.0, Calmar = CAGR / |MaxDD|.

The vectorised generator draws the same Politis-Romano stationary bootstrap as src/eval/bootstrap.py
(geometric block lengths, mean `mean_block`, circular wrap), but for many draws at once.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.eval.spycash import CUTOFF, assert_pre_cutoff

METRIC_NAMES = ("cagr", "sharpe", "maxdd", "calmar")


def stationary_index_matrix(n: int, mean_block: float, draws: int, rng: np.random.Generator) -> np.ndarray:
    """(draws, n) matrix of resample indices. Each row is one stationary bootstrap resample of 0..n-1."""
    if n <= 0:
        raise ValueError("n must be positive")
    if mean_block < 1:
        raise ValueError("mean_block must be >= 1")
    restart = rng.random((draws, n)) < (1.0 / mean_block)
    restart[:, 0] = True  # every row starts with a fresh random block
    starts = rng.integers(n, size=(draws, n))
    pos = np.broadcast_to(np.arange(n), (draws, n))
    last = np.maximum.accumulate(np.where(restart, pos, 0), axis=1)  # position of the last block start <= t
    s = np.take_along_axis(starts, last, axis=1)
    return ((s + (pos - last)) % n).astype(np.int64)


def metric_rows(R: np.ndarray, periods: int) -> dict[str, np.ndarray]:
    """Metrics for each row of a (draws, n) return matrix."""
    R = np.asarray(R, dtype=float)
    if np.any(R <= -1.0):
        raise ValueError("simple returns must be > -1")
    n = R.shape[1]
    cagr = np.exp(np.log1p(R).sum(axis=1) * periods / n) - 1.0
    vol = R.std(axis=1, ddof=1) * np.sqrt(periods)
    with np.errstate(over="ignore", invalid="ignore"):  # very long paths (calibration truth) may overflow NAV
        nav = np.concatenate([np.ones((R.shape[0], 1)), np.cumprod(1.0 + R, axis=1)], axis=1)
        mdd = (nav / np.maximum.accumulate(nav, axis=1) - 1.0).min(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        sharpe = cagr / vol
        calmar = np.where(mdd < 0, cagr / np.abs(mdd), np.nan)
    return {"cagr": cagr, "sharpe": sharpe, "maxdd": mdd, "calmar": calmar}


def metric_point(r: np.ndarray, periods: int) -> dict[str, float]:
    """Point estimate of each metric on one return series."""
    out = metric_rows(np.asarray(r, dtype=float)[None, :], periods)
    return {k: float(v[0]) for k, v in out.items()}


def paired_bootstrap(series: dict[str, np.ndarray], base: str, *, mean_block: float, periods: int,
                     n_draws: int = 5000, seed: int = 0, chunk: int = 250) -> dict:
    """Paired bootstrap of metric levels and of differences (strategy minus `base`).

    All series must have equal length. Returns {"levels": {name: {metric: samples}},
    "diffs": {name: {metric: samples}}} where samples has shape (n_draws,).
    """
    lengths = {len(v) for v in series.values()}
    if len(lengths) != 1:
        raise ValueError("all series must have the same length")
    n = lengths.pop()
    rng = np.random.default_rng(seed)
    levels = {k: {m: np.empty(n_draws) for m in METRIC_NAMES} for k in series}
    diffs = {k: {m: np.empty(n_draws) for m in METRIC_NAMES} for k in series if k != base}
    done = 0
    while done < n_draws:
        d = min(chunk, n_draws - done)
        idx = stationary_index_matrix(n, mean_block, d, rng)  # shared by all strategies
        mets = {k: metric_rows(np.asarray(v, dtype=float)[idx], periods) for k, v in series.items()}
        for k in series:
            for m in METRIC_NAMES:
                levels[k][m][done:done + d] = mets[k][m]
                if k != base:
                    diffs[k][m][done:done + d] = mets[k][m] - mets[base][m]
        done += d
    return {"levels": levels, "diffs": diffs, "n": n, "mean_block": mean_block, "seed": seed}


def ci95(samples: np.ndarray) -> tuple[float, float]:
    lo, hi = np.nanpercentile(samples, [2.5, 97.5])
    return float(lo), float(hi)


def excludes_zero(lo: float, hi: float) -> bool:
    return bool(lo > 0.0 or hi < 0.0)


def monthly_from_daily(r: pd.Series) -> pd.Series:
    """Calendar-month compounding of daily returns (month-end index)."""
    g = (1.0 + r).groupby(r.index.to_period("M")).prod() - 1.0
    g.index = g.index.to_timestamp("M")
    return g


def in_year_maxdd(r: pd.Series) -> pd.Series:
    """Max drawdown within each calendar year (NAV restarts at 1.0 on the first day of the year)."""
    out = {}
    for y, grp in r.groupby(r.index.year):
        out[int(y)] = metric_point(grp.to_numpy(), 252)["maxdd"]
    return pd.Series(out, name="maxdd")


def check_cutoff(*indices: pd.DatetimeIndex) -> None:
    for ix in indices:
        assert_pre_cutoff(pd.DatetimeIndex(ix))
        if len(ix) and pd.DatetimeIndex(ix).max() > CUTOFF:  # belt and braces
            raise AssertionError("post-cutoff date in result")
