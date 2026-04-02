"""Tests for InstitutionalFetcher (FMP Premium)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from sibyl.domains.equities.data.institutional_fetcher import InstitutionalFetcher


@pytest.fixture
def fetcher():
    return InstitutionalFetcher(api_key="test-key")


# ------------------------------------------------------------------ #
#  Fetch tests with mocked HTTP                                       #
# ------------------------------------------------------------------ #


class TestFetchInstitutional:
    @pytest.mark.asyncio
    async def test_fetch_returns_aggregated_snapshot(self, fetcher):
        """FMP returns a flat list of holders; fetcher aggregates into 1 row."""
        mock_data = [
            {"holder": "Vanguard", "shares": 100_000, "dateReported": "2026-01-15"},
            {"holder": "BlackRock", "shares": 80_000, "dateReported": "2026-01-15"},
            {"holder": "Fidelity", "shares": 50_000, "dateReported": "2026-01-15"},
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_data
        mock_resp.raise_for_status.return_value = None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_institutional_holdings("AAPL")
        assert len(result) == 1
        assert result[0]["institution_count"] == 3
        assert result[0]["shares_held_total"] == 230_000
        assert result[0]["date"] == "2026-01-15"

    @pytest.mark.asyncio
    async def test_fetch_empty_response(self, fetcher):
        """Empty API response returns []."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status = lambda: None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_institutional_holdings("XYZ")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_handles_http_error(self, fetcher):
        """HTTP errors return [] gracefully."""
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("Connection refused"),
        )

        result = await fetcher.fetch_institutional_holdings("AAPL")
        assert result == []

    @pytest.mark.asyncio
    async def test_requires_api_key(self):
        """Raises ValueError when no API key is set."""
        with patch.dict("os.environ", {}, clear=True):
            f = InstitutionalFetcher(api_key="")
            with pytest.raises(ValueError, match="FMP_API_KEY"):
                await f.fetch_institutional_holdings("AAPL")

    @pytest.mark.asyncio
    async def test_top10_concentration(self, fetcher):
        """Top10 concentration correctly computed."""
        # 12 holders, top 10 should have 100k each = 1M, total 1.05M
        mock_data = [
            {"holder": f"Fund_{i}", "shares": 100_000, "dateReported": "2026-01-15"}
            for i in range(10)
        ] + [
            {"holder": "Fund_10", "shares": 30_000, "dateReported": "2026-01-15"},
            {"holder": "Fund_11", "shares": 20_000, "dateReported": "2026-01-15"},
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_data
        mock_resp.raise_for_status.return_value = None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_institutional_holdings("AAPL")
        assert len(result) == 1
        assert result[0]["institution_count"] == 12
        # Top 10 = 10*100k = 1M, total = 1.05M
        expected_conc = 1_000_000 / 1_050_000
        assert abs(result[0]["top10_concentration"] - expected_conc) < 0.001

    @pytest.mark.asyncio
    async def test_close(self, fetcher):
        fetcher._client = AsyncMock()
        await fetcher.close()
        fetcher._client.aclose.assert_called_once()


# ------------------------------------------------------------------ #
#  Signal computation                                                  #
# ------------------------------------------------------------------ #


class TestComputeInstitutionalSignals:
    def test_empty_holdings(self):
        signals = InstitutionalFetcher.compute_institutional_signals([])
        assert signals["institutional_ownership_pct"] == 0.0
        assert signals["institutional_holders_change"] == 0

    def test_with_two_periods(self):
        holdings = [
            {"institution_count": 120, "shares_change_pct": 5.0, "top10_concentration": 0.45},
            {"institution_count": 115, "shares_change_pct": 2.0, "top10_concentration": 0.42},
        ]
        signals = InstitutionalFetcher.compute_institutional_signals(holdings)
        assert signals["institutional_holders_change"] == 5
        assert signals["institutional_shares_change"] == 5.0
        assert signals["institutional_concentration"] == 0.45

    def test_single_period(self):
        holdings = [
            {"institution_count": 100, "shares_change_pct": 0.0, "top10_concentration": 0.5},
        ]
        signals = InstitutionalFetcher.compute_institutional_signals(holdings)
        assert signals["institutional_holders_change"] == 0
