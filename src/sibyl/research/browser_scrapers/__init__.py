"""Playwright-based scrapers using OpenClaw's browser plugin.

OpenClaw runs a Playwright instance on http://127.0.0.1:18791/ (the
``browser`` plugin auto-loads when the gateway starts). This package
contains thin scraper modules that drive that browser via OpenClaw's
``openclaw browser`` CLI subcommands and parse the result.

Each scraper writes to ``data/research/scrape/<source-name>/<date>.md``
and can optionally drop a HYPOTHESIS / AUDIT ticket via
``sibyl.research.queue.ResearchQueue``.

Usage from CLI:
    sibyl research scrape <source-name>

Adding a new scraper:
    1. Create ``src/sibyl/research/browser_scrapers/<name>.py``
    2. Implement ``scrape(*, dry_run: bool = False) -> ScrapeResult``
    3. Register the source name in ``REGISTRY``
"""

from sibyl.research.browser_scrapers.base import (
    REGISTRY,
    BrowserPlaywright,
    ScrapeResult,
    register,
    scrape_source,
)

__all__ = ["BrowserPlaywright", "REGISTRY", "ScrapeResult", "register", "scrape_source"]
