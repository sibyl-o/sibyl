"""Tests for Phase 6: Execution Alpha.

Covers:
  - 6A: Maker positioning in DirectionalStrategy
  - 6B: Stale order sweep in TradeExecutor
  - 6C: Cross-exchange arbitrage strategy
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.crypto.contract_matcher import CanonicalContract, MatchedContract
from sibyl.execution.trade_executor import (
    KALSHI_COSTS,
    POLYMARKET_COSTS,
    CostModel,
    ExecutorConfig,
    TrackedOrder,
    TradeExecutor,
)
from sibyl.markets.base import Order, OrderBook, OrderBookLevel, OrderStatus, Side
from sibyl.trading.cross_exchange_arb import (
    CrossExchangeArbConfig,
    CrossExchangeArbStrategy,
)
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy
from sibyl.trading.signal import Signal

# ============================================================
# Helpers
# ============================================================


def _make_orderbook(
    bid: int = 45,
    ask: int = 55,
    bid_qty: int = 100,
    ask_qty: int = 100,
) -> OrderBook:
    """Build an OrderBook with a single level on each side."""
    return OrderBook(
        contract_id="TEST",
        yes_bids=[OrderBookLevel(price_cents=bid, quantity=bid_qty)],
        yes_asks=[OrderBookLevel(price_cents=ask, quantity=ask_qty)],
    )


def _make_signal(
    side: Side = Side.YES,
    price_cents: int = 50,
    metadata: dict | None = None,
) -> Signal:
    """Build a minimal Signal for testing."""
    return Signal(
        contract_id="TEST-CONTRACT",
        side=side,
        quantity=10,
        price_cents=price_cents,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="directional",
        metadata=metadata or {},
    )


def _make_matched(
    kalshi_yes: int = 40,
    poly_yes: int = 55,
    inverted: bool = False,
    asset: str = "BTC",
    strike: int = 100000,
) -> MatchedContract:
    """Build a MatchedContract for arb testing."""
    return MatchedContract(
        canonical=CanonicalContract(
            asset=asset,
            strike=strike,
            expiry_date="2026-03-01",
            direction="above",
        ),
        kalshi_ticker=f"KXBTC-26MAR01-T{strike}",
        kalshi_yes_cents=kalshi_yes,
        polymarket_token_id="0xabc123",
        polymarket_yes_cents=poly_yes,
        price_diff_cents=kalshi_yes - poly_yes,
        inverted=inverted,
    )


# ============================================================
# 6A: Maker Positioning
# ============================================================


class TestMakerConfigDefaults:
    """Maker positioning config fields."""

    def test_config_defaults(self):
        cfg = DirectionalConfig()
        assert cfg.maker_enabled is True
        assert cfg.maker_spread_threshold_cents == 4
        assert cfg.maker_offset_cents == 0
        assert cfg.maker_max_wait_seconds == 60.0
        assert cfg.maker_requote_aggression_cents == 1
        assert cfg.maker_max_requotes == 3

    def test_config_custom(self):
        cfg = DirectionalConfig(
            maker_enabled=False,
            maker_spread_threshold_cents=6,
            maker_offset_cents=2,
            maker_max_wait_seconds=30.0,
        )
        assert cfg.maker_enabled is False
        assert cfg.maker_spread_threshold_cents == 6
        assert cfg.maker_offset_cents == 2
        assert cfg.maker_max_wait_seconds == 30.0


class TestComputeMakerPrice:
    """_compute_maker_price() — passive price calculation."""

    @pytest.fixture
    def strategy(self):
        config = DirectionalConfig(
            min_edge_cents=5,
            use_meta_labeling=False,
            use_kelly_sizing=False,
            maker_enabled=True,
            maker_offset_cents=0,
        )
        return DirectionalStrategy(config=config)

    def test_yes_at_best_bid(self, strategy):
        """YES buy posts at best_bid when offset=0."""
        ob = _make_orderbook(bid=45, ask=55)
        # model_prob_cents=60, min_edge=5 → need price <= 60-5=55
        result = strategy._compute_maker_price(Side.YES, ob, 60, 5)
        assert result == 45  # best_bid

    def test_no_at_complement_of_ask(self, strategy):
        """NO buy posts at (100 - best_ask) when offset=0."""
        ob = _make_orderbook(bid=45, ask=55)
        # model_prob_cents=40 → NO prob = 60, min_edge=5 → need price <= 60-5=55
        result = strategy._compute_maker_price(Side.NO, ob, 40, 5)
        assert result == 45  # 100 - 55 = 45

    def test_fallback_narrow_edge(self, strategy):
        """Returns None if passive price violates min_edge."""
        ob = _make_orderbook(bid=55, ask=60)
        # model_prob_cents=58, min_edge=5 → need price <= 58-5=53, but bid=55
        result = strategy._compute_maker_price(Side.YES, ob, 58, 5)
        assert result is None

    def test_offset_shifts_price(self, strategy):
        """Offset moves passive price into the spread."""
        strategy._config.maker_offset_cents = 2
        ob = _make_orderbook(bid=40, ask=60)
        # YES: bid + offset = 40 + 2 = 42
        result = strategy._compute_maker_price(Side.YES, ob, 60, 5)
        assert result == 42

    def test_no_orderbook_bids(self, strategy):
        """Returns None when orderbook has no bids."""
        ob = OrderBook(
            contract_id="TEST",
            yes_bids=[],
            yes_asks=[OrderBookLevel(price_cents=55, quantity=100)],
        )
        result = strategy._compute_maker_price(Side.YES, ob, 60, 5)
        assert result is None

    def test_no_orderbook_asks(self, strategy):
        """Returns None when orderbook has no asks."""
        ob = OrderBook(
            contract_id="TEST",
            yes_bids=[OrderBookLevel(price_cents=45, quantity=100)],
            yes_asks=[],
        )
        result = strategy._compute_maker_price(Side.YES, ob, 60, 5)
        assert result is None

    def test_price_clamp_low(self, strategy):
        """Price clamped to minimum of 1."""
        ob = _make_orderbook(bid=0, ask=10)
        # YES: bid + 0 = 0 → clamped to 1
        result = strategy._compute_maker_price(Side.YES, ob, 99, 5)
        assert result == 1

    def test_price_clamp_high(self, strategy):
        """Price clamped to maximum of 99."""
        strategy._config.maker_offset_cents = 5
        ob = _make_orderbook(bid=96, ask=99)
        # YES: 96 + 5 = 101 → clamped to 99
        # model_prob_cents=99+5=104 → edge check: 99 <= 104-5=99 → OK (edge exactly meets)
        result = strategy._compute_maker_price(Side.YES, ob, 110, 5)
        assert result == 99

    def test_no_side_edge_violation(self, strategy):
        """NO side: returns None when passive price violates edge."""
        ob = _make_orderbook(bid=45, ask=48)
        # model_prob_cents=55 → NO prob = 45, min_edge=5
        # passive_price = 100 - 48 = 52, need <= 45 - 5 = 40 → None
        result = strategy._compute_maker_price(Side.NO, ob, 55, 5)
        assert result is None


class TestMakerSignalIntegration:
    """Maker metadata is tagged on signals when conditions are met."""

    def _make_strategy(self, maker_enabled=True, threshold=4):
        """Build a DirectionalStrategy for integration tests.

        Patches _get_prediction to return a fixed 60% YES probability,
        bypassing model/parser complexity (those are tested elsewhere).
        """
        config = DirectionalConfig(
            min_edge_cents=5,
            use_meta_labeling=False,
            use_kelly_sizing=False,
            max_contracts_per_signal=10,
            bankroll_cents=100_000,
            maker_enabled=maker_enabled,
            maker_spread_threshold_cents=threshold,
            maker_max_wait_seconds=45.0,
            maker_max_requotes=2,
            maker_requote_aggression_cents=1,
        )
        from sibyl.trading.directional import CachedPrediction

        strategy = DirectionalStrategy(config=config)
        # Inject a fixed prediction: 60% YES probability (10¢ edge vs 50¢ market)
        strategy._get_prediction = lambda cid: CachedPrediction(
            cache_key=cid,
            probability=0.60,
            confidence=0.85,
            full_output={"model_type": "test", "probability": 0.60},
        )
        return strategy

    @pytest.mark.asyncio
    async def test_maker_metadata_tagged(self):
        """Signal gets execution_style=maker when spread is wide."""
        strategy = self._make_strategy()
        from sibyl.markets.base import MarketData

        md = MarketData(
            contract_id="TEST-MKR",
            last_price_cents=50,
            yes_bid_cents=45,
            yes_ask_cents=55,
            volume_24h=1000,
            open_interest=500,
        )
        ob = _make_orderbook(bid=45, ask=55)  # spread = 10 >= 4

        signals = await strategy.on_market_data("TEST-MKR", md, ob)
        assert len(signals) == 1
        sig = signals[0]
        assert sig.metadata.get("execution_style") == "maker"
        assert sig.metadata.get("maker_max_wait_seconds") == 45.0
        assert sig.metadata.get("maker_max_requotes") == 2
        assert sig.metadata.get("maker_requote_aggression_cents") == 1
        # Price should be at best_bid (passive): 45
        assert sig.price_cents == 45

    @pytest.mark.asyncio
    async def test_maker_disabled_no_metadata(self):
        """When maker_enabled=False, no maker metadata appears."""
        strategy = self._make_strategy(maker_enabled=False)
        from sibyl.markets.base import MarketData

        md = MarketData(
            contract_id="TEST-MKR",
            last_price_cents=50,
            yes_bid_cents=45,
            yes_ask_cents=55,
            volume_24h=1000,
            open_interest=500,
        )
        ob = _make_orderbook(bid=45, ask=55)

        signals = await strategy.on_market_data("TEST-MKR", md, ob)
        assert len(signals) == 1
        assert "execution_style" not in signals[0].metadata

    @pytest.mark.asyncio
    async def test_maker_narrow_spread_falls_back(self):
        """When spread < threshold, signal keeps taker price."""
        strategy = self._make_strategy(threshold=20)
        from sibyl.markets.base import MarketData

        md = MarketData(
            contract_id="TEST-MKR",
            last_price_cents=50,
            yes_bid_cents=48,
            yes_ask_cents=52,
            volume_24h=1000,
            open_interest=500,
        )
        ob = _make_orderbook(bid=48, ask=52)  # spread=4 < 20

        signals = await strategy.on_market_data("TEST-MKR", md, ob)
        assert len(signals) == 1
        assert "execution_style" not in signals[0].metadata

    @pytest.mark.asyncio
    async def test_maker_no_orderbook(self):
        """Without orderbook, maker logic is skipped."""
        strategy = self._make_strategy()
        from sibyl.markets.base import MarketData

        md = MarketData(
            contract_id="TEST-MKR",
            last_price_cents=50,
            yes_bid_cents=45,
            yes_ask_cents=55,
            volume_24h=1000,
            open_interest=500,
        )

        signals = await strategy.on_market_data("TEST-MKR", md, None)
        assert len(signals) == 1
        assert "execution_style" not in signals[0].metadata


# ============================================================
# 6B: Stale Order Sweep
# ============================================================


class TestTrackedOrderMakerFields:
    """TrackedOrder dataclass has requote management fields."""

    def test_default_fields(self):
        sig = _make_signal()
        order = Order("oid1", "TEST", Side.YES, 50, 10)
        tracked = TrackedOrder(signal=sig, order=order)
        assert tracked.requote_count == 0
        assert tracked.max_age_seconds == 0.0
        assert tracked.max_requotes == 0
        assert tracked.requote_aggression_cents == 1

    def test_custom_fields(self):
        sig = _make_signal()
        order = Order("oid1", "TEST", Side.YES, 50, 10)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            requote_count=2,
            max_age_seconds=30.0,
            max_requotes=5,
            requote_aggression_cents=2,
        )
        assert tracked.requote_count == 2
        assert tracked.max_age_seconds == 30.0
        assert tracked.max_requotes == 5
        assert tracked.requote_aggression_cents == 2


class TestMakerFieldPopulation:
    """submit_signals populates maker fields from signal metadata."""

    @pytest.mark.asyncio
    async def test_maker_signal_populates_tracked(self):
        """Maker signals get management fields on TrackedOrder."""
        client = AsyncMock()
        client.place_order = AsyncMock(side_effect=lambda o: o)
        executor = TradeExecutor(client, ExecutorConfig(use_batch_api=False))

        sig = _make_signal(
            metadata={
                "execution_style": "maker",
                "maker_max_wait_seconds": 45.0,
                "maker_max_requotes": 3,
                "maker_requote_aggression_cents": 2,
            }
        )

        results = await executor.submit_signals([sig])
        assert len(results) == 1

        tracked = list(executor._tracked.values())[0]
        assert tracked.max_age_seconds == 45.0
        assert tracked.max_requotes == 3
        assert tracked.requote_aggression_cents == 2

    @pytest.mark.asyncio
    async def test_taker_signal_no_maker_fields(self):
        """Non-maker signals keep default TrackedOrder fields."""
        client = AsyncMock()
        client.place_order = AsyncMock(side_effect=lambda o: o)
        executor = TradeExecutor(client, ExecutorConfig(use_batch_api=False))

        sig = _make_signal(metadata={})
        await executor.submit_signals([sig])

        tracked = list(executor._tracked.values())[0]
        assert tracked.max_age_seconds == 0.0
        assert tracked.max_requotes == 0


class TestBuildRequoteSignal:
    """_build_requote_signal constructs improved-price signals."""

    def test_requote_increments_price(self):
        client = AsyncMock()
        executor = TradeExecutor(client)

        sig = _make_signal(price_cents=45, metadata={"execution_style": "maker"})
        order = Order("oid1", "TEST", Side.YES, 45, 10)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            requote_count=0,
            max_requotes=3,
            requote_aggression_cents=1,
        )

        result = executor._build_requote_signal(tracked)
        assert result is not None
        # First requote: 45 + 1 * (0+1) = 46
        assert result.price_cents == 46

    def test_requote_cumulative_increment(self):
        """Requote N gets price + N*aggression."""
        client = AsyncMock()
        executor = TradeExecutor(client)

        sig = _make_signal(price_cents=45)
        order = Order("oid1", "TEST", Side.YES, 45, 10)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            requote_count=2,
            max_requotes=5,
            requote_aggression_cents=2,
        )

        result = executor._build_requote_signal(tracked)
        assert result is not None
        # Third requote: 45 + 2 * (2+1) = 45 + 6 = 51
        assert result.price_cents == 51

    def test_requote_strips_execution_style(self):
        """Requote signal does not carry execution_style=maker."""
        client = AsyncMock()
        executor = TradeExecutor(client)

        sig = _make_signal(metadata={"execution_style": "maker", "model_type": "nfl"})
        order = Order("oid1", "TEST", Side.YES, 50, 10)
        tracked = TrackedOrder(signal=sig, order=order, requote_count=0)

        result = executor._build_requote_signal(tracked)
        assert result is not None
        assert "execution_style" not in result.metadata
        assert result.metadata.get("model_type") == "nfl"

    def test_requote_boundary_returns_none(self):
        """Returns None when requote price exceeds 99."""
        client = AsyncMock()
        executor = TradeExecutor(client)

        sig = _make_signal(price_cents=98)
        order = Order("oid1", "TEST", Side.YES, 98, 10)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            requote_count=0,
            requote_aggression_cents=3,
        )

        result = executor._build_requote_signal(tracked)
        # 98 + 3*(0+1) = 101 > 99 → None
        assert result is None

    def test_requote_preserves_signal_fields(self):
        """Requote signal copies contract_id, side, quantity, etc."""
        client = AsyncMock()
        executor = TradeExecutor(client)

        sig = _make_signal(side=Side.NO, price_cents=30)
        sig.model_prob = 0.4
        sig.confidence = 0.9
        sig.strategy = "directional"
        order = Order("oid1", "TEST", Side.NO, 30, 10)
        tracked = TrackedOrder(signal=sig, order=order, requote_count=0)

        result = executor._build_requote_signal(tracked)
        assert result is not None
        assert result.contract_id == "TEST-CONTRACT"
        assert result.side == Side.NO
        assert result.quantity == 10
        assert result.model_prob == 0.4
        assert result.confidence == 0.9


class TestSweepStaleOrders:
    """sweep_stale_orders cancels old maker orders and requotes."""

    def _setup_executor_with_stale_order(
        self,
        age_seconds=120.0,
        max_age=60.0,
        max_requotes=3,
    ):
        """Create executor with a single stale maker order."""
        client = AsyncMock()
        cancelled_order = Order("oid1", "TEST", Side.YES, 45, 10, status=OrderStatus.CANCELLED)
        client.cancel_order = AsyncMock(return_value=cancelled_order)
        new_order = Order("oid2", "TEST", Side.YES, 46, 10, status=OrderStatus.OPEN)
        client.place_order = AsyncMock(return_value=new_order)

        executor = TradeExecutor(client, ExecutorConfig(use_batch_api=False))

        sig = _make_signal(price_cents=45, metadata={"execution_style": "maker"})
        order = Order("oid1", "TEST", Side.YES, 45, 10, status=OrderStatus.OPEN)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            submitted_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
            max_age_seconds=max_age,
            max_requotes=max_requotes,
            requote_aggression_cents=1,
        )
        executor._tracked["oid1"] = tracked

        return executor, client

    @pytest.mark.asyncio
    async def test_sweep_cancels_stale(self):
        """Stale maker order gets cancelled and requoted."""
        executor, client = self._setup_executor_with_stale_order()

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 1
        client.cancel_order.assert_called_once_with("oid1")

    @pytest.mark.asyncio
    async def test_sweep_requotes_at_better_price(self):
        """Requote signal has improved price."""
        executor, client = self._setup_executor_with_stale_order()

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 1
        # The requote signal should have price 46 (45 + 1)
        submitted_order = client.place_order.call_args[0][0]
        assert submitted_order.price_cents == 46

    @pytest.mark.asyncio
    async def test_sweep_respects_max_requotes(self):
        """After max requotes, no more attempts."""
        executor, client = self._setup_executor_with_stale_order(max_requotes=0)

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 0
        # Cancel still happens, just no requote
        client.cancel_order.assert_called_once()
        client.place_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_sweep_ignores_non_maker(self):
        """Taker orders (max_age=0) are not swept."""
        client = AsyncMock()
        executor = TradeExecutor(client)

        sig = _make_signal()
        order = Order("oid1", "TEST", Side.YES, 50, 10, status=OrderStatus.OPEN)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            submitted_at=datetime.now(UTC) - timedelta(seconds=300),
            max_age_seconds=0.0,  # Not a managed maker
        )
        executor._tracked["oid1"] = tracked

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 0

    @pytest.mark.asyncio
    async def test_sweep_ignores_filled(self):
        """Already-filled orders are not swept."""
        client = AsyncMock()
        executor = TradeExecutor(client)

        sig = _make_signal()
        order = Order("oid1", "TEST", Side.YES, 50, 10, status=OrderStatus.FILLED)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            submitted_at=datetime.now(UTC) - timedelta(seconds=120),
            max_age_seconds=60.0,
        )
        executor._tracked["oid1"] = tracked

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 0

    @pytest.mark.asyncio
    async def test_sweep_empty_when_fresh(self):
        """No stale orders → empty result."""
        client = AsyncMock()
        executor = TradeExecutor(client)

        sig = _make_signal(metadata={"execution_style": "maker"})
        order = Order("oid1", "TEST", Side.YES, 50, 10, status=OrderStatus.OPEN)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            submitted_at=datetime.now(UTC),  # Just submitted
            max_age_seconds=60.0,
        )
        executor._tracked["oid1"] = tracked

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 0

    @pytest.mark.asyncio
    async def test_sweep_cancel_failure_logged(self):
        """Cancel failure doesn't crash — order skipped."""
        client = AsyncMock()
        client.cancel_order = AsyncMock(return_value=None)
        executor = TradeExecutor(client)

        sig = _make_signal()
        order = Order("oid1", "TEST", Side.YES, 50, 10, status=OrderStatus.OPEN)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            submitted_at=datetime.now(UTC) - timedelta(seconds=120),
            max_age_seconds=60.0,
            max_requotes=3,
        )
        executor._tracked["oid1"] = tracked

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 0

    @pytest.mark.asyncio
    async def test_sweep_race_condition_filled(self):
        """Order that gets filled during cancel is not requoted."""
        client = AsyncMock()
        filled_order = Order("oid1", "TEST", Side.YES, 45, 10, status=OrderStatus.FILLED)
        client.cancel_order = AsyncMock(return_value=filled_order)
        executor = TradeExecutor(client)

        sig = _make_signal(price_cents=45)
        order = Order("oid1", "TEST", Side.YES, 45, 10, status=OrderStatus.OPEN)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            submitted_at=datetime.now(UTC) - timedelta(seconds=120),
            max_age_seconds=60.0,
            max_requotes=3,
        )
        executor._tracked["oid1"] = tracked

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 0
        client.place_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_sweep_transfers_requote_fields(self):
        """Requoted order's TrackedOrder gets incremented requote_count."""
        # Custom setup: place_order returns the order it receives (preserving its UUID)
        client = AsyncMock()
        cancelled_order = Order("oid1", "TEST", Side.YES, 45, 10, status=OrderStatus.CANCELLED)
        client.cancel_order = AsyncMock(return_value=cancelled_order)
        client.place_order = AsyncMock(side_effect=lambda o: o)

        executor = TradeExecutor(client, ExecutorConfig(use_batch_api=False))

        sig = _make_signal(price_cents=45, metadata={"execution_style": "maker"})
        order = Order("oid1", "TEST", Side.YES, 45, 10, status=OrderStatus.OPEN)
        tracked = TrackedOrder(
            signal=sig,
            order=order,
            submitted_at=datetime.now(UTC) - timedelta(seconds=120),
            max_age_seconds=60.0,
            max_requotes=3,
            requote_aggression_cents=1,
        )
        executor._tracked["oid1"] = tracked

        replacements = await executor.sweep_stale_orders()
        assert len(replacements) == 1

        # Find the new tracked order by looking for one that isn't oid1
        new_entries = [
            t for oid, t in executor._tracked.items() if oid != "oid1" and t.requote_count > 0
        ]
        assert len(new_entries) == 1
        new_tracked = new_entries[0]
        assert new_tracked.requote_count == 1
        assert new_tracked.max_age_seconds == 60.0
        assert new_tracked.max_requotes == 3
        assert new_tracked.requote_aggression_cents == 1


# ============================================================
# 6C: Cross-Exchange Arbitrage
# ============================================================


class TestArbConfigDefaults:
    """CrossExchangeArbConfig has sensible defaults."""

    def test_defaults(self):
        cfg = CrossExchangeArbConfig()
        assert cfg.min_edge_cents == 5
        assert cfg.max_contracts_per_leg == 50
        assert cfg.cooldown_seconds == 10
        assert cfg.max_open_pairs == 20
        assert cfg.unhedged_timeout_seconds == 60.0
        assert cfg.kalshi_cost.slippage_cents == KALSHI_COSTS.slippage_cents
        assert cfg.polymarket_cost.exchange_fee_pct == POLYMARKET_COSTS.exchange_fee_pct


class TestArbDetection:
    """scan_opportunities detects price discrepancies."""

    @pytest.fixture
    def strategy(self):
        # Zero-cost models to make edge arithmetic simple
        cfg = CrossExchangeArbConfig(
            kalshi_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            polymarket_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            cooldown_seconds=0,  # No cooldown for testing
        )
        return CrossExchangeArbStrategy(cfg)

    def test_arb_detected_kalshi_cheaper(self, strategy):
        """Kalshi YES cheaper → buy YES on Kalshi, NO on Poly."""
        matched = _make_matched(kalshi_yes=40, poly_yes=55)  # 15c edge
        signals = strategy.scan_opportunities([matched])
        assert len(signals) == 2

        # One Kalshi, one Polymarket
        kalshi_sig = next(s for s in signals if s.metadata["target_exchange"] == "kalshi")
        poly_sig = next(s for s in signals if s.metadata["target_exchange"] == "polymarket")

        assert kalshi_sig.side == Side.YES
        assert kalshi_sig.price_cents == 40
        assert poly_sig.side == Side.NO
        assert poly_sig.price_cents == 45  # 100 - 55

    def test_arb_detected_poly_cheaper(self, strategy):
        """Poly YES cheaper → buy YES on Poly, NO on Kalshi."""
        matched = _make_matched(kalshi_yes=55, poly_yes=40)  # 15c edge
        signals = strategy.scan_opportunities([matched])
        assert len(signals) == 2

        kalshi_sig = next(s for s in signals if s.metadata["target_exchange"] == "kalshi")
        poly_sig = next(s for s in signals if s.metadata["target_exchange"] == "polymarket")

        assert kalshi_sig.side == Side.NO
        assert kalshi_sig.price_cents == 45  # 100 - 55
        assert poly_sig.side == Side.YES
        assert poly_sig.price_cents == 40

    def test_arb_edge_below_threshold(self, strategy):
        """No signal when edge < min_edge_cents."""
        matched = _make_matched(kalshi_yes=48, poly_yes=50)  # 2c edge < 5
        signals = strategy.scan_opportunities([matched])
        assert len(signals) == 0

    def test_arb_signals_tagged_exchange(self, strategy):
        """Both signals have target_exchange metadata."""
        matched = _make_matched(kalshi_yes=40, poly_yes=55)
        signals = strategy.scan_opportunities([matched])

        exchanges = {s.metadata["target_exchange"] for s in signals}
        assert exchanges == {"kalshi", "polymarket"}

    def test_arb_signals_linked_pair_id(self, strategy):
        """Both signals share the same arb_pair_id."""
        matched = _make_matched(kalshi_yes=40, poly_yes=55)
        signals = strategy.scan_opportunities([matched])

        pair_ids = {s.metadata["arb_pair_id"] for s in signals}
        assert len(pair_ids) == 1  # Same pair ID

    def test_arb_cost_models_applied(self):
        """Edge accounts for both exchanges' costs."""
        # With costs, a 5c raw edge might not clear after fees
        cfg = CrossExchangeArbConfig(
            kalshi_cost=CostModel(slippage_cents=1, exchange_fee_cents=1),
            polymarket_cost=CostModel(slippage_cents=1, exchange_fee_cents=1),
            cooldown_seconds=0,
            min_edge_cents=3,
        )
        strategy = CrossExchangeArbStrategy(cfg)

        # Raw edge = 5, but costs = 2 + 2 = 4, net = 1 < 3
        matched = _make_matched(kalshi_yes=47, poly_yes=52)
        signals = strategy.scan_opportunities([matched])
        assert len(signals) == 0

        # Raw edge = 10, costs = 4, net = 6 >= 3
        matched2 = _make_matched(kalshi_yes=40, poly_yes=50, strike=95000)
        signals2 = strategy.scan_opportunities([matched2])
        assert len(signals2) == 2

    def test_arb_quantity_from_config(self, strategy):
        """Quantity equals max_contracts_per_leg from config."""
        matched = _make_matched(kalshi_yes=40, poly_yes=55)
        signals = strategy.scan_opportunities([matched])
        for sig in signals:
            assert sig.quantity == 50  # Default max_contracts_per_leg

    def test_arb_cooldown(self):
        """Respects cooldown between scans."""
        cfg = CrossExchangeArbConfig(
            kalshi_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            polymarket_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            cooldown_seconds=60,
        )
        strategy = CrossExchangeArbStrategy(cfg)

        matched = _make_matched(kalshi_yes=40, poly_yes=55)

        # First scan succeeds
        signals1 = strategy.scan_opportunities([matched])
        assert len(signals1) == 2

        # Second scan within cooldown returns empty
        signals2 = strategy.scan_opportunities(
            [
                _make_matched(
                    kalshi_yes=30,
                    poly_yes=60,
                    strike=99000,
                )
            ]
        )
        assert len(signals2) == 0

    def test_arb_no_duplicate_pairs(self, strategy):
        """Cannot create a second pair for the same canonical contract."""
        matched = _make_matched(kalshi_yes=40, poly_yes=55)

        # First scan creates a pair
        signals1 = strategy.scan_opportunities([matched])
        assert len(signals1) == 2

        # Second scan for same contract → no new pair
        signals2 = strategy.scan_opportunities([matched])
        assert len(signals2) == 0


class TestArbFillTracking:
    """on_fill tracks leg completion and profit."""

    @pytest.fixture
    def strategy_with_pair(self):
        cfg = CrossExchangeArbConfig(
            kalshi_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            polymarket_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            cooldown_seconds=0,
        )
        strategy = CrossExchangeArbStrategy(cfg)
        matched = _make_matched(kalshi_yes=40, poly_yes=55)
        strategy.scan_opportunities([matched])
        return strategy

    @pytest.mark.asyncio
    async def test_fill_both_legs(self, strategy_with_pair):
        """Both legs fill → completed arb with correct profit."""
        strategy = strategy_with_pair
        pair = list(strategy._active_pairs.values())[0]

        # Fill Kalshi leg (YES at 40)
        await strategy.on_fill(pair.kalshi_leg.contract_id, pair.kalshi_leg.side.value, 40, 50)
        assert pair.status == "partial"

        # Fill Polymarket leg (NO at 45)
        await strategy.on_fill(
            pair.polymarket_leg.contract_id,
            pair.polymarket_leg.side.value,
            45,
            50,
        )
        assert pair.status == "filled"
        assert strategy._completed_arbs == 1
        # Profit: 100 - 40 - 45 = 15 per contract, * 50 = 750
        assert strategy._total_profit_cents == 750

    @pytest.mark.asyncio
    async def test_partial_fill(self, strategy_with_pair):
        """One leg fills, other doesn't → partial status."""
        strategy = strategy_with_pair
        pair = list(strategy._active_pairs.values())[0]

        await strategy.on_fill(pair.kalshi_leg.contract_id, pair.kalshi_leg.side.value, 40, 50)
        assert pair.status == "partial"
        assert strategy._completed_arbs == 0


class TestArbSummary:
    """summary() returns correct diagnostic counts."""

    def test_summary_empty(self):
        strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig())
        s = strategy.summary()
        assert s["completed_arbs"] == 0
        assert s["total_profit_cents"] == 0
        assert s["active_pairs"] == 0
        assert s["partial_fills"] == 0
        assert s["cancelled_pairs"] == 0

    @pytest.mark.asyncio
    async def test_summary_after_arb(self):
        cfg = CrossExchangeArbConfig(
            kalshi_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            polymarket_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            cooldown_seconds=0,
        )
        strategy = CrossExchangeArbStrategy(cfg)
        matched = _make_matched(kalshi_yes=40, poly_yes=55)
        strategy.scan_opportunities([matched])

        s = strategy.summary()
        assert s["active_pairs"] == 1
        assert s["total_pairs_tracked"] == 1


class TestArbAbortAndStale:
    """Pair abort and stale detection."""

    def test_abort_pair(self):
        cfg = CrossExchangeArbConfig(
            kalshi_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            polymarket_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            cooldown_seconds=0,
        )
        strategy = CrossExchangeArbStrategy(cfg)
        matched = _make_matched(kalshi_yes=40, poly_yes=55)
        strategy.scan_opportunities([matched])

        pair_id = list(strategy._active_pairs.keys())[0]
        result = strategy.abort_pair(pair_id)
        assert result is not None  # Returns the aborted ArbPair
        assert result.status == "aborted"

        # Aborting again returns None (already aborted)
        assert strategy.abort_pair(pair_id) is None

    @pytest.mark.asyncio
    async def test_get_stale_pairs(self):
        cfg = CrossExchangeArbConfig(
            kalshi_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            polymarket_cost=CostModel(slippage_cents=0, exchange_fee_cents=0),
            cooldown_seconds=0,
            unhedged_timeout_seconds=30.0,
        )
        strategy = CrossExchangeArbStrategy(cfg)
        matched = _make_matched(kalshi_yes=40, poly_yes=55)
        strategy.scan_opportunities([matched])

        pair = list(strategy._active_pairs.values())[0]
        # Fill one leg to make it partial
        await strategy.on_fill(pair.kalshi_leg.contract_id, pair.kalshi_leg.side.value, 40, 50)

        # Backdate creation to trigger staleness
        pair.kalshi_leg.created_at = datetime.now(UTC) - timedelta(seconds=60)
        pair.polymarket_leg.created_at = datetime.now(UTC) - timedelta(seconds=60)

        stale = strategy.get_stale_pairs()
        assert len(stale) == 1
        assert stale[0].pair_id == pair.pair_id


class TestArbOnMarketData:
    """on_market_data returns empty (ABC compliance)."""

    @pytest.mark.asyncio
    async def test_on_market_data_returns_empty(self):
        strategy = CrossExchangeArbStrategy()
        from sibyl.markets.base import MarketData

        md = MarketData(
            contract_id="TEST",
            last_price_cents=50,
            yes_bid_cents=45,
            yes_ask_cents=55,
            volume_24h=1000,
            open_interest=500,
        )
        signals = await strategy.on_market_data("TEST", md)
        assert signals == []
