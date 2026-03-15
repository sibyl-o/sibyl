"""Weather temperature straddle strategy — profit from NWP disagreement.

When NWP models disagree significantly (>5°F), temperature outcome
uncertainty is high. Buy both a high-threshold YES and low-threshold YES
contract to capture whichever direction resolves.

Strategy:
    If nwp_disagreement_f > trigger_threshold:
        1. Buy YES on daily_high contract (profits if temp is high)
        2. Buy YES on daily_low contract (profits if temp is low)
    Each leg at half-Kelly, only for 1-3 day leads.

Usage:
    straddle = WeatherStraddleStrategy(config=WeatherStraddleConfig(...))
    signals = await straddle.on_market_data(contract_id, market_data, orderbook)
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

logger = logging.getLogger(__name__)


@dataclass
class WeatherStraddleConfig(StrategyConfig):
    """Configuration for weather temperature straddle strategy."""

    # Trigger: minimum NWP model disagreement (°F) to enter a straddle
    disagreement_trigger_f: float = 5.0

    # Position sizing
    kelly_fraction_cap: float = 0.08  # Max Kelly per leg (half of directional)
    bankroll_cents: int = 100_000
    max_contracts_per_leg: int = 25

    # Lead time filter: only trade contracts 1-3 days out
    min_lead_days: int = 1
    max_lead_days: int = 3

    # Min edge per leg (both legs must have edge)
    min_leg_edge_cents: int = 3

    # Cooldown between straddle entries on same city/date
    straddle_cooldown_seconds: int = 600

    # Max simultaneous straddles
    max_open_straddles: int = 5


class WeatherStraddleStrategy(TradingStrategy):
    """Buy both high and low weather contracts when NWP models disagree.

    When GFS and ECMWF disagree by >5°F, the outcome is genuinely
    uncertain — more uncertain than the market prices imply. This
    strategy profits by buying both tails: if temp goes high, the
    high-threshold YES contract pays; if temp goes low, the low-threshold
    YES contract pays.

    Edge source: NWP disagreement correlates with fat-tailed outcomes
    that thin-tailed market pricing underweights.
    """

    def __init__(
        self,
        config: WeatherStraddleConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or WeatherStraddleConfig()
        super().__init__(cfg)
        self._config: WeatherStraddleConfig = cfg
        self._registry = registry
        self._open_straddles: set[str] = set()  # city-date keys with open straddles
        self._bankroll_cents: int = cfg.bankroll_cents

    @property
    def name(self) -> str:
        return "weather_straddle"

    def update_bankroll(self, equity_cents: int) -> None:
        if equity_cents > 0:
            self._bankroll_cents = equity_cents

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Generate straddle signals from weather market data.

        Only triggers for weather contracts with sufficient NWP disagreement.
        Returns 0 or 1 signal per call (each leg is generated independently).
        """
        if self._registry is None:
            return []

        # Parse contract
        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return []

        # Only temperature contracts
        if metadata.contract_type not in ("daily_high", "daily_low"):
            return []

        # Get prediction with NWP disagreement info
        model = self._registry.get_model_for_contract(contract_id)
        if model is None:
            return []

        # Get prediction context from plugin
        plugin = self._registry.get_plugin_by_name("weather")
        context: dict[str, Any] = {}
        if plugin is not None and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        prediction = model.predict_full(contract_id, metadata, **context)
        if prediction is None:
            return []

        nwp_disagreement = prediction.get("nwp_disagreement_f")
        if nwp_disagreement is None or nwp_disagreement < self._config.disagreement_trigger_f:
            return []

        # Lead time filter
        lead_days = prediction.get("lead_days")
        if lead_days is not None:
            if lead_days < self._config.min_lead_days or lead_days > self._config.max_lead_days:
                return []

        # Check straddle limits
        city = metadata.extra.get("city", "")
        target_date = metadata.extra.get("target_date", "")
        straddle_key = f"{city}-{target_date}"

        if len(self._open_straddles) >= self._config.max_open_straddles:
            if straddle_key not in self._open_straddles:
                return []

        # Cooldown check
        if not self._check_cooldown(contract_id):
            return []

        # Market price
        market_price_cents = _get_market_price(market_data)
        if market_price_cents is None:
            return []

        # Edge calculation
        model_prob = prediction.get("probability", 0.5)
        model_prob_cents = round(model_prob * 100)
        edge_cents = abs(model_prob_cents - market_price_cents)

        if edge_cents < self._config.min_leg_edge_cents:
            return []

        # Kelly sizing (half-Kelly for straddle legs)
        p = model_prob
        c = market_price_cents / 100.0
        kelly_raw = _bounded_kelly(p, c)
        if kelly_raw <= 0:
            return []

        kelly_capped = min(kelly_raw, self._config.kelly_fraction_cap)
        bankroll_dollars = self._bankroll_cents / 100.0
        quantity = int(kelly_capped * bankroll_dollars / c)
        quantity = min(quantity, self._config.max_contracts_per_leg)
        quantity = max(0, quantity)

        if quantity <= 0:
            return []

        # Determine side: always buy YES for straddle legs
        side = Side.YES if model_prob_cents > market_price_cents else Side.NO

        self._open_straddles.add(straddle_key)
        self._last_signal_time[contract_id] = __import__("datetime").datetime.now(
            __import__("datetime").UTC,
        )

        signal = Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=market_price_cents,
            edge_cents=edge_cents,
            model_prob=model_prob,
            confidence=prediction.get("confidence", 0.5),
            strategy=self.name,
            metadata={
                "nwp_disagreement_f": round(nwp_disagreement, 2),
                "straddle_key": straddle_key,
                "contract_type": metadata.contract_type,
                "lead_days": lead_days,
            },
        )

        logger.info(
            "%s: straddle leg %s qty=%d edge=%d¢ (disagree=%.1f°F)",
            contract_id,
            side.value,
            quantity,
            edge_cents,
            nwp_disagreement,
        )
        return [signal]


def _get_market_price(md: MarketData) -> int | None:
    """Extract market price from MarketData."""
    if md.yes_bid_cents is not None and md.yes_ask_cents is not None:
        return (md.yes_bid_cents + md.yes_ask_cents) // 2
    return md.last_price_cents


def _bounded_kelly(p: float, c: float) -> float:
    """Bounded Kelly for binary contracts in [0, 1]."""
    if p <= 0 or p >= 1 or c <= 0 or c >= 1:
        return 0.0
    if p <= c:
        return 0.0
    # Standard Kelly: f = (p*(1-c) - (1-p)*c) / (1-c) = (p - c) / (1 - c)
    return (p - c) / (1.0 - c)
