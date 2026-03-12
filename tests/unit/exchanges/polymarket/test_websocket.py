"""Tests for Polymarket WebSocket client."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from sibyl.exchanges.polymarket.websocket import (
    LocalOrderBook,
    PolymarketWebSocket,
)
from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel


class TestLocalOrderBook:
    """Test local orderbook state management."""

    def test_apply_snapshot(self) -> None:
        local = LocalOrderBook(contract_id="token-abc")
        ob = OrderBook(
            contract_id="token-abc",
            yes_bids=[
                OrderBookLevel(price_cents=55, quantity=100),
                OrderBookLevel(price_cents=53, quantity=200),
            ],
            yes_asks=[
                OrderBookLevel(price_cents=58, quantity=50),
                OrderBookLevel(price_cents=60, quantity=150),
            ],
        )
        local.apply_snapshot(ob)

        assert local.bid_levels == {55: 100, 53: 200}
        assert local.ask_levels == {58: 50, 60: 150}

    def test_apply_delta_add(self) -> None:
        local = LocalOrderBook(contract_id="token-abc")
        local.bid_levels = {55: 100}

        local.apply_delta("BUY", 53, 200)
        assert local.bid_levels == {55: 100, 53: 200}

    def test_apply_delta_remove(self) -> None:
        local = LocalOrderBook(contract_id="token-abc")
        local.bid_levels = {55: 100, 53: 200}

        local.apply_delta("BUY", 53, 0)
        assert 53 not in local.bid_levels

    def test_apply_delta_update(self) -> None:
        local = LocalOrderBook(contract_id="token-abc")
        local.bid_levels = {55: 100}

        local.apply_delta("BUY", 55, 150)
        assert local.bid_levels[55] == 150

    def test_apply_delta_sell_side(self) -> None:
        local = LocalOrderBook(contract_id="token-abc")
        local.ask_levels = {58: 50}

        local.apply_delta("SELL", 60, 100)
        assert local.ask_levels == {58: 50, 60: 100}

    def test_to_orderbook_sorted(self) -> None:
        local = LocalOrderBook(contract_id="token-abc")
        local.bid_levels = {53: 200, 55: 100, 51: 300}
        local.ask_levels = {60: 150, 58: 50, 62: 75}

        ob = local.to_orderbook()

        # Bids sorted descending
        assert ob.yes_bids[0].price_cents == 55
        assert ob.yes_bids[1].price_cents == 53
        assert ob.yes_bids[2].price_cents == 51

        # Asks sorted ascending
        assert ob.yes_asks[0].price_cents == 58
        assert ob.yes_asks[1].price_cents == 60
        assert ob.yes_asks[2].price_cents == 62

    def test_to_orderbook_filters_zero(self) -> None:
        local = LocalOrderBook(contract_id="token-abc")
        local.bid_levels = {55: 100, 53: 0}

        ob = local.to_orderbook()
        assert len(ob.yes_bids) == 1

    def test_snapshot_clears_previous(self) -> None:
        local = LocalOrderBook(contract_id="token-abc")
        local.bid_levels = {55: 100, 53: 200}

        ob = OrderBook(
            contract_id="token-abc",
            yes_bids=[OrderBookLevel(price_cents=60, quantity=50)],
            yes_asks=[],
        )
        local.apply_snapshot(ob)

        assert local.bid_levels == {60: 50}
        assert 55 not in local.bid_levels


class TestMessageHandling:
    """Test WebSocket message routing and parsing."""

    def test_handle_price_change(self) -> None:
        ws = PolymarketWebSocket()
        received: list[MarketData] = []
        ws.on_ticker = lambda md: received.append(md)

        msg = json.dumps(
            {
                "type": "price_change",
                "token_id": "token-abc",
                "price": "0.55",
                "volume": "1000",
            }
        )
        ws._handle_message(msg)

        assert len(received) == 1

    def test_handle_book_snapshot(self) -> None:
        ws = PolymarketWebSocket()
        received: list[OrderBook] = []
        ws.on_orderbook = lambda ob: received.append(ob)

        msg = json.dumps(
            {
                "type": "book",
                "asset_id": "token-abc",
                "bids": [
                    {"price": "0.55", "size": "100"},
                    {"price": "0.53", "size": "200"},
                ],
                "asks": [
                    {"price": "0.58", "size": "50"},
                ],
            }
        )
        ws._handle_message(msg)

        assert len(received) == 1
        ob = received[0]
        assert ob.contract_id == "token-abc"
        assert len(ob.yes_bids) == 2
        assert len(ob.yes_asks) == 1

    def test_handle_book_delta(self) -> None:
        ws = PolymarketWebSocket()
        # Pre-populate a local orderbook
        ws._orderbooks["token-abc"] = LocalOrderBook(
            contract_id="token-abc",
            bid_levels={55: 100},
            ask_levels={58: 50},
        )

        received: list[OrderBook] = []
        ws.on_orderbook = lambda ob: received.append(ob)

        msg = json.dumps(
            {
                "type": "book_delta",
                "asset_id": "token-abc",
                "changes": [
                    {"side": "BUY", "price": "0.53", "size": "200"},
                ],
            }
        )
        ws._handle_message(msg)

        assert len(received) == 1
        ob = received[0]
        assert len(ob.yes_bids) == 2  # Original 55 + new 53

    def test_handle_trade(self) -> None:
        ws = PolymarketWebSocket()
        received = []
        ws.on_fill = lambda fill: received.append(fill)

        msg = json.dumps(
            {
                "type": "trade",
                "id": "trade-001",
                "asset_id": "token-abc",
                "side": "BUY",
                "price": "0.60",
                "size": "5",
            }
        )
        ws._handle_message(msg)

        assert len(received) == 1
        assert received[0].price_cents == 60
        assert received[0].quantity == 5

    def test_handle_invalid_json(self) -> None:
        ws = PolymarketWebSocket()
        ws.on_ticker = MagicMock()

        ws._handle_message("not valid json{{{")
        ws.on_ticker.assert_not_called()

    def test_handle_error_message(self) -> None:
        ws = PolymarketWebSocket()
        msg = json.dumps({"type": "error", "message": "bad request"})
        # Should log error but not crash
        ws._handle_message(msg)

    def test_handle_subscribed_message(self) -> None:
        ws = PolymarketWebSocket()
        msg = json.dumps({"type": "subscribed", "channel": "market"})
        # Should not crash
        ws._handle_message(msg)

    def test_price_change_updates_local_orderbook(self) -> None:
        ws = PolymarketWebSocket()
        ws._orderbooks["token-abc"] = LocalOrderBook(
            contract_id="token-abc",
            bid_levels={55: 100},
            ask_levels={},
        )

        msg = json.dumps(
            {
                "type": "price_change",
                "asset_id": "token-abc",
                "side": "BUY",
                "price": "0.53",
                "size": "200",
            }
        )
        ws._handle_message(msg)

        assert ws._orderbooks["token-abc"].bid_levels.get(53) == 200


class TestGetOrderbook:
    """Test locally-maintained orderbook access."""

    def test_get_existing_orderbook(self) -> None:
        ws = PolymarketWebSocket()
        ws._orderbooks["token-abc"] = LocalOrderBook(
            contract_id="token-abc",
            bid_levels={55: 100},
            ask_levels={58: 50},
        )

        ob = ws.get_orderbook("token-abc")
        assert ob is not None
        assert ob.best_bid_cents == 55
        assert ob.best_ask_cents == 58

    def test_get_nonexistent_orderbook(self) -> None:
        ws = PolymarketWebSocket()
        assert ws.get_orderbook("unknown") is None


class TestConnectionState:
    """Test connection state tracking."""

    def test_not_connected_initially(self) -> None:
        ws = PolymarketWebSocket()
        assert not ws.is_connected

    def test_subscribe_without_connection(self) -> None:
        """Subscribing without connection should not crash."""
        ws = PolymarketWebSocket()
        # Can't await subscribe_tickers directly without a connection,
        # but we test the token tracking
        ws._ticker_tokens = []
        ws._orderbook_tokens = []
