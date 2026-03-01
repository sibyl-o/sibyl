"""Earnings call transcript fetcher — stub.

FMP Premium tier returns empty for transcript endpoints.
Stubbed to avoid wasted API calls. Re-implement if upgrading
to Ultimate ($149/mo) or switching to an alternative data source.

The interface is preserved so callers (ingestion, scanner) work unchanged.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class TranscriptFetcher:
    """Stub transcript fetcher — returns empty results."""

    def __init__(self, **_kwargs: object) -> None:
        pass

    async def close(self) -> None:
        pass

    async def fetch_transcript(
        self,
        ticker: str,
        year: int | None = None,
        quarter: int | None = None,
    ) -> str:
        """Return empty string — transcripts unavailable on FMP Premium."""
        logger.info(
            "Transcript fetch skipped for %s (stubbed — Premium tier returns empty)",
            ticker,
        )
        return ""

    async def fetch_recent_transcripts(
        self,
        ticker: str,
        limit: int = 4,
    ) -> list[dict]:
        """Return empty list — transcripts unavailable on FMP Premium."""
        logger.info(
            "Recent transcripts fetch skipped for %s (stubbed — Premium tier returns empty)",
            ticker,
        )
        return []
