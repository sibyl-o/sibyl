"""Tests for statistical arbitrage strategy."""

from __future__ import annotations

import pytest

from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Side
from sibyl.trading.stat_arb import (
    ContractPairDef,
    PairState,
    StatArbConfig,
    StatArbStrategy,
)


# ============================================================
# Helpers
# ============================================================


def _market_data(
    contract_id: str = "A",
    last: int = 50,
) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=last,
        yes_bid_cents=last - 1,
        yes_ask_cents=last + 1,
        volume_24h=1000,
        open_interest=500,
    )


def _seed_history(strategy: StatArbStrategy, pair_key: str, spread: int, n: int):
    """Manually seed spread history for testing."""
    pair = strategy._pairs[pair_key]
    for _ in range(n):
        pair.spread_history.append(spread)


# ============================================================
# PairState properties
# ============================================================


class TestPairState:
    def test_current_spread(self):
        pair = PairState(
            definition=ContractPairDef("A", "B"),
            price_a=60,
            price_b=45,
        )
        assert pair.current_spread == 15

    def test_current_spread_none_when_missing(self):
        pair = PairState(definition=ContractPairDef("A", "B"), price_a=60)
        assert pair.current_spread is None

    def test_mean_spread(self):
        pair = PairState(definition=ContractPairDef("A", "B"))
        for v in [10, 12, 14, 10, 14]:
            pair.spread_history.append(v)
        assert pair.mean_spread == pytest.approx(12.0)

    def test_std_spread(self):
        pair = PairState(definition=ContractPairDef("A", "B"))
        for v in [10, 10, 10, 10]:
            pair.spread_history.append(v)
        assert pair.std_spread is None  # Zero variance → None

    def test_z_score(self):
        pair = PairState(definition=ContractPairDef("A", "B"))
        # All 10s, then current is 15 → z = (15-10)/std
        for _ in range(20):
            pair.spread_history.append(10)
        pair.spread_history.append(15)  # Outlier
        pair.price_a = 65
        pair.price_b = 50  # current_spread = 15
        z = pair.z_score
        assert z is not None
        assert z > 0  # Positive divergence


# ============================================================
# Pair registration
# ============================================================


class TestPairRegistration:
    def test_add_pair(self):
        strategy = StatArbStrategy()
        key = strategy.add_pair("CONTRACT-A", "CONTRACT-B")
        assert key == "CONTRACT-A|CONTRACT-B"
        assert strategy.stats["pairs_tracked"] == 1

    def test_multiple_pairs(self):
        strategy = StatArbStrategy()
        strategy.add_pair("A", "B")
        strategy.add_pair("C", "D")
        assert strategy.stats["pairs_tracked"] == 2


# ============================================================
# No signal (insufficient data)
# ============================================================


class TestInsufficientData:
    @pytest.mark.asyncio
    async def test_no_signal_without_history(self):
        """No signals before min_observations are collected."""
        strategy = StatArbStrategy()
        strategy.add_pair("A", "B")
        md = _market_data("A", last=50)
        signals = await strategy.on_market_data("A", md)
        assert signals == []

    @pytest.mark.asyncio
    async def test_no_signal_for_untracked_contract(self):
        """Contracts not in any pair are ignored."""
        strategy = StatArbStrategy()
        strategy.add_pair("A", "B")
        md = _market_data("C", last=50)
        signals = await strategy.on_market_data("C", md)
        assert signals == []


# ============================================================
# Signal on divergence
# ============================================================


class TestDivergenceSignal:
    @pytest.mark.asyncio
    async def test_negative_z_generates_buy_a_sell_b(self):
        """When A is abnormally cheap vs B, buy A and sell B."""
        config = StatArbConfig(min_observations=5, z_score_threshold=1.5, min_edge_cents=1)
        strategy = StatArbStrategy(config)
        pair_key = strategy.add_pair("A", "B")

        # Seed history: spread normally around 10
        _seed_history(strategy, pair_key, 10, 25)
        strategy._pairs[pair_key].price_b = 50

        # Now A drops to 35 → spread = 35-50 = -15 → very negative z
        md_a = _market_data("A", last=35)
        signals = await strategy.on_market_data("A", md_a)
        assert len(signals) >= 1

        # Should buy A (it's cheap)
        buy_a = [s for s in signals if s.contract_id == "A" and s.side == Side.YES]
        assert len(buy_a) == 1

    @pytest.mark.asyncio
    async def test_positive_z_generates_sell_a_buy_b(self):
        """When A is abnormally expensive vs B, sell A and buy B."""
        config = StatArbConfig(min_observations=5, z_score_threshold=1.5, min_edge_cents=1)
        strategy = StatArbStrategy(config)
        pair_key = strategy.add_pair("A", "B")

        # Seed history: spread normally around 5
        _seed_history(strategy, pair_key, 5, 25)
        strategy._pairs[pair_key].price_b = 40

        # Now A jumps to 70 → spread = 70-40 = 30 → very positive z
        md_a = _market_data("A", last=70)
        signals = await strategy.on_market_data("A", md_a)
        assert len(signals) >= 1

        # Should sell A (it's expensive)
        sell_a = [s for s in signals if s.contract_id == "A" and s.side == Side.NO]
        assert len(sell_a) == 1


# ============================================================
# No signal (within bounds)
# ============================================================


class TestWithinBounds:
    @pytest.mark.asyncio
    async def test_normal_spread_no_signal(self):
        """When spread is within z-score threshold, no signals."""
        config = StatArbConfig(min_observations=5, z_score_threshold=2.0)
        strategy = StatArbStrategy(config)
        pair_key = strategy.add_pair("A", "B")

        # Seed consistent history
        _seed_history(strategy, pair_key, 10, 25)
        strategy._pairs[pair_key].price_b = 50

        # Spread = 60-50 = 10 → exactly at mean → z=0
        md_a = _market_data("A", last=60)
        signals = await strategy.on_market_data("A", md_a)
        assert signals == []


# ============================================================
# Stats tracking
# ============================================================


class TestStatArbStats:
    def test_initial_stats(self):
        strategy = StatArbStrategy()
        assert strategy.stats["signals_generated"] == 0
        assert strategy.stats["pairs_tracked"] == 0
        assert strategy.stats["convergence_trades"] == 0

    @pytest.mark.asyncio
    async def test_stats_after_signal(self):
        config = StatArbConfig(min_observations=5, z_score_threshold=1.5, min_edge_cents=1)
        strategy = StatArbStrategy(config)
        pair_key = strategy.add_pair("A", "B")
        _seed_history(strategy, pair_key, 10, 25)
        strategy._pairs[pair_key].price_b = 50

        md = _market_data("A", last=35)  # Big divergence
        await strategy.on_market_data("A", md)
        assert strategy.stats["convergence_trades"] >= 1


# ============================================================
# Name property
# ============================================================


class TestStatArbMeta:
    def test_name(self):
        strategy = StatArbStrategy()
        assert strategy.name == "stat_arb"
