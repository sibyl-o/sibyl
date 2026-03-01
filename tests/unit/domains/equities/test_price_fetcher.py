"""Tests for EquityPriceFetcher (all API calls mocked)."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from sibyl.domains.equities.data.price_fetcher import EquityPriceFetcher


@pytest.fixture
def fetcher() -> EquityPriceFetcher:
    return EquityPriceFetcher(api_key="test-key-123")


# ------------------------------------------------------------------ #
#  Initialization                                                     #
# ------------------------------------------------------------------ #


class TestInit:
    def test_explicit_api_key(self) -> None:
        f = EquityPriceFetcher(api_key="my-key")
        assert f._api_key == "my-key"

    @patch.dict("os.environ", {"POLYGON_API_KEY": "env-key"})
    def test_env_api_key(self) -> None:
        f = EquityPriceFetcher()
        assert f._api_key == "env-key"

    @patch.dict("os.environ", {}, clear=True)
    def test_no_api_key(self) -> None:
        f = EquityPriceFetcher(api_key="")
        with pytest.raises(ValueError, match="POLYGON_API_KEY"):
            f._require_key()


# ------------------------------------------------------------------ #
#  fetch_daily                                                        #
# ------------------------------------------------------------------ #


class TestFetchDaily:
    @pytest.mark.asyncio
    async def test_successful_fetch(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "results": [
                {"t": 1704067200000, "o": 150.0, "h": 155.0, "l": 148.0,
                 "c": 153.0, "v": 1000000, "vw": 152.0},
                {"t": 1704153600000, "o": 153.0, "h": 157.0, "l": 151.0,
                 "c": 155.0, "v": 1200000, "vw": 154.0},
            ]
        }
        fetcher._client.get = AsyncMock(return_value=mock_response)

        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert len(df) == 2
        assert "close" in df.columns
        assert "volume" in df.columns
        assert df["close"].iloc[0] == 153.0

    @pytest.mark.asyncio
    async def test_empty_response(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"results": []}
        fetcher._client.get = AsyncMock(return_value=mock_response)

        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert df.empty

    @pytest.mark.asyncio
    async def test_no_results_key(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {}
        fetcher._client.get = AsyncMock(return_value=mock_response)

        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert df.empty

    @pytest.mark.asyncio
    async def test_api_error(self, fetcher: EquityPriceFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("Connection refused"),
        )
        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert df.empty

    @pytest.mark.asyncio
    async def test_ticker_uppercased(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"results": []}
        fetcher._client.get = AsyncMock(return_value=mock_response)

        await fetcher.fetch_daily("aapl", date(2024, 1, 1), date(2024, 1, 2))
        call_args = fetcher._client.get.call_args
        assert "AAPL" in call_args[0][0]


# ------------------------------------------------------------------ #
#  fetch_splits                                                       #
# ------------------------------------------------------------------ #


class TestFetchSplits:
    @pytest.mark.asyncio
    async def test_successful_splits(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "results": [
                {"execution_date": "2020-08-31", "split_from": 1, "split_to": 4},
            ]
        }
        fetcher._client.get = AsyncMock(return_value=mock_response)

        splits = await fetcher.fetch_splits("AAPL")
        assert len(splits) == 1
        assert splits[0]["split_to"] == 4

    @pytest.mark.asyncio
    async def test_empty_splits(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"results": []}
        fetcher._client.get = AsyncMock(return_value=mock_response)

        splits = await fetcher.fetch_splits("AAPL")
        assert splits == []

    @pytest.mark.asyncio
    async def test_api_error_returns_empty(self, fetcher: EquityPriceFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timeout"),
        )
        splits = await fetcher.fetch_splits("AAPL")
        assert splits == []


# ------------------------------------------------------------------ #
#  fetch_dividends                                                    #
# ------------------------------------------------------------------ #


class TestFetchDividends:
    @pytest.mark.asyncio
    async def test_successful_dividends(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "results": [
                {
                    "ex_dividend_date": "2024-02-09",
                    "cash_amount": 0.24,
                    "declaration_date": "2024-02-01",
                    "pay_date": "2024-02-15",
                    "frequency": 4,
                },
            ]
        }
        fetcher._client.get = AsyncMock(return_value=mock_response)

        dividends = await fetcher.fetch_dividends("AAPL")
        assert len(dividends) == 1
        assert dividends[0]["cash_amount"] == 0.24
        assert dividends[0]["frequency"] == 4

    @pytest.mark.asyncio
    async def test_empty_dividends(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"results": []}
        fetcher._client.get = AsyncMock(return_value=mock_response)

        dividends = await fetcher.fetch_dividends("AAPL")
        assert dividends == []

    @pytest.mark.asyncio
    async def test_api_error_returns_empty(self, fetcher: EquityPriceFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("refused"),
        )
        dividends = await fetcher.fetch_dividends("AAPL")
        assert dividends == []
