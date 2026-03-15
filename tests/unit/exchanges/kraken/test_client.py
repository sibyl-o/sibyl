"""Tests for Kraken REST client — mock HTTP, error handling, ABC methods."""

from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from sibyl.exchanges.kraken.auth import KrakenAuth
from sibyl.exchanges.kraken.client import KrakenClient, KrakenClientConfig
from sibyl.markets.base import (
    ConnectionError as MarketConnectionError,
)
from sibyl.markets.base import (
    ContractNotFoundError,
    InsufficientBalanceError,
    MarketError,
    Order,
    OrderRejectedError,
    OrderStatus,
    RateLimitError,
    Side,
)


@pytest.fixture()
def auth() -> KrakenAuth:
    secret = base64.b64encode(b"test-secret-key-32bytes!12345678").decode()
    return KrakenAuth(api_key="test-key", api_secret=secret)


@pytest.fixture()
def client(auth: KrakenAuth) -> KrakenClient:
    return KrakenClient(
        auth=auth,
        config=KrakenClientConfig(max_retries=0, timeout_seconds=5.0),
    )


# ---------------------------------------------------------------------------
# Public endpoint tests
# ---------------------------------------------------------------------------


class TestPublicRequests:
    """Test unauthenticated public API requests."""

    @pytest.mark.asyncio()
    async def test_get_orderbook(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "XXBTZUSD": {
                        "bids": [["50000.00", "1.0", 1709000000]],
                        "asks": [["50001.00", "0.5", 1709000000]],
                    }
                },
            },
        )
        client._http = AsyncMock()
        client._http.get = AsyncMock(return_value=mock_response)

        book = await client.get_orderbook("XXBTZUSD")
        assert book.contract_id == "XXBTZUSD"
        assert book.best_bid_cents == 5000000
        assert book.best_ask_cents == 5000100

    @pytest.mark.asyncio()
    async def test_get_market_data(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "XXBTZUSD": {
                        "a": ["50001.00", "1", "1"],
                        "b": ["50000.00", "1", "1"],
                        "c": ["50000.50", "0.1"],
                        "v": ["100", "500"],
                    }
                },
            },
        )
        client._http = AsyncMock()
        client._http.get = AsyncMock(return_value=mock_response)

        md = await client.get_market_data("XXBTZUSD")
        assert md.last_price_cents == 5000050
        assert md.volume_24h == 500

    @pytest.mark.asyncio()
    async def test_get_contract(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={
                "error": [],
                "result": {"XXBTZUSD": {"base": "XXBT", "quote": "ZUSD"}},
            },
        )
        client._http = AsyncMock()
        client._http.get = AsyncMock(return_value=mock_response)

        contract = await client.get_contract("XXBTZUSD")
        assert contract.contract_id == "XXBTZUSD"
        assert contract.domain == "crypto"

    @pytest.mark.asyncio()
    async def test_unknown_pair_raises(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": ["EQuery:Unknown asset pair"], "result": {}},
        )
        client._http = AsyncMock()
        client._http.get = AsyncMock(return_value=mock_response)

        with pytest.raises(ContractNotFoundError):
            await client.get_orderbook("INVALID")


# ---------------------------------------------------------------------------
# Private endpoint tests
# ---------------------------------------------------------------------------


class TestPrivateRequests:
    """Test authenticated private API requests."""

    @pytest.mark.asyncio()
    async def test_get_balance(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": [], "result": {"ZUSD": "10000.50"}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        balance = await client.get_balance_cents()
        assert balance == 1000050  # $10,000.50 in cents

    @pytest.mark.asyncio()
    async def test_get_balance_usd_fallback(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": [], "result": {"USD": "500.00"}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        balance = await client.get_balance_cents()
        assert balance == 50000

    @pytest.mark.asyncio()
    async def test_place_order(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "descr": {"order": "buy 1.0 XXBTZUSD @ limit 50000.0"},
                    "txid": ["OXXXXX-XXXXX-XXXXXX"],
                },
            },
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        order = Order(
            order_id="local-1",
            contract_id="XXBTZUSD",
            side=Side.BUY,
            price_cents=5000000,
            quantity=1,
            strategy="directional",
        )
        result = await client.place_order(order)
        assert result.exchange_order_id == "OXXXXX-XXXXX-XXXXXX"
        assert result.status == OrderStatus.OPEN
        assert result.strategy == "directional"

    @pytest.mark.asyncio()
    async def test_cancel_order(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": [], "result": {"count": 1}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        result = await client.cancel_order("OXXXXX-XXXXX-XXXXXX")
        assert result.status == OrderStatus.CANCELLED

    @pytest.mark.asyncio()
    async def test_get_order(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "OXXXXX": {
                        "descr": {"pair": "XXBTZUSD", "type": "buy", "price": "50000.00"},
                        "status": "open",
                        "vol": "2",
                        "vol_exec": "0",
                        "price": "0",
                    }
                },
            },
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        order = await client.get_order("OXXXXX")
        assert order.side == Side.BUY
        assert order.quantity == 2

    @pytest.mark.asyncio()
    async def test_get_positions(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "POS-001": {
                        "pair": "XXBTZUSD",
                        "type": "buy",
                        "vol": "1",
                        "cost": "50000.00",
                    }
                },
            },
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        positions = await client.get_positions()
        assert len(positions) == 1
        assert positions[0].contract_id == "XXBTZUSD"

    @pytest.mark.asyncio()
    async def test_get_fills(self, client: KrakenClient):
        # First page returns trades, second page returns empty (pagination end)
        page1 = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "trades": {
                        "TRADE-1": {
                            "ordertxid": "ORDER-1",
                            "pair": "XXBTZUSD",
                            "type": "buy",
                            "price": "50000.00",
                            "vol": "1",
                            "fee": "130.00",
                            "time": 1709000000.0,
                        }
                    }
                },
            },
        )
        page2 = httpx.Response(
            200,
            json={"error": [], "result": {"trades": {}}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(side_effect=[page1, page2])

        fills = await client.get_fills()
        assert len(fills) == 1
        assert fills[0].fill_id == "TRADE-1"

    @pytest.mark.asyncio()
    async def test_get_fills_filtered_by_order(self, client: KrakenClient):
        page1 = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "trades": {
                        "T1": {
                            "ordertxid": "O1",
                            "pair": "XXBTZUSD",
                            "type": "buy",
                            "price": "50000",
                            "vol": "1",
                            "fee": "0",
                            "time": 0,
                        },
                        "T2": {
                            "ordertxid": "O2",
                            "pair": "XETHZUSD",
                            "type": "sell",
                            "price": "3000",
                            "vol": "2",
                            "fee": "0",
                            "time": 0,
                        },
                    }
                },
            },
        )
        page2 = httpx.Response(
            200,
            json={"error": [], "result": {"trades": {}}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(side_effect=[page1, page2])

        fills = await client.get_fills(order_id="O1")
        assert len(fills) == 1
        assert fills[0].order_id == "O1"

    @pytest.mark.asyncio()
    async def test_get_fills_paginates(self, client: KrakenClient):
        """get_fills fetches multiple pages via ofs parameter."""
        page1 = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "trades": {
                        "T1": {
                            "ordertxid": "O1",
                            "pair": "XXBTZUSD",
                            "type": "buy",
                            "price": "50000",
                            "vol": "1",
                            "fee": "0",
                            "time": 0,
                        },
                    }
                },
            },
        )
        page2 = httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "trades": {
                        "T2": {
                            "ordertxid": "O2",
                            "pair": "XETHZUSD",
                            "type": "sell",
                            "price": "3000",
                            "vol": "2",
                            "fee": "0",
                            "time": 0,
                        },
                    }
                },
            },
        )
        page3 = httpx.Response(
            200,
            json={"error": [], "result": {"trades": {}}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(side_effect=[page1, page2, page3])

        fills = await client.get_fills()
        assert len(fills) == 2

    @pytest.mark.asyncio()
    async def test_cancel_all(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": [], "result": {"count": 3}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        count = await client.cancel_all_orders()
        assert count == 3


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    """Test error classification from Kraken responses."""

    @pytest.mark.asyncio()
    async def test_rate_limit_error(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": ["EAPI:Rate limit exceeded"], "result": {}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        with pytest.raises(RateLimitError):
            await client.get_balance_cents()

    @pytest.mark.asyncio()
    async def test_insufficient_balance(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": ["EOrder:Insufficient funds"], "result": {}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        order = Order(
            order_id="test",
            contract_id="XXBTZUSD",
            side=Side.BUY,
            price_cents=5000000,
            quantity=1,
        )
        with pytest.raises(InsufficientBalanceError):
            await client.place_order(order)

    @pytest.mark.asyncio()
    async def test_invalid_order_rejected(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": ["EOrder:Invalid order"], "result": {}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        order = Order(
            order_id="test",
            contract_id="XXBTZUSD",
            side=Side.BUY,
            price_cents=5000000,
            quantity=1,
        )
        with pytest.raises(OrderRejectedError):
            await client.place_order(order)

    @pytest.mark.asyncio()
    async def test_connection_error(self, client: KrakenClient):
        client._http = AsyncMock()
        client._http.get = AsyncMock(side_effect=httpx.ConnectError("refused"))

        with pytest.raises(MarketConnectionError):
            await client.get_orderbook("XXBTZUSD")

    @pytest.mark.asyncio()
    async def test_timeout_error(self, client: KrakenClient):
        client._http = AsyncMock()
        client._http.get = AsyncMock(side_effect=httpx.TimeoutException("timed out"))

        with pytest.raises(MarketConnectionError):
            await client.get_market_data("XXBTZUSD")

    @pytest.mark.asyncio()
    async def test_generic_error(self, client: KrakenClient):
        mock_response = httpx.Response(
            200,
            json={"error": ["EGeneral:Something went wrong"], "result": {}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        with pytest.raises(MarketError, match="Something went wrong"):
            await client.get_balance_cents()


# ---------------------------------------------------------------------------
# Client lifecycle
# ---------------------------------------------------------------------------


class TestClientLifecycle:
    """Test client creation and teardown."""

    def test_default_config(self, auth: KrakenAuth):
        client = KrakenClient(auth=auth)
        assert client._config.max_retries == 3
        assert client._config.timeout_seconds == 30.0

    def test_custom_config(self, auth: KrakenAuth):
        cfg = KrakenClientConfig(max_retries=5, timeout_seconds=10.0)
        client = KrakenClient(auth=auth, config=cfg)
        assert client._config.max_retries == 5

    @pytest.mark.asyncio()
    async def test_close(self, client: KrakenClient):
        client._http = AsyncMock()
        await client.close()
        client._http.aclose.assert_called_once()

    def test_order_not_found_raises(self, client: KrakenClient):
        """Querying nonexistent order raises ContractNotFoundError."""
        import asyncio

        mock_response = httpx.Response(
            200,
            json={"error": [], "result": {}},
        )
        client._http = AsyncMock()
        client._http.post = AsyncMock(return_value=mock_response)

        with pytest.raises(ContractNotFoundError):
            asyncio.run(client.get_order("NONEXISTENT"))
