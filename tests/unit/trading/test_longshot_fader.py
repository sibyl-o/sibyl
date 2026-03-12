"""Tests for LongshotFaderStrategy — structural bias fading."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.markets.base import MarketData, OrderBook, Side
from sibyl.trading.longshot_fader import (
    LongshotFaderConfig,
    LongshotFaderStrategy,
)

# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def strategy() -> LongshotFaderStrategy:
    return LongshotFaderStrategy(config=LongshotFaderConfig())


@pytest.fixture
def conservative_strategy() -> LongshotFaderStrategy:
    return LongshotFaderStrategy(
        config=LongshotFaderConfig(
            threshold_cents=10,
            min_edge_cents=5,
            kelly_fraction_cap=0.05,
        )
    )


def _md(last_price: int) -> MarketData:
    return MarketData(
        contract_id="KXNFL-26-AFC-KC",
        last_price_cents=last_price,
        yes_bid_cents=max(1, last_price - 1),
        yes_ask_cents=min(99, last_price + 1),
        volume_24h=100,
        open_interest=500,
    )


def _ob(mid: int, depth: int = 50) -> OrderBook:
    ob = MagicMock(spec=OrderBook)
    ob.mid_price_cents = mid
    ob.best_bid_cents = mid - 1
    ob.best_ask_cents = mid + 1
    ob.spread_cents = 2
    ob.bid_depth = depth
    ob.ask_depth = depth
    return ob


# -------------------------------------------------------------------
# TestSignalGeneration
# -------------------------------------------------------------------


class TestSignalGeneration:
    @pytest.mark.asyncio
    async def test_fade_longshot(self, strategy: LongshotFaderStrategy) -> None:
        """YES at 10c → buy NO."""
        signals = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(10),
            _ob(10),
        )
        assert len(signals) == 1
        assert signals[0].side == Side.NO
        assert signals[0].price_cents == 90  # NO price = 100 - 10
        assert signals[0].strategy == "longshot_fader"

    @pytest.mark.asyncio
    async def test_fade_favourite(self, strategy: LongshotFaderStrategy) -> None:
        """YES at 90c → buy YES (NO is the overpriced longshot)."""
        signals = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(90),
            _ob(90),
        )
        assert len(signals) == 1
        assert signals[0].side == Side.YES
        assert signals[0].price_cents == 90

    @pytest.mark.asyncio
    async def test_no_signal_in_skip_zone(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        """Prices in [40-60] should generate no signals."""
        for price in [40, 50, 60]:
            signals = await strategy.on_market_data(
                "KXNFL-26-AFC-KC",
                _md(price),
                _ob(price),
            )
            assert len(signals) == 0
        assert strategy.stats["skipped_zone"] == 3

    @pytest.mark.asyncio
    async def test_no_signal_in_neutral_zone(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        """Prices between threshold and skip zone should not generate."""
        for price in [20, 30, 70, 80]:
            signals = await strategy.on_market_data(
                "KXNFL-26-AFC-KC",
                _md(price),
                _ob(price),
            )
            assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_edge_at_threshold(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        """Price exactly at threshold (15) → should still trigger."""
        signals = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(15),
            _ob(15),
        )
        assert len(signals) == 1

    @pytest.mark.asyncio
    async def test_no_market_price(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        """No usable price → no signal."""
        md = MarketData(
            contract_id="KXNFL-26-AFC-KC",
            last_price_cents=0,
            yes_bid_cents=0,
            yes_ask_cents=0,
            volume_24h=0,
            open_interest=0,
        )
        signals = await strategy.on_market_data("KXNFL-26-AFC-KC", md)
        assert len(signals) == 0


# -------------------------------------------------------------------
# TestCategoryFiltering
# -------------------------------------------------------------------


class TestCategoryFiltering:
    @pytest.mark.asyncio
    async def test_sports_category(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        signals = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
            _ob(5),
        )
        assert len(signals) == 1
        assert signals[0].metadata["category"] == "sports"
        assert signals[0].metadata["category_multiplier"] == 1.0

    @pytest.mark.asyncio
    async def test_crypto_category(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        """Crypto contracts use the crypto multiplier."""
        signals = await strategy.on_market_data(
            "KXBTC-26JAN15-B60000",
            _md(5),
            _ob(5),
        )
        assert len(signals) == 1
        assert signals[0].metadata["category"] == "crypto"
        assert signals[0].metadata["category_multiplier"] == 0.7

    @pytest.mark.asyncio
    async def test_zero_multiplier_blocks(self) -> None:
        """Category with 0 multiplier should block signal."""
        cfg = LongshotFaderConfig(
            category_multipliers={"sports": 0.0},
        )
        strategy = LongshotFaderStrategy(config=cfg)
        signals = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
            _ob(5),
        )
        assert len(signals) == 0
        assert strategy.stats["skipped_category"] == 1

    @pytest.mark.asyncio
    async def test_weather_category(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        signals = await strategy.on_market_data(
            "KXHIGH-26JAN15-CHI-T50",
            _md(5),
            _ob(5),
        )
        assert len(signals) == 1
        assert signals[0].metadata["category"] == "weather"


# -------------------------------------------------------------------
# TestLiquidityFilter
# -------------------------------------------------------------------


class TestLiquidityFilter:
    @pytest.mark.asyncio
    async def test_thin_book_blocks(self) -> None:
        """Order book with depth < min_book_depth should block."""
        cfg = LongshotFaderConfig(min_book_depth=20)
        strategy = LongshotFaderStrategy(config=cfg)
        signals = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
            _ob(5, depth=5),
        )
        assert len(signals) == 0
        assert strategy.stats["skipped_liquidity"] == 1

    @pytest.mark.asyncio
    async def test_no_orderbook_passes(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        """No orderbook → liquidity filter passes (deferred to LiquidityGate)."""
        signals = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
        )
        assert len(signals) == 1


# -------------------------------------------------------------------
# TestSizing
# -------------------------------------------------------------------


class TestSizing:
    @pytest.mark.asyncio
    async def test_quantity_respects_max(self) -> None:
        cfg = LongshotFaderConfig(
            max_contracts_per_signal=5,
            bankroll_cents=1_000_000,
        )
        strategy = LongshotFaderStrategy(config=cfg)
        signals = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
            _ob(5),
        )
        assert len(signals) == 1
        assert signals[0].quantity <= 5

    @pytest.mark.asyncio
    async def test_quantity_scales_with_bankroll(self) -> None:
        small = LongshotFaderStrategy(config=LongshotFaderConfig(bankroll_cents=10_000))
        large = LongshotFaderStrategy(config=LongshotFaderConfig(bankroll_cents=1_000_000))

        small_signals = await small.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
            _ob(5),
        )
        large_signals = await large.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
            _ob(5),
        )

        assert len(small_signals) == 1
        assert len(large_signals) == 1
        assert large_signals[0].quantity >= small_signals[0].quantity


# -------------------------------------------------------------------
# TestCooldown
# -------------------------------------------------------------------


class TestCooldown:
    @pytest.mark.asyncio
    async def test_cooldown_blocks_repeat(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        """Second call within cooldown should be blocked."""
        signals1 = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
            _ob(5),
        )
        assert len(signals1) == 1

        signals2 = await strategy.on_market_data(
            "KXNFL-26-AFC-KC",
            _md(5),
            _ob(5),
        )
        assert len(signals2) == 0  # Cooldown active


# -------------------------------------------------------------------
# TestStats
# -------------------------------------------------------------------


class TestStats:
    @pytest.mark.asyncio
    async def test_stats_tracking(
        self,
        strategy: LongshotFaderStrategy,
    ) -> None:
        await strategy.on_market_data("KXNFL-26-AFC-KC", _md(5), _ob(5))
        await strategy.on_market_data("KXNFL-26-SB-KC", _md(90), _ob(90))
        await strategy.on_market_data("KXNFL-26-MVP-KC", _md(50), _ob(50))

        stats = strategy.stats
        assert stats["signals_generated"] == 2
        assert stats["longshots_faded"] == 1
        assert stats["favorites_faded"] == 1
        assert stats["skipped_zone"] == 1


# -------------------------------------------------------------------
# TestNameProperty
# -------------------------------------------------------------------


class TestNameProperty:
    def test_name(self, strategy: LongshotFaderStrategy) -> None:
        assert strategy.name == "longshot_fader"
