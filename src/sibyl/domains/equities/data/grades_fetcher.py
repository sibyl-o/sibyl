"""Fetch analyst grades and consensus ratings from FMP API.

Requires ``FMP_API_KEY`` env var (Premium tier).

Usage:
    fetcher = GradesFetcher()
    grades = await fetcher.fetch_grades("AAPL", limit=50)
    signals = GradesFetcher.compute_grades_signals(grades)
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"

# Map analyst grade strings to numeric scores.
_GRADE_MAP: dict[str, int] = {
    "Strong Buy": 5,
    "Buy": 4,
    "Outperform": 4,
    "Overweight": 4,
    "Hold": 3,
    "Neutral": 3,
    "Equal-Weight": 3,
    "Market Perform": 3,
    "Sell": 2,
    "Underperform": 2,
    "Underweight": 2,
    "Strong Sell": 1,
}


class GradesFetcher:
    """Fetch analyst grades and consensus ratings from FMP."""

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

    async def fetch_grades(
        self,
        ticker: str,
        limit: int = 50,
    ) -> list[dict]:
        """Fetch analyst upgrade/downgrade history from ``/grades``.

        The path used to be the legacy v3 shape ``/grade/{symbol}``, which 404s
        on the ``/stable`` base and — because the handler below swallows
        HTTPStatusError into ``[]`` — produced an empty list for every ticker,
        forever. ``grades_signals`` IS a live context key, so a real feature
        block was silently NaN while ~440 requests/day were spent on a 404. The
        identical mistake is documented in ``fundamental_fetcher.py`` for
        ``/score``. Verified 2026-08-01: ``/stable/grades?symbol=AAPL`` returns
        1,784 records with exactly the keys mapped below.

        Args:
            ticker: Stock ticker symbol.
            limit: Maximum number of grade actions to fetch.

        Returns:
            List of dicts with keys: date, company, grading_company,
            previous_grade, new_grade.  Most recent first.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/grades",
                params={"symbol": ticker, "limit": str(limit), "apikey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP grades fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        results = []
        for entry in data:
            results.append(
                {
                    "date": entry.get("date", ""),
                    "company": entry.get("symbol", ticker),
                    "grading_company": entry.get("gradingCompany", ""),
                    "previous_grade": entry.get("previousGrade", ""),
                    "new_grade": entry.get("newGrade", ""),
                }
            )

        logger.info("Fetched %d grade records for %s", len(results), ticker)
        return results

    @staticmethod
    def compute_grades_signals(
        grades: list[dict],
        days_window: int = 90,
    ) -> dict:
        """Compute feature-ready grades signals.

        Args:
            grades: List of grade dicts from :meth:`fetch_grades`.
            days_window: Only consider grades within this many days.

        Returns:
            Dict with keys:
                consensus_rating: Average numeric rating of recent new grades
                    (Strong Buy=5, Buy=4, Hold=3, Sell=2, Strong Sell=1).
                rating_change_30d: Net upgrades minus downgrades in the
                    last 30 days.
                upgrade_pct: Fraction of recent actions that are upgrades.
        """
        if not grades:
            return {
                "consensus_rating": 3.0,
                "rating_change_30d": 0,
                "upgrade_pct": 0.0,
            }

        today = date.today()
        cutoff = today - timedelta(days=days_window)
        cutoff_30 = today - timedelta(days=30)

        recent: list[dict] = []
        for g in grades:
            raw_date = g.get("date", "")
            if not raw_date:
                continue
            try:
                g_date = datetime.strptime(raw_date[:10], "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue
            if g_date >= cutoff:
                recent.append({**g, "_parsed_date": g_date})

        if not recent:
            return {
                "consensus_rating": 3.0,
                "rating_change_30d": 0,
                "upgrade_pct": 0.0,
            }

        # Consensus rating: average of numeric new_grade values.
        numeric_ratings: list[int] = []
        for g in recent:
            new_grade = g.get("new_grade", "")
            score = _GRADE_MAP.get(new_grade, 3)
            numeric_ratings.append(score)

        consensus_rating = sum(numeric_ratings) / len(numeric_ratings)

        # Upgrades vs downgrades.
        upgrades = 0
        downgrades = 0
        net_30d = 0

        for g in recent:
            prev = _GRADE_MAP.get(g.get("previous_grade", ""), 3)
            curr = _GRADE_MAP.get(g.get("new_grade", ""), 3)

            if curr > prev:
                upgrades += 1
            elif curr < prev:
                downgrades += 1

            if g["_parsed_date"] >= cutoff_30:
                if curr > prev:
                    net_30d += 1
                elif curr < prev:
                    net_30d -= 1

        total_actions = upgrades + downgrades
        upgrade_pct = upgrades / total_actions if total_actions > 0 else 0.0

        return {
            "consensus_rating": round(consensus_rating, 2),
            "rating_change_30d": net_30d,
            "upgrade_pct": round(upgrade_pct, 4),
        }
