"""FOMC statement and minutes text fetcher.

Fetches FOMC statement text, meeting minutes, and optionally governor
speeches from the Federal Reserve website.

- Statements: released immediately after each FOMC meeting
- Minutes: released ~3 weeks after each meeting
- Both are publicly available at federalreserve.gov

URL patterns:
  Statement: federalreserve.gov/newsevents/pressreleases/monetary{YYYYMMDD}a.htm
  Minutes:   federalreserve.gov/monetarypolicy/fomcminutes{YYYYMMDD}.htm

Text files can also be pre-downloaded and placed in a configurable
directory (e.g. data/economics/fomc_texts/).  The fetcher checks local
files first before attempting to download.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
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

    meeting_date: str  # YYYY-MM-DD
    doc_type: str  # "statement" or "minutes"
    text: str  # Full text content
    source: str = ""  # "local" or "fetched"


# URL templates for Federal Reserve press releases.
_FED_STATEMENT_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary{date}a.htm"
_FED_MINUTES_URL = "https://www.federalreserve.gov/monetarypolicy/fomcminutes{date}.htm"

# Known FOMC meeting dates (2024-2027) for iterating when fetching.
_FOMC_DATES = [
    "2024-01-31",
    "2024-03-20",
    "2024-05-01",
    "2024-06-12",
    "2024-07-31",
    "2024-09-18",
    "2024-11-07",
    "2024-12-18",
    "2025-01-29",
    "2025-03-19",
    "2025-05-07",
    "2025-06-18",
    "2025-07-30",
    "2025-09-17",
    "2025-10-29",
    "2025-12-17",
    "2026-01-28",
    "2026-03-18",
    "2026-05-06",
    "2026-06-17",
    "2026-07-29",
    "2026-09-16",
    "2026-10-28",
    "2026-12-16",
    "2027-01-27",
    "2027-03-17",
    "2027-05-05",
    "2027-06-16",
    "2027-07-28",
    "2027-09-15",
    "2027-10-27",
    "2027-12-15",
]


def _extract_text(html: str) -> str:
    """Extract clean text from a Fed HTML page.

    Tries the article content div first, then falls back to full-page
    text extraction with tag stripping.
    """
    # Try the main article content column
    match = re.search(
        r'<div[^>]*class="col-xs-12 col-sm-8 col-md-8"[^>]*>(.*?)</div>\s*<div',
        html,
        re.DOTALL,
    )
    if match:
        text = match.group(1)
    else:
        # Fallback: strip scripts/styles and all tags
        text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL)
        text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL)

    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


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
        text = self._load_local("statement", as_of)
        if text is not None:
            return text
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
        self,
        doc_type: str,
        as_of: datetime | None,
    ) -> FedStatementText | None:
        """Search local directory for matching text files."""
        if not self._local_dir.exists():
            return None

        pattern = f"*_{doc_type}.txt"
        files = sorted(self._local_dir.glob(pattern), reverse=True)

        for f in files:
            name = f.stem  # e.g. "2026-01-29_statement"
            date_str = name.split("_")[0]
            try:
                file_date = datetime.strptime(date_str, "%Y-%m-%d").replace(
                    tzinfo=timezone.utc
                )
                if as_of is not None and file_date > as_of.replace(tzinfo=timezone.utc):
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

    def _fetch_doc(
        self,
        url_template: str,
        date_str: str,
        doc_type: str,
    ) -> FedStatementText | None:
        """Fetch a single document from the Fed website and optionally cache."""
        if not _HAS_HTTPX:
            return None
        compact = date_str.replace("-", "")
        url = url_template.format(date=compact)
        try:
            resp = httpx.get(url, timeout=15.0, follow_redirects=True)
            if resp.status_code != 200:
                return None
            text = _extract_text(resp.text)
            if len(text) < 100:
                return None
            # Cache to local directory for future use
            self._local_dir.mkdir(parents=True, exist_ok=True)
            cache_path = self._local_dir / f"{date_str}_{doc_type}.txt"
            if not cache_path.exists():
                cache_path.write_text(text, encoding="utf-8")
            return FedStatementText(
                meeting_date=date_str,
                doc_type=doc_type,
                text=text,
                source="fetched",
            )
        except Exception:
            logger.debug("Failed to fetch %s for %s", doc_type, date_str, exc_info=True)
            return None

    def _fetch_latest_statement(
        self,
        as_of: datetime | None,
    ) -> FedStatementText | None:
        """Try FOMC meeting dates in reverse order until one succeeds."""
        for date_str in reversed(_FOMC_DATES):
            if as_of is not None:
                meeting = datetime.strptime(date_str, "%Y-%m-%d").replace(
                    tzinfo=timezone.utc
                )
                if meeting > as_of.replace(tzinfo=timezone.utc):
                    continue
            result = self._fetch_doc(_FED_STATEMENT_URL, date_str, "statement")
            if result is not None:
                return result
        return None

    def _fetch_latest_minutes(
        self,
        as_of: datetime | None,
    ) -> FedStatementText | None:
        """Try FOMC meeting dates in reverse order until one succeeds."""
        for date_str in reversed(_FOMC_DATES):
            if as_of is not None:
                meeting = datetime.strptime(date_str, "%Y-%m-%d").replace(
                    tzinfo=timezone.utc
                )
                if meeting > as_of.replace(tzinfo=timezone.utc):
                    continue
            result = self._fetch_doc(_FED_MINUTES_URL, date_str, "minutes")
            if result is not None:
                return result
        return None
