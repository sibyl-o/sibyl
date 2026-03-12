"""Tests for IBKR schema parsing and contract building."""

from __future__ import annotations

import pytest

from sibyl.exchanges.ibkr.schemas import (
    IBKRContractSpec,
    equity_contract,
    forecastex_contract,
    futures_contract,
    parse_contract_details,
    parse_execution,
    parse_order_status,
    parse_orderbook_data,
    parse_position_data,
    parse_ticker_data,
)
from sibyl.markets.base import ContractType, OrderStatus, Side


class TestPriceConversion:
    """Test dollar/cents conversion for equities and ForecastEx."""

    def test_dollars_to_cents(self):
        from sibyl.exchanges.ibkr.schemas import _dollars_to_cents

        assert _dollars_to_cents(150.50) == 15050
        assert _dollars_to_cents(0.01) == 1

    def test_cents_to_dollars(self):
        from sibyl.exchanges.ibkr.schemas import _cents_to_dollars

        assert _cents_to_dollars(15050) == 150.50

    def test_forecastex_to_cents(self):
        from sibyl.exchanges.ibkr.schemas import _forecastex_to_cents

        assert _forecastex_to_cents(0.50) == 50
        assert _forecastex_to_cents(0.01) == 1
        assert _forecastex_to_cents(0.99) == 99
        # Clamp to 1-99
        assert _forecastex_to_cents(0.001) == 1
        assert _forecastex_to_cents(0.999) == 99

    def test_cents_to_forecastex(self):
        from sibyl.exchanges.ibkr.schemas import _cents_to_forecastex

        assert _cents_to_forecastex(50) == 0.50
        assert _cents_to_forecastex(1) == 0.01


class TestContractSpecs:
    """Test contract spec builders."""

    def test_equity_contract(self):
        spec = equity_contract("AAPL")
        assert spec.symbol == "AAPL"
        assert spec.sec_type == "STK"
        assert spec.exchange == "SMART"
        assert spec.currency == "USD"

    def test_futures_contract(self):
        spec = futures_contract("MBT", "20260320", exchange="CME", multiplier="5")
        assert spec.symbol == "MBT"
        assert spec.sec_type == "FUT"
        assert spec.exchange == "CME"
        assert spec.last_trade_date == "20260320"
        assert spec.multiplier == "5"

    def test_forecastex_contract(self):
        spec = forecastex_contract("FED-RATE-CUT-YES")
        assert spec.symbol == "FED-RATE-CUT-YES"
        assert spec.sec_type == "OPT"
        assert spec.exchange == "FORECASTX"


class TestParseOrderStatus:
    """Test IBKR order status parsing."""

    def test_open_order(self):
        order = parse_order_status(
            order_id="123",
            status_str="Submitted",
            filled=0,
            remaining=10,
            avg_fill_price=0,
            contract_id="AAPL",
            side_str="BUY",
            limit_price=150.00,
        )
        assert order.order_id == "123"
        assert order.status == OrderStatus.OPEN
        assert order.side == Side.BUY
        assert order.price_cents == 15000
        assert order.quantity == 10

    def test_filled_order(self):
        order = parse_order_status(
            order_id="456",
            status_str="Filled",
            filled=5,
            remaining=0,
            avg_fill_price=151.25,
            contract_id="AAPL",
            side_str="SELL",
            limit_price=150.00,
        )
        assert order.status == OrderStatus.FILLED
        assert order.side == Side.SELL
        assert order.filled_quantity == 5
        assert order.avg_fill_price_cents == 15125

    def test_partial_fill(self):
        order = parse_order_status(
            order_id="789",
            status_str="Submitted",
            filled=3,
            remaining=7,
            avg_fill_price=150.50,
            contract_id="AAPL",
            side_str="BUY",
            limit_price=150.00,
        )
        assert order.status == OrderStatus.PARTIAL
        assert order.filled_quantity == 3
        assert order.quantity == 10

    def test_forecastex_price_conversion(self):
        order = parse_order_status(
            order_id="100",
            status_str="Submitted",
            filled=0,
            remaining=5,
            avg_fill_price=0,
            contract_id="FED-RATE",
            side_str="BUY",
            limit_price=0.65,  # 65% probability
            is_forecastex=True,
        )
        assert order.price_cents == 65  # ForecastEx 0.65 → 65 cents

    def test_cancelled(self):
        order = parse_order_status(
            order_id="200",
            status_str="Cancelled",
            filled=0,
            remaining=0,
            avg_fill_price=0,
        )
        assert order.status == OrderStatus.CANCELLED
        # Cancelled with no price: clamped to 1 for Order validation
        assert order.price_cents == 1


class TestParsePositionData:
    """Test IBKR position parsing."""

    def test_long_equity(self):
        pos = parse_position_data("AAPL", position=100, avg_cost=150.50)
        assert pos.contract_id == "AAPL"
        assert pos.side == Side.BUY
        assert pos.quantity == 100
        assert pos.avg_entry_cents == 15050

    def test_short_equity(self):
        pos = parse_position_data("TSLA", position=-50, avg_cost=200.00)
        assert pos.side == Side.SELL
        assert pos.quantity == 50

    def test_forecastex_position(self):
        pos = parse_position_data("FED-RATE", position=10, avg_cost=0.65, is_forecastex=True)
        assert pos.avg_entry_cents == 65


class TestParseOrderbookData:
    """Test IBKR orderbook parsing."""

    def test_equity_book(self):
        book = parse_orderbook_data(
            "AAPL",
            bids=[(150.00, 100), (149.99, 200)],
            asks=[(150.01, 50), (150.02, 150)],
        )
        assert book.contract_id == "AAPL"
        assert len(book.yes_bids) == 2
        assert len(book.yes_asks) == 2
        assert book.best_bid_cents == 15000
        assert book.best_ask_cents == 15001

    def test_forecastex_book(self):
        book = parse_orderbook_data(
            "FED-RATE",
            bids=[(0.60, 10)],
            asks=[(0.65, 5)],
            is_forecastex=True,
        )
        assert book.best_bid_cents == 60
        assert book.best_ask_cents == 65

    def test_empty_book(self):
        book = parse_orderbook_data("AAPL", bids=[], asks=[])
        assert book.best_bid_cents is None


class TestParseTickerData:
    """Test IBKR ticker parsing."""

    def test_equity_ticker(self):
        md = parse_ticker_data(
            "AAPL",
            bid=150.00,
            ask=150.01,
            last=150.005,
            volume=1000000,
        )
        assert md.contract_id == "AAPL"
        assert md.yes_bid_cents == 15000
        assert md.yes_ask_cents == 15001
        assert md.volume_24h == 1000000

    def test_forecastex_ticker(self):
        md = parse_ticker_data(
            "FED-RATE",
            bid=0.60,
            ask=0.65,
            last=0.62,
            volume=500,
            is_forecastex=True,
        )
        assert md.yes_bid_cents == 60
        assert md.yes_ask_cents == 65
        assert md.last_price_cents == 62


class TestParseContractDetails:
    """Test IBKR contract details parsing."""

    def test_equity(self):
        contract = parse_contract_details(
            con_id=265598,
            symbol="AAPL",
            sec_type="STK",
            exchange="SMART",
            long_name="Apple Inc.",
        )
        assert contract.contract_id == "265598"
        assert contract.domain == "equities"
        assert contract.asset_class == "equity"
        assert "Apple" in contract.title

    def test_futures(self):
        contract = parse_contract_details(
            con_id=999,
            symbol="MBT",
            sec_type="FUT",
            exchange="CME",
            expiry="20260320",
        )
        assert contract.domain == "crypto"
        assert contract.contract_type == ContractType.FUTURES
        assert contract.expiry is not None

    def test_forecastex(self):
        contract = parse_contract_details(
            con_id=888,
            symbol="FED-RATE",
            sec_type="OPT",
            exchange="FORECASTEX",
        )
        assert contract.asset_class == "prediction_market"


class TestParseExecution:
    """Test IBKR execution/fill parsing."""

    def test_buy_fill(self):
        fill = parse_execution(
            exec_id="E001",
            order_id=123,
            contract_id="AAPL",
            side_str="BOT",  # IBKR uses BOT/SLD
            price=150.50,
            shares=100,
            commission=1.00,
            exec_time=1709000000.0,
        )
        assert fill.fill_id == "E001"
        assert fill.side == Side.BUY
        assert fill.price_cents == 15050
        assert fill.quantity == 100
        assert fill.fee_cents == 100  # $1.00

    def test_sell_fill(self):
        fill = parse_execution(
            exec_id="E002",
            order_id=456,
            contract_id="TSLA",
            side_str="SLD",
            price=200.00,
            shares=50,
            commission=0.50,
            exec_time=0,
        )
        assert fill.side == Side.SELL
        assert fill.quantity == 50
