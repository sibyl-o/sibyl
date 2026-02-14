"""Tests for Polymarket response schema parsers."""

from __future__ import annotations

import pytest

from sibyl.exchanges.polymarket.schemas import (
    _cents_to_dollars,
    _dollars_to_cents,
    build_batch_create_body,
    build_create_order_body,
    parse_contract,
    parse_fill,
    parse_market_data,
    parse_order,
    parse_orderbook,
    parse_position,
)
from sibyl.markets.base import Order, OrderStatus, OrderType, Side


class TestDollarsCentsConversion:
    """Test price conversion between Polymarket dollars and Sibyl cents."""

    def test_dollars_to_cents_typical(self) -> None:
        assert _dollars_to_cents(0.55) == 55
        assert _dollars_to_cents(0.01) == 1
        assert _dollars_to_cents(0.99) == 99

    def test_dollars_to_cents_string(self) -> None:
        assert _dollars_to_cents("0.65") == 65

    def test_dollars_to_cents_zero(self) -> None:
        assert _dollars_to_cents(0.0) == 0

    def test_dollars_to_cents_one(self) -> None:
        assert _dollars_to_cents(1.0) == 100

    def test_dollars_to_cents_clamps(self) -> None:
        assert _dollars_to_cents(1.5) == 100
        assert _dollars_to_cents(-0.1) == 0

    def test_dollars_to_cents_rounding(self) -> None:
        assert _dollars_to_cents(0.555) == 56  # rounds up
        assert _dollars_to_cents(0.554) == 55  # rounds down

    def test_dollars_to_cents_invalid(self) -> None:
        assert _dollars_to_cents("invalid") == 0

    def test_cents_to_dollars(self) -> None:
        assert _cents_to_dollars(55) == "0.55"
        assert _cents_to_dollars(1) == "0.01"
        assert _cents_to_dollars(99) == "0.99"

    def test_cents_to_dollars_zero(self) -> None:
        assert _cents_to_dollars(0) == "0.00"


class TestParseOrder:
    """Test Polymarket order JSON → Order dataclass."""

    def test_basic_buy_order(self) -> None:
        data = {
            "id": "order-123",
            "asset_id": "token-abc",
            "side": "BUY",
            "price": "0.60",
            "original_size": "10",
            "size_matched": "0",
            "status": "live",
        }
        order = parse_order(data)
        assert order.order_id == "order-123"
        assert order.contract_id == "token-abc"
        assert order.side == Side.YES
        assert order.price_cents == 60
        assert order.quantity == 10
        assert order.filled_quantity == 0
        assert order.status == OrderStatus.OPEN

    def test_sell_order_maps_to_no(self) -> None:
        data = {
            "id": "order-456",
            "asset_id": "token-xyz",
            "side": "SELL",
            "price": "0.40",
            "original_size": "5",
            "size_matched": "0",
            "status": "live",
        }
        order = parse_order(data)
        assert order.side == Side.NO
        assert order.price_cents == 40

    def test_matched_order(self) -> None:
        data = {
            "id": "order-789",
            "asset_id": "token-abc",
            "side": "BUY",
            "price": "0.55",
            "original_size": "10",
            "size_matched": "10",
            "status": "matched",
        }
        order = parse_order(data)
        assert order.status == OrderStatus.FILLED
        assert order.filled_quantity == 10

    def test_partial_fill(self) -> None:
        data = {
            "id": "order-partial",
            "asset_id": "token-abc",
            "side": "BUY",
            "price": "0.55",
            "original_size": "10",
            "size_matched": "3",
            "status": "live",
        }
        order = parse_order(data)
        assert order.status == OrderStatus.PARTIAL
        assert order.filled_quantity == 3

    def test_cancelled_order(self) -> None:
        data = {
            "id": "order-cancel",
            "asset_id": "token-abc",
            "side": "BUY",
            "price": "0.50",
            "original_size": "5",
            "size_matched": "0",
            "status": "unmatched",
        }
        order = parse_order(data)
        assert order.status == OrderStatus.CANCELLED


class TestParseFill:
    """Test Polymarket fill/trade JSON → Fill dataclass."""

    def test_basic_fill(self) -> None:
        data = {
            "id": "fill-001",
            "order_id": "order-123",
            "asset_id": "token-abc",
            "side": "BUY",
            "price": "0.60",
            "size": "5",
            "fee": "0.02",
        }
        fill = parse_fill(data)
        assert fill.fill_id == "fill-001"
        assert fill.order_id == "order-123"
        assert fill.contract_id == "token-abc"
        assert fill.side == Side.YES
        assert fill.price_cents == 60
        assert fill.quantity == 5
        assert fill.fee_cents == 2

    def test_sell_fill(self) -> None:
        data = {
            "id": "fill-002",
            "order_id": "order-456",
            "asset_id": "token-xyz",
            "side": "SELL",
            "price": "0.45",
            "size": "10",
        }
        fill = parse_fill(data)
        assert fill.side == Side.NO
        assert fill.price_cents == 45
        assert fill.quantity == 10


class TestParsePosition:
    """Test Polymarket position JSON → Position dataclass."""

    def test_basic_position(self) -> None:
        data = {
            "asset_id": "token-abc",
            "side": "BUY",
            "size": "20",
            "avg_price": "0.55",
        }
        pos = parse_position(data)
        assert pos.contract_id == "token-abc"
        assert pos.side == Side.YES
        assert pos.quantity == 20
        assert pos.avg_entry_cents == 55


class TestParseOrderbook:
    """Test Polymarket orderbook JSON → OrderBook dataclass."""

    def test_basic_orderbook(self) -> None:
        data = {
            "bids": [
                {"price": "0.55", "size": "100"},
                {"price": "0.53", "size": "200"},
            ],
            "asks": [
                {"price": "0.58", "size": "50"},
                {"price": "0.60", "size": "150"},
            ],
        }
        ob = parse_orderbook(data, "token-abc")
        assert ob.contract_id == "token-abc"

        # Bids sorted descending
        assert len(ob.yes_bids) == 2
        assert ob.yes_bids[0].price_cents == 55
        assert ob.yes_bids[1].price_cents == 53

        # Asks sorted ascending
        assert len(ob.yes_asks) == 2
        assert ob.yes_asks[0].price_cents == 58
        assert ob.yes_asks[1].price_cents == 60

    def test_orderbook_best_bid_ask(self) -> None:
        data = {
            "bids": [{"price": "0.55", "size": "100"}],
            "asks": [{"price": "0.58", "size": "50"}],
        }
        ob = parse_orderbook(data, "token-abc")
        assert ob.best_bid_cents == 55
        assert ob.best_ask_cents == 58
        assert ob.spread_cents == 3

    def test_empty_orderbook(self) -> None:
        data = {"bids": [], "asks": []}
        ob = parse_orderbook(data, "token-abc")
        assert len(ob.yes_bids) == 0
        assert len(ob.yes_asks) == 0

    def test_zero_size_levels_filtered(self) -> None:
        data = {
            "bids": [
                {"price": "0.55", "size": "100"},
                {"price": "0.53", "size": "0"},
            ],
            "asks": [],
        }
        ob = parse_orderbook(data, "token-abc")
        assert len(ob.yes_bids) == 1


class TestParseMarketData:
    """Test Polymarket market data → MarketData dataclass."""

    def test_basic_market_data(self) -> None:
        data = {
            "token_id": "token-abc",
            "last_trade_price": "0.55",
            "best_bid": "0.53",
            "best_ask": "0.57",
            "volume": "10000",
            "open_interest": "5000",
        }
        md = parse_market_data(data)
        assert md.contract_id == "token-abc"
        assert md.last_price_cents == 55
        assert md.yes_bid_cents == 53
        assert md.yes_ask_cents == 57
        assert md.volume_24h == 10000
        assert md.open_interest == 5000


class TestParseContract:
    """Test Polymarket contract/market JSON → Contract dataclass."""

    def test_basic_contract(self) -> None:
        data = {
            "condition_id": "cond-123",
            "question": "Will BTC hit 100k?",
            "active": True,
            "last_trade_price": "0.45",
            "volume": "50000",
        }
        contract = parse_contract(data)
        assert contract.contract_id == "cond-123"
        assert contract.title == "Will BTC hit 100k?"
        assert contract.is_active is True
        assert contract.last_price_cents == 45
        assert contract.volume == 50000


class TestBuildOrderBody:
    """Test Order → Polymarket request body conversion."""

    def test_build_buy_order(self) -> None:
        order = Order(
            order_id="my-order-1",
            contract_id="token-abc",
            side=Side.YES,
            price_cents=60,
            quantity=10,
        )
        body = build_create_order_body(order)
        assert body["tokenID"] == "token-abc"
        assert body["price"] == "0.60"
        assert body["size"] == "10"
        assert body["side"] == "BUY"

    def test_build_sell_order(self) -> None:
        order = Order(
            order_id="my-order-2",
            contract_id="token-xyz",
            side=Side.NO,
            price_cents=40,
            quantity=5,
        )
        body = build_create_order_body(order)
        assert body["side"] == "SELL"
        assert body["price"] == "0.40"

    def test_build_batch(self) -> None:
        orders = [
            Order(order_id="o1", contract_id="t1", side=Side.YES, price_cents=55, quantity=10),
            Order(order_id="o2", contract_id="t2", side=Side.NO, price_cents=45, quantity=5),
        ]
        batch = build_batch_create_body(orders)
        assert len(batch) == 2
        assert batch[0]["side"] == "BUY"
        assert batch[1]["side"] == "SELL"
