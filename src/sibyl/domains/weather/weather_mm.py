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

from sibyl.markets.base import Side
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
    return WeatherMarketMaker(config=mm_config)


class WeatherMarketMaker(MarketMaker):
    """Recheck venue geometry when consuming a previously installed fair value."""

    def __init__(self, config: MarketMakerConfig | None = None) -> None:
        super().__init__(config)
        self._prediction_snapshots: dict[str, dict[str, Any]] = {}

    def set_fair_value(self, contract_id: str, value_cents: float, confidence: float = 0.8) -> None:
        super().set_fair_value(contract_id, value_cents, confidence)
        # Only the bridge may attach the model snapshot after setting a value.
        self._prediction_snapshots.pop(contract_id, None)

    def clear_fair_value(self, contract_id: str) -> None:
        super().clear_fair_value(contract_id)
        self._prediction_snapshots.pop(contract_id, None)

    async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):
        from sibyl.domains.weather.contract_geometry import (
            get_target,
            requires_verified_target,
            unsupported_weather_venue,
        )

        if unsupported_weather_venue(contract_id) or (
            requires_verified_target(contract_id)
            and (get_target(contract_id) is None or contract_id not in self._prediction_snapshots)
        ):
            self.clear_fair_value(contract_id)
            return []
        signals = await super().on_market_data(contract_id, market_data, orderbook, positions)
        for signal in signals:
            signal.domain = "weather"
            snapshot = self._prediction_snapshots.get(contract_id)
            signal.metadata["forecast_prob"] = (
                snapshot["probability"] if snapshot else self._fair_values[contract_id][0] / 100
            )
            if snapshot is not None:
                signal.model_prob = (
                    snapshot["probability"]
                    if signal.side == Side.YES
                    else 1 - snapshot["probability"]
                )
            if snapshot is not None and isinstance(snapshot.get("features"), dict):
                signal.metadata["prediction_features"] = dict(snapshot["features"])
        return signals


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
        # Any refusal invalidates the prior quote opinion too.
        mm.clear_fair_value(contract_id)
        metadata = registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return

        from sibyl.domains.weather.contract_geometry import eligible

        if not eligible(metadata, contract_id):
            return

        model = registry.get_model_for_contract(contract_id)
        if model is None:
            return

        plugin = registry.get_plugin_by_name("weather")
        context: dict[str, Any] = {}
        if plugin and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        prediction = model.predict_full(contract_id, metadata, **context)
        from sibyl.domains.weather.contract_geometry import (
            prediction_is_admitted,
            requires_verified_target,
        )

        if not prediction_is_admitted(prediction):
            return

        lead_days = prediction.get("lead_days")
        if lead_days is not None and lead_days < min_lead_days:
            return

        prob = prediction.get("probability", 0.5)
        confidence = prediction.get("confidence", 0.5)
        fair_value_cents = prob * 100

        # Reduce confidence (= widen spread) when ensemble is uncertain
        if ensemble is not None and not requires_verified_target(contract_id):
            ens_std = getattr(ensemble, "temp_high_std", None)
            if ens_std is not None and ens_std > ensemble_std_threshold_f:
                confidence *= 0.6  # Reduce confidence -> wider spread

        mm.set_fair_value(contract_id, fair_value_cents, confidence)
        if isinstance(mm, WeatherMarketMaker):
            mm._prediction_snapshots[contract_id] = {
                "probability": prob,
                "features": dict(prediction["features"])
                if isinstance(prediction.get("features"), dict)
                else None,
            }
