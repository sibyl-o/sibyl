"""Tests for WeatherDomainPlugin integration."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData
from sibyl.domains.weather.plugin import WeatherDomainPlugin


@pytest.fixture
def plugin() -> WeatherDomainPlugin:
    return WeatherDomainPlugin()


class TestPlugin:
    def test_name(self, plugin: WeatherDomainPlugin) -> None:
        assert plugin.name == "weather"

    def test_get_parser(self, plugin: WeatherDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser.can_handle("KXHIGH-26JAN15-CHI-T35")
        assert not parser.can_handle("KXNFL-26-AFC-KC")

    def test_get_model(self, plugin: WeatherDomainPlugin) -> None:
        model = plugin.get_model()
        assert model is not None
        # Second call returns same instance
        assert model is plugin.get_model()

    def test_configure_resets_model(self, plugin: WeatherDomainPlugin) -> None:
        model1 = plugin.get_model()
        plugin.configure({"model_dir": "models/weather_v1"})
        model2 = plugin.get_model()
        assert model1 is not model2

    def test_get_feature_groups(self, plugin: WeatherDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert "forecast" in groups
        assert groups["forecast"]["critical"] is True

    def test_get_prediction_context_empty(
        self,
        plugin: WeatherDomainPlugin,
    ) -> None:
        meta = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={"city": "CHI", "target_date": "2026-01-15", "threshold": 35},
        )
        ctx = plugin.get_prediction_context(meta)
        assert isinstance(ctx, dict)

    def test_get_prediction_context_with_config(self) -> None:
        plugin = WeatherDomainPlugin()
        plugin.configure(
            {
                "model_dir": "",
                "forecast_high_f": 42.0,
                "forecast_low_f": 25.0,
            }
        )
        meta = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={"city": "CHI", "target_date": "2026-01-15", "threshold": 35},
        )
        ctx = plugin.get_prediction_context(meta)
        assert ctx["forecast_high_f"] == 42.0
        assert ctx["forecast_low_f"] == 25.0

    def test_forecast_service_provides_context(self) -> None:
        """Forecast service should take priority over static config."""
        forecast = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=38.5,
            forecast_low_f=22.3,
            forecast_date="2026-01-14",
        )
        mock_service = MagicMock()
        mock_service.get_forecast.return_value = forecast

        plugin = WeatherDomainPlugin(forecast_service=mock_service)
        # Also set static config — should NOT be used
        plugin.configure({"model_dir": "", "forecast_high_f": 99.0})

        meta = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={"city": "CHI", "target_date": "2026-01-15", "threshold": 35},
        )
        ctx = plugin.get_prediction_context(meta)
        assert ctx["forecast_high_f"] == 38.5
        assert ctx["forecast_low_f"] == 22.3
        assert ctx["forecast_date"] == "2026-01-14"
        mock_service.get_forecast.assert_called_once_with("CHI", "2026-01-15")

    def test_forecast_service_miss_falls_back_to_config(self) -> None:
        """When forecast service returns None, fall back to static config."""
        mock_service = MagicMock()
        mock_service.get_forecast.return_value = None

        plugin = WeatherDomainPlugin(forecast_service=mock_service)
        plugin.configure({"model_dir": "", "forecast_high_f": 42.0})

        meta = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={"city": "CHI", "target_date": "2026-01-15", "threshold": 35},
        )
        ctx = plugin.get_prediction_context(meta)
        assert ctx["forecast_high_f"] == 42.0

    def test_no_forecast_service_uses_config(self) -> None:
        """Without forecast service, should use static config (backward compat)."""
        plugin = WeatherDomainPlugin()
        plugin.configure({"model_dir": "", "forecast_high_f": 50.0})

        meta = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={"city": "CHI", "target_date": "2026-01-15", "threshold": 35},
        )
        ctx = plugin.get_prediction_context(meta)
        assert ctx["forecast_high_f"] == 50.0

    def test_forecast_service_with_missing_metadata(self) -> None:
        """Missing city/date in metadata should fall through to config."""
        mock_service = MagicMock()
        plugin = WeatherDomainPlugin(forecast_service=mock_service)

        meta = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-CHI-T35",
            extra={},  # No city or target_date
        )
        ctx = plugin.get_prediction_context(meta)
        assert ctx == {}
        mock_service.get_forecast.assert_not_called()


class TestDomainRegistryIntegration:
    def test_register_and_route(self) -> None:
        from sibyl.domains.registry import DomainRegistry

        registry = DomainRegistry()
        plugin = WeatherDomainPlugin()
        registry.register(plugin)

        meta = registry.parse_contract("KXHIGH-26JAN15-CHI-T35")
        assert meta is not None
        assert meta.domain == "weather"

        meta_nfl = registry.parse_contract("KXNFL-26-AFC-KC")
        # Should return None since NFL isn't registered
        assert meta_nfl is None

    def test_model_predict_through_registry(self) -> None:
        from sibyl.domains.registry import DomainRegistry

        registry = DomainRegistry()
        plugin = WeatherDomainPlugin()
        registry.register(plugin)

        model = registry.get_model_for_contract("KXHIGH-26JAN15-CHI-T35")
        assert model is not None
