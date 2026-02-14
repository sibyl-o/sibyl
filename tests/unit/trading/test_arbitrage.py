"""Tests for cross-market arbitrage strategy."""

from __future__ import annotations

import pytest

from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Side
from sibyl.trading.arbitrage import ArbitrageConfig, ArbitrageStrategy, ContractPair


# ============================================================
# Helpers
# ============================================================


def _market_data(
    contract_id: str = "TEST-01",
    yes_bid: int = 48,
    yes_ask: int = 52,
    last: int = 50,
) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=last,
        yes_bid_cents=yes_bid,
        yes_ask_cents=yes_ask,
        volume_24h=1000,
        open_interest=500,
    )


def _orderbook(
    contract_id: str = "TEST-01",
    best_bid: int = 48,
    best_ask: int = 52,
    quantity: int = 100,
) -> OrderBook:
    return OrderBook(
        contract_id=contract_id,
        yes_bids=[OrderBookLevel(price_cents=best_bid, quantity=quantity)],
        yes_asks=[OrderBookLevel(price_cents=best_ask, quantity=quantity)],
    )


# ============================================================
# ContractPair properties
# ============================================================


class TestContractPair:
    def test_combined_cost(self):
        pair = ContractPair(
            contract_id="TEST", yes_price_cents=47, no_price_cents=48
        )
        assert pair.combined_cost == 95

    def test_edge_positive(self):
        """5c arb: YES@47 + NO@48 = 95c, edge = 5c."""
        pair = ContractPair(
            contract_id="TEST", yes_price_cents=47, no_price_cents=48
        )
        assert pair.edge_cents == 5

    def test_edge_zero(self):
        """No arb: YES@50 + NO@50 = 100c."""
        pair = ContractPair(
            contract_id="TEST", yes_price_cents=50, no_price_cents=50
        )
        assert pair.edge_cents == 0

    def test_edge_negative(self):
        """Overpriced: YES@55 + NO@50 = 105c (negative edge)."""
        pair = ContractPair(
            contract_id="TEST", yes_price_cents=55, no_price_cents=50
        )
        assert pair.edge_cents == -5

    def test_none_when_missing_price(self):
        pair = ContractPair(contract_id="TEST", yes_price_cents=47)
        assert pair.combined_cost is None
        assert pair.edge_cents is None


# ============================================================
# No arbitrage (efficient market)
# ============================================================


class TestNoArbitrage:
    @pytest.mark.asyncio
    async def test_efficient_market_no_signal(self):
        """When YES+NO >= 100c, no signals generated."""
        strategy = ArbitrageStrategy()
        # Bid@48, Ask@52 → YES=52 (buy at ask), NO=100-48=52 (buy at 100-bid)
        # Combined = 52 + 52 = 104 → no arb
        ob = _orderbook(best_bid=48, best_ask=52)
        md = _market_data()
        signals = await strategy.on_market_data("TEST-01", md, ob)
        assert signals == []

    @pytest.mark.asyncio
    async def test_edge_below_minimum(self):
        """Edge of 1c is below default min_edge_cents=3."""
        strategy = ArbitrageStrategy()
        # YES ask=50, NO price=100-51=49, combined=99, edge=1
        ob = _orderbook(best_bid=51, best_ask=50, quantity=100)
        md = _market_data()
        signals = await strategy.on_market_data("TEST-01", md, ob)
        assert signals == []


# ============================================================
# Arbitrage opportunity detected
# ============================================================


class TestArbitrageFound:
    @pytest.mark.asyncio
    async def test_basic_arb_generates_two_signals(self):
        """YES+NO < 100c generates two signals (one per side)."""
        strategy = ArbitrageStrategy()
        # YES ask=45, NO=100-50=50, combined=95, edge=5
        ob = _orderbook(best_bid=50, best_ask=45, quantity=100)
        md = _market_data()
        signals = await strategy.on_market_data("TEST-01", md, ob)
        assert len(signals) == 2
        sides = {s.side for s in signals}
        assert sides == {Side.YES, Side.NO}

    @pytest.mark.asyncio
    async def test_arb_signal_prices(self):
        """Signal prices match the orderbook levels."""
        strategy = ArbitrageStrategy()
        ob = _orderbook(best_bid=50, best_ask=45, quantity=100)
        md = _market_data()
        signals = await strategy.on_market_data("TEST-01", md, ob)
        yes_signal = next(s for s in signals if s.side == Side.YES)
        no_signal = next(s for s in signals if s.side == Side.NO)
        assert yes_signal.price_cents == 45  # Buy YES at ask
        assert no_signal.price_cents == 50  # NO price = 100 - bid

    @pytest.mark.asyncio
    async def test_arb_confidence_is_one(self):
        """Arbitrage is a guaranteed profit — confidence = 1.0."""
        strategy = ArbitrageStrategy()
        ob = _orderbook(best_bid=50, best_ask=45, quantity=100)
        md = _market_data()
        signals = await strategy.on_market_data("TEST-01", md, ob)
        for s in signals:
            assert s.confidence == 1.0

    @pytest.mark.asyncio
    async def test_quantity_limited_by_availability(self):
        """Quantity is min of both sides and max_contracts_per_signal."""
        strategy = ArbitrageStrategy()
        # Small quantity on one side
        ob = OrderBook(
            contract_id="TEST-01",
            yes_bids=[OrderBookLevel(price_cents=50, quantity=200)],
            yes_asks=[OrderBookLevel(price_cents=45, quantity=15)],
        )
        md = _market_data()
        signals = await strategy.on_market_data("TEST-01", md, ob)
        for s in signals:
            assert s.quantity == 15  # Limited by ask side


# ============================================================
# Configuration
# ============================================================


class TestArbitrageConfig:
    @pytest.mark.asyncio
    async def test_custom_min_edge(self):
        """Raise min_edge to filter out small opportunities."""
        config = ArbitrageConfig(min_edge_cents=10)
        strategy = ArbitrageStrategy(config)
        # 5c edge — below our 10c threshold
        ob = _orderbook(best_bid=50, best_ask=45, quantity=100)
        md = _market_data()
        signals = await strategy.on_market_data("TEST-01", md, ob)
        assert signals == []

    @pytest.mark.asyncio
    async def test_max_contracts_caps_quantity(self):
        """max_contracts_per_signal caps the signal quantity."""
        config = ArbitrageConfig(max_contracts_per_signal=10)
        strategy = ArbitrageStrategy(config)
        ob = _orderbook(best_bid=50, best_ask=45, quantity=500)
        md = _market_data()
        signals = await strategy.on_market_data("TEST-01", md, ob)
        for s in signals:
            assert s.quantity == 10


# ============================================================
# Stats tracking
# ============================================================


class TestArbitrageStats:
    @pytest.mark.asyncio
    async def test_stats_updated(self):
        """Stats track opportunities and signals."""
        strategy = ArbitrageStrategy()
        ob = _orderbook(best_bid=50, best_ask=45, quantity=100)
        md = _market_data()
        await strategy.on_market_data("TEST-01", md, ob)
        assert strategy.stats["opportunities_found"] == 1
        assert strategy.stats["signals_generated"] == 2

    @pytest.mark.asyncio
    async def test_stats_no_signal(self):
        """Efficient market doesn't increment stats."""
        strategy = ArbitrageStrategy()
        ob = _orderbook(best_bid=48, best_ask=52)
        md = _market_data()
        await strategy.on_market_data("TEST-01", md, ob)
        assert strategy.stats["opportunities_found"] == 0


# ============================================================
# Fallback to market data (no orderbook)
# ============================================================


class TestMarketDataFallback:
    @pytest.mark.asyncio
    async def test_uses_market_data_when_no_orderbook(self):
        """Falls back to bid/ask from MarketData when orderbook is None."""
        strategy = ArbitrageStrategy()
        # bid=52, ask=45 → YES=45, NO=100-52=48, combined=93, edge=7
        md = _market_data(yes_bid=52, yes_ask=45)
        signals = await strategy.on_market_data("TEST-01", md, None)
        assert len(signals) == 2
