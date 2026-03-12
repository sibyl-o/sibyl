"""Tests for Polymarket REST client."""

from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from sibyl.exchanges.polymarket.auth import PolymarketAuth
from sibyl.exchanges.polymarket.client import (
    MAX_BATCH_SIZE,
    PolymarketClient,
    PolymarketClientConfig,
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

TEST_SECRET = base64.urlsafe_b64encode(b"test-secret").decode()


@pytest.fixture
def auth() -> PolymarketAuth:
    return PolymarketAuth(
        api_key="test-key",
        api_secret=TEST_SECRET,
        passphrase="test-pass",
        address="0xTestAddr",
    )


@pytest.fixture
def client(auth: PolymarketAuth) -> PolymarketClient:
    return PolymarketClient(auth=auth, config=PolymarketClientConfig(max_retries=0))


def _mock_response(
    status_code: int = 200,
    json_data: dict | list | None = None,
    text: str = "",
) -> httpx.Response:
    """Create a mock httpx Response."""
    resp = httpx.Response(
        status_code=status_code,
        content=json.dumps(json_data).encode() if json_data is not None else text.encode(),
        headers={"content-type": "application/json"} if json_data is not None else {},
        request=httpx.Request("GET", "https://test.com"),
    )
    return resp


class TestClientInit:
    """Test PolymarketClient initialization."""

    def test_creates_three_http_clients(self, client: PolymarketClient) -> None:
        assert client._clob_http is not None
        assert client._gamma_http is not None
        assert client._data_http is not None

    def test_base_url(self, client: PolymarketClient) -> None:
        assert client.base_url == "https://clob.polymarket.com"

    def test_batch_size_is_15(self) -> None:
        assert MAX_BATCH_SIZE == 15


class TestPlaceOrder:
    """Test order placement."""

    @pytest.mark.asyncio
    async def test_place_order_success(self, client: PolymarketClient) -> None:
        order = Order(
            order_id="test-1",
            contract_id="token-abc",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            strategy="directional",
        )
        response_data = {
            "id": "exchange-order-1",
            "asset_id": "token-abc",
            "side": "BUY",
            "price": "0.55",
            "original_size": "10",
            "size_matched": "0",
            "status": "live",
        }

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        result = await client.place_order(order)
        assert result.side == Side.YES
        assert result.price_cents == 55
        assert result.strategy == "directional"

    @pytest.mark.asyncio
    async def test_place_order_rejected(self, client: PolymarketClient) -> None:
        order = Order(
            order_id="test-2",
            contract_id="token-abc",
            side=Side.YES,
            price_cents=55,
            quantity=10,
        )
        response_data = {"success": False, "errorMsg": "Price out of range"}

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        with pytest.raises(OrderRejectedError, match="Price out of range"):
            await client.place_order(order)


class TestCancelOrder:
    """Test order cancellation."""

    @pytest.mark.asyncio
    async def test_cancel_order(self, client: PolymarketClient) -> None:
        response_data = {
            "id": "order-to-cancel",
            "asset_id": "token-abc",
            "side": "BUY",
            "price": "0.55",
            "original_size": "10",
            "size_matched": "0",
            "status": "canceled",
        }

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        result = await client.cancel_order("order-to-cancel")
        assert result.status == OrderStatus.CANCELLED


class TestGetOrder:
    """Test order retrieval."""

    @pytest.mark.asyncio
    async def test_get_order(self, client: PolymarketClient) -> None:
        response_data = {
            "id": "order-123",
            "asset_id": "token-abc",
            "side": "BUY",
            "price": "0.60",
            "original_size": "20",
            "size_matched": "5",
            "status": "live",
        }

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        result = await client.get_order("order-123")
        assert result.order_id == "order-123"
        assert result.filled_quantity == 5
        assert result.status == OrderStatus.PARTIAL


class TestGetPositions:
    """Test position retrieval."""

    @pytest.mark.asyncio
    async def test_get_positions(self, client: PolymarketClient) -> None:
        response_data = [
            {"asset_id": "token-1", "side": "BUY", "size": "10", "avg_price": "0.55"},
            {"asset_id": "token-2", "side": "SELL", "size": "5", "avg_price": "0.40"},
        ]

        client._data_http = AsyncMock()
        client._data_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        positions = await client.get_positions()
        assert len(positions) == 2
        assert positions[0].contract_id == "token-1"
        assert positions[0].quantity == 10

    @pytest.mark.asyncio
    async def test_get_positions_filters_zero(self, client: PolymarketClient) -> None:
        response_data = [
            {"asset_id": "token-1", "side": "BUY", "size": "0", "avg_price": "0.55"},
        ]

        client._data_http = AsyncMock()
        client._data_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        positions = await client.get_positions()
        assert len(positions) == 0


class TestGetBalance:
    """Test balance retrieval."""

    @pytest.mark.asyncio
    async def test_get_balance_dollars(self, client: PolymarketClient) -> None:
        # USDC has 6 decimals: 150_000_000 raw = $150.00 = 15000 cents
        response_data = {"balance": "150000000"}

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        balance = await client.get_balance_cents()
        assert balance == 15000  # $150.00 = 15000 cents

    @pytest.mark.asyncio
    async def test_get_balance_invalid_format(self, client: PolymarketClient) -> None:
        """Non-numeric balance returns 0 and logs warning."""
        response_data = {"balance": "not-a-number"}

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        balance = await client.get_balance_cents()
        assert balance == 0

    @pytest.mark.asyncio
    async def test_get_balance_none(self, client: PolymarketClient) -> None:
        """None balance returns 0."""
        response_data = {"balance": None}

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        balance = await client.get_balance_cents()
        assert balance == 0


class TestCancelAllOrders:
    """Test cancel-all order flow."""

    @pytest.mark.asyncio
    async def test_cancel_all_returns_count(self, client: PolymarketClient) -> None:
        """cancel_all_orders returns count of orders that were open."""
        open_orders = [
            {"id": "o1", "status": "live"},
            {"id": "o2", "status": "live"},
        ]

        # First call: GET open orders, Second call: DELETE cancel-all
        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(
            side_effect=[
                _mock_response(200, open_orders),  # GET /data/orders
                _mock_response(200, {}),  # DELETE /cancel-all
            ]
        )

        count = await client.cancel_all_orders()
        assert count == 2

    @pytest.mark.asyncio
    async def test_cancel_all_pre_count_fails(self, client: PolymarketClient) -> None:
        """If pre-cancel query fails, still cancels and returns 0."""

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(
            side_effect=[
                _mock_response(500, text="error"),  # GET /data/orders fails
                _mock_response(200, {}),  # DELETE /cancel-all
            ]
        )

        # max_retries=0 means the 500 raises immediately, but cancel_all catches it
        count = await client.cancel_all_orders()
        assert count == 0


class TestBatchPlaceOrdersHardened:
    """Test batch order hardening — partial results."""

    @pytest.mark.asyncio
    async def test_batch_partial_response(self, client: PolymarketClient) -> None:
        """If API returns fewer items than submitted, remainder marked REJECTED."""
        orders = [
            Order(
                order_id=f"o{i}",
                contract_id="token-abc",
                side=Side.YES,
                price_cents=55,
                quantity=10,
            )
            for i in range(5)
        ]
        # API only returns 3 results
        response_data = [
            {
                "id": f"eo{i}",
                "asset_id": "token-abc",
                "side": "BUY",
                "price": "0.55",
                "original_size": "10",
                "size_matched": "0",
                "status": "live",
            }
            for i in range(3)
        ]

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        results = await client.batch_place_orders(orders)
        assert len(results) == 5
        # First 3 succeed, last 2 rejected
        assert results[3].status == OrderStatus.REJECTED
        assert results[4].status == OrderStatus.REJECTED


class TestGetOrderbook:
    """Test orderbook retrieval."""

    @pytest.mark.asyncio
    async def test_get_orderbook(self, client: PolymarketClient) -> None:
        response_data = {
            "bids": [{"price": "0.55", "size": "100"}, {"price": "0.53", "size": "200"}],
            "asks": [{"price": "0.58", "size": "50"}],
        }

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        ob = await client.get_orderbook("token-abc")
        assert ob.contract_id == "token-abc"
        assert len(ob.yes_bids) == 2
        assert len(ob.yes_asks) == 1
        assert ob.best_bid_cents == 55
        assert ob.best_ask_cents == 58


class TestGetMarketData:
    """Test market data retrieval."""

    @pytest.mark.asyncio
    async def test_get_market_data(self, client: PolymarketClient) -> None:
        response_data = {
            "last_trade_price": "0.55",
            "best_bid": "0.53",
            "best_ask": "0.57",
            "volume": "10000",
        }

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        md = await client.get_market_data("token-abc")
        assert md.contract_id == "token-abc"
        assert md.last_price_cents == 55


class TestGetContract:
    """Test contract metadata retrieval."""

    @pytest.mark.asyncio
    async def test_get_contract(self, client: PolymarketClient) -> None:
        response_data = {
            "condition_id": "cond-123",
            "question": "Will X happen?",
            "active": True,
            "volume": "50000",
        }

        client._gamma_http = AsyncMock()
        client._gamma_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        contract = await client.get_contract("cond-123")
        assert contract.title == "Will X happen?"
        assert contract.is_active


class TestBatchPlaceOrders:
    """Test batch order placement."""

    @pytest.mark.asyncio
    async def test_batch_within_limit(self, client: PolymarketClient) -> None:
        orders = [
            Order(
                order_id=f"o{i}",
                contract_id="token-abc",
                side=Side.YES,
                price_cents=55,
                quantity=10,
            )
            for i in range(5)
        ]
        response_data = [
            {
                "id": f"eo{i}",
                "asset_id": "token-abc",
                "side": "BUY",
                "price": "0.55",
                "original_size": "10",
                "size_matched": "0",
                "status": "live",
            }
            for i in range(5)
        ]

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(200, response_data))

        results = await client.batch_place_orders(orders)
        assert len(results) == 5

    @pytest.mark.asyncio
    async def test_batch_exceeds_limit_splits(self, client: PolymarketClient) -> None:
        """Orders exceeding MAX_BATCH_SIZE are split into chunks."""
        orders = [
            Order(
                order_id=f"o{i}",
                contract_id="token-abc",
                side=Side.YES,
                price_cents=55,
                quantity=10,
            )
            for i in range(20)  # Exceeds 15
        ]

        # Create response for each chunk call
        def make_response(*args, **kwargs):
            body = kwargs.get("json", args[2] if len(args) > 2 else [])
            batch_size = len(body) if isinstance(body, list) else 15
            resp_data = [
                {
                    "id": f"eo{i}",
                    "asset_id": "token-abc",
                    "side": "BUY",
                    "price": "0.55",
                    "original_size": "10",
                    "size_matched": "0",
                    "status": "live",
                }
                for i in range(batch_size)
            ]
            return _mock_response(200, resp_data)

        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(side_effect=make_response)

        await client.batch_place_orders(orders)
        # Should have called request twice: 15 + 5
        assert client._clob_http.request.call_count == 2


class TestErrorHandling:
    """Test HTTP error responses."""

    @pytest.mark.asyncio
    async def test_404_raises_not_found(self, client: PolymarketClient) -> None:
        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(return_value=_mock_response(404, text="Not Found"))

        with pytest.raises(ContractNotFoundError):
            await client.get_orderbook("nonexistent")

    @pytest.mark.asyncio
    async def test_429_raises_rate_limit(self, client: PolymarketClient) -> None:
        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(
            return_value=_mock_response(429, text="Too Many Requests")
        )

        with pytest.raises(RateLimitError):
            await client.get_orderbook("token-abc")

    @pytest.mark.asyncio
    async def test_500_raises_market_error(self, client: PolymarketClient) -> None:
        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(
            return_value=_mock_response(500, text="Internal Server Error")
        )

        with pytest.raises(MarketError, match="Server error"):
            await client.get_orderbook("token-abc")

    @pytest.mark.asyncio
    async def test_400_insufficient_balance(self, client: PolymarketClient) -> None:
        client._clob_http = AsyncMock()
        client._clob_http.request = AsyncMock(
            return_value=_mock_response(400, text="Insufficient balance")
        )

        order = Order(
            order_id="test",
            contract_id="token",
            side=Side.YES,
            price_cents=55,
            quantity=10,
        )
        with pytest.raises(InsufficientBalanceError):
            await client.place_order(order)
