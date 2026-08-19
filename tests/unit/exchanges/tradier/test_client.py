"""Tests for the Tradier REST client with mocked HTTP responses."""

from __future__ import annotations

import httpx
import pytest

from sibyl.exchanges.tradier.auth import (
    LIVE_BASE_URL,
    SANDBOX_BASE_URL,
    TradierAuth,
)
from sibyl.exchanges.tradier.client import (
    TradierClient,
    _map_status,
    _sanitize_tag,
    _side_to_tradier,
    _tradier_to_side,
)
from sibyl.exchanges.tradier.schemas import (
    TradierBalances,
    TradierPosition,
    TradierQuote,
    _items,
    _to_cents,
    is_occ_option_symbol,
    occ_underlying,
)
from sibyl.markets.base import (
    ContractNotFoundError,
    ContractType,
    InsufficientBalanceError,
    Order,
    OrderRejectedError,
    OrderStatus,
    Side,
)

# ============================================================
# Helpers
# ============================================================


def _mock_auth(*, sandbox: bool = True) -> TradierAuth:
    return TradierAuth(access_token="test-token", account_id="VA00000000", sandbox=sandbox)


def _mock_response(status_code: int = 200, json_data: dict | list | None = None) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        json=json_data if json_data is not None else {},
        request=httpx.Request("GET", "https://test.com"),
    )


class MockTransport(httpx.AsyncBaseTransport):
    """Returns pre-configured responses keyed by 'METHOD /path'."""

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


def _make_client(
    *, sandbox: bool = True, transport: MockTransport | None = None
) -> tuple[TradierClient, MockTransport]:
    auth = _mock_auth(sandbox=sandbox)
    transport = transport or MockTransport()
    client = TradierClient(auth=auth, max_retries=0, timeout_seconds=5.0)
    client._http = httpx.AsyncClient(
        base_url=auth.base_url,
        headers=auth.headers(),
        transport=transport,
        timeout=httpx.Timeout(5.0),
    )
    return client, transport


ACCT = "/v1/accounts/VA00000000"

# asyncio_mode = "auto" (pyproject) auto-runs bare ``async def`` tests.


# ============================================================
# Auth
# ============================================================


class TestTradierAuth:
    def test_from_env_reads_vars(self, monkeypatch):
        monkeypatch.setenv("TRADIER_ACCESS_TOKEN", "tok-123")
        monkeypatch.setenv("TRADIER_ACCOUNT_ID", "VA99")
        monkeypatch.delenv("TRADIER_SANDBOX", raising=False)
        auth = TradierAuth.from_env()
        assert auth.access_token == "tok-123"
        assert auth.account_id == "VA99"
        assert auth.sandbox is True  # default
        assert auth.base_url == SANDBOX_BASE_URL

    def test_api_key_alias(self, monkeypatch):
        monkeypatch.delenv("TRADIER_ACCESS_TOKEN", raising=False)
        monkeypatch.setenv("TRADIER_API_KEY", "alias-tok")
        monkeypatch.setenv("TRADIER_ACCOUNT_ID", "VA1")
        assert TradierAuth.from_env().access_token == "alias-tok"

    def test_sandbox_false_uses_live(self, monkeypatch):
        monkeypatch.setenv("TRADIER_ACCESS_TOKEN", "t")
        monkeypatch.setenv("TRADIER_ACCOUNT_ID", "VA1")
        monkeypatch.setenv("TRADIER_SANDBOX", "false")
        auth = TradierAuth.from_env()
        assert auth.sandbox is False
        assert auth.base_url == LIVE_BASE_URL

    def test_missing_token_raises(self, monkeypatch):
        monkeypatch.delenv("TRADIER_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("TRADIER_API_KEY", raising=False)
        monkeypatch.setenv("TRADIER_ACCOUNT_ID", "VA1")
        with pytest.raises(ValueError, match="TRADIER_ACCESS_TOKEN"):
            TradierAuth.from_env()

    def test_missing_account_raises(self, monkeypatch):
        monkeypatch.setenv("TRADIER_ACCESS_TOKEN", "t")
        monkeypatch.delenv("TRADIER_ACCOUNT_ID", raising=False)
        with pytest.raises(ValueError, match="TRADIER_ACCOUNT_ID"):
            TradierAuth.from_env()

    def test_headers(self):
        auth = _mock_auth()
        h = auth.headers()
        assert h["Authorization"] == "Bearer test-token"
        assert h["Accept"] == "application/json"


# ============================================================
# Schema helpers — the single/list/"null" footgun
# ============================================================


class TestItemsNormalizer:
    def test_empty_null_string(self):
        assert _items({"positions": "null"}, "positions", "position") == []

    def test_missing_wrapper(self):
        assert _items({}, "positions", "position") == []

    def test_single_object(self):
        payload = {"positions": {"position": {"symbol": "AAPL"}}}
        assert _items(payload, "positions", "position") == [{"symbol": "AAPL"}]

    def test_list(self):
        payload = {"positions": {"position": [{"symbol": "A"}, {"symbol": "B"}]}}
        assert _items(payload, "positions", "position") == [{"symbol": "A"}, {"symbol": "B"}]


class TestOccDetection:
    @pytest.mark.parametrize(
        "symbol,expected",
        [
            ("AAPL260702C00110000", True),
            ("SPY251219P00450000", True),
            ("AAPL", False),
            ("BRK.B", False),
            ("", False),
        ],
    )
    def test_is_occ(self, symbol, expected):
        assert is_occ_option_symbol(symbol) is expected

    def test_underlying(self):
        assert occ_underlying("AAPL260702C00110000") == "AAPL"
        assert occ_underlying("AAPL") == "AAPL"


class TestToCents:
    @pytest.mark.parametrize(
        "value,expected",
        [(150.25, 15025), ("150.25", 15025), (None, 0), ("", 0), (0, 0)],
    )
    def test_to_cents(self, value, expected):
        assert _to_cents(value) == expected


class TestSchemas:
    def test_balances(self):
        payload = {
            "balances": {
                "account_number": "VA1",
                "total_equity": 100000.0,
                "total_cash": 100000.0,
                "market_value": 0,
                "open_pl": 0,
                "margin": {"option_buying_power": 100000.0},
            }
        }
        b = TradierBalances.from_api(payload)
        assert b.total_equity_cents == 10_000_000
        assert b.buying_power_cents == 10_000_000

    def test_position_avg_entry(self):
        # cost_basis is TOTAL; 10 shares @ $1482.50 total -> $148.25/share
        tp = TradierPosition.from_api({"symbol": "AAPL", "quantity": 10, "cost_basis": 1482.50})
        assert tp.avg_entry_cents == 14825

    def test_position_short_avg_entry_positive(self):
        tp = TradierPosition.from_api({"symbol": "AAPL", "quantity": -5, "cost_basis": -500.0})
        assert tp.avg_entry_cents == 10000  # abs

    def test_quote_greeks(self):
        q = TradierQuote.from_api(
            {"symbol": "AAPL260702C00110000", "bid": 1.0, "ask": 1.2, "greeks": {"delta": 0.5}}
        )
        assert q.greeks["delta"] == 0.5


# ============================================================
# Pure functions
# ============================================================


class TestPureHelpers:
    def test_side_mapping(self):
        assert _side_to_tradier(Side.BUY) == "buy"
        assert _side_to_tradier(Side.SELL) == "sell"
        assert _tradier_to_side("buy_to_open") == Side.BUY
        assert _tradier_to_side("sell_to_close") == Side.SELL

    def test_status_mapping(self):
        assert _map_status("ok") == OrderStatus.PENDING
        assert _map_status("filled") == OrderStatus.FILLED
        assert _map_status("partially_filled") == OrderStatus.PARTIAL
        assert _map_status("canceled") == OrderStatus.CANCELLED
        assert _map_status("rejected") == OrderStatus.REJECTED
        assert _map_status("weird-new-status") == OrderStatus.PENDING

    def test_sanitize_tag(self):
        assert _sanitize_tag("abc-123") == "abc-123"
        assert _sanitize_tag("a/b c!d") == "a-b-c-d"
        assert len(_sanitize_tag("x" * 500)) == 255


# ============================================================
# Client — orders
# ============================================================


class TestPlaceOrder:
    async def test_equity_order_form_encoded(self):
        transport = MockTransport(
            {
                f"POST {ACCT}/orders": _mock_response(
                    json_data={"order": {"id": 12345, "status": "ok"}}
                )
            }
        )
        client, _ = _make_client(transport=transport)
        order = Order(
            order_id="my-order",
            contract_id="AAPL",
            side=Side.BUY,
            price_cents=15050,
            quantity=10,
        )
        result = await client.place_order(order)
        assert result.exchange_order_id == "12345"
        assert result.status == OrderStatus.PENDING
        # Body is form-encoded with the right fields
        sent = transport.requests[-1]
        body = sent.content.decode()
        assert "class=equity" in body
        assert "symbol=AAPL" in body
        assert "side=buy" in body
        assert "price=150.50" in body
        await client.close()

    async def test_option_symbol_rejected_by_place_order(self):
        client, _ = _make_client()
        order = Order(
            order_id="o1",
            contract_id="AAPL260702C00110000",
            side=Side.BUY,
            price_cents=100,
            quantity=1,
        )
        with pytest.raises(OrderRejectedError, match="place_option_order"):
            await client.place_order(order)
        await client.close()

    async def test_place_option_order(self):
        transport = MockTransport(
            {
                f"POST {ACCT}/orders": _mock_response(
                    json_data={"order": {"id": 999, "status": "ok"}}
                )
            }
        )
        client, _ = _make_client(transport=transport)
        result = await client.place_option_order(
            "AAPL260702C00110000", "buy_to_open", 2, 105, order_id="opt-1"
        )
        assert result.exchange_order_id == "999"
        assert result.side == Side.BUY
        body = transport.requests[-1].content.decode()
        assert "class=option" in body
        assert "option_symbol=AAPL260702C00110000" in body
        assert "side=buy_to_open" in body
        await client.close()

    async def test_place_option_order_bad_side(self):
        client, _ = _make_client()
        with pytest.raises(OrderRejectedError, match="option side"):
            await client.place_option_order("AAPL260702C00110000", "buy", 1, 100)
        await client.close()

    async def test_insufficient_balance_maps(self):
        transport = MockTransport(
            {
                f"POST {ACCT}/orders": _mock_response(
                    status_code=400,
                    json_data={"errors": {"error": "insufficient buying power"}},
                )
            }
        )
        client, _ = _make_client(transport=transport)
        order = Order(order_id="o", contract_id="AAPL", side=Side.BUY, price_cents=100, quantity=1)
        with pytest.raises(InsufficientBalanceError):
            await client.place_order(order)
        await client.close()

    async def test_generic_reject_maps(self):
        transport = MockTransport(
            {
                f"POST {ACCT}/orders": _mock_response(
                    status_code=400, json_data={"errors": {"error": ["bad symbol", "nope"]}}
                )
            }
        )
        client, _ = _make_client(transport=transport)
        order = Order(order_id="o", contract_id="ZZZZ", side=Side.BUY, price_cents=100, quantity=1)
        with pytest.raises(OrderRejectedError, match="bad symbol; nope"):
            await client.place_order(order)
        await client.close()


class TestGetCancelOrder:
    def _order_payload(self, **kw):
        base = {
            "id": 555,
            "status": "filled",
            "class": "equity",
            "symbol": "AAPL",
            "side": "buy",
            "quantity": 10,
            "exec_quantity": 10,
            "type": "limit",
            "price": 150.50,
            "avg_fill_price": 150.40,
            "tag": "my-tag",
        }
        base.update(kw)
        return {"order": base}

    async def test_get_order_by_numeric_id(self):
        transport = MockTransport(
            {f"GET {ACCT}/orders/555": _mock_response(json_data=self._order_payload())}
        )
        client, _ = _make_client(transport=transport)
        o = await client.get_order("555")
        assert o.exchange_order_id == "555"
        assert o.status == OrderStatus.FILLED
        assert o.filled_quantity == 10
        assert o.avg_fill_price_cents == 15040
        await client.close()

    async def test_tag_resolves_to_exchange_id(self):
        # place then get by client tag -> resolves via the local map
        transport = MockTransport(
            {
                f"POST {ACCT}/orders": _mock_response(
                    json_data={"order": {"id": 777, "status": "ok"}}
                ),
                f"GET {ACCT}/orders/777": _mock_response(json_data=self._order_payload(id=777)),
            }
        )
        client, _ = _make_client(transport=transport)
        order = Order(
            order_id="client-abc", contract_id="AAPL", side=Side.BUY, price_cents=100, quantity=1
        )
        await client.place_order(order)
        fetched = await client.get_order("client-abc")
        assert fetched.exchange_order_id == "777"
        await client.close()

    async def test_cancel_order(self):
        transport = MockTransport(
            {
                f"DELETE {ACCT}/orders/555": _mock_response(
                    json_data={"order": {"id": 555, "status": "ok"}}
                ),
                f"GET {ACCT}/orders/555": _mock_response(
                    json_data=self._order_payload(status="canceled")
                ),
            }
        )
        client, _ = _make_client(transport=transport)
        o = await client.cancel_order("555")
        assert o.status == OrderStatus.CANCELLED
        await client.close()


# ============================================================
# Client — portfolio + market data
# ============================================================


class TestPortfolio:
    async def test_balance(self):
        transport = MockTransport(
            {
                f"GET {ACCT}/balances": _mock_response(
                    json_data={"balances": {"total_equity": 100000.0, "total_cash": 100000.0}}
                )
            }
        )
        client, _ = _make_client(transport=transport)
        assert await client.get_balance_cents() == 10_000_000
        await client.close()

    async def test_account_summary(self):
        transport = MockTransport(
            {
                f"GET {ACCT}/balances": _mock_response(
                    json_data={
                        "balances": {
                            "total_equity": 100000.0,
                            "total_cash": 100000.0,
                            "margin": {"option_buying_power": 100000.0},
                        }
                    }
                )
            }
        )
        client, _ = _make_client(transport=transport)
        s = await client.get_account_summary()
        assert s.total_equity_cents == 10_000_000
        assert s.available_cents == 10_000_000
        await client.close()

    async def test_positions_empty_null(self):
        transport = MockTransport(
            {f"GET {ACCT}/positions": _mock_response(json_data={"positions": "null"})}
        )
        client, _ = _make_client(transport=transport)
        assert await client.get_positions() == []
        await client.close()

    async def test_positions_single(self):
        transport = MockTransport(
            {
                f"GET {ACCT}/positions": _mock_response(
                    json_data={
                        "positions": {
                            "position": {"symbol": "AAPL", "quantity": 10, "cost_basis": 1482.50}
                        }
                    }
                )
            }
        )
        client, _ = _make_client(transport=transport)
        positions = await client.get_positions()
        assert len(positions) == 1
        p = positions[0]
        assert p.contract_id == "AAPL"
        assert p.side == Side.BUY
        assert p.quantity == 10
        assert p.avg_entry_cents == 14825
        assert p.asset_class == "us_equity"
        assert p.multiplier == 1
        await client.close()

    async def test_positions_option_routing(self):
        transport = MockTransport(
            {
                f"GET {ACCT}/positions": _mock_response(
                    json_data={
                        "positions": {
                            "position": [
                                {"symbol": "AAPL", "quantity": 10, "cost_basis": 1000.0},
                                {
                                    "symbol": "AAPL260702C00110000",
                                    "quantity": -2,
                                    "cost_basis": -400.0,
                                },
                            ]
                        }
                    }
                )
            }
        )
        client, _ = _make_client(transport=transport)
        positions = await client.get_positions()
        opt = next(p for p in positions if p.asset_class == "us_option")
        assert opt.multiplier == 100
        assert opt.domain == "options"
        assert opt.side == Side.SELL  # negative quantity = short
        await client.close()

    async def test_get_fills(self):
        transport = MockTransport(
            {
                f"GET {ACCT}/orders": _mock_response(
                    json_data={
                        "orders": {
                            "order": {
                                "id": 42,
                                "status": "filled",
                                "class": "equity",
                                "symbol": "AAPL",
                                "side": "buy",
                                "quantity": 5,
                                "exec_quantity": 5,
                                "avg_fill_price": 149.80,
                            }
                        }
                    }
                )
            }
        )
        client, _ = _make_client(transport=transport)
        fills = await client.get_fills()
        assert len(fills) == 1
        assert fills[0].quantity == 5
        assert fills[0].price_cents == 14980
        await client.close()


class TestMarketData:
    _QUOTE = {
        "quotes": {
            "quote": {
                "symbol": "AAPL",
                "description": "Apple Inc",
                "type": "stock",
                "last": 308.63,
                "bid": 308.01,
                "ask": 308.09,
                "bidsize": 40,
                "asksize": 80,
                "volume": 75240301,
            }
        }
    }

    async def test_market_data(self):
        transport = MockTransport({"GET /v1/markets/quotes": _mock_response(json_data=self._QUOTE)})
        client, _ = _make_client(transport=transport)
        md = await client.get_market_data("AAPL")
        assert md.yes_bid_cents == 30801
        assert md.yes_ask_cents == 30809
        assert md.last_price_cents == 30863
        await client.close()

    async def test_orderbook(self):
        transport = MockTransport({"GET /v1/markets/quotes": _mock_response(json_data=self._QUOTE)})
        client, _ = _make_client(transport=transport)
        ob = await client.get_orderbook("AAPL")
        assert ob.best_bid_cents == 30801
        assert ob.best_ask_cents == 30809
        await client.close()

    async def test_contract(self):
        transport = MockTransport({"GET /v1/markets/quotes": _mock_response(json_data=self._QUOTE)})
        client, _ = _make_client(transport=transport)
        c = await client.get_contract("AAPL")
        assert c.contract_type == ContractType.EQUITY
        assert c.asset_class == "us_equity"
        await client.close()

    async def test_quote_not_found(self):
        transport = MockTransport(
            {"GET /v1/markets/quotes": _mock_response(json_data={"quotes": "null"})}
        )
        client, _ = _make_client(transport=transport)
        with pytest.raises(ContractNotFoundError):
            await client.get_market_data("NOPE")
        await client.close()


class TestOptions:
    async def test_expirations(self):
        transport = MockTransport(
            {
                "GET /v1/markets/options/expirations": _mock_response(
                    json_data={"expirations": {"date": ["2026-07-02", "2026-07-06"]}}
                )
            }
        )
        client, _ = _make_client(transport=transport)
        exp = await client.get_option_expirations("AAPL")
        assert exp == ["2026-07-02", "2026-07-06"]
        await client.close()

    async def test_option_chain_greeks(self):
        transport = MockTransport(
            {
                "GET /v1/markets/options/chains": _mock_response(
                    json_data={
                        "options": {
                            "option": [
                                {
                                    "symbol": "AAPL260702C00110000",
                                    "bid": 1.0,
                                    "ask": 1.2,
                                    "open_interest": 1117,
                                    "strike": 110.0,
                                    "option_type": "call",
                                    "greeks": {"delta": 0.5, "mid_iv": 0.37},
                                }
                            ]
                        }
                    }
                )
            }
        )
        client, _ = _make_client(transport=transport)
        chain = await client.get_option_chain("AAPL", "2026-07-02")
        assert len(chain) == 1
        assert chain[0].greeks["delta"] == 0.5
        assert chain[0].strike == 110.0
        await client.close()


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
