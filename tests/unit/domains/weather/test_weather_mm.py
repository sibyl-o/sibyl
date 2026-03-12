"""Tests for Weather Market Maker — config preset + fair value bridge."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.weather_mm import (
    WeatherFairValueBridge,
    WeatherMMConfig,
    create_weather_market_maker,
)


class TestWeatherMMConfig:
    def test_defaults(self) -> None:
        cfg = WeatherMMConfig()
        assert cfg.base_spread_cents == 4
        assert cfg.max_inventory == 30
        assert cfg.min_lead_days == 2
        assert cfg.ensemble_std_threshold_f == 5.0


class TestCreateWeatherMM:
    def test_factory_creates_valid_mm(self) -> None:
        mm = create_weather_market_maker()
        assert mm.name == "market_maker"

    def test_custom_config(self) -> None:
        cfg = WeatherMMConfig(base_spread_cents=6, max_inventory=20)
        mm = create_weather_market_maker(config=cfg)
        assert mm._config.base_spread_cents == 6
        assert mm._config.max_inventory == 20

    def test_default_config_values(self) -> None:
        mm = create_weather_market_maker()
        assert mm._config.base_spread_cents == 4
        assert mm._config.max_inventory == 30
        assert mm._config.quote_size == 10


class TestWeatherFairValueBridge:
    def test_inject_fair_value(self) -> None:
        """Bridge injects model probability as fair value."""
        mm = create_weather_market_maker()
        bridge = WeatherFairValueBridge()

        registry = MagicMock()
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.65,
            "confidence": 0.8,
            "lead_days": 3,
        }
        registry.get_model_for_contract.return_value = model
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"forecast_high_f": 50.0}
        registry.get_plugin.return_value = plugin

        metadata = MagicMock()
        metadata.domain = "weather"
        metadata.extra = {"city": "CHI", "target_date": "2026-01-15"}
        registry.parse_contract.return_value = metadata

        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050")
        assert mm._fair_values.get("KXHIGH-26JAN15-CHI-T050") is not None

    def test_short_lead_excluded(self) -> None:
        """Contracts with lead_days < min_lead_days not quoted."""
        mm = create_weather_market_maker(config=WeatherMMConfig(min_lead_days=2))
        bridge = WeatherFairValueBridge()

        registry = MagicMock()
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.65,
            "confidence": 0.8,
            "lead_days": 1,
        }
        registry.get_model_for_contract.return_value = model
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {}
        registry.get_plugin.return_value = plugin
        metadata = MagicMock()
        metadata.domain = "weather"
        metadata.extra = {}
        registry.parse_contract.return_value = metadata

        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050")
        assert mm._fair_values.get("KXHIGH-26JAN15-CHI-T050") is None

    def test_ensemble_std_widens_spread(self) -> None:
        """High ensemble std reduces confidence."""
        cfg = WeatherMMConfig(ensemble_std_threshold_f=3.0)
        mm = create_weather_market_maker(config=cfg)
        bridge = WeatherFairValueBridge()

        ensemble = MagicMock()
        ensemble.temp_high_std = 6.0

        registry = MagicMock()
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.65,
            "confidence": 0.8,
            "lead_days": 3,
        }
        registry.get_model_for_contract.return_value = model
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin.return_value = plugin
        metadata = MagicMock()
        metadata.domain = "weather"
        metadata.extra = {}
        registry.parse_contract.return_value = metadata

        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050", ensemble=ensemble)
        fv = mm._fair_values.get("KXHIGH-26JAN15-CHI-T050")
        assert fv is not None
        assert fv[1] < 0.8  # confidence reduced

    def test_non_weather_excluded(self) -> None:
        mm = create_weather_market_maker()
        bridge = WeatherFairValueBridge()
        registry = MagicMock()
        metadata = MagicMock()
        metadata.domain = "nfl"
        registry.parse_contract.return_value = metadata
        bridge.refresh_fair_value(mm, registry, "KXNFL-26-WIN-KC")
        assert mm._fair_values.get("KXNFL-26-WIN-KC") is None

    def test_no_model_no_fair_value(self) -> None:
        mm = create_weather_market_maker()
        bridge = WeatherFairValueBridge()
        registry = MagicMock()
        metadata = MagicMock()
        metadata.domain = "weather"
        registry.parse_contract.return_value = metadata
        registry.get_model_for_contract.return_value = None
        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050")
        assert mm._fair_values.get("KXHIGH-26JAN15-CHI-T050") is None

    def test_ensemble_below_threshold_keeps_confidence(self) -> None:
        """Ensemble std below threshold -> confidence unchanged."""
        mm = create_weather_market_maker()
        bridge = WeatherFairValueBridge()

        ensemble = MagicMock()
        ensemble.temp_high_std = 2.0  # Below default 5.0

        registry = MagicMock()
        model = MagicMock()
        model.predict_full.return_value = {
            "probability": 0.65,
            "confidence": 0.8,
            "lead_days": 3,
        }
        registry.get_model_for_contract.return_value = model
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {}
        registry.get_plugin.return_value = plugin
        metadata = MagicMock()
        metadata.domain = "weather"
        metadata.extra = {}
        registry.parse_contract.return_value = metadata

        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050", ensemble=ensemble)
        fv = mm._fair_values.get("KXHIGH-26JAN15-CHI-T050")
        assert fv is not None
        assert fv[1] == pytest.approx(0.8)

    def test_null_prediction_no_fair_value(self) -> None:
        mm = create_weather_market_maker()
        bridge = WeatherFairValueBridge()
        registry = MagicMock()
        metadata = MagicMock()
        metadata.domain = "weather"
        registry.parse_contract.return_value = metadata
        model = MagicMock()
        model.predict_full.return_value = None
        registry.get_model_for_contract.return_value = model
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {}
        registry.get_plugin.return_value = plugin
        bridge.refresh_fair_value(mm, registry, "KXHIGH-26JAN15-CHI-T050")
        assert mm._fair_values.get("KXHIGH-26JAN15-CHI-T050") is None
