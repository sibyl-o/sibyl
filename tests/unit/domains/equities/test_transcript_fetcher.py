"""Tests for TranscriptFetcher."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.equities.data.transcript_fetcher import TranscriptFetcher


@pytest.fixture
def fetcher():
    return TranscriptFetcher(api_key="test-key")


# ------------------------------------------------------------------ #
#  Single transcript                                                   #
# ------------------------------------------------------------------ #


class TestFetchTranscript:
    @pytest.mark.asyncio
    async def test_fetch_returns_content(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = [
            {"content": "Good morning, everyone. This is our Q4 earnings call..."},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        text = await fetcher.fetch_transcript("AAPL", year=2025, quarter=4)
        assert "earnings call" in text

    @pytest.mark.asyncio
    async def test_fetch_empty_response(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = []
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        text = await fetcher.fetch_transcript("AAPL", year=2025, quarter=4)
        assert text == ""

    @pytest.mark.asyncio
    async def test_fetch_handles_error(self, fetcher):
        import httpx
        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("timeout"),
        )
        text = await fetcher.fetch_transcript("AAPL")
        assert text == ""


# ------------------------------------------------------------------ #
#  Recent transcripts                                                  #
# ------------------------------------------------------------------ #


class TestFetchRecentTranscripts:
    @pytest.mark.asyncio
    async def test_fetch_recent_returns_list(self, fetcher):
        call_count = 0

        async def mock_get(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            resp = MagicMock()
            resp.raise_for_status = lambda: None
            if call_count <= 2:
                resp.json.return_value = [
                    {"date": f"2025-{12 - call_count * 3:02d}-01",
                     "content": f"Transcript Q{5 - call_count}"},
                ]
            else:
                resp.json.return_value = []
            return resp

        fetcher._client.get = mock_get

        transcripts = await fetcher.fetch_recent_transcripts("AAPL", limit=2)
        assert len(transcripts) == 2
        assert transcripts[0]["text"].startswith("Transcript")

    @pytest.mark.asyncio
    async def test_truncates_text(self, fetcher):
        long_text = "x" * 10_000
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = [
            {"date": "2025-12-01", "content": long_text},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        transcripts = await fetcher.fetch_recent_transcripts("AAPL", limit=1)
        assert len(transcripts) == 1
        assert len(transcripts[0]["text"]) == 8000
