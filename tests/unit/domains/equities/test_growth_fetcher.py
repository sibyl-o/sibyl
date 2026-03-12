"""Tests for GrowthFetcher (FMP Premium)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from sibyl.domains.equities.data.growth_fetcher import GrowthFetcher


@pytest.fixture
def fetcher():
    return GrowthFetcher(api_key="test-key")


class TestFetchFinancialGrowth:
    @pytest.mark.asyncio
    async def test_fetch_returns_parsed_data(self, fetcher):
        mock_data = [
            {
                "date": "2026-03-31",
                "revenueGrowth": 0.08,
                "epsgrowth": 0.12,
                "netIncomeGrowth": 0.10,
                "grossProfitGrowth": 0.09,
                "operatingIncomeGrowth": 0.11,
                "freeCashFlowGrowth": 0.15,
                "rdExpenseGrowth": 0.06,
                "sgaExpenseGrowth": 0.04,
            },
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_data
        mock_resp.raise_for_status.return_value = None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_financial_growth("AAPL")
        assert len(result) == 1
        assert result[0]["revenue_growth"] == 0.08
        assert result[0]["eps_growth"] == 0.12
        assert result[0]["fcf_growth"] == 0.15

    @pytest.mark.asyncio
    async def test_fetch_empty_response(self, fetcher):
        mock_resp = AsyncMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status = lambda: None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_financial_growth("XYZ")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_handles_http_error(self, fetcher):
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("Connection refused"),
        )
        result = await fetcher.fetch_financial_growth("AAPL")
        assert result == []

    @pytest.mark.asyncio
    async def test_requires_api_key(self):
        with patch.dict("os.environ", {}, clear=True):
            f = GrowthFetcher(api_key="")
            with pytest.raises(ValueError, match="FMP_API_KEY"):
                await f.fetch_financial_growth("AAPL")


class TestComputeGrowthSignals:
    def test_compounded_growth(self):
        """4 quarters of 10% growth = (1.1)^4 - 1 ≈ 46.4%."""
        growth_data = [
            {
                "revenue_growth": 0.10,
                "eps_growth": 0.10,
                "fcf_growth": 0.10,
                "operating_income_growth": 0.12,
            }
            for _ in range(4)
        ]
        signals = GrowthFetcher.compute_growth_signals(growth_data)
        expected = 1.1**4 - 1  # ~0.4641
        assert abs(signals["revenue_growth_3y"] - expected) < 0.001
        assert abs(signals["eps_growth_3y"] - expected) < 0.001

    def test_margin_expansion(self):
        """Operating income growing faster than revenue = expanding margins."""
        growth_data = [
            {
                "revenue_growth": 0.05,
                "operating_income_growth": 0.10,
                "eps_growth": 0.08,
                "fcf_growth": 0.06,
            },
            {
                "revenue_growth": 0.04,
                "operating_income_growth": 0.08,
                "eps_growth": 0.07,
                "fcf_growth": 0.05,
            },
        ]
        signals = GrowthFetcher.compute_growth_signals(growth_data)
        # avg(0.10-0.05, 0.08-0.04) = avg(0.05, 0.04) = 0.045
        assert abs(signals["margin_expansion_rate"] - 0.045) < 0.001

    def test_growth_stability(self):
        """Stable growth → high stability score."""
        growth_data = [{"revenue_growth": 0.10} for _ in range(8)]
        signals = GrowthFetcher.compute_growth_signals(growth_data)
        # std=0, so stability = 1 - 0/0.10 = 1.0
        assert signals["growth_stability"] == 1.0

    def test_growth_acceleration(self):
        """Most recent quarter above average = positive acceleration."""
        growth_data = [
            {"revenue_growth": 0.15},  # Latest
            {"revenue_growth": 0.10},
            {"revenue_growth": 0.08},
            {"revenue_growth": 0.07},
        ]
        signals = GrowthFetcher.compute_growth_signals(growth_data)
        # avg = (0.15 + 0.10 + 0.08 + 0.07) / 4 = 0.10
        # acceleration = 0.15 - 0.10 = 0.05
        assert abs(signals["growth_acceleration"] - 0.05) < 0.001

    def test_empty_data(self):
        signals = GrowthFetcher.compute_growth_signals([])
        assert signals["revenue_growth_3y"] == 0.0
        assert signals["eps_growth_3y"] == 0.0
        assert signals["growth_stability"] == 0.0

    def test_none_fields_handled(self):
        """None values in growth fields are skipped gracefully."""
        growth_data = [
            {"revenue_growth": None, "eps_growth": 0.05, "fcf_growth": None},
        ]
        signals = GrowthFetcher.compute_growth_signals(growth_data)
        assert signals["revenue_growth_3y"] == 0.0  # No valid data
        assert abs(signals["eps_growth_3y"] - 0.05) < 0.001
