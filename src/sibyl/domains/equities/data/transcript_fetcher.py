"""Fetch earnings call transcripts from FMP API.

Requires ``FMP_API_KEY`` env var.

Usage:
    fetcher = TranscriptFetcher()
    transcripts = await fetcher.fetch_recent_transcripts("AAPL", limit=4)
"""

from __future__ import annotations

import logging
import os
from datetime import date

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/api/v3"

# Truncation limit for transcript text (LLM budget).
_MAX_TEXT_LEN = 8000


class TranscriptFetcher:
    """Fetch earnings call transcripts from FMP."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = FMP_BASE,
        *,
        timeout: float = 60.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FMP_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "FMP_API_KEY is required. "
                "Get a key at https://financialmodelingprep.com"
            )
        return self._api_key

    async def fetch_transcript(
        self,
        ticker: str,
        year: int | None = None,
        quarter: int | None = None,
    ) -> str:
        """Fetch a single earnings call transcript.

        Args:
            ticker: Stock ticker symbol.
            year: Year of the earnings call.
            quarter: Quarter (1-4).

        Returns:
            Full transcript text, or empty string if not found.
        """
        key = self._require_key()
        ticker = ticker.upper()

        if year is None:
            year = date.today().year
        if quarter is None:
            quarter = max(1, (date.today().month - 1) // 3)

        try:
            resp = await self._client.get(
                f"/earning_call_transcript/{ticker}",
                params={
                    "year": str(year),
                    "quarter": str(quarter),
                    "apikey": key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning(
                "FMP transcript fetch failed for %s Q%d %d: %s",
                ticker, quarter, year, exc,
            )
            return ""

        if isinstance(data, list) and data:
            content = data[0].get("content", "")
            logger.info(
                "Fetched transcript for %s Q%d %d (%d chars)",
                ticker, quarter, year, len(content),
            )
            return content
        return ""

    async def fetch_recent_transcripts(
        self,
        ticker: str,
        limit: int = 4,
    ) -> list[dict]:
        """Fetch the most recent earnings call transcripts.

        Args:
            ticker: Stock ticker symbol.
            limit: Number of quarters to fetch.

        Returns:
            List of dicts with keys: date, quarter, year, text.
            Text is truncated to _MAX_TEXT_LEN chars for LLM budget.
        """
        key = self._require_key()
        ticker = ticker.upper()

        # Walk backwards from current quarter.
        today = date.today()
        year = today.year
        quarter = max(1, (today.month - 1) // 3)
        if quarter == 0:
            quarter = 4
            year -= 1

        results = []
        attempts = 0
        max_attempts = limit + 4  # Allow for missing quarters.

        while len(results) < limit and attempts < max_attempts:
            try:
                resp = await self._client.get(
                    f"/earning_call_transcript/{ticker}",
                    params={
                        "year": str(year),
                        "quarter": str(quarter),
                        "apikey": key,
                    },
                )
                resp.raise_for_status()
                data = resp.json()

                if isinstance(data, list) and data:
                    content = data[0].get("content", "")
                    results.append({
                        "date": data[0].get("date", f"{year}-{quarter * 3:02d}-01"),
                        "quarter": quarter,
                        "year": year,
                        "text": content[:_MAX_TEXT_LEN],
                    })
            except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException):
                pass

            # Move to previous quarter.
            quarter -= 1
            if quarter <= 0:
                quarter = 4
                year -= 1
            attempts += 1

        logger.info(
            "Fetched %d transcripts for %s", len(results), ticker,
        )
        return results
