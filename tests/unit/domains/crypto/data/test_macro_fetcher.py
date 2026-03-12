"""Tests for the macro fetcher (FRED API)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.crypto.data.macro_fetcher import MacroFetcher


@pytest.fixture
def fetcher():
    return MacroFetcher(api_key="test-key", timeout=5.0)


class TestFetchSeries:
    async def test_fetch_series(self, fetcher):
        """FRED returns valid observations."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "observations": [
                {"date": "2024-01-02", "value": "13.50"},
                {"date": "2024-01-03", "value": "14.20"},
                {"date": "2024-01-04", "value": "."},  # Missing value
            ],
        }

        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await fetcher.fetch_series("VIXCLS")
        assert len(points) == 2  # Missing '.' skipped
        assert points[0].value == pytest.approx(13.50)
        assert points[1].value == pytest.approx(14.20)

    async def test_fetch_series_failure(self, fetcher):
        """Network error returns empty list."""
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "500",
                request=MagicMock(),
                response=MagicMock(),
            ),
        )

        points = await fetcher.fetch_series("VIXCLS")
        assert points == []


class TestFetchAll:
    async def test_fetch_all(self, fetcher):
        """Fetches all 9 macro series."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "observations": [
                {"date": "2024-01-02", "value": "10.0"},
            ],
        }

        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_all()
        assert set(result.keys()) == {
            "VIXCLS",
            "DTWEXBGS",
            "DGS10",
            "DGS2",
            "DFF",
            "T10Y2Y",
            "WALCL",
            "M2SL",
            "BAMLH0A0HYM2",
        }
        assert all(len(v) == 1 for v in result.values())


class TestMissingAPIKey:
    async def test_missing_api_key_raises(self, monkeypatch):
        """No API key raises ValueError."""
        monkeypatch.delenv("FRED_API_KEY", raising=False)
        fetcher = MacroFetcher(api_key="")
        with pytest.raises(ValueError, match="FRED_API_KEY"):
            await fetcher.fetch_series("VIXCLS")
