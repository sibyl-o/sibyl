"""Institutional holdings data (stubbed — not available on FMP Premium tier).

The ``fetch_institutional_holdings`` method returns an empty list.
``compute_institutional_signals`` handles empty input gracefully, producing
zero-valued features that XGBoost treats as NaN-equivalent.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class InstitutionalFetcher:
    """Stub — institutional holdings requires FMP Ultimate ($149/mo)."""

    async def close(self) -> None:  # noqa: D102
        pass

    async def fetch_institutional_holdings(
        self,
        ticker: str,
        limit: int = 4,
    ) -> list[dict]:
        """Return empty list (data not available on FMP Premium).

        Args:
            ticker: Stock ticker symbol.
            limit: Ignored — no API call is made.

        Returns:
            Empty list.
        """
        logger.info(
            "Institutional data not available (FMP Premium). Skipping %s.",
            ticker,
        )
        return []

    @staticmethod
    def compute_institutional_signals(holdings: list[dict]) -> dict:
        """Compute aggregate institutional signals.

        Args:
            holdings: List of holding dicts from fetch_institutional_holdings().

        Returns:
            Dict with keys:
                institutional_ownership_pct: Estimated ownership (top10_concentration).
                institutional_holders_change: QoQ change in holder count.
                institutional_shares_change: QoQ change in shares held %.
                institutional_concentration: Herfindahl of top 10.
        """
        if not holdings:
            return {
                "institutional_ownership_pct": 0.0,
                "institutional_holders_change": 0,
                "institutional_shares_change": 0.0,
                "institutional_concentration": 0.0,
            }

        latest = holdings[0]
        previous = holdings[1] if len(holdings) > 1 else None

        holders_change = 0
        if previous:
            holders_change = (
                latest.get("institution_count", 0)
                - previous.get("institution_count", 0)
            )

        return {
            "institutional_ownership_pct": latest.get("top10_concentration", 0.0),
            "institutional_holders_change": holders_change,
            "institutional_shares_change": latest.get("shares_change_pct", 0.0),
            "institutional_concentration": latest.get("top10_concentration", 0.0),
        }
