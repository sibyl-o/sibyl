"""Fetch analyst earnings estimates from FMP API.

Requires ``FMP_API_KEY`` env var (Premium tier).

Usage:
    fetcher = EstimatesFetcher()
    estimates = await fetcher.fetch_estimates("AAPL")
    signals = EstimatesFetcher.compute_estimates_signals(estimates)
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class EstimatesFetcher:
    """Fetch analyst earnings estimates from FMP."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = FMP_BASE,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FMP_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "FMP_API_KEY is required. Get a key at https://financialmodelingprep.com"
            )
        return self._api_key

    async def fetch_estimates(
        self,
        ticker: str,
        limit: int = 8,
    ) -> list[dict]:
        """Fetch analyst estimates from /analyst-estimates.

        Uses annual period (quarterly requires higher FMP tier).

        Args:
            ticker: Stock ticker symbol.
            limit: Number of periods to fetch.

        Returns:
            List of dicts with keys: date, estimated_eps_avg,
            estimated_revenue_avg, number_of_analysts,
            estimated_eps_low, estimated_eps_high,
            estimated_revenue_low, estimated_revenue_high.
            Most recent first.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/analyst-estimates",
                params={
                    "symbol": ticker,
                    "period": "annual",
                    "limit": str(limit),
                    "apikey": key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP analyst estimates fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        results = []
        for entry in data:
            results.append(
                {
                    "date": entry.get("date", ""),
                    "estimated_eps_avg": entry.get("estimatedEpsAvg"),
                    "estimated_revenue_avg": entry.get("estimatedRevenueAvg"),
                    "number_of_analysts": entry.get("numberAnalystEstimatedEps"),
                    "estimated_eps_low": entry.get("estimatedEpsLow"),
                    "estimated_eps_high": entry.get("estimatedEpsHigh"),
                    "estimated_revenue_low": entry.get("estimatedRevenueLow"),
                    "estimated_revenue_high": entry.get("estimatedRevenueHigh"),
                }
            )

        logger.info("Fetched %d analyst estimate records for %s", len(results), ticker)
        return results

    @staticmethod
    def compute_estimates_signals(estimates: list[dict]) -> dict:
        """Compute feature-ready estimates signals.

        Args:
            estimates: List of estimate dicts from fetch_estimates().

        Returns:
            Dict with keys:
                eps_revision_pct: Change between latest and previous
                    estimate as a percentage.
                revenue_revision_pct: Change between latest and previous
                    revenue estimate as a percentage.
                analyst_count: Number of analysts covering.
                estimate_dispersion: (high - low) / abs(avg) — analyst
                    disagreement for EPS.
                revision_breadth: Direction indicator (+1 upward,
                    -1 downward, 0 neutral).
                revision_magnitude: Absolute % change in EPS consensus.
        """
        if len(estimates) < 2:
            return {
                "eps_revision_pct": float("nan"),
                "revenue_revision_pct": float("nan"),
                "analyst_count": estimates[0].get("number_of_analysts", 0) if estimates else 0,
                "estimate_dispersion": float("nan"),
                "revision_breadth": 0,
                "revision_magnitude": float("nan"),
            }

        latest = estimates[0]
        previous = estimates[1]

        # --- EPS revision ---
        eps_latest = latest.get("estimated_eps_avg")
        eps_prev = previous.get("estimated_eps_avg")

        eps_revision_pct = float("nan")
        if eps_latest is not None and eps_prev is not None:
            try:
                if eps_prev != 0:
                    eps_revision_pct = (eps_latest - eps_prev) / abs(eps_prev) * 100
            except (TypeError, ZeroDivisionError):
                eps_revision_pct = float("nan")

        # --- Revenue revision ---
        rev_latest = latest.get("estimated_revenue_avg")
        rev_prev = previous.get("estimated_revenue_avg")

        revenue_revision_pct = float("nan")
        if rev_latest is not None and rev_prev is not None:
            try:
                if rev_prev != 0:
                    revenue_revision_pct = (rev_latest - rev_prev) / abs(rev_prev) * 100
            except (TypeError, ZeroDivisionError):
                revenue_revision_pct = float("nan")

        # --- Analyst count ---
        analyst_count = latest.get("number_of_analysts", 0) or 0

        # --- Estimate dispersion: (high - low) / abs(avg) ---
        eps_high = latest.get("estimated_eps_high")
        eps_low = latest.get("estimated_eps_low")
        eps_avg = latest.get("estimated_eps_avg")

        estimate_dispersion = float("nan")
        if eps_high is not None and eps_low is not None and eps_avg is not None:
            try:
                if eps_avg != 0:
                    estimate_dispersion = (eps_high - eps_low) / abs(eps_avg)
            except (TypeError, ZeroDivisionError):
                estimate_dispersion = float("nan")

        # --- Revision breadth and magnitude ---
        if eps_revision_pct != eps_revision_pct:  # NaN check
            revision_breadth = 0
            revision_magnitude = float("nan")
        elif eps_revision_pct > 0:
            revision_breadth = 1
            revision_magnitude = abs(eps_revision_pct)
        elif eps_revision_pct < 0:
            revision_breadth = -1
            revision_magnitude = abs(eps_revision_pct)
        else:
            revision_breadth = 0
            revision_magnitude = 0.0

        return {
            "eps_revision_pct": eps_revision_pct,
            "revenue_revision_pct": revenue_revision_pct,
            "analyst_count": analyst_count,
            "estimate_dispersion": estimate_dispersion,
            "revision_breadth": revision_breadth,
            "revision_magnitude": revision_magnitude,
        }
