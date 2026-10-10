"""Tests for Alpaca REST client with mocked HTTP responses."""

from __future__ import annotations

import httpx
import pytest

from sibyl.exchanges.alpaca.auth import (
    DATA_BASE_URL,
    LIVE_BASE_URL,
    PAPER_BASE_URL,
    AlpacaAuth,
)
from sibyl.exchanges.alpaca.client import (
    AlpacaClient,
    _alpaca_to_side,
    _map_status,
    _side_to_alpaca,
)
from sibyl.exchanges.alpaca.schemas import (
    AlpacaAccount,
    AlpacaOrder,
    AlpacaPosition,
    AlpacaQuote,
    _dollars_to_cents,
)
from sibyl.markets.base import (
    ContractNotFoundError,
    ContractType,
    InsufficientBalanceError,
    MarketError,
    Order,
    OrderRejectedError,
    OrderStatus,
    RateLimitError,
    Side,
)

# ============================================================
# Helpers
# ============================================================


def _mock_auth(*, paper: bool = True) -> AlpacaAuth:
    """Create a real AlpacaAuth instance for testing."""
    return AlpacaAuth(api_key="test-key-id", api_secret="test-secret", paper=paper)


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
        # Per-route FIFO progress (see handle_async_request) — index-based so
        # the caller's registered lists are never mutated.
        self._fifo_served: dict[str, int] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = f"{request.method} {request.url.path}"
        hit = self._responses.get(key, self._default)
        if isinstance(hit, list):
            # FIFO per route: a flow that hits one route TWICE with different
            # true states (e.g. cancel's lookup-GET sees a LIVE order, the
            # re-fetch-GET sees it canceled) can model the real timeline
            # instead of serving an impossible one (panel: a fixture that
            # reports "canceled" before the cancel was sent documents a lie).
            # The last element stays sticky for further hits ([r] ≡ scalar r).
            #
            # Progress is tracked by INDEX, never by mutating the registered
            # list (panel final-state check, 6 of 7 legs): pop(0) consumed the
            # caller's own object, so a module-scoped fixture list would leak
            # depletion across tests — and a copy at construction would miss
            # the `transport._responses = {...}` assignment path tests use.
            # An EMPTY list falls closed to the default, not IndexError.
            if not hit:
                return self._default  # type: ignore[return-value]
            idx = self._fifo_served.get(key, 0)
            self._fifo_served[key] = idx + 1
            return hit[min(idx, len(hit) - 1)]
        return hit


def _mock_response(status_code: int = 200, json_data: dict | list | None = None) -> httpx.Response:
    """Create a real httpx.Response for use with MockTransport."""
    return httpx.Response(
        status_code=status_code,
        json=json_data if json_data is not None else {},
        request=httpx.Request("GET", "https://test.com"),
    )


def _make_client(
    *, paper: bool = True, transport: MockTransport | None = None
) -> tuple[AlpacaClient, MockTransport]:
    """Create an AlpacaClient with mock transport injected."""
    auth = _mock_auth(paper=paper)
    transport = transport or MockTransport()
    client = AlpacaClient(auth=auth, max_retries=0, timeout_seconds=5.0)
    # Replace lazy-init httpx clients with mock-transported ones
    client._http = httpx.AsyncClient(
        base_url=auth.base_url,
        headers=auth.headers(),
        transport=transport,
        timeout=httpx.Timeout(5.0),
    )
    client._data_http = httpx.AsyncClient(
        base_url=auth.data_url,
        headers=auth.headers(),
        transport=transport,
        timeout=httpx.Timeout(5.0),
    )
    return client, transport


# ============================================================
# Sample API responses
# ============================================================

SAMPLE_ORDER_RESPONSE = {
    "id": "alpaca-order-001",
    "client_order_id": "my-order-id",
    "symbol": "AAPL",
    "side": "buy",
    "type": "limit",
    "qty": "10",
    "filled_qty": "0",
    "filled_avg_price": None,
    "limit_price": "150.50",
    "status": "accepted",
    "created_at": "2026-02-28T10:00:00Z",
}

SAMPLE_FILLED_ORDER = {
    "id": "alpaca-order-002",
    "client_order_id": "my-fill-id",
    "symbol": "AAPL",
    "side": "buy",
    "type": "limit",
    "qty": "5",
    "filled_qty": "5",
    "filled_avg_price": "149.80",
    "limit_price": "150.00",
    "status": "filled",
    "created_at": "2026-02-28T10:05:00Z",
}

SAMPLE_ACCOUNT_RESPONSE = {
    "id": "account-123",
    "account_number": "PA1234567",
    "equity": "25000.00",
    "cash": "10000.00",
    "buying_power": "50000.00",
    "portfolio_value": "15000.00",
    "pattern_day_trader": False,
    "status": "ACTIVE",
}

SAMPLE_POSITION_RESPONSE = {
    "symbol": "AAPL",
    "qty": "10",
    "side": "long",
    "avg_entry_price": "148.25",
    "current_price": "150.50",
    "market_value": "1505.00",
    "unrealized_pl": "22.50",
}

SAMPLE_QUOTE_RESPONSE = {
    "symbol": "AAPL",
    "quote": {
        "bp": 150.25,
        "ap": 150.50,
        "bs": 100,
        "as": 200,
        "t": "2026-02-28T10:00:00Z",
    },
}

SAMPLE_ASSET_RESPONSE = {
    "id": "asset-123",
    "symbol": "AAPL",
    "name": "Apple Inc.",
    "class": "us_equity",
    "tradable": True,
    "status": "active",
}


pytestmark = pytest.mark.anyio


# ============================================================
# Auth Tests
# ============================================================


class TestAlpacaAuth:
    """AlpacaAuth credential loading and header generation."""

    def test_from_env_reads_correct_vars(self, monkeypatch):
        """from_env reads ALPACA_API_KEY and ALPACA_API_SECRET."""
        monkeypatch.setenv("ALPACA_API_KEY", "my-key-id")
        monkeypatch.setenv("ALPACA_API_SECRET", "my-secret")
        monkeypatch.setenv("ALPACA_PAPER", "true")

        auth = AlpacaAuth.from_env()

        assert auth.api_key == "my-key-id"
        assert auth.api_secret == "my-secret"
        assert auth.paper is True

    def test_from_env_missing_key_raises(self, monkeypatch):
        """Raises ValueError when ALPACA_API_KEY is not set."""
        monkeypatch.delenv("ALPACA_API_KEY", raising=False)
        monkeypatch.delenv("ALPACA_API_SECRET", raising=False)

        with pytest.raises(ValueError, match="ALPACA_API_KEY"):
            AlpacaAuth.from_env()

    def test_from_env_missing_secret_raises(self, monkeypatch):
        """Raises ValueError when ALPACA_API_SECRET is not set."""
        monkeypatch.setenv("ALPACA_API_KEY", "my-key")
        monkeypatch.delenv("ALPACA_API_SECRET", raising=False)

        with pytest.raises(ValueError, match="ALPACA_API_SECRET"):
            AlpacaAuth.from_env()

    def test_base_url_paper(self):
        """Paper mode returns paper API URL."""
        auth = _mock_auth(paper=True)
        assert auth.base_url == PAPER_BASE_URL

    def test_base_url_live(self):
        """Live mode returns live API URL."""
        auth = _mock_auth(paper=False)
        assert auth.base_url == LIVE_BASE_URL

    def test_data_url_constant(self):
        """Data URL is the same regardless of paper mode."""
        assert _mock_auth(paper=True).data_url == DATA_BASE_URL
        assert _mock_auth(paper=False).data_url == DATA_BASE_URL

    def test_headers_returns_correct_keys(self):
        """Headers contain the two Alpaca authentication keys."""
        auth = _mock_auth()
        headers = auth.headers()

        assert headers["APCA-API-KEY-ID"] == "test-key-id"
        assert headers["APCA-API-SECRET-KEY"] == "test-secret"
        assert len(headers) == 2

    def test_from_env_paper_false(self, monkeypatch):
        """ALPACA_PAPER=false yields paper=False."""
        monkeypatch.setenv("ALPACA_API_KEY", "k")
        monkeypatch.setenv("ALPACA_API_SECRET", "s")
        monkeypatch.setenv("ALPACA_PAPER", "false")

        auth = AlpacaAuth.from_env()
        assert auth.paper is False


# ============================================================
# Schema Tests
# ============================================================


class TestSchemas:
    """Alpaca API response parsing."""

    def test_dollars_to_cents_string(self):
        """Convert dollar string to cents."""
        assert _dollars_to_cents("150.50") == 15050

    def test_dollars_to_cents_float(self):
        """Convert dollar float to cents."""
        assert _dollars_to_cents(150.25) == 15025

    def test_dollars_to_cents_int(self):
        """Convert dollar int to cents."""
        assert _dollars_to_cents(150) == 15000

    def test_dollars_to_cents_none(self):
        """None returns 0 cents."""
        assert _dollars_to_cents(None) == 0

    def test_dollars_to_cents_invalid(self):
        """Invalid string returns 0 cents."""
        assert _dollars_to_cents("not-a-number") == 0

    def test_dollars_to_cents_small(self):
        """Small dollar values convert correctly."""
        assert _dollars_to_cents("0.01") == 1
        assert _dollars_to_cents("0.99") == 99

    def test_account_from_api(self):
        """AlpacaAccount.from_api parses account response."""
        account = AlpacaAccount.from_api(SAMPLE_ACCOUNT_RESPONSE)

        assert account.account_id == "account-123"
        assert account.equity_cents == 2500000
        assert account.cash_cents == 1000000
        assert account.buying_power_cents == 5000000
        assert account.portfolio_value_cents == 1500000
        assert account.pattern_day_trader is False
        assert account.status == "ACTIVE"

    def test_order_from_api(self):
        """AlpacaOrder.from_api parses order response."""
        order = AlpacaOrder.from_api(SAMPLE_ORDER_RESPONSE)

        assert order.order_id == "alpaca-order-001"
        assert order.client_order_id == "my-order-id"
        assert order.symbol == "AAPL"
        assert order.side == "buy"
        assert order.qty == "10"
        assert order.filled_qty == "0"
        assert order.limit_price == "150.50"
        assert order.status == "accepted"

    def test_order_from_api_filled(self):
        """AlpacaOrder.from_api parses filled order."""
        order = AlpacaOrder.from_api(SAMPLE_FILLED_ORDER)

        assert order.filled_qty == "5"
        assert order.filled_avg_price == "149.80"
        assert order.status == "filled"

    def test_position_from_api(self):
        """AlpacaPosition.from_api parses position response."""
        pos = AlpacaPosition.from_api(SAMPLE_POSITION_RESPONSE)

        assert pos.symbol == "AAPL"
        assert pos.qty == "10"
        assert pos.side == "long"
        assert pos.avg_entry_price == "148.25"
        assert pos.current_price == "150.50"

    def test_quote_from_api_nested(self):
        """AlpacaQuote.from_api parses nested quote response."""
        quote = AlpacaQuote.from_api(SAMPLE_QUOTE_RESPONSE)

        assert quote.symbol == "AAPL"
        assert quote.bid_price == 150.25
        assert quote.ask_price == 150.50
        assert quote.bid_size == 100
        assert quote.ask_size == 200

    def test_quote_from_api_flat(self):
        """AlpacaQuote.from_api parses flat quote response."""
        flat = {
            "symbol": "TSLA",
            "bp": 220.10,
            "ap": 220.40,
            "bs": 50,
            "as": 75,
            "t": "2026-01-01T00:00:00Z",
        }
        quote = AlpacaQuote.from_api(flat)

        assert quote.symbol == "TSLA"
        assert quote.bid_price == pytest.approx(220.10)
        assert quote.ask_price == pytest.approx(220.40)


# ============================================================
# Status & Side Mapping Tests
# ============================================================


class TestStatusMapping:
    """Alpaca status/side string to Sibyl enum conversion."""

    def test_map_new_to_pending(self):
        assert _map_status("new") == OrderStatus.PENDING

    def test_map_accepted_to_open(self):
        assert _map_status("accepted") == OrderStatus.OPEN

    def test_map_partially_filled_to_partial(self):
        assert _map_status("partially_filled") == OrderStatus.PARTIAL

    def test_map_filled_to_filled(self):
        assert _map_status("filled") == OrderStatus.FILLED

    def test_map_canceled_to_cancelled(self):
        assert _map_status("canceled") == OrderStatus.CANCELLED

    def test_map_rejected_to_rejected(self):
        assert _map_status("rejected") == OrderStatus.REJECTED

    def test_map_expired_to_cancelled(self):
        assert _map_status("expired") == OrderStatus.CANCELLED

    def test_map_unknown_defaults_pending(self):
        assert _map_status("unknown_status") == OrderStatus.PENDING

    def test_map_case_insensitive(self):
        assert _map_status("FILLED") == OrderStatus.FILLED
        assert _map_status("Accepted") == OrderStatus.OPEN

    def test_side_to_alpaca_buy(self):
        assert _side_to_alpaca(Side.BUY) == "buy"

    def test_side_to_alpaca_sell(self):
        assert _side_to_alpaca(Side.SELL) == "sell"

    def test_side_to_alpaca_yes(self):
        """YES maps to buy (prediction market compatibility)."""
        assert _side_to_alpaca(Side.YES) == "buy"

    def test_alpaca_to_side_buy(self):
        assert _alpaca_to_side("buy") == Side.BUY

    def test_alpaca_to_side_sell(self):
        assert _alpaca_to_side("sell") == Side.SELL

    def test_alpaca_to_side_case_insensitive(self):
        assert _alpaca_to_side("BUY") == Side.BUY


# ============================================================
# Place Order Tests
# ============================================================


class TestPlaceOrder:
    """Order placement via Alpaca REST API."""

    async def test_place_order_sends_correct_request(self):
        """POST /v2/orders with correct body fields."""
        client, transport = _make_client()
        transport._default = _mock_response(200, SAMPLE_ORDER_RESPONSE)

        order = Order(
            order_id="my-order-id",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15050,
            quantity=10,
            strategy="directional",
        )
        await client.place_order(order)

        # Verify request was sent
        assert len(transport.requests) == 1
        req = transport.requests[0]
        assert req.method == "POST"
        assert "/v2/orders" in str(req.url.path)

        # Parse request body
        import json

        body = json.loads(req.content)
        assert body["symbol"] == "AAPL"
        assert body["qty"] == "10"
        assert body["side"] == "buy"
        assert body["type"] == "limit"
        assert body["time_in_force"] == "day"
        # price_cents=15050 -> $150.50
        assert body["limit_price"] == "150.5"

    async def test_place_order_returns_updated_order(self):
        """Returned order has exchange_order_id and updated status."""
        client, transport = _make_client()
        transport._default = _mock_response(200, SAMPLE_ORDER_RESPONSE)

        order = Order(
            order_id="my-order-id",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15050,
            quantity=10,
            strategy="directional",
        )
        result = await client.place_order(order)

        assert result.exchange_order_id == "alpaca-order-001"
        assert result.status == OrderStatus.OPEN  # "accepted" -> OPEN
        assert result.strategy == "directional"

    async def test_place_order_sell_side(self):
        """SELL side is converted to 'sell' for Alpaca."""
        client, transport = _make_client()
        resp = dict(SAMPLE_ORDER_RESPONSE)
        resp["side"] = "sell"
        transport._default = _mock_response(200, resp)

        order = Order(
            order_id="sell-order",
            contract_id="AAPL",
            side=Side.SELL,
            price_cents=15050,
            quantity=5,
        )
        await client.place_order(order)

        import json

        body = json.loads(transport.requests[0].content)
        assert body["side"] == "sell"


# ============================================================
# Cancel Order Tests
# ============================================================


class TestCancelOrder:
    """Order cancellation via Alpaca REST API."""

    async def test_cancel_by_broker_id_uses_the_canonical_delete(self):
        """REWRITTEN when the transport went fail-closed (P1). The old test
        registered `DELETE /v2/orders:by_client_order_id` — a route the client
        never calls for cancels — and passed anyway, because the 200-default
        answered the client's REAL first hop (`DELETE /v2/orders/{id}`) with a
        free success. The test's route table described a flow that does not
        exist; its `requests[0].method == "DELETE"` assertion held by luck.
        The fail-closed transport exposed it within an hour of the flip."""
        client, transport = _make_client()
        cancelled_resp = dict(SAMPLE_ORDER_RESPONSE)
        cancelled_resp["status"] = "canceled"
        transport._responses = {
            "DELETE /v2/orders/alpaca-order-001": _mock_response(204),
            "GET /v2/orders:by_client_order_id": _mock_response(200, cancelled_resp),
        }

        result = await client.cancel_order("alpaca-order-001")

        # Canonical DELETE by broker id, then the state re-fetch ("alpaca-
        # order-001" is not UUID-shaped, so get_order uses by_client_order_id).
        assert [r.method for r in transport.requests] == ["DELETE", "GET"]
        assert transport.requests[0].url.path == "/v2/orders/alpaca-order-001"
        assert result.status == OrderStatus.CANCELLED

    async def test_cancel_by_CLIENT_id_walks_the_fallback_chain(self):
        """The path the OLD test claimed to cover and never did: the canonical
        DELETE 404s, the client translates via by_client_order_id, DELETEs the
        broker id it learned, then re-fetches state. Four hops, each pinned by
        path (and the GETs by their client_order_id param).

        Panel-hardened twice: hop 1's 404 is REGISTERED, vendor-shaped (the
        fail-closed default remains the backstop, but the trigger is a
        fixture, and the 404->ContractNotFoundError mapping meets a realistic
        body); and the two GETs to one route serve a HONEST TIMELINE via the
        transport's FIFO — the lookup sees a LIVE order, only the re-fetch
        sees it canceled. One body for both GETs depicted the broker
        reporting "canceled" before the cancel was sent."""
        client, transport = _make_client()
        # A REALISTIC learned id: Alpaca broker ids are UUIDs, and get_order's
        # UUID heuristic routes the final re-fetch by that shape. A non-UUID
        # fixture id here silently drove the re-fetch down the
        # by_client_order_id branch with a BROKER id in the client_order_id
        # param — a flow the real API would 404 (panel, Kimi).
        broker_uuid = "9f6b1a2c-3d4e-4f50-8a6b-7c8d9e0f1a2b"
        live_resp = dict(SAMPLE_ORDER_RESPONSE)  # status "accepted" — still live
        live_resp["id"] = broker_uuid
        live_resp["client_order_id"] = "my-client-id"  # the lookup echoes OUR id
        cancelled_resp = dict(live_resp)
        cancelled_resp["status"] = "canceled"
        transport._responses = {
            "DELETE /v2/orders/my-client-id": _mock_response(
                404, {"code": 40410000, "message": "order not found"}
            ),
            # hop 2: the pre-cancel lookup sees a LIVE order (honest timeline).
            "GET /v2/orders:by_client_order_id": _mock_response(200, live_resp),
            f"DELETE /v2/orders/{broker_uuid}": _mock_response(204),
            # hop 4: the re-fetch goes by the learned UUID and sees it canceled.
            f"GET /v2/orders/{broker_uuid}": _mock_response(200, cancelled_resp),
        }

        result = await client.cancel_order("my-client-id")

        assert [r.method for r in transport.requests] == ["DELETE", "GET", "DELETE", "GET"]
        assert [r.url.path for r in transport.requests] == [
            "/v2/orders/my-client-id",
            "/v2/orders:by_client_order_id",
            f"/v2/orders/{broker_uuid}",  # the LEARNED id, not an echo of the input
            f"/v2/orders/{broker_uuid}",
        ]
        assert transport.requests[1].url.params["client_order_id"] == "my-client-id"
        assert result.status == OrderStatus.CANCELLED


# ============================================================
# Get Order Tests
# ============================================================


class TestGetOrder:
    """Order retrieval and status mapping."""

    async def test_get_order_maps_status(self):
        """Alpaca status strings mapped to Sibyl OrderStatus."""
        client, transport = _make_client()
        resp = dict(SAMPLE_ORDER_RESPONSE)
        resp["status"] = "partially_filled"
        resp["filled_qty"] = "3"
        resp["filled_avg_price"] = "149.90"
        transport._default = _mock_response(200, resp)

        result = await client.get_order("alpaca-order-001")

        assert result.status == OrderStatus.PARTIAL
        assert result.filled_quantity == 3
        assert result.avg_fill_price_cents == 14990

    async def test_get_order_uses_limit_price_for_price_cents(self):
        """Price cents uses limit_price when available."""
        client, transport = _make_client()
        transport._default = _mock_response(200, SAMPLE_ORDER_RESPONSE)

        result = await client.get_order("alpaca-order-001")

        # limit_price is "150.50" -> 15050 cents
        assert result.price_cents == 15050

    async def test_get_order_uses_fill_price_when_no_limit(self):
        """Falls back to filled_avg_price when limit_price is None."""
        client, transport = _make_client()
        resp = dict(SAMPLE_ORDER_RESPONSE)
        resp["limit_price"] = None
        resp["filled_avg_price"] = "149.00"
        transport._default = _mock_response(200, resp)

        result = await client.get_order("alpaca-order-001")

        assert result.price_cents == 14900


# ============================================================
# Get Positions Tests
# ============================================================


class TestGetPositions:
    """Position retrieval and conversion."""

    async def test_get_positions_long(self):
        """Long position has side=BUY and correct entry price in cents."""
        client, transport = _make_client()
        transport._default = _mock_response(200, [SAMPLE_POSITION_RESPONSE])

        positions = await client.get_positions()

        assert len(positions) == 1
        pos = positions[0]
        assert pos.contract_id == "AAPL"
        assert pos.side == Side.BUY
        assert pos.quantity == 10
        # avg_entry_price "148.25" -> 14825 cents
        assert pos.avg_entry_cents == 14825
        assert pos.domain == "equities"

    async def test_get_positions_short(self):
        """Short position has side=SELL. The body models Alpaca's (#2509 round 3, the
        recorded tests/fixtures/alpaca/positions.json): a short's qty and market_value
        are negative."""
        client, transport = _make_client()
        short_pos = {**SAMPLE_POSITION_RESPONSE, "side": "short", "qty": "-10",
                     "market_value": "-1505.00"}  # fmt: skip
        transport._default = _mock_response(200, [short_pos])

        positions = await client.get_positions()

        assert len(positions) == 1
        assert positions[0].side == Side.SELL and positions[0].quantity == 10

    async def test_get_positions_empty(self):
        """Empty position list returns empty."""
        client, transport = _make_client()
        transport._default = _mock_response(200, [])

        positions = await client.get_positions()
        assert positions == []

    async def test_get_positions_skips_tiny_qty(self):
        """Positions with qty < 0.0001 are skipped."""
        client, transport = _make_client()
        tiny = dict(SAMPLE_POSITION_RESPONSE)
        tiny["qty"] = "0.00001"
        transport._default = _mock_response(200, [tiny])

        positions = await client.get_positions()
        assert len(positions) == 0

    async def test_get_positions_us_equity_default(self):
        """Position without asset_class defaults to equities/us_equity."""
        client, transport = _make_client()
        # SAMPLE_POSITION_RESPONSE has no asset_class — default = us_equity.
        transport._default = _mock_response(200, [SAMPLE_POSITION_RESPONSE])

        positions = await client.get_positions()
        assert len(positions) == 1
        assert positions[0].domain == "equities"
        assert positions[0].asset_class == "us_equity"

    async def test_get_positions_us_option_routes_to_options_domain(self):
        """``us_option`` asset_class maps to domain='options', asset_class='us_option'."""
        client, transport = _make_client()
        opt = dict(SAMPLE_POSITION_RESPONSE)
        opt["asset_class"] = "us_option"
        opt["symbol"] = "AAPL250620C00150000"
        transport._default = _mock_response(200, [opt])

        positions = await client.get_positions()
        assert len(positions) == 1
        assert positions[0].domain == "options"
        assert positions[0].asset_class == "us_option"

    async def test_get_positions_crypto_routes_to_crypto_domain(self):
        """``crypto`` asset_class maps to domain='crypto'."""
        client, transport = _make_client()
        c = dict(SAMPLE_POSITION_RESPONSE)
        c["asset_class"] = "crypto"
        c["symbol"] = "BTCUSD"
        transport._default = _mock_response(200, [c])

        positions = await client.get_positions()
        assert len(positions) == 1
        assert positions[0].domain == "crypto"
        assert positions[0].asset_class == "crypto"

    async def test_get_positions_unknown_asset_class_falls_back_to_equities(self):
        """Unknown asset_class falls back to domain='equities' but preserves raw label."""
        client, transport = _make_client()
        weird = dict(SAMPLE_POSITION_RESPONSE)
        weird["asset_class"] = "futures_micro"
        transport._default = _mock_response(200, [weird])

        positions = await client.get_positions()
        assert len(positions) == 1
        assert positions[0].domain == "equities"
        assert positions[0].asset_class == "futures_micro"


# ============================================================
# Get Balance Tests
# ============================================================


class TestGetBalance:
    """Account balance retrieval."""

    async def test_get_balance_cents(self):
        """Returns equity in cents."""
        client, transport = _make_client()
        transport._default = _mock_response(200, SAMPLE_ACCOUNT_RESPONSE)

        balance = await client.get_balance_cents()

        # equity "25000.00" -> 2500000 cents
        assert balance == 2500000


# ============================================================
# Get Orderbook Tests
# ============================================================


class TestGetOrderbook:
    """Order book construction from NBBO quote."""

    async def test_get_orderbook_from_quote(self):
        """Constructs single-level book from latest quote."""
        client, transport = _make_client()
        transport._default = _mock_response(200, SAMPLE_QUOTE_RESPONSE)

        book = await client.get_orderbook("AAPL")

        assert book.contract_id == "AAPL"
        assert len(book.yes_bids) == 1
        assert len(book.yes_asks) == 1
        # bid 150.25 -> 15025 cents
        assert book.yes_bids[0].price_cents == 15025
        assert book.yes_bids[0].quantity == 100
        # ask 150.50 -> 15050 cents
        assert book.yes_asks[0].price_cents == 15050
        assert book.yes_asks[0].quantity == 200

    async def test_get_orderbook_zero_prices(self):
        """Skips levels with zero price."""
        client, transport = _make_client()
        zero_quote = {
            "symbol": "XYZ",
            "quote": {"bp": 0, "ap": 0, "bs": 0, "as": 0, "t": ""},
        }
        transport._default = _mock_response(200, zero_quote)

        book = await client.get_orderbook("XYZ")

        assert book.yes_bids == []
        assert book.yes_asks == []


# ============================================================
# Get Market Data Tests
# ============================================================


class TestGetMarketData:
    """Market data retrieval."""

    async def test_get_market_data_returns_prices_in_cents(self):
        """MarketData bid/ask/last are in cents."""
        client, transport = _make_client()
        transport._default = _mock_response(200, SAMPLE_QUOTE_RESPONSE)

        md = await client.get_market_data("AAPL")

        assert md.contract_id == "AAPL"
        assert md.yes_bid_cents == 15025
        assert md.yes_ask_cents == 15050
        # mid = (15025 + 15050) // 2 = 15037
        assert md.last_price_cents == 15037
        assert md.volume_24h == 0
        assert md.open_interest == 0

    async def test_get_batch_quotes_uses_single_request(self):
        """Phase H: batch endpoint issues ONE request per chunk, not N."""
        client, transport = _make_client()
        # Multi-symbol response shape from /v2/stocks/quotes/latest
        transport._default = _mock_response(
            200,
            {
                "quotes": {
                    "AAPL": {
                        "bp": 150.25,
                        "ap": 150.50,
                        "bs": 100,
                        "as": 200,
                        "t": "2026-04-23T20:00:00Z",
                    },
                    "MSFT": {
                        "bp": 425.10,
                        "ap": 425.30,
                        "bs": 50,
                        "as": 80,
                        "t": "2026-04-23T20:00:00Z",
                    },
                }
            },
        )

        out = await client.get_batch_quotes(["AAPL", "MSFT"])

        assert set(out) == {"AAPL", "MSFT"}
        assert out["AAPL"].yes_bid_cents == 15025
        assert out["AAPL"].yes_ask_cents == 15050
        assert out["MSFT"].yes_bid_cents == 42510
        # Exactly ONE data-API call (batch), not two parallel single-symbol.
        data_api_calls = [r for r in transport.requests if "/v2/stocks/quotes/latest" in str(r.url)]
        assert len(data_api_calls) == 1
        # The batch endpoint was hit with ?symbols=AAPL,MSFT.
        assert "symbols=AAPL%2CMSFT" in str(data_api_calls[0].url) or "symbols=AAPL,MSFT" in str(
            data_api_calls[0].url
        )

    async def test_get_batch_quotes_empty_returns_empty(self):
        client, _ = _make_client()
        out = await client.get_batch_quotes([])
        assert out == {}

    async def test_get_batch_quotes_chunks_at_200(self):
        """For 300 symbols the client must issue 2 chunked calls."""
        client, transport = _make_client()
        # Respond with the same payload either way — we care about call count.
        transport._default = _mock_response(200, {"quotes": {}})
        symbols = [f"T{i:03d}" for i in range(300)]

        await client.get_batch_quotes(symbols)

        data_api_calls = [r for r in transport.requests if "/v2/stocks/quotes/latest" in str(r.url)]
        assert len(data_api_calls) == 2  # 200 + 100


# ============================================================
# Get Contract Tests
# ============================================================


class TestGetContract:
    """Asset metadata retrieval."""

    async def test_get_contract_equity(self):
        """us_equity maps to ContractType.EQUITY."""
        client, transport = _make_client()
        transport._default = _mock_response(200, SAMPLE_ASSET_RESPONSE)

        contract = await client.get_contract("AAPL")

        assert contract.contract_id == "AAPL"
        assert contract.title == "Apple Inc."
        assert contract.contract_type == ContractType.EQUITY
        assert contract.asset_class == "equity"
        assert contract.domain == "equities"
        assert contract.is_active is True

    async def test_get_contract_etf(self):
        """Non-us_equity class maps to ContractType.ETF."""
        client, transport = _make_client()
        etf_resp = dict(SAMPLE_ASSET_RESPONSE)
        etf_resp["class"] = "etf"
        transport._default = _mock_response(200, etf_resp)

        contract = await client.get_contract("SPY")

        assert contract.contract_type == ContractType.ETF
        assert contract.asset_class == "etf"

    async def test_get_contract_inactive(self):
        """Untradable asset has is_active=False."""
        client, transport = _make_client()
        inactive = dict(SAMPLE_ASSET_RESPONSE)
        inactive["tradable"] = False
        transport._default = _mock_response(200, inactive)

        contract = await client.get_contract("DELISTED")
        assert contract.is_active is False

    async def test_get_contract_us_option_routes_to_options_domain(self):
        """``us_option`` asset class maps to domain='options'."""
        client, transport = _make_client()
        opt_resp = dict(SAMPLE_ASSET_RESPONSE)
        opt_resp["class"] = "us_option"
        opt_resp["symbol"] = "AAPL250620C00150000"
        transport._default = _mock_response(200, opt_resp)

        contract = await client.get_contract("AAPL250620C00150000")
        assert contract.domain == "options"
        assert contract.asset_class == "option"

    async def test_get_contract_crypto_routes_to_crypto_domain(self):
        """``crypto`` asset class maps to domain='crypto'."""
        client, transport = _make_client()
        c_resp = dict(SAMPLE_ASSET_RESPONSE)
        c_resp["class"] = "crypto"
        c_resp["symbol"] = "BTCUSD"
        transport._default = _mock_response(200, c_resp)

        contract = await client.get_contract("BTCUSD")
        assert contract.domain == "crypto"
        assert contract.asset_class == "crypto"


# ============================================================
# Get Fills Tests
# ============================================================


class TestGetFills:
    """Fill retrieval from filled orders."""

    async def test_get_fills_returns_fills(self):
        """Derives fills from filled orders."""
        client, transport = _make_client()
        transport._default = _mock_response(200, [SAMPLE_FILLED_ORDER])

        fills = await client.get_fills()

        assert len(fills) == 1
        fill = fills[0]
        assert fill.fill_id == "alpaca-order-002-fill"
        assert fill.order_id == "alpaca-order-002"
        assert fill.contract_id == "AAPL"
        assert fill.side == Side.BUY
        # filled_avg_price "149.80" -> 14980 cents
        assert fill.price_cents == 14980
        assert fill.quantity == 5
        assert fill.fee_cents == 0  # commission-free

    async def test_get_fills_filters_by_order_id(self):
        """Filters fills by order_id when specified."""
        client, transport = _make_client()
        transport._default = _mock_response(200, [SAMPLE_FILLED_ORDER])

        # Non-matching order_id
        fills = await client.get_fills(order_id="nonexistent")
        assert len(fills) == 0

    async def test_get_fills_skips_zero_qty(self):
        """Skips orders with 0 filled quantity."""
        client, transport = _make_client()
        unfilled = dict(SAMPLE_FILLED_ORDER)
        unfilled["filled_qty"] = "0"
        transport._default = _mock_response(200, [unfilled])

        fills = await client.get_fills()
        assert len(fills) == 0


# ============================================================
# Error Handling Tests
# ============================================================


class TestErrorHandling:
    """HTTP error responses mapped to Sibyl exceptions."""

    async def test_404_raises_contract_not_found(self):
        """404 -> ContractNotFoundError."""
        client, transport = _make_client()
        transport._default = _mock_response(404)

        with pytest.raises(ContractNotFoundError):
            await client.get_contract("NOSYMBOL")

    async def test_422_insufficient_balance(self):
        """422 with 'insufficient' message -> InsufficientBalanceError."""
        client, transport = _make_client()
        transport._default = _mock_response(422, {"message": "insufficient buying power"})

        order = Order(
            order_id="low-balance",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=50000,
            quantity=100,
        )
        with pytest.raises(InsufficientBalanceError):
            await client.place_order(order)

    async def test_422_order_rejected(self):
        """422 without balance message -> OrderRejectedError."""
        client, transport = _make_client()
        transport._default = _mock_response(422, {"message": "market is closed"})

        order = Order(
            order_id="rejected",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15000,
            quantity=1,
        )
        with pytest.raises(OrderRejectedError, match="market is closed"):
            await client.place_order(order)

    async def test_400_raises_order_rejected(self):
        """400 -> OrderRejectedError."""
        client, transport = _make_client()
        transport._default = _mock_response(400, {"message": "bad request"})

        with pytest.raises(OrderRejectedError):
            await client.get_order("bad-id")

    async def test_403_raises_order_rejected(self):
        """403 -> OrderRejectedError."""
        client, transport = _make_client()
        transport._default = _mock_response(403, {"message": "forbidden"})

        with pytest.raises(OrderRejectedError):
            await client.get_balance_cents()

    async def test_429_raises_rate_limit_error(self):
        """429 -> RateLimitError (max_retries=0 so no retry)."""
        client, transport = _make_client()
        transport._default = _mock_response(429)

        with pytest.raises(RateLimitError):
            await client.get_balance_cents()

    async def test_500_raises_market_error(self):
        """500 -> MarketError (max_retries=0 so no retry)."""
        client, transport = _make_client()
        transport._default = _mock_response(500)

        with pytest.raises(MarketError):
            await client.get_balance_cents()


# ============================================================
# Client Properties Tests
# ============================================================


class TestClientProperties:
    """Client diagnostic properties."""

    def test_is_paper_true(self):
        """is_paper reflects auth.paper."""
        client, _ = _make_client(paper=True)
        assert client.is_paper is True

    def test_is_paper_false(self):
        client, _ = _make_client(paper=False)
        assert client.is_paper is False

    def test_base_url_paper(self):
        client, _ = _make_client(paper=True)
        assert client.base_url == PAPER_BASE_URL

    def test_base_url_live(self):
        client, _ = _make_client(paper=False)
        assert client.base_url == LIVE_BASE_URL


# ============================================================
# Close / Cleanup Tests
# ============================================================


class TestClose:
    """Client cleanup."""

    async def test_close_clears_http_clients(self):
        """close() sets internal clients to None."""
        client, _ = _make_client()

        assert client._http is not None
        assert client._data_http is not None

        await client.close()

        assert client._http is None
        assert client._data_http is None

    async def test_close_idempotent(self):
        """Calling close() twice does not raise."""
        client, _ = _make_client()
        await client.close()
        await client.close()  # Should not raise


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
