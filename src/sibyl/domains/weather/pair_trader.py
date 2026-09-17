"""Cross-city pair trader — exploit spatial lag in weather markets.

Weather systems move regionally. When city A's forecast shifts between GFS
runs, adjacent city B's contracts may not have repriced. This strategy
wraps the SpatialEdgeScanner to detect lag opportunities and generates
trading signals on lagging target-city contracts.

Usage:
    trader = CrossCityPairTrader(
        config=CrossCityPairConfig(min_shift_f=4.0),
        registry=domain_registry,
    )
    trader.update_shifts({"CHI": -7.0, "DTW": 0.0}, target_date="2026-01-15")
    signals = await trader.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sibyl.domains.weather.spatial_correlation import SpatialEdge, SpatialEdgeScanner
from sibyl.domains.weather.touchable import touchable_entry
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class CrossCityPairConfig(StrategyConfig):
    """Configuration for cross-city pair trader strategy."""

    # SpatialEdgeScanner thresholds
    min_lag_f: float = 3.0
    min_shift_f: float = 4.0
    cents_per_degree: int = 2

    # Pair limits
    max_open_pairs: int = 3

    # Cooldown between signals on same contract
    cooldown_seconds: int = 900

    # Position sizing
    kelly_fraction_cap: float = 0.08
    bankroll_cents: int = 100_000

    # Minimum spatial edge to act on
    min_edge_cents: int = 3


class CrossCityPairTrader(TradingStrategy):
    """Trade weather contracts lagging behind adjacent city forecast shifts.

    Wraps SpatialEdgeScanner to detect when a source city's forecast has
    shifted significantly but an adjacent target city hasn't repriced.
    Generates directional signals on the lagging target city's contracts.

    Edge source: Regional weather systems propagate with 6-12h lag.
    Forecast model updates reprice source city first; adjacent cities
    follow with market delay.
    """

    def __init__(
        self,
        config: CrossCityPairConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or CrossCityPairConfig()
        super().__init__(cfg)
        self._config: CrossCityPairConfig = cfg
        self._registry = registry
        self._spatial_edges: list[SpatialEdge] = []
        self._open_pairs: set[str] = set()
        self._bankroll_cents: int = cfg.bankroll_cents

    @property
    def name(self) -> str:
        return "pair_trader"

    def update_bankroll(self, equity_cents: int) -> None:
        if equity_cents > 0:
            self._bankroll_cents = equity_cents

    def update_shifts(
        self,
        forecast_shifts: dict[str, float],
        target_date: str = "",
    ) -> None:
        """Accept inter-run temperature deltas and scan for spatial edges.

        Should be called whenever a new GFS/ECMWF run arrives with updated
        forecasts. The scanner identifies source->target lag pairs.

        Args:
            forecast_shifts: City code -> temperature shift (deg F) between
                current and previous NWP run (positive = warmer).
            target_date: ISO date string for the contract date.
        """
        scanner = SpatialEdgeScanner(
            min_shift_f=self._config.min_shift_f,
            min_lag_f=self._config.min_lag_f,
            cents_per_degree=self._config.cents_per_degree,
        )
        self._spatial_edges = scanner.scan(
            forecast_shifts,
            target_date=target_date,
        )
        if self._spatial_edges:
            logger.info(
                "Pair trader: %d spatial edges detected for %s",
                len(self._spatial_edges),
                target_date,
            )

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Generate signals for contracts on lagging target cities.

        Checks if any spatial edge has this contract's city as target_city.
        If found, uses the estimated_edge_cents from the spatial edge as
        bonus edge for signal generation.
        """
        if self._registry is None:
            return []

        if not self._spatial_edges:
            return []

        # Parse contract
        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return []
        from sibyl.domains.weather.contract_geometry import independent_strategy_eligible

        if not independent_strategy_eligible(metadata, contract_id):
            return []
        from sibyl.domains.weather.contract_geometry import get_target

        target = get_target(contract_id)
        if target is not None and target.strike_type == "between":
            # This strategy's tail/spatial probability heuristic has no interval
            # distribution. A bounded bin must not masquerade as a threshold.
            return []

        city = metadata.extra.get("city", "")
        if not city:
            return []

        # Find spatial edges targeting this city
        matching_edges = [e for e in self._spatial_edges if e.target_city == city]
        if not matching_edges:
            return []

        # Use the strongest edge (highest estimated_edge_cents)
        best_edge = max(matching_edges, key=lambda e: e.estimated_edge_cents)

        if best_edge.estimated_edge_cents < self._config.min_edge_cents:
            return []

        # Check pair limit
        pair_key = f"{best_edge.source_city}->{best_edge.target_city}"
        if pair_key not in self._open_pairs:
            if len(self._open_pairs) >= self._config.max_open_pairs:
                return []

        # Cooldown check
        if not self._check_cooldown(contract_id):
            return []

        # Get model prediction
        model = self._registry.get_model_for_contract(contract_id)
        if model is None:
            return []

        plugin = self._registry.get_plugin_by_name("weather")
        context: dict[str, Any] = {}
        if plugin is not None and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        prediction = model.predict_full(contract_id, metadata, **context)
        from sibyl.domains.weather.contract_geometry import prediction_is_admitted

        if not prediction_is_admitted(prediction):
            return []

        # Market price
        market_price_cents = _get_market_price(market_data)
        if market_price_cents is None:
            return []

        # Edge: combine model edge with spatial edge bonus
        model_prob = prediction.get("probability", 0.5)
        model_prob_cents = round(model_prob * 100)

        # Spatial edge tells us the direction: source shift sign indicates
        # whether target city should move up or down
        shift_direction = "cooling" if best_edge.source_shift_f < 0 else "warming"

        # Sizing prices against the TOUCH, not the mid: a YES buy pays the ask
        # and a NO buy costs `100 - bid`. `market_price_cents` (the mid) stays
        # ONLY as a directional reference for the spatial bump below and for the
        # diagnostic `base_edge_cents` — it is not a price anyone can trade.
        base_edge_cents = abs(model_prob_cents - market_price_cents)
        used_spatial_bump = False

        entry = touchable_entry(
            model_prob=model_prob,
            bid_cents=market_data.yes_bid_cents,
            ask_cents=market_data.yes_ask_cents,
        )
        if entry is None:
            # Spatial edge may justify a take the raw model does not. Bump the
            # probability in the direction the model already leans (mid used as a
            # LEAN, never as a price) and re-price against the touch.
            #
            # The old code did the NO case by flipping `c = 1-c; p = 1-p` — the
            # transformation `touchable_entry` performs internally — so the flip
            # is gone rather than reimplemented, and the bumped probability now
            # has to clear a real ask or bid instead of the mid.
            spatial_bump = best_edge.estimated_edge_cents / 100.0
            if model_prob_cents >= market_price_cents:
                bumped = min(0.99, model_prob + spatial_bump)
            else:
                bumped = max(0.01, model_prob - spatial_bump)
            entry = touchable_entry(
                model_prob=bumped,
                bid_cents=market_data.yes_bid_cents,
                ask_cents=market_data.yes_ask_cents,
            )
            if entry is None:
                return []
            used_spatial_bump = True

        # Gate and record the edge the trade ACTUALLY has — counting the spatial
        # component EXACTLY ONCE.
        #
        # The old gate was computed before the bump, so the spatial term was
        # added once on either path. Computing it after the bump is what makes
        # the executable edge real, but on the bumped path that edge was CREATED
        # by the bump: `entry.edge_cents` already embeds the spatial estimate, and
        # adding it again would double-count it into the threshold and into the
        # ledger — inflating exactly the number this work exists to make honest.
        total_edge_cents = entry.edge_cents
        if not used_spatial_bump:
            total_edge_cents += best_edge.estimated_edge_cents
        if total_edge_cents < self._config.min_edge_cents:
            return []

        kelly_capped = min(entry.kelly_fraction, self._config.kelly_fraction_cap)
        bankroll_dollars = self._bankroll_cents / 100.0
        quantity = int(kelly_capped * bankroll_dollars / max(entry.price_cents / 100.0, 0.01))
        quantity = min(quantity, self._config.max_contracts_per_signal)
        quantity = max(0, quantity)

        if quantity <= 0:
            return []

        # Side comes from which touch the model actually clears, not from which
        # way it leans against an untradeable mid.
        side = Side.YES if entry.side_yes else Side.NO

        # Record signal and pair
        self._open_pairs.add(pair_key)
        self._record_signal(contract_id)

        signal = Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            # The EXECUTABLE limit, not the mid. Sizing was converted and this
            # was missed: a NO order limited at the mid cannot fill, because the
            # paper client requires `price_cents >= 100 - bid`.
            price_cents=entry.price_cents,
            edge_cents=total_edge_cents,
            model_prob=model_prob if side == Side.YES else 1.0 - model_prob,
            confidence=prediction.get("confidence", 0.5),
            strategy=self.name,
            domain="weather",
            metadata={
                "forecast_prob": model_prob,
                "source_city": best_edge.source_city,
                "target_city": best_edge.target_city,
                "lag_f": round(best_edge.lag_f, 2),
                "shift_direction": shift_direction,
                "source_shift_f": round(best_edge.source_shift_f, 2),
                "spatial_edge_cents": best_edge.estimated_edge_cents,
                "pair_key": pair_key,
                # The mid-based edge, kept as a labelled DIAGNOSTIC beside the
                # executable one in `edge_cents`. Recording both is what makes
                # the gap between a tradeable price and an untradeable mid
                # measurable once rows accrue, instead of an argument.
                "base_edge_cents": base_edge_cents,
                "used_spatial_bump": used_spatial_bump,
                "market_mid_cents": market_price_cents,
            },
        )

        logger.info(
            "%s: pair %s qty=%d edge=%d¢ (lag=%.1f°F, %s)",
            contract_id,
            pair_key,
            quantity,
            total_edge_cents,
            best_edge.lag_f,
            shift_direction,
        )
        return [signal]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def on_settlement(self, contract_id: str, outcome: bool) -> None:
        """Remove settled contract from open pairs tracking."""
        self._open_pairs.discard(contract_id)

    def reset(self) -> None:
        """Clear all open pair tracking state."""
        self._open_pairs.clear()


def _get_market_price(md: MarketData) -> int | None:
    """Extract market price from MarketData."""
    if md.yes_bid_cents is not None and md.yes_ask_cents is not None:
        return (md.yes_bid_cents + md.yes_ask_cents) // 2
    return md.last_price_cents
