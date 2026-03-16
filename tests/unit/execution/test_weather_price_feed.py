"""Tests for WeatherPaperPriceFeed."""

from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.execution.price_feed import WeatherPaperPriceFeed


@pytest.fixture
def paper_client():
    client = MagicMock()
    client.set_price = MagicMock()
    return client


@pytest.fixture
def forecast_service():
    return MagicMock()


@pytest.fixture
def registry():
    return MagicMock()


def _make_metadata(
    contract_type: str, city: str, target_date: str, threshold, raw_id: str = "TEST"
) -> ContractMetadata:
    """Helper to build a weather ContractMetadata."""
    return ContractMetadata(
        domain="weather",
        contract_type=contract_type,
        raw_id=raw_id,
        extra={"city": city, "target_date": target_date, "threshold": threshold},
    )


class TestWeatherPaperPriceFeed:
    def test_update_sets_realistic_price_for_high_contract(
        self,
        paper_client,
        forecast_service,
        registry,
    ):
        """KXHIGH contract near forecast should price ~50c, not exactly 50."""
        # Contract: will CHI high exceed 35°F?
        registry.parse_contract.return_value = _make_metadata(
            "daily_high",
            "CHI",
            "2026-01-15",
            35,
            "KXHIGH-26JAN15-CHI-T35",
        )

        # GFS says 40°F high → raw CDF P(>35) should be high (~85-90%)
        fc = MagicMock()
        fc.forecast_high_f = 40.0
        fc.forecast_low_f = 25.0
        forecast_service.get_forecast.return_value = fc

        feed = WeatherPaperPriceFeed(paper_client, forecast_service, registry)
        feed.update_prices(["KXHIGH-26JAN15-CHI-T35"])

        paper_client.set_price.assert_called_once()
        price = paper_client.set_price.call_args[0][1]
        assert 70 <= price <= 95  # Raw CDF with σ~4.5°F: forecast 5°F above threshold

    def test_update_low_contract(self, paper_client, forecast_service, registry):
        """KXLOW contract priced from forecast_low_f."""
        registry.parse_contract.return_value = _make_metadata(
            "daily_low",
            "CHI",
            "2026-01-15",
            20,
            "KXLOW-26JAN15-CHI-T20",
        )

        fc = MagicMock()
        fc.forecast_high_f = 35.0
        fc.forecast_low_f = 22.0  # Forecast low 2°F above threshold
        forecast_service.get_forecast.return_value = fc

        feed = WeatherPaperPriceFeed(paper_client, forecast_service, registry)
        feed.update_prices(["KXLOW-26JAN15-CHI-T20"])

        price = paper_client.set_price.call_args[0][1]
        assert 55 <= price <= 75  # Forecast slightly above threshold

    def test_no_forecast_returns_50(self, paper_client, forecast_service, registry):
        """When no forecast available, don't change from 50c default."""
        registry.parse_contract.return_value = _make_metadata(
            "daily_high",
            "CHI",
            "2026-01-15",
            35,
            "KXHIGH-26JAN15-CHI-T35",
        )
        forecast_service.get_forecast.return_value = None

        feed = WeatherPaperPriceFeed(paper_client, forecast_service, registry)
        feed.update_prices(["KXHIGH-26JAN15-CHI-T35"])

        # No forecast → don't set price (leave at 50c default)
        paper_client.set_price.assert_not_called()

    def test_non_weather_contract_skipped(self, paper_client, forecast_service, registry):
        """Non-weather contracts are skipped."""
        registry.parse_contract.return_value = None
        feed = WeatherPaperPriceFeed(paper_client, forecast_service, registry)
        feed.update_prices(["KXNFL-26-WIN-KC"])
        paper_client.set_price.assert_not_called()

    def test_snow_contract_pricing(self, paper_client, forecast_service, registry):
        """KXSNOW contracts use log-normal CDF from forecast snowfall."""
        registry.parse_contract.return_value = _make_metadata(
            "snowfall",
            "CHI",
            "2026-01-15",
            2.0,
            "KXSNOW-26JAN15-CHI-S2",
        )

        fc = MagicMock()
        fc.forecast_high_f = 30.0
        fc.forecast_low_f = 18.0
        fc.snowfall_sum_in = 4.0  # Forecast 4 inches, threshold 2 → likely above
        forecast_service.get_forecast.return_value = fc

        feed = WeatherPaperPriceFeed(paper_client, forecast_service, registry)
        feed.update_prices(["KXSNOW-26JAN15-CHI-S2"])

        price = paper_client.set_price.call_args[0][1]
        assert 50 <= price <= 90  # Forecast well above threshold

    def test_rain_contract_pricing(self, paper_client, forecast_service, registry):
        """KXRAIN contracts use forecast precip."""
        registry.parse_contract.return_value = _make_metadata(
            "precipitation",
            "NYC",
            "2026-03-10",
            0.25,
            "KXRAIN-26MAR10-NYC-R0.25",
        )

        fc = MagicMock()
        fc.forecast_high_f = 50.0
        fc.forecast_low_f = 38.0
        fc.precip_sum_in = 0.5  # Forecast 0.5 inches, threshold 0.25
        fc.precip_probability_max = 80.0
        forecast_service.get_forecast.return_value = fc

        feed = WeatherPaperPriceFeed(paper_client, forecast_service, registry)
        feed.update_prices(["KXRAIN-26MAR10-NYC-R0.25"])

        price = paper_client.set_price.call_args[0][1]
        assert 40 <= price <= 85

    def test_extreme_threshold_prices_at_tails(
        self,
        paper_client,
        forecast_service,
        registry,
    ):
        """Contract threshold far from forecast should price near tails."""
        # Forecast high is 40°F, contract asks if high > 70°F → very unlikely
        registry.parse_contract.return_value = _make_metadata(
            "daily_high",
            "CHI",
            "2026-01-15",
            70,
            "KXHIGH-26JAN15-CHI-T70",
        )

        fc = MagicMock()
        fc.forecast_high_f = 40.0
        fc.forecast_low_f = 25.0
        forecast_service.get_forecast.return_value = fc

        feed = WeatherPaperPriceFeed(paper_client, forecast_service, registry)
        feed.update_prices(["KXHIGH-26JAN15-CHI-T70"])

        price = paper_client.set_price.call_args[0][1]
        assert 1 <= price <= 5  # 30°F below forecast → near zero

    def test_wind_contract_pricing(self, paper_client, forecast_service, registry):
        """KXWIND contracts use forecast wind speed."""
        registry.parse_contract.return_value = _make_metadata(
            "wind_speed",
            "CHI",
            "2026-01-15",
            25,
            "KXWIND-26JAN15-CHI-W25",
        )

        fc = MagicMock()
        fc.forecast_high_f = 35.0
        fc.forecast_low_f = 22.0
        fc.wind_speed_max_mph = 30.0  # Forecast 30 mph, threshold 25
        forecast_service.get_forecast.return_value = fc

        feed = WeatherPaperPriceFeed(paper_client, forecast_service, registry)
        feed.update_prices(["KXWIND-26JAN15-CHI-W25"])

        price = paper_client.set_price.call_args[0][1]
        assert 50 <= price <= 85  # Forecast above threshold
