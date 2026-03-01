"""Tests for TranscriptFetcher (stubbed — FMP Premium)."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.data.transcript_fetcher import TranscriptFetcher


@pytest.fixture
def fetcher():
    return TranscriptFetcher()


# ------------------------------------------------------------------ #
#  Stub returns empty                                                 #
# ------------------------------------------------------------------ #


class TestFetchTranscript:
    @pytest.mark.asyncio
    async def test_fetch_returns_empty_string(self, fetcher):
        text = await fetcher.fetch_transcript("AAPL", year=2025, quarter=4)
        assert text == ""

    @pytest.mark.asyncio
    async def test_fetch_default_args(self, fetcher):
        text = await fetcher.fetch_transcript("MSFT")
        assert text == ""


class TestFetchRecentTranscripts:
    @pytest.mark.asyncio
    async def test_fetch_recent_returns_empty_list(self, fetcher):
        transcripts = await fetcher.fetch_recent_transcripts("AAPL", limit=4)
        assert transcripts == []

    @pytest.mark.asyncio
    async def test_fetch_recent_default_limit(self, fetcher):
        transcripts = await fetcher.fetch_recent_transcripts("MSFT")
        assert transcripts == []


class TestClose:
    @pytest.mark.asyncio
    async def test_close_is_noop(self, fetcher):
        await fetcher.close()  # Should not raise


class TestInit:
    def test_accepts_kwargs(self):
        f = TranscriptFetcher(api_key="test", base_url="http://x", timeout=5.0)
        assert f is not None
