"""Smoke tests for IronbeamClient against a mocked HTTP transport."""

from __future__ import annotations

from datetime import date

import httpx

from sibyl.exchanges.ironbeam.auth import IronbeamAuth
from sibyl.exchanges.ironbeam.client import IronbeamClient
from sibyl.markets.base import FuturesMarketClient, Order, OrderStatus, Side


def _handler(request: httpx.Request) -> httpx.Response:
    path, method = request.url.path, request.method
    if path == "/v2/auth" and method == "POST":
        return httpx.Response(200, json={"token": "TOK123"})
    if path == "/v2/order/513X/place" and method == "POST":
        return httpx.Response(200, json={"orderId": "OID9", "status": "WORKING"})
    if path == "/v2/account/513X/positions":
        return httpx.Response(
            200,
            json={"positions": [{"exchSym": "XCME:MES.M26", "netQuantity": 2, "avgPrice": 5280.0}]},
        )
    if path == "/v2/account/513X/balance":
        return httpx.Response(200, json={"netLiquidity": 50000.0, "cashBalance": 48000.0})
    return httpx.Response(404, json={"error": "not found"})


def _client() -> IronbeamClient:
    auth = IronbeamAuth(username="u", api_key="k", account_id="513X", demo=True)
    c = IronbeamClient(auth=auth, futures_registry=None)
    c._http = httpx.AsyncClient(  # inject the mock transport
        transport=httpx.MockTransport(_handler), base_url=auth.base_url
    )
    return c


async def test_place_order_authenticates_then_places():
    c = _client()
    order = Order(order_id="", contract_id="MESM26", side=Side.SELL, price_cents=528025, quantity=2)
    placed = await c.place_order(order)
    assert placed.order_id == "OID9"
    assert placed.status == OrderStatus.OPEN  # WORKING → OPEN
    assert placed.contract_id == "MESM26"  # from fallback
    assert c._token == "TOK123"  # auth happened transparently
    await c.close()


async def test_get_positions_maps_symbol_and_side():
    c = _client()
    positions = await c.get_positions()
    assert len(positions) == 1
    assert positions[0].contract_id == "MESM26"
    assert positions[0].side == Side.BUY and positions[0].quantity == 2
    await c.close()


async def test_get_balance_cents():
    c = _client()
    assert await c.get_balance_cents() == 5_000_000  # $50,000 → cents
    await c.close()


async def test_settlement_price_is_none_failsoft():
    c = _client()
    assert await c.get_settlement_price(object(), date(2026, 6, 30)) is None
    await c.close()


def test_is_a_futures_market_client():
    # Structural conformance — satisfies the FuturesMarketClient Protocol.
    assert isinstance(_client(), FuturesMarketClient)
