"""Tests for ForecastExWeatherScanner."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.domains.weather.forecastex_scanner import (
    ForecastExWeatherScanner,
    fx_to_kalshi,
    kalshi_to_fx,
)


class TestTickerConversion:
    def test_kalshi_to_fx(self) -> None:
        assert kalshi_to_fx("KXHIGH-26JAN15-CHI-T35") == "FX-KXHIGH-26JAN15-CHI-T35"

    def test_fx_to_kalshi(self) -> None:
        assert fx_to_kalshi("FX-KXHIGH-26JAN15-CHI-T35") == "KXHIGH-26JAN15-CHI-T35"

    def test_fx_to_kalshi_no_prefix(self) -> None:
        assert fx_to_kalshi("KXHIGH-26JAN15-CHI-T35") == "KXHIGH-26JAN15-CHI-T35"

    def test_roundtrip(self) -> None:
        original = "KXSNOW-26FEB01-BOS-S2.5"
        assert fx_to_kalshi(kalshi_to_fx(original)) == original


class TestUnsupportedDiscovery:
    @pytest.mark.parametrize("cities", [["NYC"], ["CHI"], ["NYC", "CHI"]])
    def test_no_synthetic_candidates(self, cities):
        scanner = ForecastExWeatherScanner(cities=cities)
        assert (
            scanner.generate_candidates(horizon_days=3, as_of=datetime(2026, 1, 15, tzinfo=UTC))
            == []
        )

    @pytest.mark.asyncio
    async def test_offline_scan_reports_unsupported(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = await ForecastExWeatherScanner().scan(validate_live=False)
        assert result.candidates_generated == 0
        assert result.live_validated == 0
        assert result.markets == []
        assert result.by_city == {}
        assert result.by_type == {}
        assert result.unsupported_reason == "forecastex_weather_source_and_instrument_unverified"
        assert not (tmp_path / "data").exists()
