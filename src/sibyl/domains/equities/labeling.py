"""Target and label generation for equities v6.

Provides multi-horizon outperformance labels (5d, 21d, 60d) and 
industry-neutral residual returns using FMP ETF weights.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


class TargetGenerator:
    """Generate multi-horizon and residual labels for equity training."""

    def __init__(self, data_dir: str = "data/equities") -> None:
        self.data_dir = Path(data_dir)

    def compute_returns(
        self,
        prices: pd.DataFrame,
        horizons: list[int] = [5, 21, 60],
    ) -> pd.DataFrame:
        """Compute forward returns for multiple horizons.
        
        Args:
            prices: DataFrame with 'close' and DatetimeIndex.
            horizons: List of forward trading days.
            
        Returns:
            DataFrame with 'ret_{h}d' columns.
        """
        df = pd.DataFrame(index=prices.index)
        for h in horizons:
            # Shift back to get forward return: (P_{t+h} / P_t) - 1
            df[f"ret_{h}d"] = prices["close"].shift(-h) / prices["close"] - 1
        return df

    def compute_residual_returns(
        self,
        stock_returns: pd.Series,
        market_returns: pd.Series,
        window: int = 252,
    ) -> pd.Series:
        """Compute idiosyncratic (residual) returns using rolling beta.
        
        R_stock = alpha + beta * R_market + epsilon
        Residual = R_stock - (beta * R_market)
        """
        # Align indices
        common = stock_returns.index.intersection(market_returns.index)
        s = stock_returns.loc[common]
        m = market_returns.loc[common]
        
        # Rolling covariance and variance for beta
        cov = s.rolling(window).cov(m)
        var = m.rolling(window).var()
        beta = cov / var
        
        # Residual = stock_return - beta * market_return
        residual = s - beta * m
        return residual

    def compute_cross_sectional_rank(
        self,
        returns_df: pd.DataFrame,
        sector_map: dict[str, str] | None = None,
    ) -> pd.DataFrame:
        """Convert raw returns into cross-sectional percentile ranks (0 to 1).
        
        If sector_map is provided, ranks within each sector.
        """
        if sector_map is None:
            return returns_df.rank(pct=True, axis=1)
        
        # Implementation for sector-neutral ranking
        # returns_df columns are tickers, index is date
        ranked = returns_df.copy()
        sectors = set(sector_map.values())
        
        for sector in sectors:
            tickers = [t for t, s in sector_map.items() if s == sector]
            valid = [t for t in tickers if t in returns_df.columns]
            if not valid:
                continue
            ranked[valid] = returns_df[valid].rank(pct=True, axis=1)
            
        return ranked
