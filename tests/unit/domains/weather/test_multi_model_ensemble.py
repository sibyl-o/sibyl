"""Unit tests for the multi-source weather ensemble aggregator (WX1)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.weather.data.multi_model_ensemble import (
    MultiSourceEnsemble,
    MultiSourceEnsembleAggregator,
    SourceForecast,
    _extract_ndfd_high_low,
    _mean_std,
)
from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData


class TestMeanStd:
    def test_empty(self):
        assert _mean_std([]) == (None, None)

    def test_singleton_std_zero(self):
        mean, std = _mean_std([72.0])
        assert mean == 72.0
        assert std == 0.0

    def test_equal_weight_blend(self):
        mean, std = _mean_std([70.0, 72.0, 74.0])
        assert mean == 72.0
        assert std == pytest.approx(1.6329931, rel=1e-4)


class TestNDFDExtraction:
    def test_extracts_daytime_high_and_nighttime_low(self):
        periods = [
            {"startTime": "2026-05-25T06:00:00-07:00", "isDaytime": True, "temperature": 70},
            {"startTime": "2026-05-25T18:00:00-07:00", "isDaytime": False, "temperature": 52},
            {"startTime": "2026-05-26T06:00:00-07:00", "isDaytime": True, "temperature": 75},
        ]
        high, low = _extract_ndfd_high_low(periods, "2026-05-25")
        assert high == 70.0
        assert low == 52.0

    def test_target_date_missing_returns_none(self):
        periods = [
            {"startTime": "2026-05-26T06:00:00-07:00", "isDaytime": True, "temperature": 75},
        ]
        assert _extract_ndfd_high_low(periods, "2026-05-25") == (None, None)

    def test_handles_missing_temperature_field(self):
        periods = [
            {"startTime": "2026-05-25T06:00:00-07:00", "isDaytime": True, "temperature": None},
        ]
        assert _extract_ndfd_high_low(periods, "2026-05-25") == (None, None)


class TestAggregatorBlending:
    @pytest.mark.asyncio
    async def test_equal_weight_blend_four_sources(self):
        """All four sources return — ensemble mean = arithmetic mean."""
        agg = MultiSourceEnsembleAggregator()
        await agg._direct.aclose()  # don't actually issue any HTTP
        agg._fetch_gfs = AsyncMock(return_value=SourceForecast(high_f=70.0, low_f=50.0))
        agg._fetch_ecmwf = AsyncMock(return_value=SourceForecast(high_f=72.0, low_f=51.0))
        agg._fetch_ndfd = AsyncMock(return_value=SourceForecast(high_f=71.0, low_f=49.0))
        agg._fetch_nam = AsyncMock(return_value=SourceForecast(high_f=73.0, low_f=52.0))

        result = await agg.fetch("SEA", "2026-05-25")

        assert result.n_sources_available == 4
        assert result.ensemble_mean_high_f == pytest.approx(71.5)
        assert result.ensemble_mean_low_f == pytest.approx(50.5)
        assert result.ensemble_std_high_f is not None and result.ensemble_std_high_f > 0
        assert set(result.sources.keys()) == {"gfs", "ecmwf", "ndfd", "nam"}

    @pytest.mark.asyncio
    async def test_missing_source_reduces_n_available(self):
        """If NAM errors, the blend uses only the surviving 3 sources."""
        agg = MultiSourceEnsembleAggregator()
        await agg._direct.aclose()
        agg._fetch_gfs = AsyncMock(return_value=SourceForecast(high_f=70.0, low_f=50.0))
        agg._fetch_ecmwf = AsyncMock(return_value=SourceForecast(high_f=72.0, low_f=51.0))
        agg._fetch_ndfd = AsyncMock(return_value=SourceForecast(high_f=71.0, low_f=49.0))
        agg._fetch_nam = AsyncMock(return_value=SourceForecast(error="non-CONUS"))

        result = await agg.fetch("LON", "2026-05-25")

        assert result.n_sources_available == 3
        assert result.ensemble_mean_high_f == pytest.approx(71.0)  # (70+72+71)/3
        # NAM still appears in sources dict with error captured for forensics
        assert result.sources["nam"].error == "non-CONUS"

    @pytest.mark.asyncio
    async def test_zero_surviving_sources(self):
        """All four sources fail — ensemble means are None, downstream skips."""
        agg = MultiSourceEnsembleAggregator()
        await agg._direct.aclose()
        agg._fetch_gfs = AsyncMock(return_value=SourceForecast(error="boom"))
        agg._fetch_ecmwf = AsyncMock(return_value=SourceForecast(error="boom"))
        agg._fetch_ndfd = AsyncMock(return_value=SourceForecast(error="boom"))
        agg._fetch_nam = AsyncMock(return_value=SourceForecast(error="boom"))

        result = await agg.fetch("SEA", "2026-05-25")

        assert result.n_sources_available == 0
        assert result.ensemble_mean_high_f is None
        assert result.ensemble_mean_low_f is None
        # Forensic detail still preserved
        assert all(s.error == "boom" for s in result.sources.values())


class TestSerialization:
    @pytest.mark.asyncio
    async def test_to_json_round_trip(self):
        agg = MultiSourceEnsembleAggregator()
        await agg._direct.aclose()
        agg._fetch_gfs = AsyncMock(return_value=SourceForecast(high_f=70.0, low_f=50.0))
        agg._fetch_ecmwf = AsyncMock(return_value=SourceForecast(error="rate-limited"))
        agg._fetch_ndfd = AsyncMock(return_value=SourceForecast(high_f=71.0, low_f=49.0))
        agg._fetch_nam = AsyncMock(return_value=SourceForecast(high_f=73.0, low_f=52.0))

        result = await agg.fetch("CHI", "2026-05-25")
        payload = result.to_json()

        # Must round-trip through json.dumps without TypeError
        serialized = json.dumps(payload)
        parsed = json.loads(serialized)

        assert parsed["city"] == "CHI"
        assert parsed["target_date"] == "2026-05-25"
        assert parsed["n_sources_available"] == 3
        assert parsed["sources"]["ecmwf"]["error"] == "rate-limited"


class TestNAMFetcherCONUSGate:
    @pytest.mark.asyncio
    async def test_non_us_city_short_circuits(self):
        """NAM is CONUS-only — non-US city returns error without HTTP call."""
        agg = MultiSourceEnsembleAggregator()
        try:
            # Mock the http client so an accidental call fails the test loudly
            agg._direct = MagicMock()
            agg._direct.get = AsyncMock(side_effect=AssertionError("should not be called"))
            result = await agg._fetch_nam("LON", "2026-05-25")
            assert result.error == "non-CONUS — NAM unavailable"
            assert result.high_f is None
        finally:
            pass  # MagicMock client has no real resource to close
