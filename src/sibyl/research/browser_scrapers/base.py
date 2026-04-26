"""Base scaffolding for OpenClaw-Playwright scrapers.

The browser plugin runs at ``http://127.0.0.1:18791/`` (loopback only)
and exposes a Playwright-compatible API. We talk to it via OpenClaw's
``openclaw browser`` CLI subcommands or directly via httpx for headless
fetches.

This module provides:
  - ``BrowserPlaywright`` — minimal client wrapping ``openclaw browser``
    invocations (fetch_html, screenshot)
  - ``ScrapeResult`` — dataclass returned by every scraper
  - ``REGISTRY`` — name → callable mapping populated by ``register()``
  - ``scrape_source(name, ...)`` — dispatch helper
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Resolve the openclaw binary lazily — different layouts on Mac vs NucBox.
DEFAULT_OPENCLAW_BIN = os.environ.get("OPENCLAW_BIN", "openclaw")
DEFAULT_BROWSER_BASE = os.environ.get("OPENCLAW_BROWSER_URL", "http://127.0.0.1:18791")

REGISTRY: dict[str, Callable[..., ScrapeResult]] = {}


@dataclass
class ScrapeResult:
    """Standard return shape for any scraper."""

    source: str
    fetched_at: str
    status: str  # ok | empty | error
    output_path: str | None = None
    n_items: int = 0
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def register(name: str) -> Callable:
    """Decorator for registering a scraper module by short name."""

    def deco(fn: Callable[..., ScrapeResult]) -> Callable[..., ScrapeResult]:
        if name in REGISTRY:
            raise ValueError(f"scraper {name!r} already registered")
        REGISTRY[name] = fn
        return fn

    return deco


def scrape_source(
    name: str,
    *,
    dry_run: bool = False,
    output_dir: Path | str | None = None,
) -> ScrapeResult:
    """Dispatch to the named scraper. Raises KeyError if not registered."""
    # Trigger imports of all scrapers — registry is populated as they import
    from sibyl.research.browser_scrapers import _autoload  # noqa: F401

    if name not in REGISTRY:
        available = ", ".join(sorted(REGISTRY)) or "(none)"
        raise KeyError(f"scraper {name!r} not registered. Available: {available}")
    return REGISTRY[name](dry_run=dry_run, output_dir=output_dir)


class BrowserPlaywright:
    """Minimal client over OpenClaw's browser plugin.

    Two access patterns supported:
      1. via ``openclaw browser fetch <url>`` (full Playwright, JS-rendered)
      2. via direct httpx GET to the plugin's HTTP API (faster, no JS)

    We default to (1) since the value of having OpenClaw is JS-rendered
    pages — login-walled and SPA sites. (2) is exposed for tests and
    scrapers that explicitly want raw HTML.
    """

    def __init__(
        self,
        *,
        openclaw_bin: str = DEFAULT_OPENCLAW_BIN,
        run_subprocess: Callable[..., Any] = subprocess.run,
    ) -> None:
        self._openclaw_bin = openclaw_bin
        self._run = run_subprocess

    def fetch_html(self, url: str, *, timeout: int = 60) -> str:
        """Fetch URL via Playwright; return full rendered HTML."""
        cmd = [self._openclaw_bin, "browser", "fetch", url, "--format", "html"]
        result = self._run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
        return str(result.stdout)

    def fetch_text(self, url: str, *, timeout: int = 60) -> str:
        """Fetch URL via Playwright; return cleaned text content."""
        cmd = [self._openclaw_bin, "browser", "fetch", url, "--format", "text"]
        result = self._run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
        return str(result.stdout)

    def screenshot(self, url: str, output_path: Path | str, *, timeout: int = 60) -> Path:
        """Fetch URL via Playwright; save screenshot to ``output_path``."""
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            self._openclaw_bin,
            "browser",
            "fetch",
            url,
            "--screenshot",
            str(out),
        ]
        self._run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
        return out


def write_scrape_result(
    *,
    source: str,
    content: str,
    n_items: int,
    output_dir: Path | str | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Standard write path: ``data/research/scrape/<source>/<date>.md``."""
    base = Path(output_dir) if output_dir else Path("data/research/scrape") / source
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%M%S")
    out_path = base / f"{stamp}.md"
    header = (
        f"# Scrape: {source}\n\n"
        f"**Fetched**: {datetime.now(UTC).isoformat()}\n"
        f"**Items**: {n_items}\n\n"
    )
    if extra:
        header += "## Metadata\n\n```json\n"
        header += json.dumps(extra, indent=2, default=str)
        header += "\n```\n\n"
    header += "## Content\n\n"
    out_path.write_text(header + content)
    return out_path
