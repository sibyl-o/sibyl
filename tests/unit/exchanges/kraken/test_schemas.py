"""Tests for Kraken schema parsing and request building."""

from __future__ import annotations

import pytest

from sibyl.exchanges.kraken.schemas import (
    build_add_order_body,
    parse_contract,
    parse_fill,
    parse_market_data,
    parse_order,
    parse_orderbook,
    parse_position,
)
from sibyl.markets.base import (
    ContractType,
    Order,
    OrderStatus,
    OrderType,
    Side,
)


class TestPriceConversion:
    """Test dollar/cents conversion."""

    def test_dollars_to_cents_integer(self):
        from sibyl.exchanges.kraken.schemas import _dollars_to_cents

        assert _dollars_to_cents("100.00") == 10000
        assert _dollars_to_cents("50000.50") == 5000050

    def test_dollars_to_cents_fractional(self):
        from sibyl.exchanges.kraken.schemas import _dollars_to_cents

        assert _dollars_to_cents("0.01") == 1
        assert _dollars_to_cents("99.99") == 9999

    def test_cents_to_dollars(self):
        from sibyl.exchanges.kraken.schemas import _cents_to_dollars

        assert _cents_to_dollars(10000) == "100.00000000"
        assert _cents_to_dollars(1) == "0.01000000"


class TestBuildAddOrderBody:
    """Test AddOrder request body building."""

    def test_buy_order(self):
        order = Order(
            order_id="test-1",
            contract_id="XXBTZUSD",
            side=Side.BUY,
            price_cents=5000000,  # $50,000
            quantity=1,
        )
        body = build_add_order_body(order, pair="XXBTZUSD")
        assert body["pair"] == "XXBTZUSD"
        assert body["type"] == "buy"
        assert body["ordertype"] == "limit"
        assert body["volume"] == "1"

    def test_sell_order(self):
        order = Order(
            order_id="test-2",
            contract_id="XETHZUSD",
            side=Side.SELL,
            price_cents=300000,  # $3,000
            quantity=5,
        )
        body = build_add_order_body(order, pair="XETHZUSD")
        assert body["type"] == "sell"
        assert body["volume"] == "5"

    def test_yes_side_maps_to_buy(self):
        order = Order(
            order_id="test-3",
            contract_id="XXBTZUSD",
            side=Side.YES,
            price_cents=50,  # prediction market style
            quantity=10,
        )
        body = build_add_order_body(order, pair="XXBTZUSD")
        assert body["type"] == "buy"


class TestParseOrder:
    """Test Kraken order response parsing."""

    def test_open_order(self):
        data = {
            "descr": {
                "pair": "XXBTZUSD",
                "type": "buy",
                "price": "50000.00",
            },
            "status": "open",
            "vol": "2",
            "vol_exec": "0",
            "price": "0",
        }
        order = parse_order("TXID-001", data)
        assert order.order_id == "TXID-001"
        assert order.contract_id == "XXBTZUSD"
        assert order.side == Side.BUY
        assert order.status == OrderStatus.OPEN
        assert order.quantity == 2
        assert order.filled_quantity == 0
        assert order.exchange_order_id == "TXID-001"

    def test_filled_order(self):
        data = {
            "descr": {"pair": "XETHZUSD", "type": "sell", "price": "3000.00"},
            "status": "closed",
            "vol": "5",
            "vol_exec": "5",
            "price": "3001.50",
        }
        order = parse_order("TXID-002", data)
        assert order.status == OrderStatus.FILLED
        assert order.filled_quantity == 5

    def test_partial_fill(self):
        data = {
            "descr": {"pair": "XXBTZUSD", "type": "buy", "price": "50000.00"},
            "status": "open",
            "vol": "10",
            "vol_exec": "3",
            "price": "50000.00",
        }
        order = parse_order("TXID-003", data)
        assert order.status == OrderStatus.PARTIAL
        assert order.filled_quantity == 3
        assert order.quantity == 10

    def test_cancelled_order(self):
        data = {
            "descr": {"pair": "XXBTZUSD", "type": "buy", "price": "49000.00"},
            "status": "canceled",
            "vol": "1",
            "vol_exec": "0",
            "price": "0",
        }
        order = parse_order("TXID-004", data)
        assert order.status == OrderStatus.CANCELLED

    def test_strategy_preserved(self):
        data = {
            "descr": {"pair": "XXBTZUSD", "type": "buy", "price": "50000.00"},
            "status": "open",
            "vol": "1",
            "vol_exec": "0",
            "price": "0",
        }
        order = parse_order("TXID-005", data, strategy="directional")
        assert order.strategy == "directional"


class TestParsePosition:
    """Test Kraken position parsing."""

    def test_buy_position(self):
        pos = parse_position(
            "XXBTZUSD",
            {
                "type": "buy",
                "vol": "2",
                "cost": "100000.00",  # $100,000 total
            },
        )
        assert pos.contract_id == "XXBTZUSD"
        assert pos.side == Side.BUY
        assert pos.quantity == 2
        assert pos.avg_entry_cents == 5000000  # $50,000

    def test_sell_position(self):
        pos = parse_position(
            "XETHZUSD",
            {
                "type": "sell",
                "vol": "10",
                "cost": "30000.00",
            },
        )
        assert pos.side == Side.SELL
        assert pos.quantity == 10


class TestParseOrderbook:
    """Test Kraken orderbook parsing."""

    def test_basic_book(self):
        book_data = {
            "bids": [
                ["50000.00", "1.5", 1709000000],
                ["49999.00", "2.0", 1709000001],
            ],
            "asks": [
                ["50001.00", "0.8", 1709000000],
                ["50002.00", "1.2", 1709000001],
            ],
        }
        book = parse_orderbook("XXBTZUSD", book_data)
        assert book.contract_id == "XXBTZUSD"
        assert len(book.yes_bids) == 2
        assert len(book.yes_asks) == 2
        assert book.best_bid_cents == 5000000
        assert book.best_ask_cents == 5000100

    def test_empty_book(self):
        book = parse_orderbook("XXBTZUSD", {})
        assert book.yes_bids == []
        assert book.yes_asks == []
        assert book.best_bid_cents is None


class TestParseMarketData:
    """Test Kraken ticker data parsing."""

    def test_ticker(self):
        ticker = {
            "a": ["50001.00", "1", "1.000"],  # ask
            "b": ["50000.00", "1", "1.000"],  # bid
            "c": ["50000.50", "0.1"],  # last trade
            "v": ["100", "500"],  # volume [today, 24h]
        }
        md = parse_market_data("XXBTZUSD", ticker)
        assert md.contract_id == "XXBTZUSD"
        assert md.last_price_cents == 5000050
        assert md.yes_bid_cents == 5000000
        assert md.yes_ask_cents == 5000100
        assert md.volume_24h == 500

    def test_empty_ticker(self):
        md = parse_market_data("XXBTZUSD", {})
        assert md.last_price_cents == 0
        assert md.volume_24h == 0


class TestParseContract:
    """Test Kraken asset pair parsing."""

    def test_btc_usd(self):
        pair_data = {"base": "XXBT", "quote": "ZUSD"}
        contract = parse_contract("XXBTZUSD", pair_data)
        assert contract.contract_id == "XXBTZUSD"
        assert contract.domain == "crypto"
        assert contract.asset_class == "crypto_spot"
        assert contract.contract_type == ContractType.CUSTOM

    def test_eth_usd(self):
        pair_data = {"base": "XETH", "quote": "ZUSD"}
        contract = parse_contract("XETHZUSD", pair_data)
        assert "XETH" in contract.title


class TestParseFill:
    """Test Kraken trade/fill parsing."""

    def test_buy_fill(self):
        trade = {
            "ordertxid": "ORDER-001",
            "pair": "XXBTZUSD",
            "type": "buy",
            "price": "50000.00",
            "vol": "1",
            "fee": "130.00",  # $130 fee
            "time": 1709000000.0,
        }
        fill = parse_fill("TRADE-001", trade)
        assert fill.fill_id == "TRADE-001"
        assert fill.order_id == "ORDER-001"
        assert fill.side == Side.BUY
        assert fill.price_cents == 5000000
        assert fill.quantity == 1
        assert fill.fee_cents == 13000

    def test_sell_fill(self):
        trade = {
            "ordertxid": "ORDER-002",
            "pair": "XETHZUSD",
            "type": "sell",
            "price": "3000.00",
            "vol": "5",
            "fee": "39.00",
            "time": 1709000100.0,
        }
        fill = parse_fill("TRADE-002", trade)
        assert fill.side == Side.SELL
        assert fill.contract_id == "XETHZUSD"
        assert fill.quantity == 5
