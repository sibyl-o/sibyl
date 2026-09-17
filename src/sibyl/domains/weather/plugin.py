"""Weather domain plugin for Sibyl prediction market trading.

Registers the weather domain (parser + model) with the DomainRegistry.
Supports KXHIGH-*, KXLOW-*, KXSNOW-*, KXRAIN-* contracts.

Usage:
    from sibyl.domains.weather.plugin import WeatherDomainPlugin

    plugin = WeatherDomainPlugin()
    plugin.configure({"model_dir": "models/weather_v1"})
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sibyl.domains.base import ContractMetadata, DomainPlugin, PredictionModel
from sibyl.domains.weather.city_codes import normalize_city
from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.parser import WeatherContractParser

if TYPE_CHECKING:
    from sibyl.domains.weather.data.forecast_service import WeatherForecastService


class WeatherDomainPlugin(DomainPlugin):
    """Weather domain plugin providing contract parsing and prediction model.

    Args:
        model_dir: Path to directory containing bias correction artifacts.
        config: Optional configuration dict.
        forecast_service: Optional forecast cache for production trading.
    """

    def __init__(
        self,
        model_dir: str = "",
        config: dict[str, Any] | None = None,
        forecast_service: WeatherForecastService | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = WeatherContractParser()
        self._model: WeatherPredictionModel | None = None
        self._forecast_service = forecast_service

    @property
    def name(self) -> str:
        return "weather"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            self._model = WeatherPredictionModel(model_dir=self._model_dir)
            if self._forecast_service is not None and self._model.verified_source_bases():
                self._forecast_service.configure_verified_sources(
                    self._model.verified_source_bases()
                )
        return self._model

    def get_parser(self) -> WeatherContractParser:
        return self._parser

    def prepare_forecast_sources(self) -> None:
        """Load the admitted model before the wrapper's first source refresh."""
        self.get_model()

    def get_forecast_service(self):
        """The WeatherForecastService (or None) — used by the feeder."""
        return self._forecast_service

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return weather-specific context for predict_full().

        Looks up the forecast from WeatherForecastService if available,
        falling back to static config values for backward compatibility.
        """
        ctx: dict[str, Any] = {}
        from sibyl.domains.weather.contract_geometry import requires_verified_target
        from sibyl.domains.weather.data.openmeteo_fetcher import forecast_location_basis

        verified_required = requires_verified_target(metadata.raw_id)

        def usable_grid(forecast: Any, city: str) -> bool:
            return forecast is not None and (
                not verified_required
                or getattr(forecast, "location_basis", "") == forecast_location_basis(city)
            )

        # Try forecast service first (production path)
        if self._forecast_service is not None:
            raw_city = metadata.extra.get("city", "")
            target_date = metadata.extra.get("target_date", "")
            # Normalize raw Kalshi code (e.g. "NY") to CITY_COORDS key (e.g. "NYC")
            # so service cache look-ups hit the right entry.  Unknown codes → None →
            # fall through to static config below.
            city = normalize_city(raw_city)
            if city and target_date:
                if self._model is None:
                    self.get_model()
                if self._model is not None and self._model.verified_source_bases():
                    capture = self._forecast_service.get_verified_source(city, target_date)
                    return {} if capture is None else {"weather_forecast_capture": capture}
                forecast = self._forecast_service.get_forecast(city, target_date)
                if forecast is not None and usable_grid(forecast, city):
                    ctx["forecast_high_f"] = forecast.forecast_high_f
                    ctx["forecast_low_f"] = forecast.forecast_low_f
                    ctx["forecast_date"] = forecast.forecast_date
                    # Precipitation / snowfall fields
                    ctx["snowfall_sum_in"] = forecast.snowfall_sum_in
                    ctx["precip_sum_in"] = forecast.precip_sum_in
                    ctx["precip_probability_max"] = forecast.precip_probability_max
                    ctx["precip_probability_mean"] = forecast.precip_probability_mean
                    ctx["precip_hours"] = forecast.precip_hours
                    # Wind
                    ctx["wind_speed_max_mph"] = forecast.wind_speed_max_mph
                    ctx["wind_gusts_max_mph"] = forecast.wind_gusts_max_mph
                    ctx["wind_direction_dominant_deg"] = forecast.wind_direction_dominant_deg
                    # Comfort
                    ctx["apparent_temp_max_f"] = forecast.apparent_temp_max_f
                    ctx["apparent_temp_min_f"] = forecast.apparent_temp_min_f
                    # Sunshine / atmosphere
                    ctx["sunshine_duration_s"] = forecast.sunshine_duration_s
                    ctx["daylight_duration_s"] = forecast.daylight_duration_s
                    ctx["shortwave_radiation_sum_mj"] = forecast.shortwave_radiation_sum_mj
                    ctx["et0_evapotranspiration_mm"] = forecast.et0_evapotranspiration_mm
                    # Ensemble data
                    ensemble = self._forecast_service.get_ensemble(city, target_date)
                    if usable_grid(ensemble, city):
                        ctx["ensemble"] = ensemble
                    # ECMWF data for consensus features
                    ecmwf = self._forecast_service.get_ecmwf(city, target_date)
                    if usable_grid(ecmwf, city):
                        ctx["ecmwf"] = ecmwf
                    # HRRR 3km data for short-range contracts
                    hrrr = self._forecast_service.get_hrrr(city, target_date)
                    if usable_grid(hrrr, city):
                        ctx["hrrr"] = hrrr
                    return ctx

        # A static city forecast has no station provenance for a venue contract.
        if verified_required:
            return ctx
        # Fallback: static config values (tests, manual usage)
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
            "wind": {
                "prefixes": ["wind_speed", "wind_gusts", "wind_direction"],
                "min_count": 1,
                "critical": False,
                "source": "Open-Meteo GFS API",
            },
            "precipitation": {
                "prefixes": ["precip_", "snowfall_", "rain_"],
                "min_count": 1,
                "critical": False,
                "source": "Open-Meteo GFS API",
            },
        }
