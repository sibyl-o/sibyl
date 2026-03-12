"""Tests for FOMC statement and minutes text fetcher."""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.domains.economics.data.fed_statement_fetcher import (
    FedStatementFetcher,
    FedStatementText,
)


class TestFedStatementText:
    def test_dataclass_creation(self):
        t = FedStatementText(
            meeting_date="2026-01-29",
            doc_type="statement",
            text="The committee decided to maintain...",
            source="local",
        )
        assert t.meeting_date == "2026-01-29"
        assert t.doc_type == "statement"
        assert "maintain" in t.text
        assert t.source == "local"

    def test_defaults(self):
        t = FedStatementText(meeting_date="2026-01-29", doc_type="minutes", text="Some text")
        assert t.source == ""


class TestFedStatementFetcher:
    @pytest.fixture
    def fomc_dir(self, tmp_path):
        """Create temp dir with sample FOMC texts."""
        d = tmp_path / "fomc_texts"
        d.mkdir()
        (d / "2026-01-29_statement.txt").write_text(
            "The committee decided to maintain the target range."
        )
        (d / "2026-01-29_minutes.txt").write_text("Minutes of the January 2026 meeting.")
        (d / "2025-12-18_statement.txt").write_text("December 2025 statement text.")
        (d / "2025-12-18_minutes.txt").write_text("December 2025 minutes text.")
        return d

    @pytest.fixture
    def fetcher(self, fomc_dir):
        return FedStatementFetcher(local_dir=str(fomc_dir))

    def test_get_latest_statement(self, fetcher):
        result = fetcher.get_latest_statement()
        assert result is not None
        assert result.meeting_date == "2026-01-29"
        assert result.doc_type == "statement"
        assert result.source == "local"

    def test_get_latest_minutes(self, fetcher):
        result = fetcher.get_latest_minutes()
        assert result is not None
        assert result.meeting_date == "2026-01-29"
        assert result.doc_type == "minutes"

    def test_get_statement_as_of(self, fetcher):
        # as_of before Jan 2026 → should get Dec 2025
        as_of = datetime(2026, 1, 1, tzinfo=UTC)
        result = fetcher.get_latest_statement(as_of=as_of)
        assert result is not None
        assert result.meeting_date == "2025-12-18"

    def test_get_minutes_as_of(self, fetcher):
        as_of = datetime(2026, 1, 1, tzinfo=UTC)
        result = fetcher.get_latest_minutes(as_of=as_of)
        assert result is not None
        assert result.meeting_date == "2025-12-18"

    def test_get_statement_before_any_file(self, fetcher, monkeypatch):
        # No local file before 2025 and web fetch mocked out
        monkeypatch.setattr(
            "sibyl.domains.economics.data.fed_statement_fetcher._HAS_HTTPX",
            False,
        )
        as_of = datetime(2025, 1, 1, tzinfo=UTC)
        result = fetcher.get_latest_statement(as_of=as_of)
        assert result is None

    def test_nonexistent_directory(self, monkeypatch):
        monkeypatch.setattr(
            "sibyl.domains.economics.data.fed_statement_fetcher._HAS_HTTPX",
            False,
        )
        fetcher = FedStatementFetcher(local_dir="/nonexistent/path")
        assert fetcher.get_latest_statement() is None
        assert fetcher.get_latest_minutes() is None

    def test_empty_directory(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "sibyl.domains.economics.data.fed_statement_fetcher._HAS_HTTPX",
            False,
        )
        empty = tmp_path / "empty"
        empty.mkdir()
        fetcher = FedStatementFetcher(local_dir=str(empty))
        assert fetcher.get_latest_statement() is None

    def test_empty_file_skipped(self, tmp_path):
        d = tmp_path / "fomc"
        d.mkdir()
        (d / "2026-01-29_statement.txt").write_text("")  # Empty
        (d / "2025-12-18_statement.txt").write_text("December text")
        fetcher = FedStatementFetcher(local_dir=str(d))
        result = fetcher.get_latest_statement()
        assert result is not None
        assert result.meeting_date == "2025-12-18"  # Skipped empty Jan file

    def test_bad_filename_format_skipped(self, tmp_path):
        d = tmp_path / "fomc"
        d.mkdir()
        (d / "not_a_date_statement.txt").write_text("Some text")
        (d / "2026-01-29_statement.txt").write_text("Good text")
        fetcher = FedStatementFetcher(local_dir=str(d))
        result = fetcher.get_latest_statement()
        assert result is not None
        assert result.meeting_date == "2026-01-29"

    def test_web_fetch_disabled_without_httpx(self, monkeypatch):
        monkeypatch.setattr(
            "sibyl.domains.economics.data.fed_statement_fetcher._HAS_HTTPX",
            False,
        )
        fetcher = FedStatementFetcher(local_dir="/nonexistent")
        assert fetcher._fetch_latest_statement(None) is None
        assert fetcher._fetch_latest_minutes(None) is None
