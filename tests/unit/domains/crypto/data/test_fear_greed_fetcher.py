"""Tests for the Fear & Greed Index fetcher."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.crypto.data.fear_greed_fetcher import FearGreedFetcher
from sibyl.domains.crypto.data.schema import FearGreedPoint

pytestmark = pytest.mark.anyio


class TestFearGreedFetcher:
    async def test_fetch_parses_response(self):
        """Mock HTTP response is parsed into FearGreedPoint list."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "data": [
                {
                    "value": "25",
                    "value_classification": "Extreme Fear",
                    "timestamp": "1700000000",
                },
                {
                    "value": "72",
                    "value_classification": "Greed",
                    "timestamp": "1700086400",
                },
            ],
        }

        fetcher = FearGreedFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_response)

        points = await fetcher.fetch()

        assert len(points) == 2
        assert isinstance(points[0], FearGreedPoint)
        assert points[0].value == 25
        assert points[0].classification == "Extreme Fear"
        assert points[1].value == 72
        assert points[1].classification == "Greed"

    async def test_fetch_handles_empty_response(self):
        """Empty data array returns empty list."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"data": []}

        fetcher = FearGreedFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_response)

        points = await fetcher.fetch()
        assert points == []

    async def test_fetch_handles_http_error(self):
        """HTTP errors return empty list, no crash."""
        fetcher = FearGreedFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "500",
                request=MagicMock(),
                response=MagicMock(),
            ),
        )

        points = await fetcher.fetch()
        assert points == []

    async def test_timestamp_conversion(self):
        """Unix epoch string is converted to UTC datetime."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "data": [
                {
                    "value": "50",
                    "value_classification": "Neutral",
                    "timestamp": "1700000000",
                },
            ],
        }

        fetcher = FearGreedFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_response)

        points = await fetcher.fetch()
        assert len(points) == 1
        ts = points[0].timestamp
        assert ts.tzinfo is not None
        expected = datetime.fromtimestamp(1700000000, tz=UTC)
        assert ts == expected

    async def test_value_int_conversion(self):
        """String value is converted to int."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "data": [
                {
                    "value": "83",
                    "value_classification": "Extreme Greed",
                    "timestamp": "1700000000",
                },
            ],
        }

        fetcher = FearGreedFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_response)

        points = await fetcher.fetch()
        assert points[0].value == 83
        assert isinstance(points[0].value, int)

    async def test_fetch_sorts_by_timestamp(self):
        """Results are sorted by timestamp ascending."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        # Data in reverse order
        mock_response.json.return_value = {
            "data": [
                {"value": "60", "value_classification": "Greed", "timestamp": "1700100000"},
                {"value": "30", "value_classification": "Fear", "timestamp": "1700000000"},
            ],
        }

        fetcher = FearGreedFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_response)

        points = await fetcher.fetch()
        assert points[0].timestamp < points[1].timestamp

    async def test_skips_malformed_entries(self):
        """Entries with missing/invalid fields are skipped."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "data": [
                {"value": "25", "value_classification": "Fear", "timestamp": "1700000000"},
                {"value": "bad", "value_classification": "Fear", "timestamp": "1700000000"},
                {"value_classification": "Fear", "timestamp": "1700100000"},
            ],
        }

        fetcher = FearGreedFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_response)

        points = await fetcher.fetch()
        assert len(points) == 1
        assert points[0].value == 25
