import pandas as pd
import numpy as np
from typing import Dict, Any, Optional
from src.features.base import BaseFeatureGenerator
import logging

from src.data.membership import member_flags

logger = logging.getLogger(__name__)


class StockFeatureGenerator(BaseFeatureGenerator):
    def __init__(
        self,
        data_dict: Dict[str, pd.DataFrame],
        benchmark_ticker: str = "SPY",
        sector_mapping: Optional[Dict[str, str]] = None,
        members: Optional[pd.DataFrame] = None,
        **kwargs: Any,
    ):
        super().__init__(data_dict, **kwargs)
        self.benchmark_ticker = benchmark_ticker
        self.sector_mapping = sector_mapping or {}
        # Optional date x ticker boolean membership. When given, the cross-sectional pools for
        # liquidity_rank and the sector medians hold active members only (no ETFs, no non-members).
        self.members = members

    def generate(self) -> pd.DataFrame:
        stock_tickers = [t for t in self.data_dict if t != self.benchmark_ticker]

        # ── Build wide price / volume matrices (dates × tickers) ────────────
        close_matrix = pd.DataFrame({
            t: self.data_dict[t]["adj_close"]
            for t in stock_tickers
            if "adj_close" in self.data_dict[t].columns
        }).sort_index()

        vol_matrix = pd.DataFrame({
            t: self.data_dict[t]["volume"]
            for t in stock_tickers
            if "volume" in self.data_dict[t].columns
        }).reindex(close_matrix.index)

        open_matrix = pd.DataFrame({
            t: self.data_dict[t]["open"]
            for t in stock_tickers
            if "open" in self.data_dict[t].columns
        }).reindex(close_matrix.index)

        # Align columns (only tickers present in both)
        tickers = close_matrix.columns.intersection(vol_matrix.columns).tolist()
        close_matrix = close_matrix[tickers]
        vol_matrix = vol_matrix[tickers]

        # ── Benchmark series ─────────────────────────────────────────────────
        spy_returns = None
        if self.benchmark_ticker in self.data_dict:
            spy_adj = self.data_dict[self.benchmark_ticker]["adj_close"]
            spy_adj = spy_adj.reindex(close_matrix.index).ffill()
            spy_returns = spy_adj.pct_change()

        # ── Vectorised features (all tickers at once) ───────────────────────
        returns = close_matrix.pct_change()

        ret_1m  = close_matrix.pct_change(21)
        ret_3m  = close_matrix.pct_change(63)
        ret_6m  = close_matrix.pct_change(126)
        ret_12m = close_matrix.pct_change(252)
        ret_12m_ex_1m = close_matrix.shift(21).pct_change(231)

        ma50  = close_matrix.rolling(50).mean()
        ma200 = close_matrix.rolling(200).mean()
        above_50dma    = (close_matrix > ma50).astype(int)
        above_200dma   = (close_matrix > ma200).astype(int)
        ma_50_200_ratio = ma50 / ma200.replace(0, np.nan)

        high_52w = close_matrix.rolling(252).max()
        price_to_52w_high = close_matrix / high_52w.replace(0, np.nan)

        vol_21d = returns.rolling(21).std() * np.sqrt(252)
        vol_63d = returns.rolling(63).std() * np.sqrt(252)

        downside = returns.clip(upper=0)
        downside_vol_63d = downside.rolling(63).std() * np.sqrt(252)

        rolling_max_63 = close_matrix.rolling(63, min_periods=1).max()
        drawdown_63d = (close_matrix / rolling_max_63.replace(0, np.nan) - 1.0).rolling(63).min()

        avg_dv_63d = (close_matrix * vol_matrix).rolling(63).mean()

        # Beta and relative strength vs SPY
        if spy_returns is not None:
            spy_var = spy_returns.rolling(63).var()
            # rolling cov of each column vs spy
            beta_63d = returns.rolling(63).cov(spy_returns).div(
                spy_var.values.reshape(-1, 1), axis=0
            )
            rs_vs_spy = ret_3m.sub(spy_returns.pct_change(63), axis=0)
        else:
            beta_63d      = pd.DataFrame(1.0, index=close_matrix.index, columns=tickers)
            rs_vs_spy     = pd.DataFrame(0.0, index=close_matrix.index, columns=tickers)

        # ── Reversal features ────────────────────────────────────────────────
        ret_1w = close_matrix.pct_change(5)
        ret_2w = close_matrix.pct_change(10)
        ret_zscore_21d = returns.rolling(21).mean() / returns.rolling(21).std().replace(0, np.nan)
        overextension_20dma = close_matrix / close_matrix.rolling(20).mean().replace(0, np.nan) - 1

        # 14-day RSI approximation via Wilder smoothing of up/down moves
        delta = close_matrix.diff()
        up = delta.clip(lower=0)
        down = (-delta).clip(lower=0)
        avg_up = up.ewm(com=13, min_periods=14, adjust=False).mean()
        avg_dn = down.ewm(com=13, min_periods=14, adjust=False).mean()
        rs = avg_up / avg_dn.replace(0, np.nan)
        rsi_proxy = 100 - 100 / (1 + rs)

        # Overnight gap: today's open vs yesterday's close
        open_aligned = open_matrix[close_matrix.columns.intersection(open_matrix.columns)]
        gap_overnight = open_aligned / close_matrix[open_aligned.columns].shift(1) - 1

        # ── Quality momentum features ────────────────────────────────────────
        ret_3m_ex_1w  = ret_3m - ret_1w
        ret_6m_ex_1m  = ret_6m - ret_1m
        ret_3m_adj    = ret_3m / vol_63d.replace(0, np.nan)
        ret_6m_adj    = ret_6m / vol_63d.replace(0, np.nan)
        mom_stability_3m  = (returns > 0).rolling(63).mean()
        trend_consistency = (ret_3m.gt(0) == ret_6m.gt(0)).astype(float)
        pct_pos_months_6m = ret_1m.gt(0).rolling(6).mean()

        # ── Shift all features by 1 day (leakage guard) ─────────────────────
        feature_frames = {
            # baseline features
            "ret_1m":                        ret_1m,
            "ret_3m":                        ret_3m,
            "ret_6m":                        ret_6m,
            "ret_12m":                       ret_12m,
            "ret_12m_ex_1m":                 ret_12m_ex_1m,
            "above_50dma":                   above_50dma,
            "above_200dma":                  above_200dma,
            "ma_50_200_ratio":               ma_50_200_ratio,
            "price_to_52w_high":             price_to_52w_high,
            "volatility_21d":                vol_21d,
            "volatility_63d":                vol_63d,
            "downside_vol_63d":              downside_vol_63d,
            "max_drawdown_63d":              drawdown_63d,
            "avg_dollar_volume_63d":         avg_dv_63d,
            "beta_to_spy_63d":               beta_63d,
            "relative_strength_vs_spy_63d":  rs_vs_spy,
            # reversal features
            "ret_1w":                        ret_1w,
            "ret_2w":                        ret_2w,
            "ret_zscore_21d":                ret_zscore_21d,
            "overextension_20dma":           overextension_20dma,
            "rsi_proxy":                     rsi_proxy,
            "gap_overnight":                 gap_overnight.reindex(columns=close_matrix.columns),
            # quality momentum features
            "ret_3m_ex_1w":                  ret_3m_ex_1w,
            "ret_6m_ex_1m":                  ret_6m_ex_1m,
            "ret_3m_adj":                    ret_3m_adj,
            "ret_6m_adj":                    ret_6m_adj,
            "mom_stability_3m":              mom_stability_3m,
            "trend_consistency":             trend_consistency,
            "pct_pos_months_6m":             pct_pos_months_6m,
        }

        shifted = {name: df.shift(1) for name, df in feature_frames.items()}

        # ── Stack to (date, ticker) MultiIndex ───────────────────────────────
        panel = pd.concat(
            {name: df for name, df in shifted.items()},
            axis=1
        )
        # panel columns: MultiIndex(feature, ticker)
        # Rearrange to (date, ticker) × feature
        panel = panel.stack(future_stack=True)   # → MultiIndex(date, ticker)
        panel.index.names = ["date", "ticker"]
        panel = panel.sort_index()

        flags = None if self.members is None else member_flags(self.members, panel.index)

        def pooled(name: str) -> pd.Series:
            series = panel[name]
            return series if flags is None else series.where(flags)

        def sector_median(name: str) -> pd.Series:
            if flags is None:
                return panel.groupby(["date", "_sector"])[name].transform("median")
            return pooled(name).groupby(
                [panel.index.get_level_values("date"), panel["_sector"].to_numpy()]
            ).transform("median")

        # ── Cross-sectional liquidity rank ────────────────────────────────────
        panel["liquidity_rank"] = (
            pooled("avg_dollar_volume_63d")
            .groupby(level="date")
            .rank(pct=True)
        )

        # ── Sector-relative momentum (needs sector_mapping) ──────────────────
        if self.sector_mapping:
            tickers_idx = panel.index.get_level_values("ticker")
            panel["_sector"] = tickers_idx.map(self.sector_mapping)
            sector_med = sector_median("ret_3m")
            panel["sector_rel_momentum_3m"] = panel["ret_3m"] - sector_med
            sector_med_6m = sector_median("ret_6m")
            panel["sector_rel_momentum_6m"] = panel["ret_6m"] - sector_med_6m
            panel.drop(columns=["_sector"], inplace=True)
        else:
            panel["sector_rel_momentum_3m"] = float("nan")
            panel["sector_rel_momentum_6m"] = float("nan")

        logger.info(f"StockFeatureGenerator: {panel.shape[1]} features, "
                    f"{panel.index.get_level_values('ticker').nunique()} tickers, "
                    f"{panel.index.get_level_values('date').nunique()} dates")
        return panel
