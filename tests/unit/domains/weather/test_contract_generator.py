"""Tests for weather contract generator."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.contract_generator import (
    _ACTIVE_CITIES,
    generate_paper_contracts,
)
from sibyl.domains.weather.parser import WeatherContractParser


@pytest.fixture
def parser():
    return WeatherContractParser()


@pytest.fixture
def winter_date():
    return datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


@pytest.fixture
def summer_date():
    return datetime(2026, 7, 15, 12, 0, tzinfo=UTC)


class TestGeneratePaperContracts:
    def test_generates_contracts(self, winter_date):
        contracts = generate_paper_contracts(as_of=winter_date, horizon_days=1)
        assert len(contracts) > 0

    def test_all_parseable(self, parser, winter_date):
        """Every generated contract should round-trip through the parser."""
        contracts = generate_paper_contracts(as_of=winter_date, horizon_days=2)
        for cid in contracts:
            assert parser.can_handle(cid), f"Parser can't handle: {cid}"
            meta = parser.parse(cid)
            assert meta is not None, f"Parser returned None for: {cid}"

    def test_winter_thresholds(self, winter_date):
        """Winter should use cold-weather thresholds."""
        contracts = generate_paper_contracts(as_of=winter_date, horizon_days=1)
        # Should contain typical winter values like T30, T35
        high_thresholds = set()
        for cid in contracts:
            if cid.startswith("KXHIGH"):
                t = int(cid.split("-T")[1])
                high_thresholds.add(t)
        assert 35 in high_thresholds

    def test_summer_thresholds(self, summer_date):
        """Summer should use warm-weather thresholds."""
        contracts = generate_paper_contracts(as_of=summer_date, horizon_days=1)
        high_thresholds = set()
        for cid in contracts:
            if cid.startswith("KXHIGH"):
                t = int(cid.split("-T")[1])
                high_thresholds.add(t)
        assert 85 in high_thresholds

    def test_excludes_sfo(self, winter_date):
        """SFO should not appear in generated contracts."""
        contracts = generate_paper_contracts(as_of=winter_date, horizon_days=3)
        for cid in contracts:
            assert "-SFO-" not in cid

    def test_horizon_days_scaling(self, winter_date):
        """More horizon days should produce more contracts."""
        c1 = generate_paper_contracts(as_of=winter_date, horizon_days=1)
        c3 = generate_paper_contracts(as_of=winter_date, horizon_days=3)
        assert len(c3) > len(c1)

    def test_custom_cities(self, winter_date):
        """Should respect custom city list."""
        contracts = generate_paper_contracts(
            as_of=winter_date,
            horizon_days=1,
            cities=["CHI", "NYC"],
        )
        cities_seen = set()
        parser = WeatherContractParser()
        for cid in contracts:
            meta = parser.parse(cid)
            if meta:
                cities_seen.add(meta.extra["city"])
        assert cities_seen == {"CHI", "NYC"}

    def test_forecast_service_thresholds(self, winter_date):
        """When forecast service provides data, use forecast-relative thresholds."""
        from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData

        fc = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=38.0,
            forecast_low_f=25.0,
            forecast_date="2026-01-14",
        )
        mock_service = MagicMock()
        mock_service.get_forecast.return_value = fc

        contracts = generate_paper_contracts(
            forecast_service=mock_service,
            as_of=winter_date,
            horizon_days=1,
            cities=["CHI"],
        )

        # Forecast-relative: 38 +/- [-5, 0, +5] = [33, 38, 43]
        high_thresholds = set()
        for cid in contracts:
            if cid.startswith("KXHIGH") and "-CHI-" in cid:
                t = int(cid.split("-T")[1])
                high_thresholds.add(t)
        assert high_thresholds == {33, 38, 43}

    def test_active_cities_count(self):
        """14 active cities (15 minus SFO)."""
        assert len(_ACTIVE_CITIES) == 14
        assert "SFO" not in _ACTIVE_CITIES

    def test_contract_count_no_forecast(self, winter_date):
        """Winter: 14 cities × (7 high + 6 low + 6 snow + 4 rain) = 322 per day."""
        contracts = generate_paper_contracts(as_of=winter_date, horizon_days=1)
        # Winter, no forecast → forecast_high is None, so snow included
        assert len(contracts) == 14 * (7 + 6 + 6 + 4)

    def test_date_format(self, winter_date):
        """Contract dates should match YYMMMDD format."""
        contracts = generate_paper_contracts(
            as_of=winter_date,
            horizon_days=1,
            cities=["NYC"],
        )
        # Jan 15 2026 -> 26JAN15
        for cid in contracts:
            assert "26JAN15" in cid

    def test_both_high_and_low(self, winter_date):
        """Should generate both KXHIGH and KXLOW contracts."""
        contracts = generate_paper_contracts(
            as_of=winter_date,
            horizon_days=1,
            cities=["NYC"],
        )
        has_high = any(c.startswith("KXHIGH") for c in contracts)
        has_low = any(c.startswith("KXLOW") for c in contracts)
        assert has_high
        assert has_low

    def test_forecast_low_thresholds(self, winter_date):
        """Forecast-relative low thresholds: 25 +/- [-5, 0, +5] = [20, 25, 30]."""
        from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData

        fc = ForecastData(
            city="NYC",
            target_date="2026-01-15",
            forecast_high_f=40.0,
            forecast_low_f=25.0,
            forecast_date="2026-01-14",
        )
        mock_service = MagicMock()
        mock_service.get_forecast.return_value = fc

        contracts = generate_paper_contracts(
            forecast_service=mock_service,
            as_of=winter_date,
            horizon_days=1,
            cities=["NYC"],
        )

        low_thresholds = set()
        for cid in contracts:
            if cid.startswith("KXLOW") and "-NYC-" in cid:
                t = int(cid.split("-T")[1])
                low_thresholds.add(t)
        assert low_thresholds == {20, 25, 30}

    def test_forecast_partial_data(self, winter_date):
        """If forecast has high but not low, use forecast for high, fallback for low."""
        from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData

        fc = ForecastData(
            city="DEN",
            target_date="2026-01-15",
            forecast_high_f=45.0,
            forecast_low_f=None,
        )
        mock_service = MagicMock()
        mock_service.get_forecast.return_value = fc

        contracts = generate_paper_contracts(
            forecast_service=mock_service,
            as_of=winter_date,
            horizon_days=1,
            cities=["DEN"],
        )

        high_thresholds = set()
        low_thresholds = set()
        for cid in contracts:
            if "-DEN-" in cid and cid.startswith("KXHIGH"):
                t = int(cid.split("-T")[1])
                high_thresholds.add(t)
            elif "-DEN-" in cid and cid.startswith("KXLOW"):
                t = int(cid.split("-T")[1])
                low_thresholds.add(t)

        # High: forecast-relative (45 +/- 5)
        assert high_thresholds == {40, 45, 50}
        # Low: winter fallback
        assert low_thresholds == {10, 15, 20, 25, 30, 35}

    def test_snow_contracts_winter(self, winter_date):
        """Winter generates snowfall contracts."""
        contracts = generate_paper_contracts(
            as_of=winter_date,
            horizon_days=1,
            cities=["CHI"],
        )
        snow = [c for c in contracts if c.startswith("KXSNOW")]
        assert len(snow) == 6  # 6 thresholds
        assert any("S0.5" in c for c in snow)
        assert any("S8" in c for c in snow)

    def test_no_snow_summer(self, summer_date):
        """Summer does NOT generate snowfall contracts."""
        contracts = generate_paper_contracts(
            as_of=summer_date,
            horizon_days=1,
            cities=["CHI"],
        )
        snow = [c for c in contracts if c.startswith("KXSNOW")]
        assert len(snow) == 0

    def test_rain_contracts_all_seasons(self, winter_date, summer_date):
        """Rain contracts generated in both winter and summer."""
        winter_contracts = generate_paper_contracts(
            as_of=winter_date,
            horizon_days=1,
            cities=["CHI"],
        )
        summer_contracts = generate_paper_contracts(
            as_of=summer_date,
            horizon_days=1,
            cities=["CHI"],
        )
        winter_rain = [c for c in winter_contracts if c.startswith("KXRAIN")]
        summer_rain = [c for c in summer_contracts if c.startswith("KXRAIN")]
        assert len(winter_rain) == 4  # 4 thresholds
        assert len(summer_rain) == 4

    def test_snow_rain_parseable(self, parser, winter_date):
        """All snow/rain contracts should round-trip through parser."""
        contracts = generate_paper_contracts(
            as_of=winter_date,
            horizon_days=1,
            cities=["CHI"],
        )
        for cid in contracts:
            if cid.startswith("KXSNOW") or cid.startswith("KXRAIN"):
                assert parser.can_handle(cid), f"Parser can't handle: {cid}"
                meta = parser.parse(cid)
                assert meta is not None, f"Parser returned None for: {cid}"

    def test_warm_forecast_no_snow(self, winter_date):
        """When forecast_high >= 40°F, skip snowfall contracts."""
        from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData

        fc = ForecastData(
            city="MIA",
            target_date="2026-01-15",
            forecast_high_f=75.0,
            forecast_low_f=60.0,
        )
        mock_service = MagicMock()
        mock_service.get_forecast.return_value = fc

        contracts = generate_paper_contracts(
            forecast_service=mock_service,
            as_of=winter_date,
            horizon_days=1,
            cities=["MIA"],
        )
        snow = [c for c in contracts if c.startswith("KXSNOW")]
        assert len(snow) == 0
