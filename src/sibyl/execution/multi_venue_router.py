"""Multi-venue order router — domain-aware routing across N exchanges.

Extends the dual-exchange SmartOrderRouter to support additional venues:
- ForecastEx (economics/weather carry trades with 3.83% APY)
- Kraken (crypto spot alongside Kalshi crypto prediction markets)

Each venue declares which domains it can service. For a given signal,
the router fetches orderbooks from all eligible venues, computes effective
prices (including APY carry for ForecastEx), and routes to the best venue.

Usage::

    from sibyl.execution.multi_venue_router import MultiVenueRouter, VenueConfig

    venues = {
        "kalshi": VenueConfig(executor=kalshi_exec, domains=ALL_DOMAINS),
        "polymarket": VenueConfig(executor=poly_exec, domains=ALL_DOMAINS),
        "forecastex": VenueConfig(
            executor=forecastex_exec,
            domains={"economics", "weather"},
            apy_rate=0.0383,
        ),
        "kraken": VenueConfig(executor=kraken_exec, domains={"crypto"}),
    }
    router = MultiVenueRouter(venues, config=MultiVenueConfig())
    order = await router.submit_signal(signal)
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from sibyl.execution.trade_executor import DynamicCostModel, TradeExecutor
from sibyl.markets.base import Order, OrderBook
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


ALL_DOMAINS = frozenset(
    {
        "nfl",
        "crypto",
        "economics",
        "mlb",
        "nhl",
        "weather",
        "equities",
    }
)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class VenueConfig:
    """Configuration for a single venue in the multi-venue router.

    Attributes:
        executor: TradeExecutor wired to this venue's exchange client.
        domains: Set of domain names this venue can handle.
        cost_model: Optional DynamicCostModel for orderbook-aware slippage.
        apy_rate: Annual percentage yield on collateral (e.g. 0.0383 for 3.83%).
                  Used for carry-adjusted routing on long-hold venues.
    """

    executor: TradeExecutor
    domains: frozenset[str] = field(default_factory=lambda: ALL_DOMAINS)
    cost_model: DynamicCostModel | None = None
    apy_rate: float = 0.0


@dataclass
class MultiVenueConfig:
    """Multi-venue router parameters."""

    use_smart_routing: bool = True
    min_price_advantage_cents: int = 1
    cache_ttl_seconds: float = 5.0
    default_venue: str = "kalshi"
    carry_holding_days: float = 14.0  # assumed holding period for APY carry calc

    def __post_init__(self) -> None:
        if self.min_price_advantage_cents < 0:
            raise ValueError(
                f"min_price_advantage_cents must be >= 0, got {self.min_price_advantage_cents}",
            )


# ---------------------------------------------------------------------------
# Routing decision
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MultiVenueDecision:
    """Immutable record of a multi-venue routing decision.

    Attributes:
        chosen_venue: Venue name the signal was routed to.
        venue_prices: Effective price per eligible venue.
        advantage_cents: Price advantage over second-best venue.
        carry_adjustment_cents: ForecastEx APY carry credit (0 for non-carry venues).
        reason: Why this venue was chosen.
    """

    chosen_venue: str
    venue_prices: dict[str, float]
    advantage_cents: float
    carry_adjustment_cents: float = 0.0
    reason: str = "price"


# ---------------------------------------------------------------------------
# Multi-venue router
# ---------------------------------------------------------------------------


class MultiVenueRouter:
    """Domain-aware N-venue order router.

    For each signal, identifies eligible venues (by domain), fetches orderbooks,
    computes effective prices (with optional APY carry credit for ForecastEx),
    and routes to the best venue.
    """

    def __init__(
        self,
        venues: dict[str, VenueConfig],
        config: MultiVenueConfig | None = None,
    ) -> None:
        if not venues:
            raise ValueError("At least one venue is required")

        self._venues = venues
        self._config = config or MultiVenueConfig()

        # Orderbook cache: "venue:contract_id" → (timestamp, OrderBook)
        self._ob_cache: dict[str, tuple[float, OrderBook]] = {}

        # Routing statistics
        self._stats: dict[str, int] = {
            "total_routes": 0,
            "smart_routes": 0,
            "fallback_routes": 0,
            "carry_adjustments": 0,
            "cache_hits": 0,
            "cache_misses": 0,
        }
        # Per-venue route counts
        self._venue_routes: dict[str, int] = {name: 0 for name in venues}
        self._last_decisions: list[MultiVenueDecision] = []

    # ------------------------------------------------------------------
    # Signal submission
    # ------------------------------------------------------------------

    async def submit_signal(self, signal: Signal) -> Order | None:
        """Route signal to the best venue and submit.

        Returns ``None`` when the chosen venue's executor skips the signal via
        its circuit breaker (a legitimate no-op — see
        ``TradeExecutor.submit_signal``).
        """
        self._stats["total_routes"] += 1

        if not self._config.use_smart_routing:
            return await self._fallback_submit(signal)

        try:
            decision = await self._smart_route(signal)
            self._record_decision(decision)

            logger.info(
                "Multi-venue route: %s -> %s (reason=%s, advantage=%.1f¢, carry=%.1f¢)",
                signal.contract_id[:20],
                decision.chosen_venue,
                decision.reason,
                decision.advantage_cents,
                decision.carry_adjustment_cents,
            )

            # Update signal metadata and submit to chosen venue
            updated_meta = {**signal.metadata, "target_exchange": decision.chosen_venue}
            routed_signal = Signal(
                contract_id=signal.contract_id,
                side=signal.side,
                quantity=signal.quantity,
                price_cents=signal.price_cents,
                edge_cents=signal.edge_cents,
                model_prob=signal.model_prob,
                confidence=signal.confidence,
                strategy=signal.strategy,
                market_id=signal.market_id,
                domain=signal.domain,
                meta_prob=signal.meta_prob,
                kelly_fraction=signal.kelly_fraction,
                metadata=updated_meta,
                created_at=signal.created_at,
            )

            venue = self._venues[decision.chosen_venue]
            result = await venue.executor.submit_signal(routed_signal)
            if result is None:
                # Chosen venue's circuit breaker is open for this contract — a
                # PER-VENUE block, not a global one (each venue's executor has
                # independent CB state). Fail over to another venue rather than
                # silently suppressing the trade (the router's whole purpose is
                # to route around a single-venue block). Byte-for-byte this
                # restores the pre-CB-no-op behavior, where a CB skip RAISED and
                # the ``except`` below fell back. Returns ``None`` only when the
                # fallback venue's CB is ALSO open (a genuine all-venue no-op).
                logger.info(
                    "Primary venue %s CB-open for %s; trying fallback venue",
                    decision.chosen_venue,
                    signal.contract_id[:20],
                )
                return await self._fallback_submit(signal, exclude=decision.chosen_venue)
            return result

        except Exception:
            logger.warning("Multi-venue routing failed, falling back", exc_info=True)
            return await self._fallback_submit(signal)

    async def submit_signals(self, signals: list[Signal]) -> list[Order]:
        """Submit multiple signals, routing each independently."""
        if not signals:
            return []
        coros = [self.submit_signal(sig) for sig in signals]
        # Drop circuit-breaker no-ops (None) — matches TradeExecutor.submit_signals,
        # which omits CB-skipped signals from its returned list.
        return [order for order in await asyncio.gather(*coros) if order is not None]

    # ------------------------------------------------------------------
    # Core routing logic
    # ------------------------------------------------------------------

    async def _smart_route(self, signal: Signal) -> MultiVenueDecision:
        """Compute the best venue for this signal.

        1. Find eligible venues for the signal's domain.
        2. Fetch orderbooks concurrently from eligible venues.
        3. Compute effective price per venue (with carry credit for ForecastEx).
        4. Route to venue with best effective price.
        """
        eligible = self._eligible_venues(signal.domain)

        if not eligible:
            # No venue matches this domain — use default
            self._stats["fallback_routes"] += 1
            return MultiVenueDecision(
                chosen_venue=self._config.default_venue,
                venue_prices={},
                advantage_cents=0.0,
                reason="no_eligible_venue",
            )

        if len(eligible) == 1:
            # Only one venue — no comparison needed
            name = list(eligible.keys())[0]
            self._stats["smart_routes"] += 1
            return MultiVenueDecision(
                chosen_venue=name,
                venue_prices={},
                advantage_cents=0.0,
                reason="single_venue",
            )

        # Fetch orderbooks concurrently
        ob_tasks = {name: self._get_orderbook(name, signal.contract_id) for name in eligible}
        orderbooks: dict[str, OrderBook | None] = {}
        results = await asyncio.gather(*ob_tasks.values())
        for name, ob in zip(ob_tasks.keys(), results):
            orderbooks[name] = ob

        # Compute effective prices for venues with available orderbooks
        venue_prices: dict[str, float] = {}
        carry_adjustment = 0.0

        for name, vc in eligible.items():
            ob = orderbooks.get(name)
            if ob is None:
                continue

            eff = self._effective_price(ob, signal, vc.cost_model)

            # APY carry credit: reduces effective cost for long-hold positions
            if vc.apy_rate > 0 and self._config.carry_holding_days > 0:
                carry_credit = self._carry_credit_cents(
                    signal.price_cents,
                    vc.apy_rate,
                    self._config.carry_holding_days,
                )
                eff -= carry_credit
                if carry_credit > 0:
                    carry_adjustment = carry_credit
                    self._stats["carry_adjustments"] += 1

            venue_prices[name] = eff

        if not venue_prices:
            self._stats["fallback_routes"] += 1
            return MultiVenueDecision(
                chosen_venue=self._config.default_venue,
                venue_prices={},
                advantage_cents=0.0,
                reason="no_orderbooks",
            )

        # Sort by effective price: lower is better for buys, higher for sells
        is_sell = getattr(signal, "side", None) in ("SELL", "no", "sell")
        sorted_venues = sorted(
            venue_prices.items(),
            key=lambda x: x[1],
            reverse=is_sell,
        )
        best_name, best_price = sorted_venues[0]
        second_price = sorted_venues[1][1] if len(sorted_venues) > 1 else best_price
        advantage = abs(second_price - best_price)

        if advantage < self._config.min_price_advantage_cents and len(sorted_venues) > 1:
            # Insufficient advantage — fallback to default if it's eligible
            default = self._config.default_venue
            if default in venue_prices:
                best_name = default
            reason = "fallback"
            self._stats["fallback_routes"] += 1
        else:
            reason = "price"
            self._stats["smart_routes"] += 1

        return MultiVenueDecision(
            chosen_venue=best_name,
            venue_prices=venue_prices,
            advantage_cents=advantage,
            carry_adjustment_cents=carry_adjustment,
            reason=reason,
        )

    # ------------------------------------------------------------------
    # Domain eligibility
    # ------------------------------------------------------------------

    def _eligible_venues(self, domain: str) -> dict[str, VenueConfig]:
        """Return venues that can handle this domain."""
        if not domain:
            return dict(self._venues)  # No domain filter — all venues eligible
        return {name: vc for name, vc in self._venues.items() if domain.lower() in vc.domains}

    # ------------------------------------------------------------------
    # Effective price computation
    # ------------------------------------------------------------------

    def _effective_price(
        self,
        orderbook: OrderBook,
        signal: Signal,
        cost_model: DynamicCostModel | None,
    ) -> float:
        """Compute effective price: mid +/- slippage estimate."""
        mid = orderbook.mid_price_cents
        if mid is None:
            return float(signal.price_cents)

        if cost_model is not None:
            slippage = cost_model.estimate_slippage(
                orderbook,
                signal.side,
                signal.quantity,
            )
        else:
            slippage = 0

        return mid + slippage

    @staticmethod
    def _carry_credit_cents(
        price_cents: int,
        apy_rate: float,
        holding_days: float,
    ) -> float:
        """Compute APY carry credit in cents.

        For a contract priced at ``price_cents``, held for ``holding_days``,
        earning ``apy_rate`` annual interest on collateral.

        ForecastEx pays 3.83% APY on deposited collateral. For a 50¢ contract
        held 14 days: 50 × 0.0383 × (14/365) ≈ 0.073¢.

        This is small per trade but accumulates across the portfolio and
        tilts routing toward ForecastEx for long-hold economics/weather trades.
        """
        return price_cents * apy_rate * (holding_days / 365.0)

    # ------------------------------------------------------------------
    # Orderbook fetching with TTL cache
    # ------------------------------------------------------------------

    async def _get_orderbook(
        self,
        venue: str,
        contract_id: str,
    ) -> OrderBook | None:
        """Fetch an orderbook, using the TTL cache."""
        cache_key = f"{venue}:{contract_id}"
        now = time.monotonic()

        if cache_key in self._ob_cache:
            cached_time, cached_ob = self._ob_cache[cache_key]
            if (now - cached_time) < self._config.cache_ttl_seconds:
                self._stats["cache_hits"] += 1
                return cached_ob

        self._stats["cache_misses"] += 1
        vc = self._venues.get(venue)
        if vc is None:
            return None

        try:
            ob = await vc.executor._client.get_orderbook(contract_id)
            self._ob_cache[cache_key] = (now, ob)
            return ob
        except Exception:
            logger.debug(
                "Failed to fetch orderbook from %s for %s",
                venue,
                contract_id[:20],
                exc_info=True,
            )
            return None

    # ------------------------------------------------------------------
    # Fallback
    # ------------------------------------------------------------------

    async def _fallback_submit(
        self,
        signal: Signal,
        *,
        exclude: str | None = None,
    ) -> Order | None:
        """Submit via default venue or signal metadata.

        Returns ``None`` on a circuit-breaker no-op (see
        ``TradeExecutor.submit_signal``).

        ``exclude`` names a venue to route AROUND — set by the circuit-breaker
        failover path so a per-venue CB block on the chosen venue is retried on
        a DIFFERENT venue (each venue's executor has independent CB state)
        rather than back into the same blocked executor. When ``exclude`` is the
        only venue, the block genuinely spans every venue and ``None`` flows
        through.
        """
        self._stats["fallback_routes"] += 1
        venue_name = signal.metadata.get(
            "target_exchange",
            self._config.default_venue,
        )
        if exclude is not None and venue_name == exclude:
            # The metadata/default target is the venue we are failing over FROM;
            # pick any other venue so the failover actually routes around it.
            venue_name = next((n for n in self._venues if n != exclude), venue_name)
        vc = self._venues.get(venue_name)
        if vc is None:
            # Fall back to first venue
            venue_name = next(iter(self._venues))
            vc = self._venues[venue_name]
        self._venue_routes[venue_name] = self._venue_routes.get(venue_name, 0) + 1
        return await vc.executor.submit_signal(signal)

    # ------------------------------------------------------------------
    # Cache management
    # ------------------------------------------------------------------

    def clear_cache(self) -> None:
        """Evict all cached orderbooks."""
        self._ob_cache.clear()

    def evict_stale(self) -> int:
        """Evict expired cache entries. Returns count of evicted entries."""
        now = time.monotonic()
        stale_keys = [
            k
            for k, (ts, _) in self._ob_cache.items()
            if (now - ts) >= self._config.cache_ttl_seconds
        ]
        for k in stale_keys:
            del self._ob_cache[k]
        return len(stale_keys)

    # ------------------------------------------------------------------
    # Decision tracking
    # ------------------------------------------------------------------

    def _record_decision(self, decision: MultiVenueDecision) -> None:
        """Record routing decision for diagnostics."""
        self._last_decisions.append(decision)
        if len(self._last_decisions) > 100:
            self._last_decisions = self._last_decisions[-50:]

        self._venue_routes[decision.chosen_venue] = (
            self._venue_routes.get(decision.chosen_venue, 0) + 1
        )

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    @property
    def routing_stats(self) -> dict[str, int]:
        """Routing statistics."""
        return dict(self._stats)

    @property
    def venue_routes(self) -> dict[str, int]:
        """Per-venue route counts."""
        return dict(self._venue_routes)

    @property
    def last_decisions(self) -> list[MultiVenueDecision]:
        """Recent routing decisions (up to 100)."""
        return list(self._last_decisions)
