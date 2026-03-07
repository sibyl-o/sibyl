"""Tests for ForecastExWeatherScanner."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.domains.weather.forecastex_scanner import (
    FX_PREFIX,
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


class TestGenerateCandidates:
    def test_generates_contracts(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["NYC", "CHI"])
        candidates = scanner.generate_candidates(
            horizon_days=1,
            as_of=datetime(2026, 1, 15, tzinfo=UTC),
        )
        assert len(candidates) > 0

    def test_all_have_fx_prefix(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["NYC"])
        candidates = scanner.generate_candidates(
            horizon_days=1,
            as_of=datetime(2026, 1, 15, tzinfo=UTC),
        )
        for c in candidates:
            assert c.ticker.startswith(FX_PREFIX)

    def test_kalshi_ticker_preserved(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["CHI"])
        candidates = scanner.generate_candidates(
            horizon_days=1,
            as_of=datetime(2026, 1, 15, tzinfo=UTC),
        )
        for c in candidates:
            assert not c.kalshi_ticker.startswith(FX_PREFIX)
            assert c.kalshi_ticker.startswith("KX")

    def test_parsed_metadata(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["NYC"])
        candidates = scanner.generate_candidates(
            horizon_days=1,
            as_of=datetime(2026, 1, 15, tzinfo=UTC),
        )
        for c in candidates:
            assert c.parsed is not None
            assert c.parsed.domain == "weather"
            assert c.city == "NYC"

    def test_horizon_scales_output(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["NYC"])
        one_day = scanner.generate_candidates(
            horizon_days=1,
            as_of=datetime(2026, 7, 15, tzinfo=UTC),
        )
        three_days = scanner.generate_candidates(
            horizon_days=3,
            as_of=datetime(2026, 7, 15, tzinfo=UTC),
        )
        assert len(three_days) == 3 * len(one_day)

    def test_contract_types_present(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["CHI"])
        candidates = scanner.generate_candidates(
            horizon_days=1,
            as_of=datetime(2026, 1, 15, tzinfo=UTC),
        )
        types = {c.contract_type for c in candidates}
        # Winter in CHI: expect high, low, snowfall, precipitation
        assert "daily_high" in types
        assert "daily_low" in types
        assert "precipitation" in types

    def test_not_live_validated(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["NYC"])
        candidates = scanner.generate_candidates(
            horizon_days=1,
            as_of=datetime(2026, 1, 15, tzinfo=UTC),
        )
        for c in candidates:
            assert c.live_validated is False


class TestScanOffline:
    @pytest.mark.asyncio
    async def test_scan_no_client(self) -> None:
        """Offline scan returns all candidates without validation."""
        scanner = ForecastExWeatherScanner(cities=["NYC"])
        summary = await scanner.scan(
            horizon_days=1,
            as_of=datetime(2026, 1, 15, tzinfo=UTC),
            validate_live=False,
        )
        assert summary.candidates_generated > 0
        assert summary.live_validated == 0
        assert len(summary.markets) == summary.candidates_generated

    @pytest.mark.asyncio
    async def test_scan_by_city(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["NYC", "CHI"])
        summary = await scanner.scan(
            horizon_days=1,
            as_of=datetime(2026, 1, 15, tzinfo=UTC),
            validate_live=False,
        )
        cities = set(summary.by_city.keys())
        assert "NYC" in cities
        assert "CHI" in cities

    @pytest.mark.asyncio
    async def test_scan_by_type(self) -> None:
        scanner = ForecastExWeatherScanner(cities=["NYC"])
        summary = await scanner.scan(
            horizon_days=1,
            as_of=datetime(2026, 7, 15, tzinfo=UTC),
            validate_live=False,
        )
        types = set(summary.by_type.keys())
        assert "daily_high" in types
