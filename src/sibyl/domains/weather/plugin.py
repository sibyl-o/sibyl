"""Weather domain plugin for Sibyl prediction market trading.

Registers the weather domain (parser + model) with the DomainRegistry.
Supports KXHIGH-*, KXLOW-*, KXSNOW-* contracts.

Usage:
    from sibyl.domains.weather.plugin import WeatherDomainPlugin

    plugin = WeatherDomainPlugin()
    plugin.configure({"model_dir": "models/weather_v1"})
"""

from __future__ import annotations

from typing import Any

from sibyl.domains.base import ContractMetadata, DomainPlugin, PredictionModel
from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.parser import WeatherContractParser


class WeatherDomainPlugin(DomainPlugin):
    """Weather domain plugin providing contract parsing and prediction model.

    Args:
        model_dir: Path to directory containing bias correction artifacts.
        config: Optional configuration dict.
    """

    def __init__(
        self,
        model_dir: str = "",
        config: dict[str, Any] | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = WeatherContractParser()
        self._model: WeatherPredictionModel | None = None

    @property
    def name(self) -> str:
        return "weather"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            self._model = WeatherPredictionModel(model_dir=self._model_dir)
        return self._model

    def get_parser(self) -> WeatherContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return weather-specific context for predict_full().

        The live trader or paper trader should populate this with
        forecast data from the OpenMeteoFetcher before each prediction.
        """
        ctx: dict[str, Any] = {}
        # Propagate any pre-fetched forecast data from config
        if "forecast_high_f" in self._config:
            ctx["forecast_high_f"] = self._config["forecast_high_f"]
        if "forecast_low_f" in self._config:
            ctx["forecast_low_f"] = self._config["forecast_low_f"]
        return ctx

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]
        self._model = None  # Force re-create

    def get_feature_groups(self) -> dict[str, dict]:
        """Weather-specific feature groups for FeatureHealthChecker."""
        return {
            "forecast": {
                "prefixes": ["forecast_high", "forecast_low", "corrected_"],
                "min_count": 1,
                "critical": True,
                "source": "Open-Meteo GFS API",
            },
            "bias": {
                "prefixes": ["bias_mean", "bias_std", "sigma"],
                "min_count": 1,
                "critical": False,
                "source": "per-city bias correction",
            },
        }
