"""Tests for EquityPriceFetcher (Alpaca IEX + Polygon, all API calls mocked)."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.equities.data.price_fetcher import EquityPriceFetcher


@pytest.fixture
def fetcher() -> EquityPriceFetcher:
    return EquityPriceFetcher(
        api_key="test-alpaca-key",
        api_secret="test-alpaca-secret",
        polygon_api_key="test-polygon-key",
    )


# ------------------------------------------------------------------ #
#  Initialization                                                     #
# ------------------------------------------------------------------ #


class TestInit:
    def test_explicit_alpaca_keys(self) -> None:
        f = EquityPriceFetcher(api_key="ak", api_secret="as")
        assert f._alpaca_key == "ak"
        assert f._alpaca_secret == "as"

    @patch.dict("os.environ", {"ALPACA_API_KEY": "env-ak", "ALPACA_API_SECRET": "env-as"})
    def test_env_alpaca_keys(self) -> None:
        f = EquityPriceFetcher()
        assert f._alpaca_key == "env-ak"
        assert f._alpaca_secret == "env-as"

    @patch.dict("os.environ", {}, clear=True)
    def test_no_alpaca_keys(self) -> None:
        f = EquityPriceFetcher(api_key="", api_secret="")
        with pytest.raises(ValueError, match="ALPACA_API_KEY"):
            f._require_alpaca()

    @patch.dict("os.environ", {"POLYGON_API_KEY": "env-pk"})
    def test_env_polygon_key(self) -> None:
        f = EquityPriceFetcher()
        assert f._polygon_key == "env-pk"

    @patch.dict("os.environ", {}, clear=True)
    def test_no_polygon_key(self) -> None:
        f = EquityPriceFetcher(polygon_api_key="")
        with pytest.raises(ValueError, match="POLYGON_API_KEY"):
            f._require_polygon()


# ------------------------------------------------------------------ #
#  fetch_daily (Alpaca IEX)                                           #
# ------------------------------------------------------------------ #


class TestFetchDaily:
    @pytest.mark.asyncio
    async def test_successful_fetch(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "bars": [
                {
                    "t": "2024-01-01T05:00:00Z",
                    "o": 150.0,
                    "h": 155.0,
                    "l": 148.0,
                    "c": 153.0,
                    "v": 1000000,
                    "vw": 152.0,
                },
                {
                    "t": "2024-01-02T05:00:00Z",
                    "o": 153.0,
                    "h": 157.0,
                    "l": 151.0,
                    "c": 155.0,
                    "v": 1200000,
                    "vw": 154.0,
                },
            ],
            "next_page_token": None,
        }
        fetcher._alpaca_client.get = AsyncMock(return_value=mock_response)

        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert len(df) == 2
        assert "close" in df.columns
        assert "volume" in df.columns
        assert df["close"].iloc[0] == 153.0

    @pytest.mark.asyncio
    async def test_empty_response(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"bars": [], "next_page_token": None}
        fetcher._alpaca_client.get = AsyncMock(return_value=mock_response)

        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert df.empty

    @pytest.mark.asyncio
    async def test_no_bars_key(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"next_page_token": None}
        fetcher._alpaca_client.get = AsyncMock(return_value=mock_response)

        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert df.empty

    @pytest.mark.asyncio
    async def test_api_error(self, fetcher: EquityPriceFetcher) -> None:
        import httpx

        fetcher._alpaca_client.get = AsyncMock(
            side_effect=httpx.ConnectError("Connection refused"),
        )
        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert df.empty

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 429, 503])
    async def test_raise_on_error_reraises_an_http_status(
        self, fetcher: EquityPriceFetcher, status: int
    ) -> None:
        """A bulk pull must tell 'failed' from 'no bars'; the default return cannot."""
        import httpx

        req = httpx.Request("GET", "https://alpaca.invalid/v2/stocks/AAPL/bars")
        resp = httpx.Response(status, request=req)
        fetcher._alpaca_client.get = AsyncMock(return_value=resp)

        with pytest.raises(httpx.HTTPStatusError) as info:
            await fetcher.fetch_daily(
                "AAPL", date(2024, 1, 1), date(2024, 1, 2), raise_on_error=True
            )
        assert info.value.response.status_code == status
        # The default is unchanged: every existing caller still gets the empty frame.
        assert (await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))).empty

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exc_type", ["ConnectError", "ReadTimeout"])
    async def test_raise_on_error_reraises_a_transport_failure(
        self, fetcher: EquityPriceFetcher, exc_type: str
    ) -> None:
        import httpx

        fetcher._alpaca_client.get = AsyncMock(side_effect=getattr(httpx, exc_type)("down"))
        with pytest.raises(getattr(httpx, exc_type)):
            await fetcher.fetch_daily(
                "AAPL", date(2024, 1, 1), date(2024, 1, 2), raise_on_error=True
            )
        assert (await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))).empty

    @pytest.mark.asyncio
    async def test_ticker_uppercased(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"bars": [], "next_page_token": None}
        fetcher._alpaca_client.get = AsyncMock(return_value=mock_response)

        await fetcher.fetch_daily("aapl", date(2024, 1, 1), date(2024, 1, 2))
        call_args = fetcher._alpaca_client.get.call_args
        assert "AAPL" in call_args[0][0]

    @pytest.mark.asyncio
    async def test_pagination(self, fetcher: EquityPriceFetcher) -> None:
        """Verify pagination when next_page_token is returned."""
        page1 = MagicMock()
        page1.raise_for_status = MagicMock()
        page1.json.return_value = {
            "bars": [
                {
                    "t": "2024-01-01T05:00:00Z",
                    "o": 150.0,
                    "h": 155.0,
                    "l": 148.0,
                    "c": 153.0,
                    "v": 1000000,
                    "vw": 152.0,
                },
            ],
            "next_page_token": "token123",
        }
        page2 = MagicMock()
        page2.raise_for_status = MagicMock()
        page2.json.return_value = {
            "bars": [
                {
                    "t": "2024-01-02T05:00:00Z",
                    "o": 153.0,
                    "h": 157.0,
                    "l": 151.0,
                    "c": 155.0,
                    "v": 1200000,
                    "vw": 154.0,
                },
            ],
            "next_page_token": None,
        }
        fetcher._alpaca_client.get = AsyncMock(side_effect=[page1, page2])

        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert len(df) == 2
        assert fetcher._alpaca_client.get.call_count == 2

    @pytest.mark.asyncio
    async def test_consolidated_feed_param(self, fetcher: EquityPriceFetcher) -> None:
        """Verify the CONSOLIDATED tape is requested, not a single exchange.

        Was ``test_iex_feed_param`` until 2026-08-01: it pinned ``feed == "iex"``,
        i.e. it locked in the defect (IEX-only volume, 3-8% of true). Full
        rationale + the mixed-basis hazard: ``test_price_fetcher_feed.py``.
        """
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"bars": [], "next_page_token": None}
        fetcher._alpaca_client.get = AsyncMock(return_value=mock_response)

        await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        call_kwargs = fetcher._alpaca_client.get.call_args
        params = call_kwargs.kwargs.get("params") or call_kwargs[1].get("params", {})
        assert params.get("feed") == "sip"
        assert params.get("adjustment") == "all"

    @pytest.mark.asyncio
    async def test_vwap_defaults_zero(self, fetcher: EquityPriceFetcher) -> None:
        """Missing vw field should default to 0.0."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "bars": [
                {
                    "t": "2024-01-01T05:00:00Z",
                    "o": 150.0,
                    "h": 155.0,
                    "l": 148.0,
                    "c": 153.0,
                    "v": 1000000,
                },
            ],
            "next_page_token": None,
        }
        fetcher._alpaca_client.get = AsyncMock(return_value=mock_response)

        df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 1, 2))
        assert df["vwap"].iloc[0] == 0.0


# ------------------------------------------------------------------ #
#  fetch_splits (Polygon)                                             #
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
        fetcher._polygon_client.get = AsyncMock(return_value=mock_response)

        splits = await fetcher.fetch_splits("AAPL")
        assert len(splits) == 1
        assert splits[0]["split_to"] == 4

    @pytest.mark.asyncio
    async def test_empty_splits(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"results": []}
        fetcher._polygon_client.get = AsyncMock(return_value=mock_response)

        splits = await fetcher.fetch_splits("AAPL")
        assert splits == []

    @pytest.mark.asyncio
    async def test_api_error_returns_empty(self, fetcher: EquityPriceFetcher) -> None:
        import httpx

        fetcher._polygon_client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timeout"),
        )
        splits = await fetcher.fetch_splits("AAPL")
        assert splits == []


# ------------------------------------------------------------------ #
#  fetch_dividends (Polygon)                                          #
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
        fetcher._polygon_client.get = AsyncMock(return_value=mock_response)

        dividends = await fetcher.fetch_dividends("AAPL")
        assert len(dividends) == 1
        assert dividends[0]["cash_amount"] == 0.24
        assert dividends[0]["frequency"] == 4

    @pytest.mark.asyncio
    async def test_empty_dividends(self, fetcher: EquityPriceFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"results": []}
        fetcher._polygon_client.get = AsyncMock(return_value=mock_response)

        dividends = await fetcher.fetch_dividends("AAPL")
        assert dividends == []

    @pytest.mark.asyncio
    async def test_api_error_returns_empty(self, fetcher: EquityPriceFetcher) -> None:
        import httpx

        fetcher._polygon_client.get = AsyncMock(
            side_effect=httpx.ConnectError("refused"),
        )
        dividends = await fetcher.fetch_dividends("AAPL")
        assert dividends == []
