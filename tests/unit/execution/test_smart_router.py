"""Tests for SmartOrderRouter — price-comparison routing across exchanges.

Covers:
  - SmartRouterConfig validation
  - RoutingDecision frozen dataclass
  - SmartOrderRouter routing logic (price, price_discovery, fallback)
  - Orderbook caching with TTL
  - Effective price computation with DynamicCostModel
  - Latency adjustment
  - Fallback on missing orderbooks
  - Fallback on exceptions
  - submit_signals delegation (inherits from DualExchangeExecutor)
  - Statistics and diagnostics
  - Schema integration
  - Factory integration
"""

from __future__ import annotations

import time
from dataclasses import FrozenInstanceError
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.dual_executor import DualExchangeExecutor
from sibyl.execution.smart_router import (
    RoutingDecision,
    SmartOrderRouter,
    SmartRouterConfig,
)
from sibyl.execution.trade_executor import (
    DynamicCostModel,
    TradeExecutor,
)
from sibyl.markets.base import (
    Order,
    OrderBook,
    OrderBookLevel,
    OrderStatus,
    Side,
)
from sibyl.trading.signal import Signal

# ============================================================
# Helpers
# ============================================================


def _make_signal(
    contract_id: str = "BTC-26FEB-50K",
    side: Side = Side.YES,
    price_cents: int = 50,
    quantity: int = 10,
    target_exchange: str = "kalshi",
    **extra_meta,
) -> Signal:
    """Build a minimal test signal."""
    meta = {"target_exchange": target_exchange, **extra_meta}
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="directional",
        domain="crypto",
        metadata=meta,
    )


def _make_orderbook(
    contract_id: str = "BTC-26FEB-50K",
    best_bid: int = 48,
    best_ask: int = 52,
    depth: int = 100,
) -> OrderBook:
    """Build a minimal OrderBook with one level on each side."""
    bids = [OrderBookLevel(price_cents=best_bid, quantity=depth)]
    asks = [OrderBookLevel(price_cents=best_ask, quantity=depth)]
    return OrderBook(
        contract_id=contract_id,
        yes_bids=bids,
        yes_asks=asks,
    )


def _make_order(
    order_id: str = "ORD-1",
    status: OrderStatus = OrderStatus.FILLED,
    price_cents: int = 50,
) -> Order:
    """Build a minimal Order for testing."""
    return Order(
        order_id=order_id,
        contract_id="BTC-26FEB-50K",
        side=Side.YES,
        price_cents=price_cents,
        quantity=10,
        status=status,
        avg_fill_price_cents=price_cents,
        filled_quantity=10,
    )


def _make_executor(name: str = "kalshi") -> TradeExecutor:
    """Create a mock TradeExecutor with an async client."""
    client = AsyncMock()
    client.get_orderbook = AsyncMock(return_value=_make_orderbook())
    executor = MagicMock(spec=TradeExecutor)
    executor._client = client
    executor.submit_signal = AsyncMock(return_value=_make_order())
    executor.submit_signals = AsyncMock(return_value=[_make_order()])
    executor.cancel_all = AsyncMock(return_value=0)
    executor.sweep_stale_orders = AsyncMock(return_value=[])
    executor.stats = {"submitted": 0, "filled": 0, "rejected": 0, "active_orders": 0}
    return executor


# ============================================================
# SmartRouterConfig tests
# ============================================================


class TestSmartRouterConfig:
    """Tests for SmartRouterConfig validation."""

    def test_default_values(self):
        cfg = SmartRouterConfig()
        assert cfg.use_smart_routing is True
        assert cfg.min_price_advantage_cents == 1
        assert cfg.cache_ttl_seconds == 5.0
        assert cfg.use_price_discovery_tiebreak is True
        assert cfg.min_is_advantage == 0.05
        assert cfg.use_latency_adjustment is True

    def test_custom_values(self):
        cfg = SmartRouterConfig(
            min_price_advantage_cents=3,
            cache_ttl_seconds=10.0,
            min_is_advantage=0.10,
        )
        assert cfg.min_price_advantage_cents == 3
        assert cfg.cache_ttl_seconds == 10.0
        assert cfg.min_is_advantage == 0.10

    def test_rejects_negative_advantage(self):
        with pytest.raises(ValueError, match="min_price_advantage_cents"):
            SmartRouterConfig(min_price_advantage_cents=-1)

    def test_rejects_negative_ttl(self):
        with pytest.raises(ValueError, match="cache_ttl_seconds"):
            SmartRouterConfig(cache_ttl_seconds=-1.0)

    def test_rejects_invalid_is_advantage(self):
        with pytest.raises(ValueError, match="min_is_advantage"):
            SmartRouterConfig(min_is_advantage=1.5)

    def test_accepts_zero_advantage(self):
        cfg = SmartRouterConfig(min_price_advantage_cents=0)
        assert cfg.min_price_advantage_cents == 0


# ============================================================
# RoutingDecision tests
# ============================================================


class TestRoutingDecision:
    """Tests for the frozen RoutingDecision dataclass."""

    def test_frozen(self):
        rd = RoutingDecision(
            chosen_exchange="kalshi",
            kalshi_effective_cents=50.0,
            polymarket_effective_cents=52.0,
            advantage_cents=2.0,
            reason="price",
        )
        with pytest.raises(FrozenInstanceError):
            rd.chosen_exchange = "polymarket"  # type: ignore[misc]

    def test_fields(self):
        rd = RoutingDecision(
            chosen_exchange="polymarket",
            kalshi_effective_cents=51.5,
            polymarket_effective_cents=49.5,
            advantage_cents=2.0,
            reason="price_discovery",
        )
        assert rd.chosen_exchange == "polymarket"
        assert rd.kalshi_effective_cents == 51.5
        assert rd.polymarket_effective_cents == 49.5
        assert rd.advantage_cents == 2.0
        assert rd.reason == "price_discovery"


# ============================================================
# SmartOrderRouter — basic routing tests
# ============================================================


class TestSmartOrderRouterRouting:
    """Tests for core routing logic."""

    @pytest.mark.asyncio
    async def test_routes_to_cheaper_exchange_kalshi(self):
        """Route to Kalshi when it has better effective price (lower mid)."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Kalshi mid = 48, Polymarket mid = 53 -> Kalshi is cheaper
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=52, best_ask=54)

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig(min_price_advantage_cents=1))
        signal = _make_signal()
        await router.submit_signal(signal)

        # Kalshi should have received the signal (cheaper effective price)
        kalshi.submit_signal.assert_called_once()
        poly.submit_signal.assert_not_called()

    @pytest.mark.asyncio
    async def test_routes_to_cheaper_exchange_polymarket(self):
        """Route to Polymarket when it has better effective price (lower mid)."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Kalshi mid = 55, Polymarket mid = 48 -> Polymarket is cheaper
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=54, best_ask=56)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig(min_price_advantage_cents=1))
        signal = _make_signal()
        await router.submit_signal(signal)

        poly.submit_signal.assert_called_once()
        kalshi.submit_signal.assert_not_called()

    @pytest.mark.asyncio
    async def test_disabled_routing_falls_back(self):
        """When smart routing is disabled, use parent metadata dispatch."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(use_smart_routing=False),
        )
        signal = _make_signal(target_exchange="polymarket")
        await router.submit_signal(signal)

        # Should route to polymarket via metadata (parent behavior)
        poly.submit_signal.assert_called_once()
        kalshi.submit_signal.assert_not_called()
        assert router.routing_stats["fallback_routes"] == 1

    @pytest.mark.asyncio
    async def test_fallback_on_exception(self):
        """Falls back to parent routing when smart route raises."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Make both orderbook fetches fail
        kalshi._client.get_orderbook.side_effect = Exception("API down")
        poly._client.get_orderbook.side_effect = Exception("API down")

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig())
        signal = _make_signal(target_exchange="kalshi")
        await router.submit_signal(signal)

        # Should fall back to parent routing (kalshi via metadata)
        kalshi.submit_signal.assert_called_once()
        assert router.routing_stats["fallback_routes"] >= 1

    @pytest.mark.asyncio
    async def test_fallback_when_both_orderbooks_missing(self):
        """Route to fallback when both orderbook fetches return None."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        kalshi._client.get_orderbook.side_effect = Exception("timeout")
        poly._client.get_orderbook.side_effect = Exception("timeout")

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig())
        signal = _make_signal(target_exchange="polymarket")

        # The smart_route fails entirely -> falls back to super().submit_signal()
        await router.submit_signal(signal)
        # Fallback uses signal.metadata["target_exchange"] = "polymarket"
        poly.submit_signal.assert_called_once()

    @pytest.mark.asyncio
    async def test_routes_to_only_available_exchange_kalshi(self):
        """When only Kalshi orderbook is available, route to Kalshi."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=49, best_ask=51)
        poly._client.get_orderbook.side_effect = Exception("API down")

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig())
        signal = _make_signal()
        await router.submit_signal(signal)

        kalshi.submit_signal.assert_called_once()

    @pytest.mark.asyncio
    async def test_routes_to_only_available_exchange_polymarket(self):
        """When only Polymarket orderbook is available, route to Polymarket."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        kalshi._client.get_orderbook.side_effect = Exception("API down")
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=49, best_ask=51)

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig())
        signal = _make_signal()
        await router.submit_signal(signal)

        poly.submit_signal.assert_called_once()


# ============================================================
# Price discovery tiebreak tests
# ============================================================


class TestPriceDiscoveryTiebreak:
    """Tests for information share tiebreak routing."""

    @pytest.mark.asyncio
    async def test_tiebreak_routes_to_discovery_leader(self):
        """When prices are similar, route to exchange with higher IS."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Same effective price on both exchanges
        ob = _make_orderbook(best_bid=49, best_ask=51)
        kalshi._client.get_orderbook.return_value = ob
        poly._client.get_orderbook.return_value = ob

        # Kalshi leads price discovery (IS > 0.5)
        mock_pd = MagicMock()
        mock_result = MagicMock()
        mock_result.is_valid = True
        mock_result.venue1_share = 0.65  # Kalshi leads
        mock_result.venue2_share = 0.35
        mock_pd.compute.return_value = mock_result

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=5),
            price_discovery=mock_pd,
        )
        signal = _make_signal()
        await router.submit_signal(signal)

        kalshi.submit_signal.assert_called_once()
        assert router.routing_stats["price_discovery_routes"] == 1

    @pytest.mark.asyncio
    async def test_tiebreak_routes_to_polymarket_leader(self):
        """When Polymarket leads price discovery, route there."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        ob = _make_orderbook(best_bid=49, best_ask=51)
        kalshi._client.get_orderbook.return_value = ob
        poly._client.get_orderbook.return_value = ob

        mock_pd = MagicMock()
        mock_result = MagicMock()
        mock_result.is_valid = True
        mock_result.venue1_share = 0.35
        mock_result.venue2_share = 0.65  # Polymarket leads
        mock_pd.compute.return_value = mock_result

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=5),
            price_discovery=mock_pd,
        )
        signal = _make_signal()
        await router.submit_signal(signal)

        poly.submit_signal.assert_called_once()

    @pytest.mark.asyncio
    async def test_tiebreak_skipped_when_is_too_close(self):
        """When IS difference < min_is_advantage, fall back."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        ob = _make_orderbook(best_bid=49, best_ask=51)
        kalshi._client.get_orderbook.return_value = ob
        poly._client.get_orderbook.return_value = ob

        mock_pd = MagicMock()
        mock_result = MagicMock()
        mock_result.is_valid = True
        mock_result.venue1_share = 0.51  # Only 2% difference
        mock_result.venue2_share = 0.49
        mock_pd.compute.return_value = mock_result

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=5, min_is_advantage=0.10),
            price_discovery=mock_pd,
        )
        signal = _make_signal(target_exchange="kalshi")
        await router.submit_signal(signal)

        # Falls back to metadata routing
        kalshi.submit_signal.assert_called_once()
        assert router.routing_stats["fallback_routes"] >= 1

    @pytest.mark.asyncio
    async def test_tiebreak_disabled(self):
        """When price discovery tiebreak is disabled, fall back."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        ob = _make_orderbook(best_bid=49, best_ask=51)
        kalshi._client.get_orderbook.return_value = ob
        poly._client.get_orderbook.return_value = ob

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(
                min_price_advantage_cents=5,
                use_price_discovery_tiebreak=False,
            ),
        )
        signal = _make_signal(target_exchange="polymarket")
        await router.submit_signal(signal)

        # Falls back to metadata — target_exchange=polymarket
        poly.submit_signal.assert_called_once()

    @pytest.mark.asyncio
    async def test_tiebreak_with_invalid_result(self):
        """When PriceDiscoveryShare.compute() returns invalid result, fall back."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        ob = _make_orderbook(best_bid=49, best_ask=51)
        kalshi._client.get_orderbook.return_value = ob
        poly._client.get_orderbook.return_value = ob

        mock_pd = MagicMock()
        mock_result = MagicMock()
        mock_result.is_valid = False  # Invalid result
        mock_pd.compute.return_value = mock_result

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=5),
            price_discovery=mock_pd,
        )
        signal = _make_signal(target_exchange="kalshi")
        await router.submit_signal(signal)

        kalshi.submit_signal.assert_called_once()
        assert router.routing_stats["fallback_routes"] >= 1

    @pytest.mark.asyncio
    async def test_tiebreak_with_no_pd_result(self):
        """When PriceDiscoveryShare.compute() returns None, fall back."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        ob = _make_orderbook(best_bid=49, best_ask=51)
        kalshi._client.get_orderbook.return_value = ob
        poly._client.get_orderbook.return_value = ob

        mock_pd = MagicMock()
        mock_pd.compute.return_value = None

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=5),
            price_discovery=mock_pd,
        )
        signal = _make_signal(target_exchange="kalshi")
        await router.submit_signal(signal)

        kalshi.submit_signal.assert_called_once()


# ============================================================
# Circuit-breaker cross-venue failover (regression guard)
# ============================================================


class TestCircuitBreakerFailover:
    """A circuit-breaker no-op on the smart-routed exchange must fail over to
    the other exchange, not silently return None.

    Regression: ``TradeExecutor.submit_signal`` now returns ``None`` on a CB
    skip instead of raising, so the router's ``except Exception`` fallback no
    longer fires. ``submit_signal`` must fall through to the parent metadata
    dispatch on ``None`` — a per-contract CB is per-VENUE-executor (each
    exchange has independent CB state).
    """

    @pytest.mark.asyncio
    async def test_cb_open_on_chosen_fails_over_to_other(self):
        """Smart-routed (chosen) exchange CB-skips (None); the other exchange is
        healthy → returns the OTHER exchange's Order, NOT None."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Kalshi is cheaper → chosen. Kalshi CB-skips (None); Polymarket healthy.
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=54, best_ask=56)
        kalshi.submit_signal = AsyncMock(return_value=None)  # circuit-breaker skip
        poly_order = _make_order(order_id="POLY-FALLBACK")
        poly.submit_signal = AsyncMock(return_value=poly_order)

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig(min_price_advantage_cents=1))
        order = await router.submit_signal(_make_signal(target_exchange="kalshi"))

        assert order is poly_order  # failed over to the other exchange
        kalshi.submit_signal.assert_awaited_once()
        poly.submit_signal.assert_awaited_once()
        # Smart route chose on price; the CB failover adds exactly one fallback.
        assert router.routing_stats["fallback_routes"] == 1

    @pytest.mark.asyncio
    async def test_cb_open_on_both_returns_none(self):
        """Both exchanges' CBs are open (both return None) → returns None (a
        legitimate both-venue no-op), does not raise."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=54, best_ask=56)
        kalshi.submit_signal = AsyncMock(return_value=None)
        poly.submit_signal = AsyncMock(return_value=None)

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig(min_price_advantage_cents=1))
        order = await router.submit_signal(_make_signal(target_exchange="kalshi"))

        assert order is None
        kalshi.submit_signal.assert_awaited_once()
        poly.submit_signal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_real_exception_on_chosen_still_falls_back(self):
        """A real exchange EXCEPTION (not a CB no-op) still falls back via the
        existing ``except`` path → parent metadata dispatch (behavior preserved)."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Kalshi is cheaper → chosen — but its submit raises a transient error.
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=54, best_ask=56)
        kalshi.submit_signal = AsyncMock(side_effect=RuntimeError("API down"))

        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig(min_price_advantage_cents=1))
        # target_exchange=polymarket → the ``except`` fallback's super() dispatch
        # routes to polymarket.
        order = await router.submit_signal(_make_signal(target_exchange="polymarket"))

        poly.submit_signal.assert_awaited_once()
        assert order is not None
        assert router.routing_stats["fallback_routes"] >= 1


# ============================================================
# Orderbook cache tests
# ============================================================


class TestOrderbookCache:
    """Tests for the TTL-based orderbook cache."""

    @pytest.mark.asyncio
    async def test_cache_avoids_duplicate_fetches(self):
        """Second request within TTL uses cached orderbook."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=48, best_ask=52)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=45, best_ask=55)

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(cache_ttl_seconds=10.0, min_price_advantage_cents=1),
        )

        signal = _make_signal()
        await router.submit_signal(signal)
        await router.submit_signal(signal)

        # Each exchange fetched only once (second call uses cache)
        assert kalshi._client.get_orderbook.call_count == 1
        assert poly._client.get_orderbook.call_count == 1
        assert router.routing_stats["cache_hits"] >= 2  # Both exchanges hit cache on 2nd call

    @pytest.mark.asyncio
    async def test_cache_expires_after_ttl(self):
        """After TTL, cache is stale and re-fetches."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=48, best_ask=52)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=45, best_ask=55)

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(cache_ttl_seconds=0.0, min_price_advantage_cents=1),
        )

        signal = _make_signal()
        await router.submit_signal(signal)
        await router.submit_signal(signal)

        # With TTL=0, every call fetches fresh
        assert kalshi._client.get_orderbook.call_count == 2
        assert poly._client.get_orderbook.call_count == 2

    def test_clear_cache(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly)

        # Pre-populate cache
        ob = _make_orderbook()
        router._ob_cache["kalshi:TEST"] = (time.monotonic(), ob)
        assert len(router._ob_cache) == 1

        router.clear_cache()
        assert len(router._ob_cache) == 0

    def test_evict_stale(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig(cache_ttl_seconds=0.1))

        ob = _make_orderbook()
        # Insert entry with old timestamp
        router._ob_cache["kalshi:OLD"] = (time.monotonic() - 10.0, ob)
        router._ob_cache["kalshi:NEW"] = (time.monotonic(), ob)

        evicted = router.evict_stale()
        assert evicted == 1
        assert "kalshi:OLD" not in router._ob_cache
        assert "kalshi:NEW" in router._ob_cache


# ============================================================
# Effective price computation tests
# ============================================================


class TestEffectivePrice:
    """Tests for _effective_price computation."""

    def test_effective_price_with_no_cost_model(self):
        """Without cost model, effective price = mid."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly)

        ob = _make_orderbook(best_bid=48, best_ask=52)
        signal = _make_signal()

        eff = router._effective_price(ob, signal, None)
        assert eff == 50.0  # mid = (48 + 52) / 2

    def test_effective_price_with_cost_model(self):
        """With cost model, effective price = mid + slippage."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        cost_model = DynamicCostModel(slippage_cents=2)
        router = SmartOrderRouter(kalshi, poly)

        ob = _make_orderbook(best_bid=48, best_ask=52, depth=100)
        signal = _make_signal(quantity=10)

        eff = router._effective_price(ob, signal, cost_model)
        # mid = 50, slippage should be > 0
        assert eff > 50.0

    def test_effective_price_no_mid(self):
        """When orderbook has no bids/asks, use signal price."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly)

        empty_ob = OrderBook(contract_id="TEST", yes_bids=[], yes_asks=[])
        signal = _make_signal(price_cents=55)

        eff = router._effective_price(empty_ob, signal, None)
        assert eff == 55.0


# ============================================================
# Latency adjustment tests
# ============================================================


class TestLatencyAdjustment:
    """Tests for latency-based price adjustments."""

    def test_latency_adjustment_increases_effective_price(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        mock_tracker = MagicMock()
        mock_tracker.estimated_cost_bps.return_value = 5.0  # 5 bps

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(use_latency_adjustment=True),
            latency_tracker=mock_tracker,
        )

        adjusted = router._adjust_for_latency(50.0, "kalshi", Side.YES)
        assert adjusted > 50.0

    def test_latency_adjustment_disabled(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(use_latency_adjustment=False),
        )

        adjusted = router._adjust_for_latency(50.0, "kalshi", Side.YES)
        assert adjusted == 50.0

    def test_latency_adjustment_no_tracker(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(use_latency_adjustment=True),
            latency_tracker=None,
        )

        adjusted = router._adjust_for_latency(50.0, "kalshi", Side.YES)
        assert adjusted == 50.0

    @pytest.mark.asyncio
    async def test_latency_affects_routing_decision(self):
        """Higher latency exchange should be penalized in routing."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Same orderbook on both
        ob = _make_orderbook(best_bid=49, best_ask=51)
        kalshi._client.get_orderbook.return_value = ob
        poly._client.get_orderbook.return_value = ob

        # Kalshi has much higher latency
        mock_tracker = MagicMock()

        def cost_by_exchange(exchange):
            if exchange == "kalshi":
                return 200.0  # Very high
            return 0.0

        mock_tracker.estimated_cost_bps.side_effect = cost_by_exchange

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(use_latency_adjustment=True, min_price_advantage_cents=1),
            latency_tracker=mock_tracker,
        )

        signal = _make_signal()
        await router.submit_signal(signal)

        # Polymarket should win due to lower latency
        poly.submit_signal.assert_called_once()


# ============================================================
# Inheritance and DualExchangeExecutor compatibility
# ============================================================


class TestInheritance:
    """SmartOrderRouter is a DualExchangeExecutor."""

    def test_is_subclass(self):
        assert issubclass(SmartOrderRouter, DualExchangeExecutor)

    def test_instance_check(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly)
        assert isinstance(router, DualExchangeExecutor)

    @pytest.mark.asyncio
    async def test_submit_signals_delegates_to_parent(self):
        """submit_signals is inherited from DualExchangeExecutor (batch routing)."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly, SmartRouterConfig(use_smart_routing=False))

        signals = [
            _make_signal(target_exchange="kalshi"),
            _make_signal(target_exchange="polymarket"),
        ]
        await router.submit_signals(signals)

        kalshi.submit_signals.assert_called_once()
        poly.submit_signals.assert_called_once()

    @pytest.mark.asyncio
    async def test_cancel_all_delegates(self):
        """cancel_all is inherited from DualExchangeExecutor."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly)

        await router.cancel_all()
        kalshi.cancel_all.assert_called_once()
        poly.cancel_all.assert_called_once()

    @pytest.mark.asyncio
    async def test_sweep_stale_orders_delegates(self):
        """sweep_stale_orders is inherited from DualExchangeExecutor."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly)

        await router.sweep_stale_orders()
        kalshi.sweep_stale_orders.assert_called_once()
        poly.sweep_stale_orders.assert_called_once()


# ============================================================
# Statistics and diagnostics
# ============================================================


class TestDiagnostics:
    """Tests for routing statistics and diagnostics."""

    def test_initial_stats(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly)

        stats = router.routing_stats
        assert stats["smart_routes"] == 0
        assert stats["fallback_routes"] == 0
        assert stats["price_routes"] == 0
        assert stats["price_discovery_routes"] == 0
        assert stats["cache_hits"] == 0
        assert stats["cache_misses"] == 0

    @pytest.mark.asyncio
    async def test_stats_accumulate(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Clear price advantage: Kalshi mid=48, Poly mid=54 -> 6 cent diff
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=53, best_ask=55)

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=1, cache_ttl_seconds=0.0),
        )

        for _ in range(3):
            await router.submit_signal(_make_signal())

        assert router.routing_stats["smart_routes"] == 3
        assert router.routing_stats["price_routes"] == 3

    def test_merged_stats_includes_routing(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(kalshi, poly)

        merged = router.stats
        assert "routing" in merged
        assert "kalshi" in merged
        assert "polymarket" in merged

    @pytest.mark.asyncio
    async def test_last_decisions_recorded(self):
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Kalshi mid=48, Poly mid=55 -> clear price advantage
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=54, best_ask=56)

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=1, cache_ttl_seconds=0.0),
        )

        await router.submit_signal(_make_signal())

        assert len(router.last_decisions) == 1
        decision = router.last_decisions[0]
        assert isinstance(decision, RoutingDecision)
        assert decision.chosen_exchange == "kalshi"
        assert decision.reason == "price"

    @pytest.mark.asyncio
    async def test_last_decisions_bounded(self):
        """Decisions list doesn't grow unbounded."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Kalshi mid=48, Poly mid=55
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=54, best_ask=56)

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=1, cache_ttl_seconds=0.0),
        )

        # Submit more than 100 signals
        for _ in range(105):
            await router.submit_signal(_make_signal())

        assert len(router.last_decisions) <= 100


# ============================================================
# Schema integration
# ============================================================


class TestSchemaIntegration:
    """Tests for SmartRouterConfig in SibylConfig schema."""

    def test_schema_has_smart_router(self):
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        assert hasattr(cfg, "smart_router")

    def test_schema_default_disabled(self):
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        assert cfg.smart_router.enabled is False

    def test_schema_smart_router_fields(self):
        from sibyl.config.schema import SmartRouterConfig as SchemaCfg

        cfg = SchemaCfg()
        assert cfg.min_price_advantage_cents == 1
        assert cfg.cache_ttl_seconds == 5.0
        assert cfg.use_price_discovery_tiebreak is True
        assert cfg.min_is_advantage == 0.05
        assert cfg.use_latency_adjustment is True


# ============================================================
# Signal metadata propagation
# ============================================================


class TestSignalMetadata:
    """Tests that signal metadata is correctly updated for routing."""

    @pytest.mark.asyncio
    async def test_signal_metadata_updated_to_chosen_exchange(self):
        """Routed signal should have target_exchange set to chosen exchange."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Kalshi mid=48, Poly mid=55 -> Kalshi clearly cheaper
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=54, best_ask=56)

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=1),
        )

        # Signal originally targets polymarket, but kalshi is cheaper
        signal = _make_signal(target_exchange="polymarket")
        await router.submit_signal(signal)

        # Should route to kalshi despite original metadata
        kalshi.submit_signal.assert_called_once()
        routed_signal = kalshi.submit_signal.call_args[0][0]
        assert routed_signal.metadata["target_exchange"] == "kalshi"

    @pytest.mark.asyncio
    async def test_original_signal_metadata_preserved(self):
        """Other metadata fields should be preserved."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        # Kalshi mid=48, Poly mid=55 -> Kalshi clearly cheaper
        kalshi._client.get_orderbook.return_value = _make_orderbook(best_bid=47, best_ask=49)
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=54, best_ask=56)

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=1),
        )

        signal = _make_signal(target_exchange="polymarket", extra_field="keep_me")
        await router.submit_signal(signal)

        routed_signal = kalshi.submit_signal.call_args[0][0]
        assert routed_signal.metadata.get("extra_field") == "keep_me"


# ============================================================
# Edge cases
# ============================================================


class TestEdgeCases:
    """Tests for edge cases and boundary conditions."""

    @pytest.mark.asyncio
    async def test_empty_orderbook_fallback_to_available(self):
        """When one orderbook is empty, route to the exchange with data."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        empty_ob = OrderBook(contract_id="TEST", yes_bids=[], yes_asks=[])
        kalshi._client.get_orderbook.return_value = empty_ob
        poly._client.get_orderbook.return_value = _make_orderbook(best_bid=49, best_ask=51)

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=1),
        )

        signal = _make_signal(price_cents=55)
        await router.submit_signal(signal)

        # Both orderbooks returned (no exception), so both are "available"
        # Kalshi empty OB -> mid=None -> effective_price = signal_price = 55
        # Poly -> mid=50
        # Poly cheaper -> route there. But the price difference of 5 >= threshold 1
        # so this is a "price" route to poly (since 50 < 55)
        poly.submit_signal.assert_called_once()

    @pytest.mark.asyncio
    async def test_same_prices_no_pd_fallback(self):
        """When prices are identical and no price discovery, fall back."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        ob = _make_orderbook(best_bid=49, best_ask=51)
        kalshi._client.get_orderbook.return_value = ob
        poly._client.get_orderbook.return_value = ob

        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(min_price_advantage_cents=1),
        )

        signal = _make_signal(target_exchange="polymarket")
        await router.submit_signal(signal)

        # Prices equal -> falls back to metadata routing
        poly.submit_signal.assert_called_once()
        assert router.routing_stats["fallback_routes"] >= 1

    @pytest.mark.asyncio
    async def test_large_quantity_affects_slippage(self):
        """Larger order quantity should increase slippage estimate."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")

        cost_model = DynamicCostModel(
            slippage_cents=1,
            impact_coefficient=1.0,
            min_depth_for_estimate=5,
        )
        router = SmartOrderRouter(kalshi, poly, cost_model_kalshi=cost_model)

        ob = _make_orderbook(best_bid=48, best_ask=52, depth=50)

        small_signal = _make_signal(quantity=5)
        large_signal = _make_signal(quantity=40)

        eff_small = router._effective_price(ob, small_signal, cost_model)
        eff_large = router._effective_price(ob, large_signal, cost_model)

        assert eff_large > eff_small

    def test_zero_ttl_means_no_caching(self):
        """TTL=0 means cache always expires."""
        kalshi = _make_executor("kalshi")
        poly = _make_executor("polymarket")
        router = SmartOrderRouter(
            kalshi,
            poly,
            SmartRouterConfig(cache_ttl_seconds=0.0),
        )

        ob = _make_orderbook()
        router._ob_cache["test:TEST"] = (time.monotonic(), ob)

        evicted = router.evict_stale()
        assert evicted == 1
