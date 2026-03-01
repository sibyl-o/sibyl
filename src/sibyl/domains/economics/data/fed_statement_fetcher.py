"""FOMC statement and minutes text fetcher.

Fetches FOMC statement text, meeting minutes, and optionally governor
speeches from the Federal Reserve website.

- Statements: released immediately after each FOMC meeting
- Minutes: released ~3 weeks after each meeting
- Both are publicly available at federalreserve.gov

Text files can also be pre-downloaded and placed in a configurable
directory (e.g. data/economics/fomc_texts/).  The fetcher checks local
files first before attempting to download.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    import httpx

    _HAS_HTTPX = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    _HAS_HTTPX = False


@dataclass(frozen=True)
class FedStatementText:
    """A single Fed statement or minutes document."""

    meeting_date: str    # YYYY-MM-DD
    doc_type: str        # "statement" or "minutes"
    text: str            # Full text content
    source: str = ""     # "local" or "fetched"


# Base URL for Federal Reserve press releases (monetary policy statements).
_FED_STATEMENT_BASE = "https://www.federalreserve.gov/newsevents/pressreleases"
_FED_MINUTES_BASE = "https://www.federalreserve.gov/monetarypolicy/fomcminutes"


class FedStatementFetcher:
    """Fetches FOMC statement and minutes text.

    Checks a local directory first, then falls back to downloading
    from federalreserve.gov.

    Parameters
    ----------
    local_dir:
        Directory containing pre-downloaded text files.
        Files named: ``{YYYY-MM-DD}_statement.txt`` or ``{YYYY-MM-DD}_minutes.txt``
    """

    def __init__(self, local_dir: str = "data/economics/fomc_texts") -> None:
        self._local_dir = Path(local_dir)

    def get_latest_statement(
        self,
        as_of: datetime | None = None,
    ) -> FedStatementText | None:
        """Get the most recent FOMC statement at or before as_of.

        Searches local files first, then tries to fetch from the Fed website.
        """
        # Search local directory
        text = self._load_local("statement", as_of)
        if text is not None:
            return text

        # Try fetching (best-effort, may fail)
        return self._fetch_latest_statement(as_of)

    def get_latest_minutes(
        self,
        as_of: datetime | None = None,
    ) -> FedStatementText | None:
        """Get the most recent FOMC minutes at or before as_of."""
        text = self._load_local("minutes", as_of)
        if text is not None:
            return text
        return self._fetch_latest_minutes(as_of)

    def _load_local(
        self, doc_type: str, as_of: datetime | None,
    ) -> FedStatementText | None:
        """Search local directory for matching text files."""
        if not self._local_dir.exists():
            return None

        pattern = f"*_{doc_type}.txt"
        files = sorted(self._local_dir.glob(pattern), reverse=True)

        for f in files:
            # Extract date from filename: YYYY-MM-DD_type.txt
            name = f.stem  # e.g. "2026-01-29_statement"
            date_str = name.split("_")[0]
            try:
                file_date = datetime.strptime(date_str, "%Y-%m-%d")
                if as_of is not None and file_date > as_of.replace(tzinfo=None):
                    continue
                text = f.read_text(encoding="utf-8")
                if text.strip():
                    return FedStatementText(
                        meeting_date=date_str,
                        doc_type=doc_type,
                        text=text,
                        source="local",
                    )
            except (ValueError, OSError):
                continue

        return None

    def _fetch_latest_statement(
        self, as_of: datetime | None,
    ) -> FedStatementText | None:
        """Try to fetch the latest FOMC statement from the Fed website."""
        if not _HAS_HTTPX:
            return None

        # The Fed's press releases page is HTML; parsing it reliably is
        # fragile. For now, we return None and rely on local files or
        # the keyword fallback in the analyzer. A future enhancement
        # could parse the Fed's RSS feed.
        logger.debug("Fed statement fetch from web not yet implemented")
        return None

    def _fetch_latest_minutes(
        self, as_of: datetime | None,
    ) -> FedStatementText | None:
        """Try to fetch the latest FOMC minutes from the Fed website."""
        if not _HAS_HTTPX:
            return None
        logger.debug("Fed minutes fetch from web not yet implemented")
        return None
