"""Smart order routing — price-comparison routing across exchanges.

Extends :class:`DualExchangeExecutor` with orderbook-aware routing:
fetch orderbooks from Kalshi and Polymarket concurrently, compute
effective prices via :class:`DynamicCostModel`, and route each signal
to the exchange with the better effective price.

Tiebreak: when the price advantage is below ``min_price_advantage_cents``,
the Hasbrouck information share (IS) from :class:`PriceDiscoveryShare` is
used to route to the price-discovery leader.

Falls back to ``super().submit_signal()`` (metadata dispatch) when smart
routing is disabled, fails, or both orderbooks are unavailable.

Usage::

    from sibyl.execution.smart_router import SmartOrderRouter, SmartRouterConfig

    router = SmartOrderRouter(kalshi_exec, poly_exec, SmartRouterConfig())
    order = await router.submit_signal(signal)
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from typing import Any

from sibyl.execution.dual_executor import DualExchangeExecutor
from sibyl.execution.trade_executor import DynamicCostModel, TradeExecutor
from sibyl.markets.base import Order, OrderBook, Side
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class SmartRouterConfig:
    """Smart order routing parameters."""

    use_smart_routing: bool = True
    min_price_advantage_cents: int = 1
    cache_ttl_seconds: float = 5.0
    use_price_discovery_tiebreak: bool = True
    min_is_advantage: float = 0.05
    use_latency_adjustment: bool = True

    def __post_init__(self) -> None:
        if self.min_price_advantage_cents < 0:
            raise ValueError(
                f"min_price_advantage_cents must be >= 0, got {self.min_price_advantage_cents}",
            )
        if self.cache_ttl_seconds < 0:
            raise ValueError(
                f"cache_ttl_seconds must be >= 0, got {self.cache_ttl_seconds}",
            )
        if not 0.0 <= self.min_is_advantage <= 1.0:
            raise ValueError(
                f"min_is_advantage must be in [0, 1], got {self.min_is_advantage}",
            )


# ---------------------------------------------------------------------------
# Routing decision
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RoutingDecision:
    """Immutable record of a smart routing decision.

    Attributes:
        chosen_exchange: Exchange the signal was routed to.
        kalshi_effective_cents: Effective price on Kalshi (mid +/- slippage).
        polymarket_effective_cents: Effective price on Polymarket.
        advantage_cents: Absolute price advantage of chosen exchange.
        reason: Why this exchange was chosen.
    """

    chosen_exchange: str  # "kalshi" or "polymarket"
    kalshi_effective_cents: float
    polymarket_effective_cents: float
    advantage_cents: float
    reason: str  # "price", "price_discovery", "fallback", "disabled"


# ---------------------------------------------------------------------------
# Smart order router
# ---------------------------------------------------------------------------


class SmartOrderRouter(DualExchangeExecutor):
    """Orderbook-aware smart order router across Kalshi and Polymarket.

    Extends :class:`DualExchangeExecutor` with price-comparison routing.
    For each signal, fetches orderbooks from both exchanges concurrently,
    computes the effective price (mid +/- slippage from the cost model),
    and routes to the exchange with the better price.

    When the price advantage is below the minimum threshold, an optional
    Hasbrouck information-share tiebreak routes to the venue leading
    price discovery.

    On any failure, falls back to the parent class metadata-based routing.
    """

    def __init__(
        self,
        kalshi: TradeExecutor,
        polymarket: TradeExecutor,
        config: SmartRouterConfig | None = None,
        *,
        price_discovery: Any | None = None,
        cost_model_kalshi: DynamicCostModel | None = None,
        cost_model_poly: DynamicCostModel | None = None,
        latency_tracker: Any | None = None,
    ) -> None:
        super().__init__(kalshi, polymarket)
        self._config = config or SmartRouterConfig()
        self._price_discovery = price_discovery
        self._cost_model_kalshi = cost_model_kalshi
        self._cost_model_poly = cost_model_poly
        self._latency_tracker = latency_tracker

        # Orderbook cache: key → (monotonic_timestamp, OrderBook)
        self._ob_cache: dict[str, tuple[float, OrderBook]] = {}

        # Routing statistics
        self._routing_stats: dict[str, int] = {
            "smart_routes": 0,
            "fallback_routes": 0,
            "price_routes": 0,
            "price_discovery_routes": 0,
            "cache_hits": 0,
            "cache_misses": 0,
        }
        self._last_decisions: list[RoutingDecision] = []

    # ------------------------------------------------------------------
    # Signal submission override
    # ------------------------------------------------------------------

    async def submit_signal(self, signal: Signal) -> Order | None:
        """Route signal to the exchange with the best effective price.

        Returns ``None`` when the delegate executor skips the signal via its
        circuit breaker (a legitimate no-op — see ``TradeExecutor.submit_signal``).

        Falls back to metadata-based routing on failure or when smart
        routing is disabled.
        """
        if not self._config.use_smart_routing:
            self._routing_stats["fallback_routes"] += 1
            return await super().submit_signal(signal)

        try:
            decision = await self._smart_route(signal)
            self._last_decisions.append(decision)
            # Keep bounded history
            if len(self._last_decisions) > 100:
                self._last_decisions = self._last_decisions[-50:]

            logger.info(
                "Smart route: %s -> %s (reason=%s, advantage=%.1f cents)",
                signal.contract_id[:20],
                decision.chosen_exchange,
                decision.reason,
                decision.advantage_cents,
            )

            # Update signal metadata with chosen exchange and submit
            updated_meta = {**signal.metadata, "target_exchange": decision.chosen_exchange}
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

            executor = self.kalshi if decision.chosen_exchange == "kalshi" else self.polymarket
            result = await executor.submit_signal(routed_signal)
            if result is None:
                # Chosen exchange's circuit breaker is open for this contract —
                # a PER-VENUE block, not a global one (each executor has
                # independent CB state). Fail over to the OTHER exchange via the
                # parent metadata dispatch rather than silently returning None
                # (byte-for-byte restoring the pre-CB-no-op behavior, where a CB
                # skip RAISED and the ``except`` below fell back). Returns
                # ``None`` only when the other exchange's CB is ALSO open (a
                # genuine both-venue no-op).
                other = "polymarket" if decision.chosen_exchange == "kalshi" else "kalshi"
                logger.info(
                    "Primary exchange %s CB-open for %s; trying fallback exchange %s",
                    decision.chosen_exchange,
                    signal.contract_id[:20],
                    other,
                )
                self._routing_stats["fallback_routes"] += 1
                failover_signal = replace(
                    signal,
                    metadata={**signal.metadata, "target_exchange": other},
                )
                return await super().submit_signal(failover_signal)
            return result

        except Exception:
            logger.warning("Smart routing failed, falling back", exc_info=True)
            self._routing_stats["fallback_routes"] += 1
            return await super().submit_signal(signal)

    # ------------------------------------------------------------------
    # Core routing logic
    # ------------------------------------------------------------------

    async def _smart_route(self, signal: Signal) -> RoutingDecision:
        """Compute the best exchange for this signal.

        Steps:
        1. Fetch orderbooks from both exchanges (with cache).
        2. Compute effective price per exchange.
        3. Compare prices; route to better price if advantage >= threshold.
        4. Tiebreak via information share if configured.
        5. Fallback to metadata routing otherwise.
        """
        # 1) Fetch orderbooks concurrently (with TTL cache)
        kalshi_ob, poly_ob = await asyncio.gather(
            self._get_orderbook("kalshi", signal.contract_id),
            self._get_orderbook("polymarket", signal.contract_id),
        )

        # If both orderbooks are missing, fall back
        if kalshi_ob is None and poly_ob is None:
            self._routing_stats["fallback_routes"] += 1
            return RoutingDecision(
                chosen_exchange=signal.metadata.get("target_exchange", "kalshi"),
                kalshi_effective_cents=0.0,
                polymarket_effective_cents=0.0,
                advantage_cents=0.0,
                reason="fallback",
            )

        # If only one orderbook is available, route there
        if kalshi_ob is None:
            self._routing_stats["fallback_routes"] += 1
            poly_eff = self._effective_price(poly_ob, signal, self._cost_model_poly)  # type: ignore[arg-type]
            return RoutingDecision(
                chosen_exchange="polymarket",
                kalshi_effective_cents=0.0,
                polymarket_effective_cents=poly_eff,
                advantage_cents=0.0,
                reason="fallback",
            )
        if poly_ob is None:
            self._routing_stats["fallback_routes"] += 1
            kalshi_eff = self._effective_price(kalshi_ob, signal, self._cost_model_kalshi)
            return RoutingDecision(
                chosen_exchange="kalshi",
                kalshi_effective_cents=kalshi_eff,
                polymarket_effective_cents=0.0,
                advantage_cents=0.0,
                reason="fallback",
            )

        # 2) Compute effective prices
        kalshi_eff = self._effective_price(kalshi_ob, signal, self._cost_model_kalshi)
        poly_eff = self._effective_price(poly_ob, signal, self._cost_model_poly)

        # Optional: adjust for latency
        if self._config.use_latency_adjustment and self._latency_tracker is not None:
            kalshi_eff = self._adjust_for_latency(kalshi_eff, "kalshi", signal.side)
            poly_eff = self._adjust_for_latency(poly_eff, "polymarket", signal.side)

        # 3) Compare prices
        # For buys: lower effective price is better (pay less)
        # For sells: higher effective price is better (receive more)
        advantage = abs(kalshi_eff - poly_eff)
        is_sell = signal.side in ("SELL", "no", "sell")

        if advantage >= self._config.min_price_advantage_cents:
            # Route to better price — direction depends on side
            if is_sell:
                # Selling: prefer higher effective price
                if kalshi_eff >= poly_eff:
                    chosen = "kalshi"
                else:
                    chosen = "polymarket"
            else:
                # Buying: prefer lower effective price
                if kalshi_eff <= poly_eff:
                    chosen = "kalshi"
                else:
                    chosen = "polymarket"

            self._routing_stats["smart_routes"] += 1
            self._routing_stats["price_routes"] += 1
            return RoutingDecision(
                chosen_exchange=chosen,
                kalshi_effective_cents=kalshi_eff,
                polymarket_effective_cents=poly_eff,
                advantage_cents=advantage,
                reason="price",
            )

        # 4) Tiebreak: use price discovery information share
        if self._config.use_price_discovery_tiebreak and self._price_discovery is not None:
            result = self._price_discovery.compute()
            if result is not None and result.is_valid:
                # venue1 = kalshi, venue2 = polymarket
                kalshi_is = result.venue1_share
                poly_is = result.venue2_share
                is_diff = abs(kalshi_is - poly_is)

                if is_diff >= self._config.min_is_advantage:
                    chosen = "kalshi" if kalshi_is > poly_is else "polymarket"
                    self._routing_stats["smart_routes"] += 1
                    self._routing_stats["price_discovery_routes"] += 1
                    return RoutingDecision(
                        chosen_exchange=chosen,
                        kalshi_effective_cents=kalshi_eff,
                        polymarket_effective_cents=poly_eff,
                        advantage_cents=advantage,
                        reason="price_discovery",
                    )

        # 5) No decisive advantage — fallback
        self._routing_stats["fallback_routes"] += 1
        fallback_exchange = signal.metadata.get("target_exchange", "kalshi")
        return RoutingDecision(
            chosen_exchange=fallback_exchange,
            kalshi_effective_cents=kalshi_eff,
            polymarket_effective_cents=poly_eff,
            advantage_cents=advantage,
            reason="fallback",
        )

    # ------------------------------------------------------------------
    # Orderbook fetching with TTL cache
    # ------------------------------------------------------------------

    async def _get_orderbook(
        self,
        exchange: str,
        contract_id: str,
    ) -> OrderBook | None:
        """Fetch an orderbook, using the TTL cache to avoid duplicate calls.

        Returns None if the fetch fails.
        """
        cache_key = f"{exchange}:{contract_id}"
        now = time.monotonic()

        # Check cache
        if cache_key in self._ob_cache:
            cached_time, cached_ob = self._ob_cache[cache_key]
            if (now - cached_time) < self._config.cache_ttl_seconds:
                self._routing_stats["cache_hits"] += 1
                return cached_ob

        # Cache miss — fetch
        self._routing_stats["cache_misses"] += 1
        executor = self.kalshi if exchange == "kalshi" else self.polymarket
        try:
            ob = await executor._client.get_orderbook(contract_id)
            self._ob_cache[cache_key] = (now, ob)
            return ob
        except Exception:
            logger.debug(
                "Failed to fetch orderbook from %s for %s",
                exchange,
                contract_id[:20],
                exc_info=True,
            )
            return None

    # ------------------------------------------------------------------
    # Effective price computation
    # ------------------------------------------------------------------

    def _effective_price(
        self,
        orderbook: OrderBook,
        signal: Signal,
        cost_model: DynamicCostModel | None,
    ) -> float:
        """Compute effective price: mid +/- slippage estimate.

        For buying (YES or NO): effective = mid + slippage (pay more).
        We always compute from the buyer's perspective since signals
        represent entry orders.
        """
        mid = orderbook.mid_price_cents
        if mid is None:
            # No mid available — use signal price as fallback
            return float(signal.price_cents)

        if cost_model is not None:
            slippage = cost_model.estimate_slippage(orderbook, signal.side, signal.quantity)
        else:
            slippage = 0

        # Buying: pay mid + slippage (effective cost is higher)
        return mid + slippage

    # ------------------------------------------------------------------
    # Latency adjustment
    # ------------------------------------------------------------------

    def _adjust_for_latency(
        self,
        effective_price: float,
        exchange: str,
        side: Side,
    ) -> float:
        """Add latency-based slippage estimate to the effective price.

        Higher latency = more adverse selection = worse effective price.
        """
        if self._latency_tracker is None:
            return effective_price

        cost_bps = self._latency_tracker.estimated_cost_bps(exchange)
        # Convert BPS to cents: 1 bps = 0.01 cents (on a 100-cent scale)
        latency_cost_cents = cost_bps * 0.01
        return float(effective_price + latency_cost_cents)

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
    # Diagnostics
    # ------------------------------------------------------------------

    @property
    def routing_stats(self) -> dict[str, int]:
        """Routing statistics."""
        return dict(self._routing_stats)

    @property
    def last_decisions(self) -> list[RoutingDecision]:
        """Recent routing decisions (up to 100)."""
        return list(self._last_decisions)

    @property
    def stats(self) -> dict[str, Any]:
        """Merged stats from both executors plus routing stats."""
        base = super().stats
        base["routing"] = self.routing_stats
        return base
