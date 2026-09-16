"""An old city-center cache must not acquire a station label on restart."""

from __future__ import annotations

import json
from dataclasses import asdict
from unittest.mock import MagicMock

from sibyl.domains.weather.data.openmeteo_fetcher import (
    ForecastData,
    OpenMeteoFetcher,
    _parse_daily_response,
)
from sibyl.domains.weather.station_tz import TZ_BASIS_STATION_LOCAL


def test_legacy_city_center_cache_is_a_miss_after_station_correction(tmp_path):
    fetcher = OpenMeteoFetcher(cache_dir=tmp_path)
    path = fetcher._cache_key("CHI", "2026-09-17")
    path.write_text(
        json.dumps(
            {
                **asdict(ForecastData(city="CHI", target_date="2026-09-17", forecast_high_f=70)),
                "tz_basis": TZ_BASIS_STATION_LOCAL,
            }
        )
    )
    assert fetcher._load_cache("CHI", "2026-09-17") is None


def test_fresh_station_grid_forecast_roundtrips_location_basis(tmp_path):
    fetcher = OpenMeteoFetcher(cache_dir=tmp_path)
    forecast = _parse_daily_response("CHI", "2026-09-17", {"daily": {"temperature_2m_max": [70]}})
    assert forecast.location_basis
    fetcher._save_cache(forecast)
    loaded = fetcher._load_cache("CHI", "2026-09-17")
    assert loaded.location_basis == forecast.location_basis


def test_production_plugin_refuses_old_in_memory_city_forecast():
    from pathlib import Path

    from sibyl.domains.weather.contract_geometry import clear_targets, register_market
    from sibyl.domains.weather.parser import WeatherContractParser
    from sibyl.domains.weather.plugin import WeatherDomainPlugin

    fixture = Path(__file__).parents[3] / "fixtures/weather/kalshi_current_20260916.json"
    market = json.loads(fixture.read_text())["series"][0]["markets"][0]
    clear_targets()
    try:
        register_market(market)
        meta = WeatherContractParser().parse(market["ticker"])
        service = MagicMock()
        service.get_forecast.return_value = ForecastData(
            city="CHI", target_date=meta.extra["target_date"], forecast_high_f=80
        )
        plugin = WeatherDomainPlugin(forecast_service=service, config={"forecast_high_f": 90})
        assert "forecast_high_f" not in plugin.get_prediction_context(meta)
    finally:
        clear_targets()
