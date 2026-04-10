"""Statistical signal generation from dark pool print data.

Converts raw dark pool prints into z-scores, percentiles, and rolling
statistics suitable for XGBoost features.  Offline-friendly: no network
calls — operates purely on stored data.

This class is a thin orchestrator that loads historical prints from the
:class:`EquityDataStore`, then delegates to
:meth:`DarkPoolFetcher.compute_dark_pool_signals` with the history
needed for z-score and percentile computation.

Usage:
    gen = DarkPoolSignalGenerator(store=store)
    signals = gen.compute("AAPL", avg_daily_volume=5_000_000)
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pandas as pd

logger = logging.getLogger(__name__)


class DarkPoolSignalGenerator:
    """Generate statistical dark pool signals from stored data.

    Args:
        store: :class:`EquityDataStore` instance.
        lookback_days: History window for z-score and percentile
            computation.  Default 252 (one trading year).
    """

    def __init__(self, store, lookback_days: int = 252) -> None:
        self._store = store
        self._lookback_days = lookback_days

    def compute(
        self,
        ticker: str,
        avg_daily_volume: float = 0.0,
        as_of: datetime | None = None,
    ) -> dict[str, float]:
        """Compute dark pool signals for a ticker.

        Loads recent prints (last 7 days) and historical prints
        (up to ``lookback_days``) from the store, then delegates to
        :meth:`DarkPoolFetcher.compute_dark_pool_signals`.

        Args:
            ticker: Stock symbol.
            avg_daily_volume: 20-day average volume for normalization.
            as_of: Point-in-time for feature computation.  Defaults
                to now.

        Returns:
            Dict with 7 ``dp_*`` feature keys.
        """
        from sibyl.domains.equities.data.dark_pool_fetcher import DarkPoolFetcher

        if as_of is None:
            from datetime import UTC

            as_of = datetime.now(UTC)

        recent_start = as_of - timedelta(days=7)
        history_start = as_of - timedelta(days=self._lookback_days)

        # Load recent prints (the "current" window for signal computation)
        recent_df = self._store.load_dark_pool(
            ticker,
            start=recent_start,
            end=as_of,
        )
        if recent_df.empty:
            return DarkPoolFetcher.compute_dark_pool_signals([], avg_daily_volume)

        recent_prints = recent_df.to_dict("records")

        # Load full history for z-score/percentile baseline
        history_df = self._store.load_dark_pool(
            ticker,
            start=history_start,
            end=recent_start,
        )
        history_prints = history_df.to_dict("records") if not history_df.empty else None

        return DarkPoolFetcher.compute_dark_pool_signals(
            recent_prints,
            avg_daily_volume=avg_daily_volume,
            history=history_prints,
        )
