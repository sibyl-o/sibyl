"""Weather Market Maker — config preset + fair value bridge.

Factory creates a configured MarketMaker with weather-optimized params.
WeatherFairValueBridge injects model probabilities as fair values.

Usage:
    mm = create_weather_market_maker(config=WeatherMMConfig())
    bridge = WeatherFairValueBridge()
    bridge.refresh_fair_value(mm, registry, contract_id)
    signals = await mm.on_market_data(contract_id, market_data, orderbook)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sibyl.trading.market_maker import MarketMaker, MarketMakerConfig

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class WeatherMMConfig:
    """Weather-optimized market maker configuration."""

    base_spread_cents: int = 4
    max_inventory: int = 30
    quote_size: int = 10
    uncertainty_multiplier: float = 3.0
    max_spread_cents: int = 15
    min_spread_cents: int = 3
    min_lead_days: int = 2
    refresh_interval_seconds: int = 300
    ensemble_std_threshold_f: float = 5.0
    ensemble_spread_multiplier: float = 1.5


def create_weather_market_maker(
    config: WeatherMMConfig | None = None,
) -> MarketMaker:
    """Factory: create MarketMaker with weather-optimized params."""
    cfg = config or WeatherMMConfig()
    mm_config = MarketMakerConfig(
        base_spread_cents=cfg.base_spread_cents,
        max_inventory=cfg.max_inventory,
        quote_size=cfg.quote_size,
        uncertainty_multiplier=cfg.uncertainty_multiplier,
        max_spread_cents=cfg.max_spread_cents,
        min_spread_cents=cfg.min_spread_cents,
    )
    return MarketMaker(config=mm_config)


class WeatherFairValueBridge:
    """Bridge between weather model predictions and MarketMaker fair values."""

    def refresh_fair_value(
        self,
        mm: MarketMaker,
        registry: DomainRegistry,
        contract_id: str,
        *,
        ensemble: Any = None,
        min_lead_days: int = 2,
        ensemble_std_threshold_f: float = 5.0,
    ) -> None:
        """Inject weather model fair value into MarketMaker."""
        metadata = registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return

        model = registry.get_model_for_contract(contract_id)
        if model is None:
            return

        plugin = registry.get_plugin_by_name("weather")
        context: dict[str, Any] = {}
        if plugin and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        from sibyl.domains.weather.model import is_tradeable

        prediction = model.predict_full(contract_id, metadata, **context)
        # `is None` is not the refusal test: `_no_prediction` returns a DICT carrying a
        # 0.5 placeholder, so this guard used to pass a declined contract through and
        # read that placeholder as a forecast. Against a market at 10c, a 40-cent edge
        # invented out of "I cannot place this contract in the venue's partition".
        if not is_tradeable(prediction):
            return

        lead_days = prediction.get("lead_days")
        if lead_days is not None and lead_days < min_lead_days:
            return

        prob = prediction.get("probability", 0.5)
        confidence = prediction.get("confidence", 0.5)
        fair_value_cents = round(prob * 100)

        # Reduce confidence (= widen spread) when ensemble is uncertain
        if ensemble is not None:
            ens_std = getattr(ensemble, "temp_high_std", None)
            if ens_std is not None and ens_std > ensemble_std_threshold_f:
                confidence *= 0.6  # Reduce confidence -> wider spread

        mm.set_fair_value(contract_id, fair_value_cents, confidence)
