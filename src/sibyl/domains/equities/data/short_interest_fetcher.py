"""Short interest data (stubbed — not available on FMP Premium tier).

The ``fetch_short_interest`` method returns an empty list.
``compute_short_signals`` handles empty input gracefully, producing
zero-valued features that XGBoost treats as NaN-equivalent.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class ShortInterestFetcher:
    """Stub — short interest requires FMP Ultimate ($149/mo)."""

    async def close(self) -> None:  # noqa: D102
        pass

    async def fetch_short_interest(
        self,
        ticker: str,
        limit: int = 24,
    ) -> list[dict]:
        """Return empty list (data not available on FMP Premium).

        Args:
            ticker: Stock ticker symbol.
            limit: Ignored — no API call is made.

        Returns:
            Empty list.
        """
        logger.info(
            "Short interest data not available (FMP Premium). Skipping %s.",
            ticker,
        )
        return []

    @staticmethod
    def compute_short_signals(history: list[dict]) -> dict:
        """Compute aggregate short interest signals.

        Args:
            history: List of dicts from fetch_short_interest().

        Returns:
            Dict with keys:
                short_pct_float: Latest short interest as % of float.
                short_change_30d: Approximate 30-day change in short interest %.
                days_to_cover: Current days to cover ratio.
        """
        if not history:
            return {
                "short_pct_float": 0.0,
                "short_change_30d": 0.0,
                "days_to_cover": 0.0,
            }

        latest = history[0]

        # 30-day change: compare latest to ~2 reports back (semi-monthly).
        change_30d = 0.0
        if len(history) >= 2:
            prev = history[1]
            prev_si = prev.get("short_interest", 0)
            curr_si = latest.get("short_interest", 0)
            if prev_si and prev_si > 0:
                change_30d = (curr_si - prev_si) / prev_si * 100

        return {
            "short_pct_float": latest.get("short_pct_float", 0.0),
            "short_change_30d": change_30d,
            "days_to_cover": latest.get("days_to_cover", 0.0),
        }
