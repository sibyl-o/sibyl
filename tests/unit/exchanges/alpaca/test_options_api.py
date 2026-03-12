"""Tests for Alpaca options API methods (chain, snapshot, order)."""

from __future__ import annotations

import httpx
import pytest

from sibyl.exchanges.alpaca.auth import AlpacaAuth
from sibyl.exchanges.alpaca.client import AlpacaClient
from sibyl.exchanges.alpaca.schemas import (
    AlpacaOptionsContract,
    AlpacaOptionsSnapshot,
)
from sibyl.markets.base import ContractType, Order, OrderStatus, Side


# ============================================================
# Helpers
# ============================================================


def _mock_auth(*, paper: bool = True) -> AlpacaAuth:
    return AlpacaAuth(api_key="test-key-id", api_secret="test-secret", paper=paper)


class MockTransport(httpx.AsyncBaseTransport):
    """Mock httpx transport that returns pre-configured responses."""

    def __init__(
        self,
        responses: dict[str, httpx.Response] | None = None,
        default_response: httpx.Response | None = None,
    ):
        self._responses = responses or {}
        self._default = default_response or _mock_response()
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = f"{request.method} {request.url.path}"
        return self._responses.get(key, self._default)


def _mock_response(
    status_code: int = 200,
    json_data: dict | list | None = None,
) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        json=json_data if json_data is not None else {},
        request=httpx.Request("GET", "https://test.com"),
    )


def _make_client(
    responses: dict[str, httpx.Response] | None = None,
    default_response: httpx.Response | None = None,
) -> tuple[AlpacaClient, MockTransport]:
    """Create an AlpacaClient with mocked HTTP transport."""
    transport = MockTransport(responses=responses, default_response=default_response)
    auth = _mock_auth()
    client = AlpacaClient(auth=auth)
    # Replace the internal httpx client with one using our mock transport
    client._http = httpx.AsyncClient(transport=transport, base_url=auth.base_url)
    client._data_http = httpx.AsyncClient(transport=transport, base_url=auth.data_url)
    return client, transport


# ============================================================
# AlpacaOptionsContract.from_api
# ============================================================


class TestAlpacaOptionsContract:
    def test_from_api(self) -> None:
        data = {
            "symbol": "AAPL250620C00150000",
            "underlying_symbol": "AAPL",
            "expiration_date": "2025-06-20",
            "strike_price": "150.0",
            "type": "call",
            "status": "active",
        }
        c = AlpacaOptionsContract.from_api(data)
        assert c.symbol == "AAPL250620C00150000"
        assert c.underlying_symbol == "AAPL"
        assert c.expiration_date == "2025-06-20"
        assert c.strike_price == 150.0
        assert c.option_type == "call"
        assert c.status == "active"

    def test_from_api_defaults(self) -> None:
        c = AlpacaOptionsContract.from_api({})
        assert c.symbol == ""
        assert c.strike_price == 0.0
        assert c.option_type == "call"
        assert c.status == "inactive"


# ============================================================
# AlpacaOptionsSnapshot.from_api
# ============================================================


class TestAlpacaOptionsSnapshot:
    def test_from_api(self) -> None:
        data = {
            "latestQuote": {"bp": 2.50, "ap": 2.70, "bs": 10, "as": 15},
            "latestTrade": {"p": 2.60},
            "dailyBar": {"v": 5000},
            "openInterest": 12345,
            "greeks": {"impliedVolatility": 0.35},
        }
        s = AlpacaOptionsSnapshot.from_api("AAPL250620C00150000", data)
        assert s.symbol == "AAPL250620C00150000"
        assert s.bid_price == 2.50
        assert s.ask_price == 2.70
        assert s.bid_size == 10
        assert s.ask_size == 15
        assert s.last_price == 2.60
        assert s.volume == 5000
        assert s.open_interest == 12345
        assert s.implied_volatility == 0.35

    def test_from_api_empty(self) -> None:
        s = AlpacaOptionsSnapshot.from_api("TEST", {})
        assert s.symbol == "TEST"
        assert s.bid_price == 0
        assert s.ask_price == 0
        assert s.volume == 0


# ============================================================
# get_options_chain
# ============================================================


class TestGetOptionsChain:
    @pytest.mark.asyncio
    async def test_parses_contracts(self) -> None:
        response_data = {
            "option_contracts": [
                {
                    "symbol": "AAPL250620C00150000",
                    "underlying_symbol": "AAPL",
                    "expiration_date": "2025-06-20",
                    "strike_price": "150.0",
                    "type": "call",
                    "status": "active",
                },
                {
                    "symbol": "AAPL250620C00155000",
                    "underlying_symbol": "AAPL",
                    "expiration_date": "2025-06-20",
                    "strike_price": "155.0",
                    "type": "call",
                    "status": "active",
                },
            ]
        }
        client, transport = _make_client(
            responses={
                "GET /v2/options/contracts": _mock_response(json_data=response_data),
            },
        )
        result = await client.get_options_chain("AAPL")
        assert len(result) == 2
        assert result[0].symbol == "AAPL250620C00150000"
        assert result[1].strike_price == 155.0

    @pytest.mark.asyncio
    async def test_empty_chain(self) -> None:
        client, _ = _make_client(
            responses={
                "GET /v2/options/contracts": _mock_response(
                    json_data={"option_contracts": []},
                ),
            },
        )
        result = await client.get_options_chain("AAPL")
        assert result == []


# ============================================================
# get_options_snapshot
# ============================================================


class TestGetOptionsSnapshot:
    @pytest.mark.asyncio
    async def test_parses_snapshots(self) -> None:
        response_data = {
            "snapshots": {
                "AAPL250620C00150000": {
                    "latestQuote": {"bp": 3.0, "ap": 3.2, "bs": 5, "as": 8},
                    "latestTrade": {"p": 3.1},
                    "dailyBar": {"v": 1000},
                    "openInterest": 500,
                    "greeks": {"impliedVolatility": 0.25},
                }
            }
        }
        client, _ = _make_client(
            responses={
                "GET /v1beta1/options/snapshots": _mock_response(
                    json_data=response_data,
                ),
            },
        )
        result = await client.get_options_snapshot(["AAPL250620C00150000"])
        assert "AAPL250620C00150000" in result
        snap = result["AAPL250620C00150000"]
        assert snap.bid_price == 3.0
        assert snap.implied_volatility == 0.25


# ============================================================
# place_options_order
# ============================================================


class TestPlaceOptionsOrder:
    @pytest.mark.asyncio
    async def test_places_order(self) -> None:
        order_resp = {
            "id": "order-123",
            "client_order_id": "test-cid",
            "symbol": "AAPL250620C00150000",
            "side": "buy",
            "type": "limit",
            "qty": "2",
            "filled_qty": "0",
            "filled_avg_price": None,
            "limit_price": "3.50",
            "status": "new",
            "created_at": "2025-06-01T10:00:00Z",
            "asset_class": "us_option",
        }
        client, transport = _make_client(
            responses={
                "POST /v2/orders": _mock_response(json_data=order_resp),
            },
        )
        result = await client.place_options_order(
            symbol="AAPL250620C00150000",
            side=Side.BUY,
            qty=2,
            limit_price_cents=350,
        )
        assert isinstance(result, Order)
        assert result.exchange_order_id == "order-123"
        assert result.contract_id == "AAPL250620C00150000"
        # Verify the request body
        req = transport.requests[0]
        assert req.method == "POST"

    @pytest.mark.asyncio
    async def test_options_order_body_format(self) -> None:
        """Verify that options orders include asset_class=us_option."""
        import json

        client, transport = _make_client(
            responses={
                "POST /v2/orders": _mock_response(
                    json_data={
                        "id": "o-456",
                        "client_order_id": "",
                        "symbol": "TSLA250718P00200000",
                        "side": "sell",
                        "type": "limit",
                        "qty": "1",
                        "filled_qty": "0",
                        "status": "new",
                        "created_at": "2025-06-01T10:00:00Z",
                    },
                ),
            },
        )
        await client.place_options_order(
            symbol="TSLA250718P00200000",
            side=Side.SELL,
            qty=1,
            limit_price_cents=500,
        )
        req = transport.requests[0]
        body = json.loads(req.content)
        assert body["asset_class"] == "us_option"
        assert body["symbol"] == "TSLA250718P00200000"
        assert body["side"] == "sell"
        assert body["limit_price"] == "5.0"
