"""GFS Cycle Sniper — exploit data freshness advantage over market.

GFS runs every 6h at 00Z/06Z/12Z/18Z. Market prices often embed the prior
run. When the newest run shifts the forecast >=2F, we have a 1-3 cycle
advantage worth 0-3c edge bonus.

Usage:
    sniper = CycleSniperStrategy(config=CycleSniperConfig(), registry=registry)
    signals = await sniper.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.domains.weather.data.staleness import forecast_cycle_advantage
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class CycleSniperConfig(StrategyConfig):
    """Configuration for GFS cycle sniper strategy."""

    min_temp_shift_f: float = 2.0
    max_bonus_cents: int = 3
    min_edge_cents: int = 3
    kelly_fraction_cap: float = 0.15
    bankroll_cents: int = 100_000
    cooldown_seconds: int = 300


class CycleSniperStrategy(TradingStrategy):
    """Trade on GFS data freshness advantage.

    Wraps forecast_cycle_advantage() from staleness module. Tracks previous
    forecast per city to detect inter-run temperature shifts.
    """

    def __init__(
        self,
        config: CycleSniperConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or CycleSniperConfig()
        super().__init__(cfg)
        self._config: CycleSniperConfig = cfg
        self._registry = registry
        self._prev_forecasts: dict[str, float] = {}
        self._last_refresh: datetime | None = None
        self._last_signal_time: dict[str, datetime] = {}

    @property
    def name(self) -> str:
        return "cycle_sniper"

    def record_forecast(self, city: str, forecast_high_f: float) -> None:
        """Record a forecast for later shift detection."""
        self._prev_forecasts[city.upper()] = forecast_high_f

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        if self._registry is None:
            return []

        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return []

        # Cooldown check
        now = datetime.now(UTC)
        last = self._last_signal_time.get(contract_id)
        if last and (now - last).total_seconds() < self._config.cooldown_seconds:
            return []

        # Get prediction
        model = self._registry.get_model_for_contract(contract_id)
        if model is None:
            return []
        plugin = self._registry.get_plugin_by_name("weather")
        context: dict[str, Any] = {}
        if plugin and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        prediction = model.predict_full(contract_id, metadata, **context)
        if prediction is None:
            return []

        # Compute cycle advantage
        city = metadata.extra.get("city", "").upper()
        current_high = context.get("forecast_high_f")
        prev_high = self._prev_forecasts.get(city)
        cycle_bonus = 0.0

        if current_high is not None and self._last_refresh is not None:
            adv = forecast_cycle_advantage(
                self._last_refresh,
                current_high,
                prev_high,
                reference_time=now,
                min_temp_shift_f=self._config.min_temp_shift_f,
            )
            cycle_bonus = min(adv["edge_bonus_cents"], self._config.max_bonus_cents)

            # Update previous forecast
            self._prev_forecasts[city] = current_high

        # Market price
        if market_data.yes_bid_cents is not None and market_data.yes_ask_cents is not None:
            market_cents = (market_data.yes_bid_cents + market_data.yes_ask_cents) // 2
        elif market_data.last_price_cents is not None:
            market_cents = market_data.last_price_cents
        else:
            return []

        # Edge calculation
        prob = prediction.get("probability", 0.5)
        model_cents = round(prob * 100)
        base_edge = abs(model_cents - market_cents)
        total_edge = base_edge + cycle_bonus

        if total_edge < self._config.min_edge_cents:
            return []

        # Kelly sizing
        c = market_cents / 100.0
        if prob > c and 0 < prob < 1 and 0 < c < 1:
            side = Side.YES
            kelly_raw = (prob - c) / (1.0 - c)
        elif prob < c and 0 < prob < 1 and 0 < c < 1:
            side = Side.NO
            kelly_raw = (c - prob) / c
        else:
            return []

        kelly = min(kelly_raw, self._config.kelly_fraction_cap)
        bankroll_dollars = self._config.bankroll_cents / 100.0
        price = c if side == Side.YES else (1.0 - c)
        quantity = int(kelly * bankroll_dollars / max(price, 0.01))
        quantity = max(0, min(quantity, 50))

        if quantity <= 0:
            return []

        self._last_signal_time[contract_id] = now

        return [
            Signal(
                contract_id=contract_id,
                side=side,
                quantity=quantity,
                price_cents=market_cents,
                edge_cents=int(total_edge),
                model_prob=prob,
                confidence=prediction.get("confidence", 0.5),
                strategy=self.name,
                metadata={
                    "cycle_bonus_cents": cycle_bonus,
                    "base_edge_cents": base_edge,
                    "city": city,
                },
            )
        ]
