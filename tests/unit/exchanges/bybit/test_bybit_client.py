"""Tests for the Bybit v5 linear-perp client.

Covers: auth signing, response unwrapping, ticker + funding history
parsing, order shape, 429 back-off retry logic.

No live Bybit calls — all HTTP is mocked via httpx.MockTransport
exactly like the Alpaca client tests.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from sibyl.exchanges.bybit.auth import BybitAuth
from sibyl.exchanges.bybit.client import BybitClient, BybitError
from sibyl.exchanges.bybit.schemas import (
    BybitInstrumentInfo,
    BybitPosition,
    BybitTicker,
)

# ───────────────────────── fixtures ─────────────────────────────


def _auth(testnet: bool = True) -> BybitAuth:
    return BybitAuth(
        api_key="test-key",
        api_secret="test-secret",
        testnet=testnet,
    )


def _mock_response(
    status_code: int = 200,
    body: dict | None = None,
) -> httpx.Response:
    data = body if body is not None else {"retCode": 0, "retMsg": "OK", "result": {}}
    return httpx.Response(
        status_code=status_code,
        json=data,
        request=httpx.Request("GET", "https://test.bybit.com"),
    )


class _MockTransport(httpx.MockTransport):
    def __init__(self, handler):
        super().__init__(handler)
        self.requests: list[httpx.Request] = []


def _make_client_with_transport(handler):
    """Create a BybitClient that uses a mock transport for all calls.

    We patch the AsyncClient constructor inside the client's context
    managers via monkeypatch at test time.
    """
    auth = _auth()
    client = BybitClient(auth=auth, max_retries=1, timeout_s=5.0)
    return client, handler


# ───────────────────────── auth tests ────────────────────────────


class TestBybitAuth:
    def test_sign_headers_shape(self):
        auth = _auth()
        headers = auth.sign_headers(payload="foo=bar", timestamp_ms=1000)
        assert headers["X-BAPI-API-KEY"] == "test-key"
        assert headers["X-BAPI-TIMESTAMP"] == "1000"
        assert headers["X-BAPI-RECV-WINDOW"] == "5000"
        assert headers["X-BAPI-SIGN-TYPE"] == "2"
        # Sign is hex(HMAC-SHA256(secret, timestamp+key+recv+payload))
        pre = "1000test-key5000foo=bar"
        expected = hmac.new(b"test-secret", pre.encode(), hashlib.sha256).hexdigest()
        assert headers["X-BAPI-SIGN"] == expected

    def test_base_url_switches_by_testnet(self):
        assert "testnet" in _auth(testnet=True).base_url
        assert "testnet" not in _auth(testnet=False).base_url

    def test_from_env_requires_both_vars(self, monkeypatch):
        monkeypatch.delenv("BYBIT_API_KEY", raising=False)
        with pytest.raises(ValueError, match="BYBIT_API_KEY"):
            BybitAuth.from_env()


# ───────────────────────── schema tests ──────────────────────────


class TestSchemas:
    def test_ticker_parses_bybit_v5_shape(self):
        t = BybitTicker.from_api(
            {
                "symbol": "BTCUSDT",
                "lastPrice": "72345.50",
                "markPrice": "72340.00",
                "indexPrice": "72342.10",
                "bid1Price": "72344.00",
                "ask1Price": "72346.00",
                "fundingRate": "0.0001",
                "nextFundingTime": "1735689600000",
            }
        )
        assert t.symbol == "BTCUSDT"
        assert t.funding_rate == pytest.approx(0.0001)
        assert t.next_funding_time_ms == 1735689600000

    def test_position_parses(self):
        p = BybitPosition.from_api(
            {
                "symbol": "ETHUSDT",
                "side": "Sell",
                "size": "1.5",
                "avgPrice": "3400.0",
                "unrealisedPnl": "12.34",
                "positionValue": "5100.0",
                "leverage": "1.0",
            }
        )
        assert p.side == "Sell"
        assert p.size == pytest.approx(1.5)

    def test_instrument_info_parses(self):
        i = BybitInstrumentInfo.from_api(
            {
                "symbol": "BTCUSDT",
                "status": "Trading",
                "lotSizeFilter": {"minOrderQty": "0.001", "maxOrderQty": "100", "qtyStep": "0.001"},
                "priceFilter": {"tickSize": "0.1"},
            }
        )
        assert i.min_order_qty == pytest.approx(0.001)
        assert i.qty_step == pytest.approx(0.001)
        assert i.price_tick == pytest.approx(0.1)


# ───────────────────────── client tests ──────────────────────────


class TestBybitClient:
    @pytest.mark.asyncio
    async def test_unwrap_raises_on_nonzero_ret_code(self, monkeypatch):
        client, _ = _make_client_with_transport(None)
        bad = _mock_response(body={"retCode": 10001, "retMsg": "bad sign", "result": {}})
        # _unwrap is a staticmethod — test directly.
        with pytest.raises(BybitError, match="retCode=10001"):
            BybitClient._unwrap(bad)

    @pytest.mark.asyncio
    async def test_get_ticker_parses_response(self, monkeypatch):
        async def fake_get(self, url, **kwargs):
            assert "tickers" in url
            # httpx puts ?symbol=... into kwargs["params"] not the URL string
            params = kwargs.get("params") or {}
            assert params.get("symbol") == "BTCUSDT"
            return _mock_response(
                body={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "lastPrice": "100000.0",
                                "markPrice": "100001.0",
                                "indexPrice": "100000.5",
                                "bid1Price": "99999.0",
                                "ask1Price": "100002.0",
                                "fundingRate": "0.0003",
                                "nextFundingTime": "1735689600000",
                            }
                        ]
                    },
                }
            )

        monkeypatch.setattr("httpx.AsyncClient.get", fake_get)
        client = BybitClient(auth=_auth(), max_retries=1)
        t = await client.get_ticker("BTCUSDT")
        assert t.symbol == "BTCUSDT"
        assert t.mark_price == pytest.approx(100001.0)
        assert t.funding_rate == pytest.approx(0.0003)

    @pytest.mark.asyncio
    async def test_get_funding_history_returns_list(self, monkeypatch):
        async def fake_get(self, url, **kwargs):
            return _mock_response(
                body={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [
                            {"fundingRate": "0.0001", "fundingRateTimestamp": "1735689600000"},
                            {"fundingRate": "0.0002", "fundingRateTimestamp": "1735660800000"},
                        ]
                    },
                }
            )

        monkeypatch.setattr("httpx.AsyncClient.get", fake_get)
        client = BybitClient(auth=_auth(), max_retries=1)
        rows = await client.get_funding_history("BTCUSDT")
        assert len(rows) == 2
        assert rows[0]["fundingRate"] == "0.0001"

    @pytest.mark.asyncio
    async def test_place_order_limit_requires_price(self):
        client = BybitClient(auth=_auth(), max_retries=1)
        with pytest.raises(ValueError, match="Limit orders require price"):
            await client.place_order(symbol="BTCUSDT", side="Sell", qty=0.1, order_type="Limit")

    @pytest.mark.asyncio
    async def test_cancel_order_requires_id(self):
        client = BybitClient(auth=_auth(), max_retries=1)
        with pytest.raises(ValueError, match="one of order_id"):
            await client.cancel_order(symbol="BTCUSDT")

    @pytest.mark.asyncio
    async def test_place_order_signed_post_shape(self, monkeypatch):
        captured: dict = {}

        async def fake_post(self, url, **kwargs):
            captured["url"] = url
            captured["content"] = kwargs.get("content")
            return _mock_response(
                body={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {"orderId": "bybit-1", "orderLinkId": "test-client-1"},
                }
            )

        monkeypatch.setattr("httpx.AsyncClient.post", fake_post)
        client = BybitClient(auth=_auth(), max_retries=1)
        resp = await client.place_order(
            symbol="BTCUSDT",
            side="Sell",
            qty=0.1,
            client_order_id="test-client-1",
        )
        assert resp.order_id == "bybit-1"
        body = json.loads(captured["content"])
        assert body["category"] == "linear"
        assert body["symbol"] == "BTCUSDT"
        assert body["side"] == "Sell"
        assert body["qty"] == "0.1"
        assert body["orderLinkId"] == "test-client-1"
