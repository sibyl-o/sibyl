"""Tests for browser_scrapers — Playwright scraper substrate + sec_8k_recent example."""

from __future__ import annotations

import subprocess as sp
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.research.browser_scrapers import REGISTRY, scrape_source
from sibyl.research.browser_scrapers.base import (
    BrowserPlaywright,
    ScrapeResult,
    register,
    write_scrape_result,
)


# ---- BrowserPlaywright ---------------------------------------------


class TestBrowserPlaywright:
    def test_fetch_html_invokes_openclaw_browser_fetch(self) -> None:
        runner = MagicMock()
        result = MagicMock()
        result.stdout = "<html>ok</html>"
        runner.return_value = result
        bp = BrowserPlaywright(openclaw_bin="openclaw", run_subprocess=runner)
        html = bp.fetch_html("https://example.com")
        assert html == "<html>ok</html>"
        cmd = runner.call_args[0][0]
        assert cmd[:3] == ["openclaw", "browser", "fetch"]
        assert "https://example.com" in cmd
        assert "--format" in cmd and "html" in cmd

    def test_fetch_text_uses_text_format(self) -> None:
        runner = MagicMock()
        runner.return_value = MagicMock(stdout="plain text")
        bp = BrowserPlaywright(run_subprocess=runner)
        bp.fetch_text("https://example.com")
        cmd = runner.call_args[0][0]
        assert "text" in cmd

    def test_screenshot_creates_parent_dir(self, tmp_path: Path) -> None:
        runner = MagicMock()
        runner.return_value = MagicMock(stdout="")
        bp = BrowserPlaywright(run_subprocess=runner)
        out = tmp_path / "shots" / "test.png"
        result_path = bp.screenshot("https://example.com", out)
        assert result_path == out
        assert out.parent.exists()
        cmd = runner.call_args[0][0]
        assert "--screenshot" in cmd
        assert str(out) in cmd


# ---- write_scrape_result -------------------------------------------


class TestWriteScrapeResult:
    def test_writes_markdown_with_metadata(self, tmp_path: Path) -> None:
        out_path = write_scrape_result(
            source="test",
            content="Body here",
            n_items=3,
            output_dir=tmp_path,
            extra={"url": "https://example.com"},
        )
        assert out_path.exists()
        content = out_path.read_text()
        assert "Scrape: test" in content
        assert "Items**: 3" in content
        assert "https://example.com" in content
        assert "Body here" in content


# ---- register / scrape_source dispatch ----------------------------


class TestRegistry:
    def test_register_decorator_populates_registry(self) -> None:
        @register("smoke-test-scraper")
        def smoke(*, dry_run: bool = False, output_dir=None) -> ScrapeResult:
            return ScrapeResult(
                source="smoke-test-scraper",
                fetched_at="2026-04-25T00:00:00Z",
                status="ok",
                n_items=0,
            )

        assert "smoke-test-scraper" in REGISTRY
        # Cleanup so the test is idempotent
        del REGISTRY["smoke-test-scraper"]

    def test_register_rejects_duplicate(self) -> None:
        @register("dup-test")
        def first(*, dry_run=False, output_dir=None) -> ScrapeResult:
            return ScrapeResult(source="x", fetched_at="", status="ok")

        with pytest.raises(ValueError, match="already registered"):

            @register("dup-test")
            def second(*, dry_run=False, output_dir=None) -> ScrapeResult:
                return ScrapeResult(source="x", fetched_at="", status="ok")

        del REGISTRY["dup-test"]

    def test_scrape_source_unknown_raises(self) -> None:
        with pytest.raises(KeyError, match="not registered"):
            scrape_source("does-not-exist")


# ---- sec_8k_recent example ----------------------------------------


class TestSec8kRecent:
    def test_dry_run_skips_fetch(self) -> None:
        from sibyl.research.browser_scrapers.sec_8k_recent import scrape

        bp = MagicMock()
        result = scrape(dry_run=True, browser=bp)
        assert result.status == "ok"
        assert result.extra.get("dry_run") is True
        bp.fetch_text.assert_not_called()

    def test_parse_finds_8k_lines(self, tmp_path: Path) -> None:
        from sibyl.research.browser_scrapers.sec_8k_recent import scrape

        sample_text = (
            "Other line not a filing\n"
            "8-K Apple Inc 2026-04-22 0000320193-26-000041\n"
            "8-K/A Microsoft Corp 2026-04-21 0000789019-26-000050\n"
            "Header text\n"
            "8-K NVIDIA 2026-04-20 0001045810-26-000010\n"
        )
        bp = MagicMock()
        bp.fetch_text.return_value = sample_text
        result = scrape(output_dir=tmp_path, browser=bp)
        assert result.status == "ok"
        assert result.n_items == 3
        assert Path(result.output_path).exists()
        content = Path(result.output_path).read_text()
        assert "Apple" in content
        assert "Microsoft" in content
        assert "NVIDIA" in content

    def test_empty_text_returns_empty_status(self, tmp_path: Path) -> None:
        from sibyl.research.browser_scrapers.sec_8k_recent import scrape

        bp = MagicMock()
        bp.fetch_text.return_value = "no filings here"
        result = scrape(output_dir=tmp_path, browser=bp)
        assert result.status == "empty"
        assert result.n_items == 0

    def test_browser_failure_returns_error(self, tmp_path: Path) -> None:
        from sibyl.research.browser_scrapers.sec_8k_recent import scrape

        bp = MagicMock()
        bp.fetch_text.side_effect = sp.CalledProcessError(returncode=1, cmd=["openclaw"])
        result = scrape(output_dir=tmp_path, browser=bp)
        assert result.status == "error"
        assert "CalledProcessError" in (result.error or "")
