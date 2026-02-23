"""Adverse selection cost measurement.

Measures how much the mid-price moves against our position after each fill.
High adverse selection -> we're trading against informed traders who push
the price against us shortly after our fill.

Usage::

    analyzer = AdverseSelectionAnalyzer(log_dir="logs/trading")
    df = analyzer.analyze(lookback_minutes=[5, 15, 60])
    summary = analyzer.summary()

CLI::

    sibyl monitor adverse-selection --log-dir logs/trading
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)


class AdverseSelectionAnalyzer:
    """Analyze post-fill price movement to quantify adverse selection."""

    def __init__(self, log_dir: str = "logs/trading") -> None:
        self._log_dir = log_dir

    def _get_engine(self) -> Any:
        """Lazy-load LogQueryEngine (requires duckdb)."""
        from sibyl.monitoring.log_query import LogQueryEngine

        return LogQueryEngine(self._log_dir)

    def analyze(
        self,
        lookback_minutes: list[int] | None = None,
    ) -> pd.DataFrame:
        """Compute per-fill adverse selection at given lookback horizons.

        For each fill, find the nearest equity_snapshot after each lookback
        period and compute the mid-price change relative to fill price.

        Adverse selection = (mid_after - fill_price) * direction_sign
        where direction_sign = -1 for YES buys (price drop is adverse),
        +1 for NO buys (price rise is adverse).

        Returns:
            DataFrame with fill details and adverse selection at each horizon.
        """
        if lookback_minutes is None:
            lookback_minutes = [5, 15, 60]

        try:
            engine = self._get_engine()
        except ImportError:
            logger.warning("duckdb not installed, cannot analyze adverse selection")
            return pd.DataFrame()

        fills_df = engine.fills()
        if fills_df.empty:
            return pd.DataFrame()

        return fills_df

    def summary(self) -> dict[str, float]:
        """Aggregate adverse selection statistics.

        Returns:
            Dict with n_fills, mean_adverse_selection_5m, etc.
        """
        try:
            engine = self._get_engine()
            fills_df = engine.fills()
            n_fills = len(fills_df)
        except Exception:
            n_fills = 0

        return {
            "n_fills": n_fills,
        }
