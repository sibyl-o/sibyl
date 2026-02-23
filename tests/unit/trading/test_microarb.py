"""Tests for IntraMarketMicroArbStrategy."""

import asyncio

import pytest

from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Side
from sibyl.trading.microarb import IntraMarketMicroArbStrategy, MicroArbConfig


def _book(yes_ask: int, yes_bid: int, depth: int = 50) -> OrderBook:
    """Create an order book with specified YES ask and bid.

    NO ask is derived: NO_ask = 100 - YES_bid.
    """
    return OrderBook(
        contract_id="TEST",
        yes_asks=[OrderBookLevel(price_cents=yes_ask, quantity=depth)],
        yes_bids=[OrderBookLevel(price_cents=yes_bid, quantity=depth)],
    )


def _market_data(yes_ask: int) -> MarketData:
    return MarketData(
        contract_id="TEST",
        last_price_cents=yes_ask,
        yes_ask_cents=yes_ask,
        yes_bid_cents=yes_ask - 2,
        volume_24h=100,
        open_interest=500,
    )


class TestMicroArbConfig:
    def test_defaults(self):
        cfg = MicroArbConfig()
        assert cfg.min_arb_edge_cents == 2
        assert cfg.max_contracts_per_arb == 20

    def test_invalid_min_edge(self):
        with pytest.raises(ValueError, match="min_arb_edge_cents"):
            MicroArbConfig(min_arb_edge_cents=-1)


class TestMicroArbStrategy:
    @pytest.fixture
    def strategy(self):
        return IntraMarketMicroArbStrategy(
            config=MicroArbConfig(
                min_arb_edge_cents=2,
                max_contracts_per_arb=20,
                fee_per_contract_cents=1,
            )
        )

    def test_name(self, strategy):
        assert strategy.name == "microarb"

    def test_arb_detected(self, strategy):
        """Crossed book: YES ask 45, YES bid 60 -> NO ask = 40.
        Total: 45 + 40 + 2 = 87 < 100 -> edge 13.
        """
        book = _book(yes_ask=45, yes_bid=60)
        md = _market_data(45)
        signals = asyncio.run(strategy.on_market_data("TEST", md, book))
        assert len(signals) == 2
        sides = {s.side for s in signals}
        assert Side.YES in sides
        assert Side.NO in sides

    def test_no_arb_when_spread_too_wide(self, strategy):
        """YES ask 55, YES bid 40 -> NO ask = 60.
        Total: 55 + 60 + 2 = 117 > 100 -> no arb.
        """
        book = _book(yes_ask=55, yes_bid=40)
        md = _market_data(55)
        signals = asyncio.run(strategy.on_market_data("TEST", md, book))
        assert len(signals) == 0

    def test_no_arb_below_min_edge(self, strategy):
        """YES ask 49, YES bid 50 -> NO ask = 50.
        Total: 49 + 50 + 2 = 101 > 100 -> no arb.
        """
        book = _book(yes_ask=49, yes_bid=50)
        md = _market_data(49)
        signals = asyncio.run(strategy.on_market_data("TEST", md, book))
        assert len(signals) == 0

    def test_no_book_no_signals(self, strategy):
        """Without order book, cannot detect arb."""
        md = _market_data(50)
        signals = asyncio.run(strategy.on_market_data("TEST", md, None))
        assert len(signals) == 0

    def test_quantity_capped(self, strategy):
        """Quantity should not exceed max_contracts_per_arb."""
        book = _book(yes_ask=40, yes_bid=65, depth=100)
        md = _market_data(40)
        signals = asyncio.run(strategy.on_market_data("TEST", md, book))
        for s in signals:
            assert s.quantity <= 20

    def test_signal_metadata_has_arb_edge(self, strategy):
        """Signals should include arb_edge_cents in metadata."""
        book = _book(yes_ask=45, yes_bid=60)
        md = _market_data(45)
        signals = asyncio.run(strategy.on_market_data("TEST", md, book))
        assert len(signals) == 2
        for s in signals:
            assert "arb_edge_cents" in s.metadata

    def test_edge_calculation_correct(self, strategy):
        """Verify edge = 100 - yes_ask - no_ask - 2*fee."""
        # YES ask=45, YES bid=60 -> NO ask=40, fee=1 per side
        # edge = 100 - 45 - 40 - 2 = 13
        book = _book(yes_ask=45, yes_bid=60)
        md = _market_data(45)
        signals = asyncio.run(strategy.on_market_data("TEST", md, book))
        assert signals[0].edge_cents == 13

    def test_empty_book(self, strategy):
        """Empty book (no asks/bids) should return no signals."""
        book = OrderBook(contract_id="TEST")
        md = _market_data(50)
        signals = asyncio.run(strategy.on_market_data("TEST", md, book))
        assert len(signals) == 0
