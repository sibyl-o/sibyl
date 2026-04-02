"""Tests for EstimatesFetcher (FMP Premium)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from sibyl.domains.equities.data.estimates_fetcher import EstimatesFetcher


@pytest.fixture
def fetcher():
    return EstimatesFetcher(api_key="test-key")


class TestFetchEstimates:
    @pytest.mark.asyncio
    async def test_fetch_returns_parsed_data(self, fetcher):
        mock_data = [
            {
                "date": "2026-03-31",
                "estimatedEpsAvg": 2.10,
                "estimatedRevenueAvg": 95_000_000_000,
                "numberAnalystEstimatedEps": 38,
                "estimatedEpsLow": 1.90,
                "estimatedEpsHigh": 2.30,
                "estimatedRevenueLow": 90_000_000_000,
                "estimatedRevenueHigh": 100_000_000_000,
            },
            {
                "date": "2025-12-31",
                "estimatedEpsAvg": 2.00,
                "estimatedRevenueAvg": 90_000_000_000,
                "numberAnalystEstimatedEps": 35,
                "estimatedEpsLow": 1.80,
                "estimatedEpsHigh": 2.20,
                "estimatedRevenueLow": 85_000_000_000,
                "estimatedRevenueHigh": 95_000_000_000,
            },
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_data
        mock_resp.raise_for_status.return_value = None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_estimates("AAPL")
        assert len(result) == 2
        assert result[0]["date"] == "2026-03-31"
        assert result[0]["estimated_eps_avg"] == 2.10
        assert result[0]["number_of_analysts"] == 38

    @pytest.mark.asyncio
    async def test_fetch_empty_response(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status = lambda: None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_estimates("XYZ")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_handles_http_error(self, fetcher):
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("Connection refused"),
        )
        result = await fetcher.fetch_estimates("AAPL")
        assert result == []

    @pytest.mark.asyncio
    async def test_requires_api_key(self):
        with patch.dict("os.environ", {}, clear=True):
            f = EstimatesFetcher(api_key="")
            with pytest.raises(ValueError, match="FMP_API_KEY"):
                await f.fetch_estimates("AAPL")


class TestComputeEstimatesSignals:
    def test_with_two_quarters(self):
        estimates = [
            {
                "estimated_eps_avg": 2.10,
                "estimated_revenue_avg": 95_000_000_000,
                "number_of_analysts": 38,
                "estimated_eps_low": 1.90,
                "estimated_eps_high": 2.30,
            },
            {
                "estimated_eps_avg": 2.00,
                "estimated_revenue_avg": 90_000_000_000,
                "number_of_analysts": 35,
                "estimated_eps_low": 1.80,
                "estimated_eps_high": 2.20,
            },
        ]
        signals = EstimatesFetcher.compute_estimates_signals(estimates)
        # EPS revision: (2.10 - 2.00) / 2.00 * 100 = 5.0%
        assert abs(signals["eps_revision_pct"] - 5.0) < 0.01
        # Revenue revision: (95B - 90B) / 90B * 100 ≈ 5.56%
        assert abs(signals["revenue_revision_pct"] - 5.556) < 0.01
        assert signals["analyst_count"] == 38
        # Dispersion: (2.30 - 1.90) / 2.10 ≈ 0.190
        assert abs(signals["estimate_dispersion"] - 0.190) < 0.01
        assert signals["revision_breadth"] == 1  # upward
        assert signals["revision_magnitude"] == abs(signals["eps_revision_pct"])

    def test_empty_estimates(self):
        signals = EstimatesFetcher.compute_estimates_signals([])
        assert signals["analyst_count"] == 0
        assert signals["revision_breadth"] == 0

    def test_single_estimate(self):
        estimates = [
            {
                "estimated_eps_avg": 2.10,
                "estimated_revenue_avg": 95_000_000_000,
                "number_of_analysts": 38,
                "estimated_eps_low": 1.90,
                "estimated_eps_high": 2.30,
            },
        ]
        signals = EstimatesFetcher.compute_estimates_signals(estimates)
        assert signals["analyst_count"] == 38
        # With only 1 estimate, no revision possible
        assert signals["revision_breadth"] == 0

    def test_downward_revision(self):
        estimates = [
            {
                "estimated_eps_avg": 1.80,
                "estimated_revenue_avg": 85e9,
                "number_of_analysts": 30,
                "estimated_eps_low": 1.6,
                "estimated_eps_high": 2.0,
            },
            {
                "estimated_eps_avg": 2.00,
                "estimated_revenue_avg": 90e9,
                "number_of_analysts": 30,
                "estimated_eps_low": 1.8,
                "estimated_eps_high": 2.2,
            },
        ]
        signals = EstimatesFetcher.compute_estimates_signals(estimates)
        assert signals["eps_revision_pct"] < 0
        assert signals["revision_breadth"] == -1
