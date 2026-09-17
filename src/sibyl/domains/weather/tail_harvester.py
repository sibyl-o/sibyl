"""Ensemble tail harvester strategy for weather prediction markets.

Exploits fat-tailed GFS ensemble distributions: when the 31-member GFS
ensemble shows wide p10-p90 spread (high forecast uncertainty) AND the
market prices tail-outcome contracts cheaply, buy those tails.

The idea is simple: ensemble weather models capture extreme scenarios better
than market participants price them. A contract like "daily high > 48F" might
trade at 15c when the GFS ensemble assigns ~20% probability to it.

Strategy logic:
    1. Parse contract — weather domain, daily_high type only
    2. Get EnsembleForecast from weather plugin prediction context
    3. Require wide ensemble spread (p90 - p10 >= min_spread_f)
    4. Identify tail contracts: threshold >= p75 (right tail) or <= p25 (left)
    5. Estimate ensemble probability via linear interpolation in tail range
    6. Apply skewness adjustment (positive skew boosts right tail)
    7. Require cheap market price (<= max_market_price_cents)
    8. Compute edge = ensemble_prob_cents - market_cents
    9. Kelly sizing and signal emission

Usage:
    from sibyl.domains.weather.tail_harvester import (
        EnsembleTailHarvester,
        TailHarvesterConfig,
    )

    strategy = EnsembleTailHarvester(
        config=TailHarvesterConfig(min_spread_f=12.0),
        registry=registry,
    )
    signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T045", md)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry
    from sibyl.domains.weather.data.ensemble_fetcher import EnsembleForecast

logger = logging.getLogger(__name__)


@dataclass
class TailHarvesterConfig(StrategyConfig):
    """Configuration for the ensemble tail harvester strategy."""

    # Ensemble spread gate: minimum p90-p10 to consider (degrees F)
    min_spread_f: float = 12.0

    # Only buy cheap tail contracts (cents)
    max_market_price_cents: int = 25

    # Ensemble must support at least this probability for the tail
    min_ensemble_prob: float = 0.15

    # Kelly sizing cap
    kelly_fraction_cap: float = 0.06

    # Maximum simultaneous tail positions
    max_open_tails: int = 6

    # Skewness adjustment: use ensemble skewness to bias left/right tail
    use_skew: bool = True

    # Bankroll for position sizing (cents)
    bankroll_cents: int = 100_000

    # Cooldown between signals on same contract
    cooldown_seconds: int = 600

    # Minimum edge to generate a signal (cents)
    min_edge_cents: int = 3


class EnsembleTailHarvester(TradingStrategy):
    """Buy cheap tail-outcome weather contracts backed by GFS ensemble.

    Targets contracts where the threshold sits in the tails of the ensemble
    distribution (above p75 or below p25) and the market prices them cheaply
    (below max_market_price_cents). The ensemble probability is estimated
    via linear interpolation within the tail percentile range.

    Requires a DomainRegistry wired to the WeatherDomainPlugin so the
    prediction context includes an EnsembleForecast object.
    """

    def __init__(
        self,
        config: TailHarvesterConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or TailHarvesterConfig()
        super().__init__(cfg)
        self._config: TailHarvesterConfig = cfg
        self._registry = registry
        self._open_tails: set[str] = set()
        self._live_bankroll_cents: int = cfg.bankroll_cents

    @property
    def name(self) -> str:
        return "tail_harvester"

    def update_bankroll(self, equity_cents: int) -> None:
        """Update live bankroll for Kelly sizing."""
        if equity_cents > 0:
            self._live_bankroll_cents = equity_cents

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Generate tail-harvest signals from weather market data.

        Returns at most one signal per call. Filters heavily: only weather
        daily_high contracts with wide ensemble spread, cheap market price,
        and sufficient ensemble-implied probability.
        """
        # --- Step 1: Parse contract via registry ---
        if self._registry is None:
            return []

        try:
            metadata = self._registry.parse_contract(contract_id)
        except Exception:
            return []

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

        if metadata.contract_type != "daily_high":
            return []

        # Geometry alone cannot authorize a cached-ensemble probability.
        model = self._registry.get_model_for_contract(contract_id)
        plugin = self._registry.get_plugin_by_name("weather")
        if model is None or plugin is None:
            return []
        context = plugin.get_prediction_context(metadata)
        from sibyl.domains.weather.contract_geometry import prediction_is_admitted

        if not prediction_is_admitted(model.predict_full(contract_id, metadata, **context)):
            return []

        # --- Step 2: Get ensemble from prediction context ---
        ensemble = self._get_ensemble(contract_id, metadata)
        if ensemble is None:
            return []

        # --- Step 3: Validate ensemble percentiles ---
        p10 = ensemble.temp_high_p10
        p25 = ensemble.temp_high_p25
        p75 = ensemble.temp_high_p75
        p90 = ensemble.temp_high_p90

        if p10 is None or p25 is None or p75 is None or p90 is None:
            return []

        # --- Step 4: Check spread (forecast uncertainty) ---
        spread = p90 - p10
        if spread < self._config.min_spread_f:
            return []

        # --- Step 5: Extract threshold from metadata ---
        extra = metadata.extra or {}
        threshold = extra.get("threshold")
        if threshold is None:
            return []
        threshold = float(threshold)
        if target is not None:
            lo, hi = target.cutpoints
            threshold = lo if target.strike_type == "greater" else hi
            assert threshold is not None

        # --- Step 6: Determine tail type ---
        is_right_tail = threshold >= p75
        is_left_tail = threshold <= p25
        if target is not None:
            is_right_tail = is_right_tail and target.strike_type == "greater"
            is_left_tail = is_left_tail and target.strike_type == "less"

        if not is_right_tail and not is_left_tail:
            return []

        # --- Step 7: Estimate ensemble probability ---
        ens_prob = self._estimate_ensemble_prob(
            threshold,
            p10,
            p25,
            p75,
            p90,
            is_right_tail,
        )

        if ens_prob < self._config.min_ensemble_prob:
            return []

        # --- Step 8: Skewness adjustment ---
        if self._config.use_skew:
            skew = ensemble.temp_high_skew
            if skew is not None:
                if is_right_tail and skew > 0.5:
                    ens_prob *= 1.10  # Boost right tail by 10%
                elif is_left_tail and skew < -0.5:
                    ens_prob *= 1.10  # Boost left tail by 10%

        # Clamp after adjustment
        ens_prob = min(ens_prob, 0.50)

        # --- Step 9: Market price check ---
        market_cents = self._get_market_price(market_data)
        if market_cents is None:
            return []

        if market_cents > self._config.max_market_price_cents:
            return []

        # --- Step 10: Edge calculation ---
        model_prob_cents = round(ens_prob * 100)
        edge_cents = model_prob_cents - market_cents

        if edge_cents < self._config.min_edge_cents:
            return []

        # --- Step 11: Cooldown ---
        if not self._check_cooldown(contract_id):
            return []

        # --- Step 12: Open tails limit ---
        if len(self._open_tails) >= self._config.max_open_tails:
            if contract_id not in self._open_tails:
                return []

        # --- Step 13: Kelly sizing ---
        quantity = self._compute_quantity(ens_prob, market_cents)
        if quantity <= 0:
            return []

        # Record signal and track open tail
        self._record_signal(contract_id)
        self._open_tails.add(contract_id)

        tail_type = "right" if is_right_tail else "left"
        logger.info(
            "TAIL: %s %s %dx @%dc ens_prob=%.2f edge=%dc spread=%.1fF %s_tail",
            Side.YES.value.upper(),
            contract_id,
            quantity,
            market_cents,
            ens_prob,
            edge_cents,
            spread,
            tail_type,
        )

        return [
            Signal(
                contract_id=contract_id,
                side=Side.YES,
                quantity=quantity,
                price_cents=market_cents,
                edge_cents=edge_cents,
                model_prob=ens_prob,
                confidence=min(1.0, spread / 20.0),  # Higher spread = higher confidence
                strategy=self.name,
                domain="weather",
                metadata={
                    "tail_type": tail_type,
                    "threshold": threshold,
                    "ensemble_spread_f": spread,
                    "ensemble_prob": ens_prob,
                    "p10": p10,
                    "p25": p25,
                    "p75": p75,
                    "p90": p90,
                    "skew": ensemble.temp_high_skew,
                },
            )
        ]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def on_settlement(self, contract_id: str, outcome: bool) -> None:
        """Remove settled contract from open tails tracking."""
        self._open_tails.discard(contract_id)

    def reset(self) -> None:
        """Clear all open tail tracking state."""
        self._open_tails.clear()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_ensemble(
        self,
        contract_id: str,
        metadata: Any,
    ) -> EnsembleForecast | None:
        """Retrieve EnsembleForecast from the weather plugin's prediction context."""
        try:
            plugin = self._registry.get_plugin_by_name("weather")  # type: ignore[union-attr]
            if plugin is None:
                return None
            ctx = plugin.get_prediction_context(metadata)
            if ctx is None:
                return None
            return ctx.get("ensemble")
        except Exception:
            logger.debug("Failed to get ensemble for %s", contract_id, exc_info=True)
            return None

    @staticmethod
    def _estimate_ensemble_prob(
        threshold: float,
        p10: float,
        p25: float,
        p75: float,
        p90: float,
        is_right_tail: bool,
    ) -> float:
        """Estimate P(daily_high > threshold) from ensemble percentiles.

        For right tail (threshold >= p75):
            Linearly interpolate in the p75-p90 range. The probability that
            daily_high exceeds threshold decreases from ~25% at p75 to ~10%
            at p90.

        For left tail (threshold <= p25):
            The contract is "daily_high > threshold" where threshold is low.
            Most ensemble members exceed a low threshold, so the probability
            is high — but the market prices it cheaply because the threshold
            is near the cold extreme. Interpolate in the p10-p25 range.
        """
        if is_right_tail:
            # Right tail: P(high > threshold) for threshold in [p75, p90+]
            if p90 <= p75:
                return 0.0
            if threshold >= p90:
                # Beyond p90: at most ~10% of members exceed p90
                # Linear extrapolation: probability drops toward 0
                overshoot = threshold - p90
                range_width = p90 - p75
                if range_width <= 0:
                    return 0.0
                frac_beyond = overshoot / range_width
                return max(0.0, 0.10 * (1.0 - frac_beyond))
            # Between p75 and p90: interpolate from 25% down to 10%
            frac = (threshold - p75) / (p90 - p75)
            return max(0.0, 0.25 - frac * 0.15)
        else:
            # Left tail: P(high > threshold) for threshold in [p10-, p25]
            # At p25, ~75% of members exceed threshold.
            # At p10, ~90% of members exceed threshold.
            # But we want the cheap-YES case: the contract is cheap because
            # the threshold is low and "obvious", but the edge comes from the
            # ensemble saying a cold snap is likelier than the market thinks.
            #
            # Reframe: for left tail, we care about P(high <= threshold)
            # which is the NO probability. We buy NO (or equivalently, the
            # cold-snap contract).
            # P(high <= threshold) at p25 = ~25%, at p10 = ~10%
            if p25 <= p10:
                return 0.0
            frac = (threshold - p10) / (p25 - p10)
            # Interpolate from 10% at p10 to 25% at p25
            return max(0.0, min(0.50, 0.10 + frac * 0.15))

    @staticmethod
    def _get_market_price(market_data: MarketData) -> int | None:
        """Get YES market price from market data."""
        # Prefer ask for buying
        if market_data.yes_ask_cents and 1 <= market_data.yes_ask_cents <= 99:
            return market_data.yes_ask_cents
        if market_data.last_price_cents and 1 <= market_data.last_price_cents <= 99:
            return market_data.last_price_cents
        return None

    def _compute_quantity(self, ens_prob: float, market_cents: int) -> int:
        """Compute position size using Kelly criterion."""
        if market_cents <= 0 or market_cents >= 100:
            return 0

        # Kelly: f* = (bp - q) / b
        # b = (100 - price) / price (payout odds)
        # p = ens_prob, q = 1 - p
        price_frac = market_cents / 100.0
        b = (1.0 - price_frac) / price_frac
        q = 1.0 - ens_prob

        kelly = (b * ens_prob - q) / b if b > 0 else 0.0
        kelly = max(0.0, min(kelly, self._config.kelly_fraction_cap))

        if kelly <= 0:
            return 0

        bankroll = self._live_bankroll_cents
        quantity = int(bankroll * kelly / market_cents)
        return min(max(quantity, 0), self._config.max_contracts_per_signal)
