"""Tests for Kalshi REST client with mocked HTTP responses."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import httpx
import pytest

from sibyl.exchanges.kalshi.auth import KalshiAuth
from sibyl.exchanges.kalshi.client import KalshiClient, KalshiClientConfig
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

pytestmark = pytest.mark.anyio


# Patch httpx.AsyncClient to disable http2 (avoids requiring the h2 package)
_real_async_client_init = httpx.AsyncClient.__init__


def _async_client_init_no_http2(self, *args, **kwargs):
    kwargs.pop("http2", None)
    return _real_async_client_init(self, *args, **kwargs)


@contextmanager
def _no_http2():
    """Context manager that patches httpx.AsyncClient to ignore http2=True."""
    with patch.object(httpx.AsyncClient, "__init__", _async_client_init_no_http2):
        yield


# ============================================================
# Fixtures
# ============================================================


def _mock_auth() -> KalshiAuth:
    """Create a mock KalshiAuth that returns fake headers."""
    auth = MagicMock(spec=KalshiAuth)
    auth.sign.return_value = {
        "KALSHI-ACCESS-KEY": "test-key",
        "KALSHI-ACCESS-TIMESTAMP": "1700000000000",
        "KALSHI-ACCESS-SIGNATURE": "fake-signature",
    }
    return auth


def _mock_response(status_code: int = 200, json_data: dict | None = None) -> httpx.Response:
    """Create a mock httpx response."""
    return httpx.Response(
        status_code=status_code,
        json=json_data or {},
        request=httpx.Request("GET", "https://test.com"),
    )


class MockTransport(httpx.AsyncBaseTransport):
    """Mock httpx transport that returns pre-configured responses."""

    def __init__(
        self,
        responses: dict[str, httpx.Response] | None = None,
        default_response: httpx.Response | None = None,
    ):
        self._responses = responses or {}
        # FAIL CLOSED (P1): unmatched routes answer 404, like real HTTP. The
        # old fallback answered 200 + {} for ANY unregistered route, so a test
        # calling the wrong endpoint passed on an empty success — a transport
        # more forgiving than the vendor teaches tests to lie. An explicit
        # default_response still overrides (a test may legitimately probe
        # error handling on every route).
        # `is not None`, not `or`: the stated contract is "an explicit
        # default_response overrides", and `or` would silently discard any
        # future falsy response double (httpx.Response is unconditionally
        # truthy TODAY — verified — but the contract should not depend on it).
        self._default = (
            default_response
            if default_response is not None
            else _mock_response(404, {"message": "unmatched route (fail-closed test transport)"})
        )
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = f"{request.method} {request.url.path}"
        return self._responses.get(key, self._default)


@pytest.fixture
def client_and_transport():
    """Create a KalshiClient with mock transport."""
    auth = _mock_auth()
    transport = MockTransport()
    config = KalshiClientConfig(max_retries=1, initial_backoff_ms=10)

    with _no_http2():
        client = KalshiClient(auth=auth, demo=True, config=config)
    # Replace the internal http client with one using mock transport
    client._http = httpx.AsyncClient(
        base_url="https://demo-api.kalshi.co/trade-api/v2",
        transport=transport,
        timeout=httpx.Timeout(5.0),
    )
    return client, transport


# ============================================================
# Place order
# ============================================================


class TestPlaceOrder:
    """Order placement via REST API."""

    async def test_place_order_success(self, client_and_transport):
        """Successful order placement."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            201,
            {
                "order": {
                    "order_id": "exchange-123",
                    "client_order_id": "my-order",
                    "ticker": "KXNFL-26-WIN-KC",
                    "outcome_side": "yes",
                    "book_side": "bid",
                    "side": "yes",
                    "status": "resting",
                    "yes_price_dollars": "0.5500",
                    "no_price_dollars": "0.4500",
                    "initial_count_fp": "10.00",
                    "fill_count_fp": "0.00",
                    "taker_fill_cost_dollars": "0.0000",
                    "maker_fill_cost_dollars": "0.0000",
                }
            },
        )

        order = Order(
            order_id="my-order",
            contract_id="KXNFL-26-WIN-KC",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            strategy="directional",
        )
        result = await client.place_order(order)

        assert result.status == OrderStatus.OPEN
        assert result.exchange_order_id == "exchange-123"
        assert result.strategy == "directional"

    async def test_place_order_immediately_filled(self, client_and_transport):
        """Order fills immediately (crosses spread)."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            201,
            {
                "order": {
                    "order_id": "exchange-456",
                    "client_order_id": "my-order",
                    "ticker": "TEST-01",
                    "outcome_side": "yes",
                    "book_side": "bid",
                    "side": "yes",
                    "status": "executed",
                    "yes_price_dollars": "0.5500",
                    "no_price_dollars": "0.4500",
                    "initial_count_fp": "5.00",
                    "fill_count_fp": "5.00",
                    "taker_fill_cost_dollars": "2.7500",
                    "maker_fill_cost_dollars": "0.0000",
                }
            },
        )

        order = Order(
            order_id="my-order",
            contract_id="TEST-01",
            side=Side.YES,
            price_cents=55,
            quantity=5,
        )
        result = await client.place_order(order)

        assert result.status == OrderStatus.FILLED
        assert result.filled_quantity == 5


# ============================================================
# Cancel order
# ============================================================


class TestCancelOrder:
    """Order cancellation."""

    async def test_cancel_order(self, client_and_transport):
        """Cancel a resting order."""
        client, transport = client_and_transport
        key = "DELETE /trade-api/v2/portfolio/orders/order-123"
        transport._responses[key] = _mock_response(
            200,
            {
                "order": {
                    "order_id": "order-123",
                    "ticker": "TEST-01",
                    "outcome_side": "yes",
                    "book_side": "bid",
                    "side": "yes",
                    "status": "canceled",
                    "yes_price_dollars": "0.5000",
                    "no_price_dollars": "0.5000",
                    "initial_count_fp": "10.00",
                    "fill_count_fp": "0.00",
                }
            },
        )

        result = await client.cancel_order("order-123")
        assert result.status == OrderStatus.CANCELLED


# ============================================================
# Get balance
# ============================================================


class TestGetBalance:
    """Account balance queries."""

    async def test_get_balance(self, client_and_transport):
        """Get balance in cents."""
        client, transport = client_and_transport
        transport._responses["GET /trade-api/v2/portfolio/balance"] = _mock_response(
            200,
            {
                "balance": 50000,
            },
        )

        balance = await client.get_balance_cents()
        assert balance == 50000


# ============================================================
# Get positions
# ============================================================


class TestGetPositions:
    """Position queries with pagination."""

    async def test_get_positions(self, client_and_transport):
        """Get positions from single page."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            200,
            {
                "market_positions": [
                    {
                        "ticker": "KXNFL-26-WIN-KC",
                        "position_fp": "10.00",
                        "market_exposure_dollars": "5.5000",
                    },
                    {
                        "ticker": "KXNFL-26-WIN-BUF",
                        "position_fp": "-5.00",
                        "market_exposure_dollars": "2.2500",
                    },
                ],
                "cursor": "",
            },
        )

        positions = await client.get_positions()

        assert len(positions) == 2
        assert positions[0].contract_id == "KXNFL-26-WIN-KC"
        assert positions[0].side == Side.YES
        assert positions[0].quantity == 10
        assert positions[1].side == Side.NO
        assert positions[1].quantity == 5


# ============================================================
# Get orderbook
# ============================================================


class TestGetOrderbook:
    """Orderbook queries."""

    async def test_get_orderbook(self, client_and_transport):
        """Get orderbook with levels."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            200,
            {
                "orderbook_fp": {
                    "yes_dollars": [["0.5000", "100.00"], ["0.5500", "200.00"]],
                    "no_dollars": [["0.4500", "150.00"], ["0.5000", "300.00"]],
                }
            },
        )

        ob = await client.get_orderbook("TEST-01")

        assert ob.contract_id == "TEST-01"
        assert len(ob.yes_bids) == 2
        assert ob.yes_bids[0].price_cents == 55  # Best bid
        assert len(ob.yes_asks) == 2


# ============================================================
# Get market data
# ============================================================


class TestGetMarketData:
    """Market data queries."""

    async def test_get_market_data(self, client_and_transport):
        """Get market data for a contract."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            200,
            {
                "market": {
                    "ticker": "KXNFL-26-WIN-KC",
                    "last_price_dollars": "0.5500",
                    "yes_bid_dollars": "0.5400",
                    "yes_ask_dollars": "0.5600",
                    "volume_24h_fp": "1000.00",
                    "volume_fp": "4000.00",
                    "open_interest_fp": "500.00",
                }
            },
        )

        md = await client.get_market_data("KXNFL-26-WIN-KC")

        assert md.contract_id == "KXNFL-26-WIN-KC"
        assert md.last_price_cents == 55
        assert md.spread_cents == 2


# ============================================================
# Get candlesticks
# ============================================================


class TestGetCandlesticks:
    """Historical OHLC candles (raw Kalshi dicts, unparsed)."""

    async def test_get_candlesticks_path_and_params(self, client_and_transport) -> None:
        """Path is /series/{series}/markets/{ticker}/candlesticks; params start_ts/end_ts/period_interval."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            200,
            {
                "candlesticks": [
                    {
                        "end_period_ts": 1787878800,
                        "price": {"close_dollars": "0.06"},
                        "yes_bid": {"close_dollars": "0.03"},
                        "yes_ask": {"close_dollars": "0.04"},
                        "volume_fp": "725.92",
                        "open_interest_fp": "734.60",
                    }
                ]
            },
        )
        rows = await client.get_candlesticks(
            "KXNFLPASSYDS",
            "KXNFLPASSYDS-26AUG27PITBUF-BUFSBUECHELE6-250",
            start_ts=1787800000,
            end_ts=1787900000,
            period_interval=60,
        )
        req = transport.requests[-1]
        assert req.url.path.endswith(
            "/series/KXNFLPASSYDS/markets/KXNFLPASSYDS-26AUG27PITBUF-BUFSBUECHELE6-250/candlesticks"
        )
        assert dict(req.url.params) == {
            "start_ts": "1787800000",
            "end_ts": "1787900000",
            "period_interval": "60",
        }
        assert rows[0]["volume_fp"] == "725.92"

    async def test_get_candlesticks_missing_key_raises_value_error(
        self, client_and_transport
    ) -> None:
        """A response with no 'candlesticks' key is a loud shape error, never an
        empty-list silent backfill."""
        client, transport = client_and_transport
        transport._default = _mock_response(200, {"cursor": "unrelated"})

        with pytest.raises(ValueError, match="candlesticks"):
            await client.get_candlesticks(
                "KXNFLPASSYDS",
                "KXNFLPASSYDS-26AUG27PITBUF-BUFSBUECHELE6-250",
                start_ts=1787800000,
                end_ts=1787900000,
            )


# ============================================================
# Get market
# ============================================================


class TestGetMarket:
    """Single-market fetch returning the parse_market_listing dict."""

    async def test_get_market_path_and_settlement_fields(self, client_and_transport) -> None:
        client, transport = client_and_transport
        transport._default = _mock_response(
            200,
            {
                "market": {
                    "ticker": "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
                    "event_ticker": "KXNFLPASSYDS-26SEP10SFLAR",
                    "status": "settled",
                    "settlement_ts": 1789999999,
                    "settlement_value_dollars": "1.00",
                    "last_price_dollars": "0.9900",
                    "yes_bid_dollars": "0.0000",
                    "yes_ask_dollars": "0.0000",
                    "yes_bid_size_fp": "0.00",
                    "yes_ask_size_fp": "0.00",
                    "volume_fp": "128.78",
                    "open_interest_fp": "0.00",
                }
            },
        )

        listing = await client.get_market("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350")

        req = transport.requests[-1]
        assert req.url.path.endswith("/markets/KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350")
        assert listing["settlement_ts"] == 1789999999
        assert listing["settlement_value"] == "1.00"


# ============================================================
# Error handling
# ============================================================


class TestErrorHandling:
    """HTTP error → MarketError mapping."""

    async def test_404_raises_not_found(self, client_and_transport):
        """404 maps to ContractNotFoundError."""
        client, transport = client_and_transport
        transport._default = _mock_response(404, {"message": "Market not found"})

        with pytest.raises(ContractNotFoundError):
            await client.get_market_data("INVALID-TICKER")

    async def test_400_insufficient_balance(self, client_and_transport):
        """400 with balance message maps to InsufficientBalanceError."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            400,
            {
                "message": "Insufficient balance to place order",
                "code": "insufficient_balance",
            },
        )

        order = Order(
            order_id="test",
            contract_id="TEST-01",
            side=Side.YES,
            price_cents=50,
            quantity=1,
        )
        with pytest.raises(InsufficientBalanceError):
            await client.place_order(order)

    async def test_400_generic_rejection(self, client_and_transport):
        """400 without balance message maps to OrderRejectedError."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            400,
            {
                "message": "Invalid order parameters",
                "code": "bad_request",
            },
        )

        order = Order(
            order_id="test",
            contract_id="TEST-01",
            side=Side.YES,
            price_cents=50,
            quantity=1,
        )
        with pytest.raises(OrderRejectedError):
            await client.place_order(order)

    async def test_429_rate_limit_retries_then_raises(self, client_and_transport):
        """429 retries then raises RateLimitError."""
        client, transport = client_and_transport
        # All responses are 429
        transport._default = _mock_response(429, {"message": "Rate limited"})

        with pytest.raises(RateLimitError):
            await client.get_balance_cents()

        # Should have tried max_retries + 1 times
        assert len(transport.requests) == 2  # max_retries=1 → 2 attempts

    async def test_500_retries_then_raises(self, client_and_transport):
        """500 retries then raises MarketError."""
        client, transport = client_and_transport
        transport._default = _mock_response(500, {"message": "Internal error"})

        with pytest.raises(MarketError, match="Server error"):
            await client.get_balance_cents()


# ============================================================
# Batch operations
# ============================================================


class TestBatchOperations:
    """Batch order placement and cancellation."""

    async def test_batch_place_orders(self, client_and_transport):
        """Batch placement of multiple orders."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            200,
            {
                "orders": [
                    {
                        "order": {
                            "order_id": f"exchange-{i}",
                            "client_order_id": f"my-{i}",
                            "ticker": f"C-{i}",
                            "outcome_side": "yes",
                            "book_side": "bid",
                            "side": "yes",
                            "status": "resting",
                            "yes_price_dollars": "0.5000",
                            "no_price_dollars": "0.5000",
                            "initial_count_fp": "1.00",
                            "fill_count_fp": "0.00",
                            "taker_fill_cost_dollars": "0.0000",
                            "maker_fill_cost_dollars": "0.0000",
                        }
                    }
                    for i in range(3)
                ]
            },
        )

        orders = [
            Order(
                order_id=f"my-{i}",
                contract_id=f"C-{i}",
                side=Side.YES,
                price_cents=50,
                quantity=1,
                strategy="test",
            )
            for i in range(3)
        ]
        results = await client.batch_place_orders(orders)

        assert len(results) == 3
        assert all(r.status == OrderStatus.OPEN for r in results)

    async def test_batch_with_partial_failure(self, client_and_transport):
        """Batch with one order failing."""
        client, transport = client_and_transport
        transport._default = _mock_response(
            200,
            {
                "orders": [
                    {
                        "order": {
                            "order_id": "exchange-0",
                            "client_order_id": "my-0",
                            "ticker": "C-0",
                            "outcome_side": "yes",
                            "book_side": "bid",
                            "side": "yes",
                            "status": "resting",
                            "yes_price_dollars": "0.5000",
                            "no_price_dollars": "0.5000",
                            "initial_count_fp": "1.00",
                            "fill_count_fp": "0.00",
                            "taker_fill_cost_dollars": "0.0000",
                            "maker_fill_cost_dollars": "0.0000",
                        }
                    },
                    {
                        "error": "insufficient_balance",
                    },
                ]
            },
        )

        orders = [
            Order(order_id="my-0", contract_id="C-0", side=Side.YES, price_cents=50, quantity=1),
            Order(order_id="my-1", contract_id="C-1", side=Side.YES, price_cents=50, quantity=1),
        ]
        results = await client.batch_place_orders(orders)

        assert len(results) == 2
        assert results[0].status == OrderStatus.OPEN
        assert results[1].status == OrderStatus.REJECTED


# ============================================================
# Client properties
# ============================================================


class TestClientProperties:
    """Client configuration and properties."""

    def test_demo_mode(self):
        """Demo mode uses demo base URL."""
        auth = _mock_auth()
        with _no_http2():
            client = KalshiClient(auth=auth, demo=True)
        assert client.is_demo is True
        assert "demo" in client.base_url

    def test_prod_mode(self):
        """Production mode uses prod base URL."""
        auth = _mock_auth()
        with _no_http2():
            client = KalshiClient(auth=auth, demo=False)
        assert client.is_demo is False
        assert "elections.kalshi.com" in client.base_url


def test_an_unmatched_route_fails_closed_like_real_http():
    """P1 (panel-sequenced): the transport returned 200 + {{}} for ANY route no
    test registered, so a test hitting an unexpected endpoint PASSED on an
    empty success instead of failing — the opposite of real HTTP, where an
    unknown path is a 404. A test transport that is more forgiving than the
    vendor teaches tests to lie (the two-ID bug shipped through exactly this
    kind of seam). Unmatched now means 404, and registering the route is the
    test's explicit statement of what it expects to call.

    Blast radius, measured before the flip: exactly ONE test in the repo
    relied on the implicit 200 (a DELETE route, now registered explicitly).
    """
    import asyncio

    transport = MockTransport()  # NO routes registered
    request = httpx.Request("GET", "https://test.invalid/route/nobody/registered")
    response = asyncio.run(transport.handle_async_request(request))
    assert response.status_code == 404, (
        f"an unmatched route answered {response.status_code} — the transport is "
        "more forgiving than real HTTP, and a test calling the wrong endpoint would pass"
    )
    # The diagnostic body is what makes fail-closed DEBUGGABLE — pin it too.
    assert "unmatched route" in response.text

    # And the override contract, pinned rather than assumed: an explicit
    # default still wins (418 everywhere), and a registered route beats it.
    probe = MockTransport(
        responses={"GET /registered": _mock_response(200, {"ok": True})},
        default_response=_mock_response(418, {"teapot": True}),
    )
    hit = asyncio.run(probe.handle_async_request(httpx.Request("GET", "https://t.invalid/x")))
    assert hit.status_code == 418
    reg = asyncio.run(
        probe.handle_async_request(httpx.Request("GET", "https://t.invalid/registered"))
    )
    assert reg.status_code == 200
