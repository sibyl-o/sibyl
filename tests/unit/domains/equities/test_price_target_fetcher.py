"""Tests for PriceTargetFetcher (FMP Stable API)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.equities.data.price_target_fetcher import PriceTargetFetcher


@pytest.fixture
def fetcher() -> PriceTargetFetcher:
    return PriceTargetFetcher(api_key="test-fmp-key")


# ------------------------------------------------------------------ #
#  Initialization                                                     #
# ------------------------------------------------------------------ #


class TestInit:
    def test_explicit_api_key(self) -> None:
        f = PriceTargetFetcher(api_key="my-key")
        assert f._api_key == "my-key"

    @patch.dict("os.environ", {"FMP_API_KEY": "env-fmp-key"})
    def test_env_api_key(self) -> None:
        f = PriceTargetFetcher()
        assert f._api_key == "env-fmp-key"

    @patch.dict("os.environ", {}, clear=True)
    def test_no_api_key_raises(self) -> None:
        f = PriceTargetFetcher(api_key="")
        with pytest.raises(ValueError, match="FMP_API_KEY"):
            f._require_key()


# ------------------------------------------------------------------ #
#  fetch_price_target_summary                                         #
# ------------------------------------------------------------------ #


class TestFetchPriceTargetSummary:
    @pytest.mark.asyncio
    async def test_successful_list_response(self, fetcher: PriceTargetFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = [
            {
                "lastMonthAvgPriceTarget": 195.0,
                "lastQuarterAvgPriceTarget": 200.0,
                "lastYearAvgPriceTarget": 190.0,
                "lastQuarterCount": 15,
                "lastYearCount": 40,
                "lastYearHighEstimate": 250.0,
                "lastYearLowEstimate": 150.0,
            },
        ]
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_price_target_summary("AAPL")
        assert result["lastQuarterAvgPriceTarget"] == 200.0
        assert result["lastQuarterCount"] == 15
        assert result["lastYearHighEstimate"] == 250.0

    @pytest.mark.asyncio
    async def test_successful_dict_response(self, fetcher: PriceTargetFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "lastQuarterAvgPriceTarget": 200.0,
            "lastQuarterCount": 10,
        }
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_price_target_summary("AAPL")
        assert result["lastQuarterAvgPriceTarget"] == 200.0

    @pytest.mark.asyncio
    async def test_empty_list_response(self, fetcher: PriceTargetFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = []
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_price_target_summary("NONEXISTENT")
        assert result == {}

    @pytest.mark.asyncio
    async def test_api_error_returns_empty(self, fetcher: PriceTargetFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("refused"),
        )
        result = await fetcher.fetch_price_target_summary("AAPL")
        assert result == {}

    @pytest.mark.asyncio
    async def test_timeout_returns_empty(self, fetcher: PriceTargetFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timeout"),
        )
        result = await fetcher.fetch_price_target_summary("AAPL")
        assert result == {}

    @pytest.mark.asyncio
    async def test_ticker_uppercased(self, fetcher: PriceTargetFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = [{"lastQuarterCount": 5}]
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        await fetcher.fetch_price_target_summary("aapl")
        call_params = fetcher._client.get.call_args[1].get("params", {})
        assert call_params.get("symbol") == "AAPL"


# ------------------------------------------------------------------ #
#  Close                                                              #
# ------------------------------------------------------------------ #


class TestClose:
    @pytest.mark.asyncio
    async def test_close(self, fetcher: PriceTargetFetcher) -> None:
        fetcher._client = AsyncMock()
        fetcher._client.aclose = AsyncMock()
        await fetcher.close()
        fetcher._client.aclose.assert_awaited_once()
