"""Example scraper: SEC EDGAR most-recent 8-K filings (no auth needed).

This is the canonical "starter" scraper — uses Playwright to fetch
SEC EDGAR's recent-8K landing page and writes the filing metadata to
``data/research/scrape/sec_8k_recent/<date>.md``. No login wall, no
session, just a smoke-test that the OpenClaw browser plugin is
reachable and producing useful output.

Real auth-walled scrapers (Twitter under your auth, paid newsletter,
etc.) follow this same shape with extra ``BrowserPlaywright`` calls
(login form fill + cookie persistence). Each lives as its own module
under ``browser_scrapers/`` and registers via the ``@register``
decorator.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.research.browser_scrapers.base import (
    BrowserPlaywright,
    ScrapeResult,
    register,
    write_scrape_result,
)

logger = logging.getLogger(__name__)

EDGAR_8K_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&type=8-K&dateb=&owner=include&count=40&action=getcompany"


@register("sec_8k_recent")
def scrape(
    *,
    dry_run: bool = False,
    output_dir: Path | str | None = None,
    browser: Any | None = None,
) -> ScrapeResult:
    """Fetch the SEC EDGAR most-recent 8-K filings list.

    Returns a ScrapeResult with the markdown file path on success.
    On error, status='error' and ``error`` field set.
    """
    browser = browser or BrowserPlaywright()
    fetched_at = datetime.now(UTC).isoformat()

    if dry_run:
        logger.info("sec_8k_recent: dry-run — skipping fetch")
        return ScrapeResult(
            source="sec_8k_recent",
            fetched_at=fetched_at,
            status="ok",
            n_items=0,
            extra={"dry_run": True},
        )

    try:
        text = browser.fetch_text(EDGAR_8K_URL, timeout=120)
    except Exception as e:
        logger.exception("sec_8k_recent fetch failed")
        return ScrapeResult(
            source="sec_8k_recent",
            fetched_at=fetched_at,
            status="error",
            error=f"{type(e).__name__}: {e}",
        )

    items = _parse_filings(text)
    if not items:
        return ScrapeResult(
            source="sec_8k_recent",
            fetched_at=fetched_at,
            status="empty",
            n_items=0,
            extra={"raw_first_500": text[:500]},
        )

    content_lines = [
        f"### {i['company']} ({i.get('cik', '?')}) — {i.get('filed_at', '?')}\n"
        f"  Form: {i.get('form', '?')}  Accession: {i.get('accession', '?')}\n"
        for i in items
    ]
    out_path = write_scrape_result(
        source="sec_8k_recent",
        content="\n".join(content_lines),
        n_items=len(items),
        output_dir=output_dir,
        extra={"url": EDGAR_8K_URL, "items_sample": items[:3]},
    )
    return ScrapeResult(
        source="sec_8k_recent",
        fetched_at=fetched_at,
        status="ok",
        output_path=str(out_path),
        n_items=len(items),
    )


def _parse_filings(text: str) -> list[dict[str, Any]]:
    """Extract filings from EDGAR's plain-text dump.

    EDGAR returns a tabular HTML page — Playwright's text-mode rendering
    flattens it. We grep for lines that look like filing rows. This is
    deliberately lenient (just demonstrating the pattern); a real-prod
    scraper would parse the HTML structure with BeautifulSoup or use
    EDGAR's JSON feed.
    """
    items = []
    # Heuristic: lines that start with '8-K' or '8-K/A' are filing rows.
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if not (line.startswith("8-K") or line.startswith("8-K/A")):
            continue
        # Try to find an accession-number-like token (10-7 digit pattern).
        m_acc = re.search(r"\b(\d{10}-?\d{2}-?\d{6})\b", line)
        m_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", line)
        items.append(
            {
                "form": line.split()[0],
                "accession": m_acc.group(1) if m_acc else None,
                "filed_at": m_date.group(1) if m_date else None,
                "company": " ".join(line.split()[1:8]) if len(line.split()) > 1 else "?",
                "cik": None,
                "raw": line[:200],
            }
        )
    return items
