"""Tests for MultiVenueRouter — N-venue domain-aware routing with APY carry."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.multi_venue_router import (
    ALL_DOMAINS,
    MultiVenueConfig,
    MultiVenueDecision,
    MultiVenueRouter,
    VenueConfig,
)
from sibyl.markets.base import OrderBook, OrderBookLevel, Side
from sibyl.trading.signal import Signal

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_signal(
    contract_id: str = "TEST-YES",
    domain: str = "nfl",
    price_cents: int = 50,
    side: Side = Side.YES,
    metadata: dict | None = None,
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=10,
        price_cents=price_cents,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
        domain=domain,
        metadata=metadata or {},
    )


def _make_orderbook(
    contract_id: str = "TEST-YES",
    bid: int = 48,
    ask: int = 52,
) -> OrderBook:
    return OrderBook(
        contract_id=contract_id,
        yes_bids=[OrderBookLevel(price_cents=bid, quantity=100)],
        yes_asks=[OrderBookLevel(price_cents=ask, quantity=100)],
    )


def _make_executor(orderbook: OrderBook | None = None) -> MagicMock:
    """Create a mock TradeExecutor with an orderbook-returning client."""
    exec_mock = MagicMock()
    exec_mock._client = MagicMock()
    if orderbook is not None:
        exec_mock._client.get_orderbook = AsyncMock(return_value=orderbook)
    else:
        exec_mock._client.get_orderbook = AsyncMock(side_effect=Exception("No orderbook"))

    # submit_signal returns a mock Order
    result_order = MagicMock()
    result_order.order_id = "mock-order-1"
    exec_mock.submit_signal = AsyncMock(return_value=result_order)
    return exec_mock


# ---------------------------------------------------------------------------
# Initialization
# ---------------------------------------------------------------------------


class TestMultiVenueRouterInit:
    """Test router construction and validation."""

    def test_requires_at_least_one_venue(self):
        with pytest.raises(ValueError, match="At least one venue"):
            MultiVenueRouter({})

    def test_initializes_stats(self):
        router = MultiVenueRouter(
            {
                "kalshi": VenueConfig(executor=MagicMock()),
            }
        )
        assert router.routing_stats["total_routes"] == 0
        assert router.venue_routes["kalshi"] == 0

    def test_config_defaults(self):
        config = MultiVenueConfig()
        assert config.use_smart_routing is True
        assert config.min_price_advantage_cents == 1
        assert config.carry_holding_days == 14.0
        assert config.default_venue == "kalshi"

    def test_config_negative_advantage_rejected(self):
        with pytest.raises(ValueError, match="min_price_advantage_cents"):
            MultiVenueConfig(min_price_advantage_cents=-1)


# ---------------------------------------------------------------------------
# Domain eligibility
# ---------------------------------------------------------------------------


class TestDomainEligibility:
    """Test _eligible_venues filtering."""

    def test_all_domains_venue_matches_any_signal(self):
        router = MultiVenueRouter(
            {
                "kalshi": VenueConfig(executor=MagicMock(), domains=ALL_DOMAINS),
            }
        )
        eligible = router._eligible_venues("nfl")
        assert "kalshi" in eligible

    def test_restricted_domain_matches_only_target(self):
        router = MultiVenueRouter(
            {
                "kalshi": VenueConfig(executor=MagicMock(), domains=ALL_DOMAINS),
                "forecastex": VenueConfig(
                    executor=MagicMock(),
                    domains=frozenset({"economics", "weather"}),
                ),
            }
        )
        assert "forecastex" in router._eligible_venues("economics")
        assert "forecastex" in router._eligible_venues("weather")
        assert "forecastex" not in router._eligible_venues("nfl")

    def test_empty_domain_returns_all(self):
        """Signals without a domain match all venues."""
        router = MultiVenueRouter(
            {
                "kalshi": VenueConfig(executor=MagicMock()),
                "kraken": VenueConfig(
                    executor=MagicMock(),
                    domains=frozenset({"crypto"}),
                ),
            }
        )
        eligible = router._eligible_venues("")
        assert len(eligible) == 2

    def test_case_insensitive(self):
        router = MultiVenueRouter(
            {
                "kraken": VenueConfig(
                    executor=MagicMock(),
                    domains=frozenset({"crypto"}),
                ),
            }
        )
        assert "kraken" in router._eligible_venues("CRYPTO")
        assert "kraken" in router._eligible_venues("Crypto")


# ---------------------------------------------------------------------------
# APY carry credit
# ---------------------------------------------------------------------------


class TestCarryCredit:
    """Test ForecastEx APY carry credit computation."""

    def test_forecastex_carry_14_days(self):
        # 50¢ contract, 3.83% APY, 14 days
        credit = MultiVenueRouter._carry_credit_cents(50, 0.0383, 14.0)
        expected = 50 * 0.0383 * (14 / 365)  # ≈ 0.0734
        assert abs(credit - expected) < 0.001

    def test_zero_apy_returns_zero(self):
        credit = MultiVenueRouter._carry_credit_cents(50, 0.0, 14.0)
        assert credit == 0.0

    def test_zero_holding_returns_zero(self):
        credit = MultiVenueRouter._carry_credit_cents(50, 0.0383, 0.0)
        assert credit == 0.0

    def test_higher_price_higher_carry(self):
        c_low = MultiVenueRouter._carry_credit_cents(20, 0.0383, 14.0)
        c_high = MultiVenueRouter._carry_credit_cents(80, 0.0383, 14.0)
        assert c_high > c_low

    def test_longer_hold_higher_carry(self):
        c_short = MultiVenueRouter._carry_credit_cents(50, 0.0383, 7.0)
        c_long = MultiVenueRouter._carry_credit_cents(50, 0.0383, 30.0)
        assert c_long > c_short


# ---------------------------------------------------------------------------
# Smart routing — price comparison
# ---------------------------------------------------------------------------


class TestSmartRouting:
    """Test price-comparison routing across venues."""

    @pytest.mark.asyncio
    async def test_routes_to_cheaper_venue(self):
        """Route to venue with lower effective price."""
        ob_cheap = _make_orderbook(bid=49, ask=51)  # mid=50
        ob_expensive = _make_orderbook(bid=47, ask=55)  # mid=51

        router = MultiVenueRouter(
            {
                "cheap": VenueConfig(executor=_make_executor(ob_cheap)),
                "expensive": VenueConfig(executor=_make_executor(ob_expensive)),
            },
            config=MultiVenueConfig(min_price_advantage_cents=0),
        )

        signal = _make_signal(domain="")
        await router.submit_signal(signal)

        decisions = router.last_decisions
        assert len(decisions) == 1
        assert decisions[0].chosen_venue == "cheap"

    @pytest.mark.asyncio
    async def test_single_eligible_venue(self):
        """When only one venue matches the domain, route there directly."""
        ob = _make_orderbook()
        router = MultiVenueRouter(
            {
                "kalshi": VenueConfig(
                    executor=_make_executor(ob),
                    domains=ALL_DOMAINS,
                ),
                "kraken": VenueConfig(
                    executor=_make_executor(ob),
                    domains=frozenset({"crypto"}),
                ),
            }
        )

        signal = _make_signal(domain="nfl")  # Only Kalshi handles NFL
        await router.submit_signal(signal)

        decisions = router.last_decisions
        assert len(decisions) == 1
        assert decisions[0].chosen_venue == "kalshi"
        assert decisions[0].reason == "single_venue"

    @pytest.mark.asyncio
    async def test_no_eligible_venue_falls_back(self):
        """Domain with no matching venue falls back to default."""
        router = MultiVenueRouter(
            {
                "kraken": VenueConfig(
                    executor=_make_executor(None),
                    domains=frozenset({"crypto"}),
                ),
            },
            config=MultiVenueConfig(default_venue="kraken"),
        )

        signal = _make_signal(domain="politics")  # No venue handles politics
        await router.submit_signal(signal)

        decisions = router.last_decisions
        assert decisions[0].reason == "no_eligible_venue"

    @pytest.mark.asyncio
    async def test_all_orderbooks_fail_falls_back(self):
        """When all orderbook fetches fail, fall back to default."""
        router = MultiVenueRouter(
            {
                "v1": VenueConfig(executor=_make_executor(None)),  # raises
                "v2": VenueConfig(executor=_make_executor(None)),  # raises
            },
            config=MultiVenueConfig(default_venue="v1"),
        )

        signal = _make_signal(domain="")
        await router.submit_signal(signal)

        assert router.routing_stats["fallback_routes"] >= 1


# ---------------------------------------------------------------------------
# APY carry routing
# ---------------------------------------------------------------------------


class TestCarryRouting:
    """Test that ForecastEx APY carry tilts routing."""

    @pytest.mark.asyncio
    async def test_carry_advantage_tilts_routing(self):
        """With equal prices, ForecastEx APY carry makes it cheaper."""
        ob = _make_orderbook(bid=49, ask=51)  # mid=50 for both

        router = MultiVenueRouter(
            {
                "kalshi": VenueConfig(executor=_make_executor(ob)),
                "forecastex": VenueConfig(
                    executor=_make_executor(ob),
                    domains=frozenset({"economics", "weather"}),
                    apy_rate=0.0383,
                ),
            },
            config=MultiVenueConfig(
                min_price_advantage_cents=0,  # Any advantage wins
                carry_holding_days=60.0,  # Long hold → significant carry
            ),
        )

        signal = _make_signal(domain="economics")
        await router.submit_signal(signal)

        decisions = router.last_decisions
        assert len(decisions) == 1
        # ForecastEx should win due to carry credit reducing effective price
        assert decisions[0].chosen_venue == "forecastex"
        assert decisions[0].carry_adjustment_cents > 0

    @pytest.mark.asyncio
    async def test_carry_does_not_affect_non_apy_venues(self):
        """Venues with apy_rate=0 get no carry adjustment."""
        ob_kalshi = _make_orderbook(bid=48, ask=52)  # mid=50
        ob_kraken = _make_orderbook(bid=49, ask=51)  # mid=50

        router = MultiVenueRouter(
            {
                "kalshi": VenueConfig(executor=_make_executor(ob_kalshi)),
                "kraken": VenueConfig(
                    executor=_make_executor(ob_kraken),
                    domains=frozenset({"crypto"}),
                    apy_rate=0.0,  # No carry
                ),
            },
            config=MultiVenueConfig(min_price_advantage_cents=0),
        )

        signal = _make_signal(domain="crypto")
        await router.submit_signal(signal)

        assert router.routing_stats["carry_adjustments"] == 0


# ---------------------------------------------------------------------------
# Fallback routing
# ---------------------------------------------------------------------------


class TestFallbackRouting:
    """Test fallback behavior when smart routing is disabled or fails."""

    @pytest.mark.asyncio
    async def test_disabled_smart_routing(self):
        """When smart routing is off, route to default venue."""
        exec_mock = _make_executor(_make_orderbook())
        router = MultiVenueRouter(
            {"kalshi": VenueConfig(executor=exec_mock)},
            config=MultiVenueConfig(use_smart_routing=False),
        )

        signal = _make_signal()
        await router.submit_signal(signal)

        assert router.routing_stats["fallback_routes"] >= 1
        exec_mock.submit_signal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_metadata_target_exchange(self):
        """Fallback respects signal.metadata['target_exchange']."""
        exec_a = _make_executor(None)
        exec_b = _make_executor(None)

        router = MultiVenueRouter(
            {
                "a": VenueConfig(executor=exec_a),
                "b": VenueConfig(executor=exec_b),
            },
            config=MultiVenueConfig(use_smart_routing=False),
        )

        signal = _make_signal(metadata={"target_exchange": "b"})
        await router.submit_signal(signal)

        exec_b.submit_signal.assert_awaited_once()


# ---------------------------------------------------------------------------
# Circuit-breaker cross-venue failover (regression guard)
# ---------------------------------------------------------------------------


class TestCircuitBreakerFailover:
    """A circuit-breaker no-op on the chosen venue must fail over to another
    venue, not silently return None.

    Regression: ``TradeExecutor.submit_signal`` now returns ``None`` on a CB
    skip instead of raising, so the router's ``except Exception`` fallback no
    longer fires. ``submit_signal`` must explicitly fail over on ``None`` — a
    per-contract CB is per-VENUE-executor (each venue has independent CB state),
    so a block on venue A does NOT mean venue B is blocked.
    """

    @staticmethod
    def _force_route_to(router: MultiVenueRouter, venue: str, monkeypatch) -> None:
        """Pin the router's smart-route decision to a specific venue."""

        async def _route(_sig):
            return MultiVenueDecision(
                chosen_venue=venue,
                venue_prices={},
                advantage_cents=0.0,
                reason="price",
            )

        monkeypatch.setattr(router, "_smart_route", _route)

    @pytest.mark.asyncio
    async def test_cb_open_on_primary_fails_over_to_fallback(self, monkeypatch):
        """Chosen venue CB-skips (None) but the fallback venue is healthy →
        returns the FALLBACK venue's Order (failover happened), NOT None."""
        primary = _make_executor(_make_orderbook())
        primary.submit_signal = AsyncMock(return_value=None)  # circuit-breaker skip
        fallback = _make_executor(_make_orderbook())
        fallback_order = MagicMock()
        fallback_order.order_id = "fallback-order"
        fallback.submit_signal = AsyncMock(return_value=fallback_order)

        router = MultiVenueRouter(
            {
                "primary": VenueConfig(executor=primary),
                "fallback": VenueConfig(executor=fallback),
            },
            config=MultiVenueConfig(default_venue="fallback"),
        )
        self._force_route_to(router, "primary", monkeypatch)

        order = await router.submit_signal(_make_signal(domain=""))

        assert order is fallback_order
        primary.submit_signal.assert_awaited_once()
        fallback.submit_signal.assert_awaited_once()
        # One signal routed, one failover — counters stay honest.
        assert router.routing_stats["total_routes"] == 1
        assert router.routing_stats["fallback_routes"] == 1

    @pytest.mark.asyncio
    async def test_cb_open_on_all_venues_returns_none(self, monkeypatch):
        """Every venue's CB is open (all return None) → returns None (a
        legitimate all-venue no-op), does not raise."""
        primary = _make_executor(_make_orderbook())
        primary.submit_signal = AsyncMock(return_value=None)
        fallback = _make_executor(_make_orderbook())
        fallback.submit_signal = AsyncMock(return_value=None)

        router = MultiVenueRouter(
            {
                "primary": VenueConfig(executor=primary),
                "fallback": VenueConfig(executor=fallback),
            },
            config=MultiVenueConfig(default_venue="fallback"),
        )
        self._force_route_to(router, "primary", monkeypatch)

        order = await router.submit_signal(_make_signal(domain=""))

        assert order is None
        primary.submit_signal.assert_awaited_once()
        fallback.submit_signal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_real_exception_on_primary_still_falls_back(self, monkeypatch):
        """A real venue EXCEPTION (not a CB no-op) still falls back via the
        existing ``except`` path — behavior preserved, not narrowed."""
        primary = _make_executor(_make_orderbook())
        primary.submit_signal = AsyncMock(side_effect=RuntimeError("API down"))
        fallback = _make_executor(_make_orderbook())
        fallback_order = MagicMock()
        fallback.submit_signal = AsyncMock(return_value=fallback_order)

        router = MultiVenueRouter(
            {
                "primary": VenueConfig(executor=primary),
                "fallback": VenueConfig(executor=fallback),
            },
            config=MultiVenueConfig(default_venue="fallback"),
        )
        self._force_route_to(router, "primary", monkeypatch)

        order = await router.submit_signal(_make_signal(domain=""))

        assert order is fallback_order
        fallback.submit_signal.assert_awaited_once()


# ---------------------------------------------------------------------------
# Orderbook caching
# ---------------------------------------------------------------------------


class TestOrderbookCache:
    """Test TTL-based orderbook caching."""

    @pytest.mark.asyncio
    async def test_cache_hit_avoids_refetch(self):
        ob = _make_orderbook()
        exec_mock = _make_executor(ob)

        router = MultiVenueRouter(
            {
                "v1": VenueConfig(executor=exec_mock),
                "v2": VenueConfig(executor=_make_executor(ob)),
            },
            config=MultiVenueConfig(
                cache_ttl_seconds=60.0,
                min_price_advantage_cents=0,
            ),
        )

        signal = _make_signal(domain="")
        await router.submit_signal(signal)
        await router.submit_signal(signal)

        # First call: cache miss for v1. Second call: cache hit for v1.
        assert router.routing_stats["cache_hits"] >= 1

    def test_clear_cache(self):
        router = MultiVenueRouter({"v": VenueConfig(executor=MagicMock())})
        router._ob_cache["test:key"] = (time.monotonic(), _make_orderbook())
        router.clear_cache()
        assert len(router._ob_cache) == 0

    def test_evict_stale(self):
        router = MultiVenueRouter(
            {"v": VenueConfig(executor=MagicMock())},
            config=MultiVenueConfig(cache_ttl_seconds=0.0),
        )
        router._ob_cache["test:key"] = (0.0, _make_orderbook())  # Old timestamp
        evicted = router.evict_stale()
        assert evicted == 1


# ---------------------------------------------------------------------------
# Batch submission
# ---------------------------------------------------------------------------


class TestBatchSubmission:
    """Test submit_signals batch routing."""

    @pytest.mark.asyncio
    async def test_empty_batch(self):
        router = MultiVenueRouter({"v": VenueConfig(executor=MagicMock())})
        orders = await router.submit_signals([])
        assert orders == []

    @pytest.mark.asyncio
    async def test_multiple_signals(self):
        ob = _make_orderbook()
        router = MultiVenueRouter(
            {"kalshi": VenueConfig(executor=_make_executor(ob))},
            config=MultiVenueConfig(min_price_advantage_cents=0),
        )

        signals = [_make_signal(domain="nfl"), _make_signal(domain="mlb")]
        orders = await router.submit_signals(signals)
        assert len(orders) == 2


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


class TestDiagnostics:
    """Test routing stats and decision history."""

    @pytest.mark.asyncio
    async def test_decision_history_bounded(self):
        ob = _make_orderbook()
        router = MultiVenueRouter(
            {"v": VenueConfig(executor=_make_executor(ob))},
            config=MultiVenueConfig(min_price_advantage_cents=0),
        )

        # Insert >100 decisions
        for _ in range(110):
            await router.submit_signal(_make_signal(domain=""))

        assert len(router.last_decisions) <= 100

    def test_venue_routes_tracking(self):
        router = MultiVenueRouter(
            {
                "kalshi": VenueConfig(executor=MagicMock()),
                "kraken": VenueConfig(executor=MagicMock()),
            }
        )
        assert router.venue_routes["kalshi"] == 0
        assert router.venue_routes["kraken"] == 0


# ---------------------------------------------------------------------------
# VenueConfig
# ---------------------------------------------------------------------------


class TestVenueConfig:
    """Test VenueConfig defaults."""

    def test_defaults(self):
        vc = VenueConfig(executor=MagicMock())
        assert vc.domains == ALL_DOMAINS
        assert vc.cost_model is None
        assert vc.apy_rate == 0.0

    def test_custom_domains(self):
        vc = VenueConfig(
            executor=MagicMock(),
            domains=frozenset({"crypto"}),
            apy_rate=0.05,
        )
        assert "crypto" in vc.domains
        assert "nfl" not in vc.domains
        assert vc.apy_rate == 0.05


# ---------------------------------------------------------------------------
# MultiVenueDecision
# ---------------------------------------------------------------------------


class TestMultiVenueDecision:
    """Test decision dataclass."""

    def test_frozen(self):
        d = MultiVenueDecision(
            chosen_venue="kalshi",
            venue_prices={"kalshi": 50.0},
            advantage_cents=2.0,
        )
        with pytest.raises(AttributeError):
            d.chosen_venue = "other"  # type: ignore[misc]

    def test_carry_defaults_zero(self):
        d = MultiVenueDecision(
            chosen_venue="kalshi",
            venue_prices={},
            advantage_cents=0.0,
        )
        assert d.carry_adjustment_cents == 0.0
