"""Tests for GFS ensemble forecast fetcher."""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path

import pytest

from sibyl.domains.weather.data.ensemble_fetcher import (
    EnsembleFetcher,
    EnsembleForecast,
    _mean,
    _skewness,
    _std,
)


# -------------------------------------------------------------------
# TestEnsembleForecastDataclass
# -------------------------------------------------------------------


class TestEnsembleForecastDataclass:
    def test_defaults(self) -> None:
        ef = EnsembleForecast(city="CHI", target_date="2026-01-15")
        assert ef.n_members == 0
        assert ef.temp_high_mean is None
        assert ef.precip_frac_nonzero is None

    def test_all_fields(self) -> None:
        ef = EnsembleForecast(
            city="CHI",
            target_date="2026-01-15",
            n_members=31,
            temp_high_mean=35.0,
            temp_high_std=2.0,
            temp_high_p10=31.0,
            temp_high_p25=33.0,
            temp_high_p50=35.0,
            temp_high_p75=37.0,
            temp_high_p90=39.0,
            temp_high_skew=-0.2,
            temp_low_mean=20.0,
            temp_low_std=1.5,
            precip_mean=0.3,
            precip_std=0.1,
            precip_frac_nonzero=0.6,
            snow_mean=0.5,
            snow_std=0.3,
        )
        assert ef.n_members == 31
        assert ef.temp_high_p50 == 35.0

    def test_serialization_roundtrip(self) -> None:
        from dataclasses import asdict

        ef = EnsembleForecast(
            city="CHI",
            target_date="2026-01-15",
            n_members=31,
            temp_high_mean=35.0,
            temp_high_std=2.0,
        )
        data = asdict(ef)
        restored = EnsembleForecast(**data)
        assert restored.temp_high_mean == 35.0
        assert restored.n_members == 31


# -------------------------------------------------------------------
# TestStatisticsHelpers
# -------------------------------------------------------------------


class TestStatisticsHelpers:
    def test_mean(self) -> None:
        assert _mean([1.0, 2.0, 3.0]) == pytest.approx(2.0)

    def test_mean_empty(self) -> None:
        assert _mean([]) == 0.0

    def test_std(self) -> None:
        # std of [2, 4, 6] with ddof=1 = 2.0
        assert _std([2.0, 4.0, 6.0]) == pytest.approx(2.0)

    def test_std_single_value(self) -> None:
        assert _std([5.0]) == 0.0

    def test_skewness_symmetric(self) -> None:
        """Symmetric distribution → skewness ≈ 0."""
        vals = [-2.0, -1.0, 0.0, 1.0, 2.0]
        assert abs(_skewness(vals)) < 0.01

    def test_skewness_too_few(self) -> None:
        assert _skewness([1.0, 2.0]) == 0.0


# -------------------------------------------------------------------
# TestParseResponse
# -------------------------------------------------------------------


class TestParseResponse:
    def test_parse_empty(self) -> None:
        result = EnsembleFetcher._parse_response("CHI", "2026-01-15", {})
        assert result.n_members == 0
        assert result.temp_high_mean is None

    def test_parse_list_format(self) -> None:
        """API returning data as arrays."""
        data = {
            "daily": {
                "temperature_2m_max": [30.0, 32.0, 34.0, 35.0, 36.0],
                "temperature_2m_min": [15.0, 16.0, 17.0, 18.0, 19.0],
                "precipitation_sum": [0.0, 0.1, 0.0, 0.3, 0.0],
                "snowfall_sum": [0.0, 0.5, 0.0, 1.0, 0.0],
            },
        }
        result = EnsembleFetcher._parse_response("CHI", "2026-01-15", data)
        assert result.n_members == 5
        assert result.temp_high_mean is not None
        assert result.temp_high_std is not None
        assert result.temp_high_p10 is not None
        assert result.temp_high_p90 is not None
        assert result.precip_frac_nonzero is not None
        # 2 of 5 members have precip > 0 (0.1 and 0.3)
        assert result.precip_frac_nonzero == pytest.approx(2.0 / 5.0)

    def test_parse_member_format(self) -> None:
        """API returning data as member_00, member_01, etc."""
        data = {
            "daily": {
                "temperature_2m_max_member00": [30.0],
                "temperature_2m_max_member01": [32.0],
                "temperature_2m_max_member02": [34.0],
            },
        }
        result = EnsembleFetcher._parse_response("CHI", "2026-01-15", data)
        assert result.n_members == 3
        assert result.temp_high_mean == pytest.approx(32.0)


# -------------------------------------------------------------------
# TestCaching
# -------------------------------------------------------------------


class TestEnsembleCaching:
    def test_cache_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fetcher = EnsembleFetcher(cache_dir=td, cache_ttl_hours=0)
            ef = EnsembleForecast(
                city="CHI",
                target_date="2026-01-15",
                n_members=31,
                temp_high_mean=35.0,
            )
            fetcher._save_cache(ef)
            loaded = fetcher._load_cache("CHI", "2026-01-15")
            assert loaded is not None
            assert loaded.temp_high_mean == 35.0

    def test_cache_miss_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fetcher = EnsembleFetcher(cache_dir=td)
            loaded = fetcher._load_cache("CHI", "2026-01-15")
            assert loaded is None

    def test_no_cache_dir(self) -> None:
        fetcher = EnsembleFetcher(cache_dir=None)
        assert fetcher._cache_key("CHI", "2026-01-15") is None

    @pytest.mark.asyncio
    async def test_unknown_city(self) -> None:
        fetcher = EnsembleFetcher()
        result = await fetcher.fetch("UNKNOWN_CITY", "2026-01-15")
        assert result.n_members == 0
        await fetcher.close()
