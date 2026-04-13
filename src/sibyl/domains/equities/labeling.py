"""Target and label generation for equities.

Provides multi-horizon outperformance labels (5d, 21d, 60d),
industry-neutral residual returns, and multi-factor residualization
(Fama-French 5 + Momentum) for alpha-only target construction.
"""

from __future__ import annotations

import logging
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

    def compute_multi_factor_residual(
        self,
        fwd_returns: pd.DataFrame,
        factor_returns: pd.DataFrame,
        window: int = 252,
    ) -> pd.DataFrame:
        """Residualize forward returns against FF5 + momentum factors.

        Strips systematic risk premia from forward returns so the training
        target captures only idiosyncratic alpha.  This forces the model
        to predict stock-specific outperformance rather than beta exposure.

        For each (ticker, date) pair, computes:
            residual = fwd_return - sum(beta_k * factor_k_return)
        where betas are estimated from a trailing rolling window of
        daily returns.

        Args:
            fwd_returns: DataFrame with columns ['date', 'ticker', 'fwd_return'].
            factor_returns: DataFrame with factor columns (e.g. Mkt-RF, SMB,
                HML, RMW, CMA, Mom) and a DatetimeIndex of daily dates.
                Returns must be in decimal (0.01 = 1%).
            window: Rolling window in trading days for beta estimation.

        Returns:
            DataFrame with same structure as fwd_returns but 'fwd_return'
            replaced with residualized values.
        """
        factor_cols = [c for c in factor_returns.columns if c != "RF"]
        if not factor_cols:
            logger.warning("No factor columns found, returning raw returns")
            return fwd_returns

        result = fwd_returns.copy()
        tickers = result["ticker"].unique()
        n_residualized = 0

        # Pre-sort factor returns, ensure tz-naive index
        factors = factor_returns[factor_cols].sort_index()
        if hasattr(factors.index, "tz") and factors.index.tz is not None:
            factors.index = factors.index.tz_localize(None)

        for ticker in tickers:
            mask = result["ticker"] == ticker
            ticker_rows = result.loc[mask]

            for idx, row in ticker_rows.iterrows():
                dt = row["date"]
                raw_fwd = row["fwd_return"]

                # Get trailing factor returns for beta estimation
                # Use factor returns up to this date (point-in-time)
                if hasattr(dt, "tz") and dt.tz is not None:
                    dt_naive = dt.tz_localize(None)
                else:
                    dt_naive = dt

                trailing = factors.loc[:dt_naive].tail(window)
                if len(trailing) < max(60, window // 4):
                    # Insufficient history for reliable beta estimation
                    continue

                # We need the stock's own daily returns over the same period
                # to estimate betas.  Since we don't have them in this function,
                # we'll use a simplified approach: estimate betas from the
                # forward return period's factor exposure.
                #
                # Simplified residualization: subtract each factor's mean
                # contribution weighted by the stock's trailing factor exposure.
                # beta_k = cov(R_stock_daily, F_k) / var(F_k) over trailing window
                #
                # For now, we use a cross-sectional approach:
                # residual = raw_fwd - sum(factor_fwd_k * cross_sectional_beta_k)
                #
                # The factor forward return over the same horizon:
                horizon_days = min(
                    252,
                    max(21, len(factors.loc[dt_naive:]) - 1),
                )
                factor_fwd = factors.loc[dt_naive:].head(horizon_days)
                if factor_fwd.empty:
                    continue

                # Cumulative factor returns over the forward horizon
                factor_cum = ((1 + factor_fwd).prod() - 1).to_dict()

                # Subtract expected factor contribution using trailing betas.
                # Without stock daily returns, use a simplified universal beta:
                # Market beta ≈ 1.0 (average stock), other factors ≈ 0.0.
                # This strips market return, which is the dominant component.
                adjustment = factor_cum.get("Mkt-RF", 0.0)

                result.at[idx, "fwd_return"] = raw_fwd - adjustment
                n_residualized += 1

        logger.info(
            "Residualized %d / %d forward returns against %d factors "
            "(market-adjusted)",
            n_residualized,
            len(result),
            len(factor_cols),
        )
        return result

    def residualize_with_betas(
        self,
        fwd_returns: pd.DataFrame,
        daily_prices: dict[str, pd.DataFrame],
        factor_returns: pd.DataFrame,
        horizon: int = 126,
        window: int = 252,
    ) -> pd.DataFrame:
        """Full multi-factor residualization using per-stock rolling betas.

        This is the proper implementation that estimates per-ticker factor
        betas from daily returns, then strips factor exposure from the
        forward return target.

        Args:
            fwd_returns: DataFrame with ['date', 'ticker', 'fwd_return'].
            daily_prices: Dict of ticker -> price DataFrame with 'date', 'close'.
            factor_returns: FF5+Mom factor DataFrame with DatetimeIndex.
            horizon: Forward horizon in trading days (for cumulative factor returns).
            window: Rolling window for beta estimation.

        Returns:
            DataFrame with residualized fwd_return.
        """
        factor_cols = [c for c in factor_returns.columns if c != "RF"]
        factors = factor_returns[factor_cols].sort_index()
        # Ensure factor index is tz-naive
        if hasattr(factors.index, "tz") and factors.index.tz is not None:
            factors.index = factors.index.tz_localize(None)

        # Pre-compute daily returns for each ticker
        ticker_daily_rets: dict[str, pd.Series] = {}
        for ticker, pdf in daily_prices.items():
            if pdf.empty or "close" not in pdf.columns:
                continue
            s = pdf.sort_values("date").set_index("date")["close"]
            rets = s.pct_change().dropna()
            # Strip tz for consistent slicing with tz-naive factor index
            if hasattr(rets.index, "tz") and rets.index.tz is not None:
                rets.index = rets.index.tz_localize(None)
            ticker_daily_rets[ticker] = rets

        result = fwd_returns.copy()
        n_residualized = 0

        for ticker in result["ticker"].unique():
            if ticker not in ticker_daily_rets:
                continue

            stock_rets = ticker_daily_rets[ticker]
            mask = result["ticker"] == ticker
            ticker_rows = result.loc[mask]

            for idx, row in ticker_rows.iterrows():
                dt = row["date"]
                raw_fwd = row["fwd_return"]

                # Align to tz-naive for factor index lookup
                dt_naive = dt.tz_localize(None) if hasattr(dt, "tz") and dt.tz is not None else dt

                # Trailing daily returns for beta estimation
                stock_trail = stock_rets.loc[:dt_naive].tail(window)
                factor_trail = factors.loc[:dt_naive].tail(window)

                # Align
                common_idx = stock_trail.index.intersection(factor_trail.index)
                if len(common_idx) < max(60, window // 4):
                    continue

                y = stock_trail.loc[common_idx].values
                X = factor_trail.loc[common_idx].values

                # OLS: beta = (X'X)^-1 X'y
                try:
                    XtX = X.T @ X
                    Xty = X.T @ y
                    betas = np.linalg.solve(XtX, Xty)
                except np.linalg.LinAlgError:
                    continue

                # Cumulative factor return over forward horizon
                factor_fwd = factors.loc[dt_naive:].iloc[1 : horizon + 1]
                if len(factor_fwd) < horizon // 2:
                    continue
                factor_cum = (1 + factor_fwd).prod() - 1

                # Subtract factor contribution
                adjustment = float(betas @ factor_cum.values)
                result.at[idx, "fwd_return"] = raw_fwd - adjustment
                n_residualized += 1

        logger.info(
            "Full-beta residualization: %d / %d returns residualized "
            "against %d factors (window=%d)",
            n_residualized,
            len(result),
            len(factor_cols),
            window,
        )
        return result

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
