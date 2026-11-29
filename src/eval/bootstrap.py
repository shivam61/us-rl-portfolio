"""Paired stationary bootstrap for differences in CAGR, Sharpe and Calmar between two return series.

Politis and Romano (1994) stationary bootstrap: block lengths are geometric with mean ``mean_block``
(restart probability 1/mean_block at each step; the series wraps circularly). Both series are resampled
with the same indices, so the bootstrap respects the pairing of the two strategies.

Metric conventions (monthly series, annualised with 12 periods):
- CAGR: geometric, prod(1 + r) ** (12 / n) - 1
- Sharpe: CAGR / annualised volatility (the reporting convention in src/reporting/metrics.py)
- Calmar: CAGR / |max drawdown| of the monthly NAV path (monthly path understates intra-month drawdowns)
"""

from __future__ import annotations

from statistics import NormalDist
from typing import Callable

import numpy as np
import pandas as pd

PERIODS_PER_YEAR = 12


def monthly_returns(daily: pd.Series) -> pd.Series:
    """Compound daily net returns into calendar-month returns (indexed by month-end timestamps)."""
    d = daily.dropna()
    grouped = (1.0 + d).groupby(d.index.to_period("M")).prod() - 1.0
    grouped.index = grouped.index.to_timestamp("M")
    return grouped


def cagr(r: np.ndarray, periods: int = PERIODS_PER_YEAR) -> float:
    r = np.asarray(r, dtype=float)
    if len(r) == 0:
        return float("nan")
    if np.any(r <= -1.0):
        return -1.0
    # computed in log space so long series do not overflow
    return float(np.exp(np.sum(np.log1p(r)) * periods / len(r)) - 1.0)


def annual_vol(r: np.ndarray, periods: int = PERIODS_PER_YEAR) -> float:
    r = np.asarray(r, dtype=float)
    return float(np.std(r, ddof=1) * np.sqrt(periods)) if len(r) > 1 else float("nan")


def max_drawdown(r: np.ndarray) -> float:
    r = np.asarray(r, dtype=float)
    nav = np.concatenate([[1.0], np.cumprod(1.0 + r)])
    return float((nav / np.maximum.accumulate(nav) - 1.0).min())


def sharpe(r: np.ndarray) -> float:
    vol = annual_vol(r)
    return float(cagr(r) / vol) if vol and vol > 0 else 0.0


def calmar(r: np.ndarray) -> float:
    mdd = max_drawdown(r)
    return float(cagr(r) / abs(mdd)) if mdd < 0 else 0.0


METRICS: dict[str, Callable[[np.ndarray], float]] = {"cagr": cagr, "sharpe": sharpe, "calmar": calmar}


def stationary_indices(n: int, mean_block: float, rng: np.random.Generator) -> np.ndarray:
    """Indices of one stationary-bootstrap resample of length n (same length as the input)."""
    if n <= 0:
        raise ValueError("n must be positive")
    if mean_block < 1:
        raise ValueError("mean_block must be >= 1")
    p = 1.0 / mean_block
    idx = np.empty(n, dtype=np.int64)
    idx[0] = rng.integers(n)
    restart = rng.random(n) < p
    starts = rng.integers(n, size=n)
    for t in range(1, n):
        idx[t] = starts[t] if restart[t] else (idx[t - 1] + 1) % n
    return idx


def paired_difference_bootstrap(
    a: np.ndarray,
    b: np.ndarray,
    metric: str,
    n_boot: int = 5000,
    mean_block: float = 6.0,
    seed: int = 0,
) -> dict:
    """Bootstrap distribution of metric(a) - metric(b) using common resample indices.

    Returns the point estimate, bootstrap standard error, and the 95% percentile interval.
    """
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    if a.shape != b.shape:
        raise ValueError("series must have the same length (align on the same months first)")
    if metric not in METRICS:
        raise ValueError(f"unknown metric {metric!r}")
    fn = METRICS[metric]
    n = len(a)
    rng = np.random.default_rng(seed)
    diffs = np.empty(n_boot)
    for i in range(n_boot):
        idx = stationary_indices(n, mean_block, rng)
        diffs[i] = fn(a[idx]) - fn(b[idx])
    lo, hi = np.percentile(diffs, [2.5, 97.5])
    return {
        "metric": metric,
        "point": float(fn(a) - fn(b)),
        "se": float(diffs.std(ddof=1)),
        "ci_low": float(lo),
        "ci_high": float(hi),
        "n_months": n,
        "n_boot": n_boot,
        "mean_block": mean_block,
        "seed": seed,
    }


def minimum_detectable_effect(se: float, alpha: float = 0.05, power: float = 0.80) -> float:
    """Smallest true difference detectable with the given two-sided alpha and power, given its SE."""
    z_alpha = NormalDist().inv_cdf(1.0 - alpha / 2.0)
    z_power = NormalDist().inv_cdf(power)
    return float((z_alpha + z_power) * se)


def align_monthly(a: pd.Series, b: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """Common months of two monthly series, as aligned arrays."""
    df = pd.concat([a.rename("a"), b.rename("b")], axis=1).dropna()
    return df["a"].to_numpy(), df["b"].to_numpy()
