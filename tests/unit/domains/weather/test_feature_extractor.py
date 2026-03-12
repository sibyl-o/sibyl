"""Tests for WeatherFeatureExtractor — 58-feature extraction from ForecastData."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.weather.data.bias_correction import BiasCorrector, CityBias
from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData
from sibyl.domains.weather.feature_extractor import (
    FEATURE_NAMES,
    WeatherFeatureExtractor,
    _days_between,
    _parse_date_parts,
)

# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def bias() -> BiasCorrector:
    corrector = BiasCorrector()
    corrector._biases["CHI"]["winter"] = CityBias(
        city="CHI",
        season="winter",
        bias_mean=2.0,
        bias_std=3.0,
        n_observations=50,
    )
    return corrector


@pytest.fixture
def extractor(bias: BiasCorrector) -> WeatherFeatureExtractor:
    return WeatherFeatureExtractor(bias_corrector=bias)


@pytest.fixture
def full_forecast() -> ForecastData:
    """Forecast with all fields populated."""
    return ForecastData(
        city="CHI",
        target_date="2026-01-15",
        forecast_high_f=35.0,
        forecast_low_f=20.0,
        forecast_date="2026-01-13",
        wind_speed_max_mph=15.0,
        wind_gusts_max_mph=25.0,
        wind_direction_dominant_deg=270.0,
        precip_probability_max=30.0,
        precip_probability_mean=20.0,
        precip_sum_in=0.1,
        snowfall_sum_in=0.5,
        precip_hours=3.0,
        apparent_temp_max_f=30.0,
        apparent_temp_min_f=10.0,
        sunshine_duration_s=28800.0,
        daylight_duration_s=36000.0,
        shortwave_radiation_sum_mj=5.0,
        et0_evapotranspiration_mm=2.5,
    )


@pytest.fixture
def minimal_forecast() -> ForecastData:
    """Forecast with only high/low temp — all else None."""
    return ForecastData(
        city="CHI",
        target_date="2026-01-15",
        forecast_high_f=35.0,
        forecast_low_f=20.0,
        forecast_date="",
    )


# -------------------------------------------------------------------
# TestFeatureNames
# -------------------------------------------------------------------


class TestFeatureNames:
    def test_count(self) -> None:
        assert len(FEATURE_NAMES) == 58

    def test_no_duplicates(self) -> None:
        assert len(FEATURE_NAMES) == len(set(FEATURE_NAMES))

    def test_all_strings(self) -> None:
        for name in FEATURE_NAMES:
            assert isinstance(name, str)


# -------------------------------------------------------------------
# TestExtract
# -------------------------------------------------------------------


class TestExtract:
    def test_returns_all_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        features = extractor.extract(full_forecast, target_date="2026-01-15")
        assert set(features.keys()) == set(FEATURE_NAMES)

    def test_temp_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["forecast_high_f"] == 35.0
        assert f["forecast_low_f"] == 20.0
        assert f["temp_spread_f"] == 15.0

    def test_wind_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["wind_speed_max_mph"] == 15.0
        assert f["wind_gusts_max_mph"] == 25.0
        # 270° → sin=-1, cos≈0
        assert abs(f["wind_direction_sin"] - (-1.0)) < 0.01
        assert abs(f["wind_direction_cos"] - 0.0) < 0.01

    def test_comfort_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        # apparent spread: 30 - 10 = 20
        assert f["apparent_temp_spread_f"] == 20.0
        # wind chill delta: low (20) - apparent_min (10) = 10
        assert f["wind_chill_delta_f"] == 10.0

    def test_precip_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["precip_probability_max"] == 30.0
        assert f["precip_sum_in"] == 0.1
        assert f["snowfall_sum_in"] == 0.5

    def test_sunshine(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["sunshine_hours"] == pytest.approx(8.0)

    def test_cyclical_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        # January → month=1
        expected_sin = math.sin(2 * math.pi * 1 / 12)
        assert f["month_sin"] == pytest.approx(expected_sin)

    def test_geographic_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["latitude"] == pytest.approx(41.88, abs=0.1)
        assert f["city_elevation_m"] == 181.0

    def test_bias_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["bias_mean_f"] == 2.0
        assert f["bias_std_f"] == 3.0

    def test_meta_features(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            forecast_date="2026-01-13",
            is_low_contract=False,
        )
        assert f["days_until_target"] == 2.0
        assert f["is_low_contract"] == 0.0

    def test_is_low_contract_flag(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            is_low_contract=True,
        )
        assert f["is_low_contract"] == 1.0


# -------------------------------------------------------------------
# TestMissingData
# -------------------------------------------------------------------


class TestMissingData:
    def test_minimal_forecast_has_nan(
        self,
        extractor: WeatherFeatureExtractor,
        minimal_forecast: ForecastData,
    ) -> None:
        """Missing fields should produce NaN, not crash."""
        f = extractor.extract(minimal_forecast, target_date="2026-01-15")
        assert math.isnan(f["wind_speed_max_mph"])
        assert math.isnan(f["wind_gusts_max_mph"])
        assert math.isnan(f["wind_direction_sin"])
        assert math.isnan(f["precip_probability_max"])
        assert math.isnan(f["snowfall_sum_in"])
        assert math.isnan(f["sunshine_hours"])

    def test_no_bias_corrector(
        self,
        full_forecast: ForecastData,
    ) -> None:
        """No bias corrector → default bias values."""
        extractor = WeatherFeatureExtractor(bias_corrector=None)
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["bias_mean_f"] == 0.0
        assert f["bias_std_f"] == 5.0

    def test_unknown_city_bias(
        self,
        full_forecast: ForecastData,
    ) -> None:
        """Unknown city with bias corrector → default bias values."""
        corrector = BiasCorrector()
        extractor = WeatherFeatureExtractor(bias_corrector=corrector)
        forecast = ForecastData(
            city="XYZ",
            target_date="2026-01-15",
            forecast_high_f=50.0,
            forecast_low_f=30.0,
            forecast_date="",
        )
        f = extractor.extract(forecast, target_date="2026-01-15")
        assert f["bias_mean_f"] == 0.0
        assert f["bias_std_f"] == 5.0


# -------------------------------------------------------------------
# TestDeparture
# -------------------------------------------------------------------


class TestDeparture:
    def test_departure_from_normal(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """CHI Jan normal high ≈ 31°F, forecast 35°F → departure ≈ +4."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["departure_from_norm_f"] == pytest.approx(4.0, abs=1.0)

    def test_departure_unknown_city(self) -> None:
        """Unknown city → NaN departure."""
        extractor = WeatherFeatureExtractor()
        forecast = ForecastData(
            city="XYZ",
            target_date="2026-01-15",
            forecast_high_f=50.0,
            forecast_low_f=30.0,
            forecast_date="",
        )
        f = extractor.extract(forecast, target_date="2026-01-15")
        assert math.isnan(f["departure_from_norm_f"])


# -------------------------------------------------------------------
# TestHelpers
# -------------------------------------------------------------------


class TestHelpers:
    def test_parse_date_parts(self) -> None:
        month, doy = _parse_date_parts("2026-01-15")
        assert month == 1
        assert doy == 15

    def test_parse_date_parts_summer(self) -> None:
        month, doy = _parse_date_parts("2026-07-04")
        assert month == 7
        assert doy == 181 + 4  # July 4

    def test_days_between(self) -> None:
        assert _days_between("2026-01-10", "2026-01-15") == 5.0

    def test_days_between_invalid(self) -> None:
        result = _days_between("invalid", "2026-01-15")
        assert math.isnan(result)


# -------------------------------------------------------------------
# TestThresholdOffset
# -------------------------------------------------------------------


class TestThresholdOffset:
    def test_threshold_offset(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f0 = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            threshold_offset=0.0,
        )
        f5 = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            threshold_offset=5.0,
        )
        assert f0["threshold_offset_f"] == 0.0
        assert f5["threshold_offset_f"] == 5.0


# -------------------------------------------------------------------
# TestNewPhase1Features
# -------------------------------------------------------------------


class TestNewPhase1Features:
    """Tests for Phase 1/2 expanded features."""

    def test_departure_from_norm_low(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """CHI Jan normal low ≈ 16°F, forecast_low 20°F → departure ≈ +4."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["departure_from_norm_low_f"] == pytest.approx(4.0, abs=1.0)

    def test_departure_from_norm_low_unknown_city(self) -> None:
        """Unknown city → NaN departure_from_norm_low."""
        extractor = WeatherFeatureExtractor()
        forecast = ForecastData(
            city="XYZ",
            target_date="2026-01-15",
            forecast_high_f=50.0,
            forecast_low_f=30.0,
            forecast_date="",
        )
        f = extractor.extract(forecast, target_date="2026-01-15")
        assert math.isnan(f["departure_from_norm_low_f"])

    def test_wind_gust_ratio(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """25 mph gusts / 15 mph speed = 1.667 ratio."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["wind_gust_ratio"] == pytest.approx(25.0 / 15.0, abs=0.01)

    def test_wind_gust_ratio_zero_speed(self, extractor: WeatherFeatureExtractor) -> None:
        """Zero wind speed → NaN gust ratio."""
        forecast = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=35.0,
            forecast_low_f=20.0,
            forecast_date="",
            wind_speed_max_mph=0.0,
            wind_gusts_max_mph=10.0,
        )
        f = extractor.extract(forecast, target_date="2026-01-15")
        assert math.isnan(f["wind_gust_ratio"])

    def test_apparent_temp_raw(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """Raw apparent temp values propagated correctly."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["apparent_temp_max_f"] == 30.0
        assert f["apparent_temp_min_f"] == 10.0

    def test_precip_probability_mean(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["precip_probability_mean"] == 20.0

    def test_precip_prob_spread(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """max(30) - mean(20) = 10."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["precip_prob_spread"] == pytest.approx(10.0)

    def test_precip_hours(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["precip_hours"] == 3.0

    def test_daylight_hours(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """36000s / 3600 = 10 hours."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["daylight_hours"] == pytest.approx(10.0)

    def test_et0_evapotranspiration(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["et0_evapotranspiration_mm"] == 2.5

    def test_longitude(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """CHI longitude ≈ -87.6."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["longitude"] == pytest.approx(-87.6, abs=0.5)

    def test_forecast_lead_hours(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """2 days until target → 48 lead hours."""
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            forecast_date="2026-01-13",
        )
        assert f["forecast_lead_hours"] == pytest.approx(48.0)


# -------------------------------------------------------------------
# TestEnsembleFeatures
# -------------------------------------------------------------------


class TestEnsembleFeatures:
    """Tests for Phase 4 ensemble uncertainty features."""

    def test_no_ensemble_all_nan(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """Without ensemble, all ensemble features should be NaN."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert math.isnan(f["ensemble_temp_std"])
        assert math.isnan(f["ensemble_temp_iqr"])
        assert math.isnan(f["ensemble_agreement"])
        assert math.isnan(f["ensemble_skew"])
        assert math.isnan(f["ensemble_precip_prob_any"])
        assert math.isnan(f["ensemble_spread_ratio"])

    def test_with_ensemble_data(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """Ensemble data populated → features extracted."""
        from sibyl.domains.weather.data.ensemble_fetcher import EnsembleForecast

        ensemble = EnsembleForecast(
            city="CHI",
            target_date="2026-01-15",
            n_members=31,
            temp_high_mean=35.0,
            temp_high_std=1.5,
            temp_high_p25=33.5,
            temp_high_p75=36.5,
            temp_high_skew=-0.3,
            precip_frac_nonzero=0.4,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            ensemble=ensemble,
        )
        assert f["ensemble_temp_std"] == 1.5
        assert f["ensemble_temp_iqr"] == pytest.approx(3.0)  # 36.5 - 33.5
        assert f["ensemble_agreement"] == 1.0  # std < 2.0
        assert f["ensemble_skew"] == -0.3
        assert f["ensemble_precip_prob_any"] == 0.4
        assert f["ensemble_spread_ratio"] == pytest.approx(1.5 / 3.0)

    def test_high_ensemble_std_disagreement(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """High std → ensemble_agreement = 0 (members disagree)."""
        from sibyl.domains.weather.data.ensemble_fetcher import EnsembleForecast

        ensemble = EnsembleForecast(
            city="CHI",
            target_date="2026-01-15",
            n_members=31,
            temp_high_mean=35.0,
            temp_high_std=5.0,  # High spread
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            ensemble=ensemble,
        )
        assert f["ensemble_agreement"] == 0.0


# -------------------------------------------------------------------
# TestECMWFFeatures
# -------------------------------------------------------------------


class TestECMWFFeatures:
    """Tests for ECMWF + NWP consensus features."""

    def test_no_ecmwf_all_nan(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """Without ECMWF data, all ECMWF features should be NaN."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert math.isnan(f["ecmwf_high_f"])
        assert math.isnan(f["ecmwf_low_f"])
        assert math.isnan(f["ecmwf_precip_sum_in"])
        assert math.isnan(f["ecmwf_wind_speed_max_mph"])
        assert math.isnan(f["ecmwf_gfs_high_diff"])
        assert math.isnan(f["ecmwf_gfs_low_diff"])
        assert math.isnan(f["nwp_consensus_high_f"])
        assert math.isnan(f["nwp_disagreement_f"])
        assert math.isnan(f["nwp_ensemble_vs_deterministic"])

    def test_ecmwf_features_populated(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """With ECMWF data, features should be extracted."""
        ecmwf = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=37.0,
            forecast_low_f=22.0,
            precip_sum_in=0.2,
            wind_speed_max_mph=18.0,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            ecmwf=ecmwf,
        )
        assert f["ecmwf_high_f"] == 37.0
        assert f["ecmwf_low_f"] == 22.0
        assert f["ecmwf_precip_sum_in"] == 0.2
        assert f["ecmwf_wind_speed_max_mph"] == 18.0

    def test_model_disagreement(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """GFS=35, ECMWF=37 → diff=2, disagreement=2."""
        ecmwf = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=37.0,
            forecast_low_f=22.0,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            ecmwf=ecmwf,
        )
        assert f["ecmwf_gfs_high_diff"] == pytest.approx(2.0)
        assert f["ecmwf_gfs_low_diff"] == pytest.approx(2.0)
        assert f["nwp_disagreement_f"] == pytest.approx(2.0)

    def test_nwp_consensus(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """Consensus = mean(GFS=35, ECMWF=37) = 36."""
        ecmwf = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=37.0,
            forecast_low_f=22.0,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            ecmwf=ecmwf,
        )
        assert f["nwp_consensus_high_f"] == pytest.approx(36.0)

    def test_ensemble_vs_deterministic(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """abs(ensemble_mean - GFS_high) feature."""
        from sibyl.domains.weather.data.ensemble_fetcher import EnsembleForecast

        ecmwf = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=37.0,
            forecast_low_f=22.0,
        )
        ensemble = EnsembleForecast(
            city="CHI",
            target_date="2026-01-15",
            n_members=31,
            temp_high_mean=33.0,
            temp_high_std=2.0,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            ecmwf=ecmwf,
            ensemble=ensemble,
        )
        # abs(33.0 - 35.0) = 2.0
        assert f["nwp_ensemble_vs_deterministic"] == pytest.approx(2.0)

    def test_ecmwf_null_high_still_nan(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """ECMWF with None forecast_high_f → NaN for all ECMWF features."""
        ecmwf = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=None,
            forecast_low_f=None,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            ecmwf=ecmwf,
        )
        assert math.isnan(f["ecmwf_high_f"])
        assert math.isnan(f["nwp_disagreement_f"])


# -------------------------------------------------------------------
# TestHRRRFeatures
# -------------------------------------------------------------------


class TestHRRRFeatures:
    """HRRR 3km short-range feature extraction."""

    def test_hrrr_features_present(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """HRRR features are always in output (NaN if no HRRR data)."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert "hrrr_high_f" in f
        assert "hrrr_low_f" in f
        assert "hrrr_gfs_diff" in f
        assert "hrrr_wind_speed_max_mph" in f

    def test_hrrr_nan_when_absent(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """No HRRR data → all HRRR features are NaN."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert math.isnan(f["hrrr_high_f"])
        assert math.isnan(f["hrrr_gfs_diff"])

    def test_hrrr_values_populated(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """HRRR data populates all 4 features."""
        hrrr = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=36.0,
            forecast_low_f=21.0,
            wind_speed_max_mph=18.0,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            hrrr=hrrr,
        )
        assert f["hrrr_high_f"] == pytest.approx(36.0)
        assert f["hrrr_low_f"] == pytest.approx(21.0)
        assert f["hrrr_wind_speed_max_mph"] == pytest.approx(18.0)

    def test_hrrr_gfs_diff(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """HRRR-GFS diff = hrrr_high - gfs_high."""
        hrrr = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=38.0,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            hrrr=hrrr,
        )
        # full_forecast.forecast_high_f = 35.0, hrrr_high = 38.0
        assert f["hrrr_gfs_diff"] == pytest.approx(3.0)

    def test_hrrr_null_high_still_nan(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """HRRR with None forecast_high_f → NaN for all HRRR features."""
        hrrr = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=None,
        )
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            hrrr=hrrr,
        )
        assert math.isnan(f["hrrr_high_f"])
        assert math.isnan(f["hrrr_gfs_diff"])


# -------------------------------------------------------------------
# TestPrecipSnowFeatures
# -------------------------------------------------------------------


class TestPrecipSnowFeatures:
    """Precipitation and snowfall contract indicator features."""

    def test_default_zero(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        """By default, precip/snow indicators are 0."""
        f = extractor.extract(full_forecast, target_date="2026-01-15")
        assert f["is_precip_contract"] == 0.0
        assert f["is_snow_contract"] == 0.0
        assert f["precip_threshold_offset"] == 0.0

    def test_precip_contract_flag(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            is_precip_contract=True,
            precip_threshold_offset=0.5,
        )
        assert f["is_precip_contract"] == 1.0
        assert f["is_snow_contract"] == 0.0
        assert f["precip_threshold_offset"] == pytest.approx(0.5)

    def test_snow_contract_flag(
        self,
        extractor: WeatherFeatureExtractor,
        full_forecast: ForecastData,
    ) -> None:
        f = extractor.extract(
            full_forecast,
            target_date="2026-01-15",
            is_snow_contract=True,
            precip_threshold_offset=-0.2,
        )
        assert f["is_snow_contract"] == 1.0
        assert f["is_precip_contract"] == 0.0
        assert f["precip_threshold_offset"] == pytest.approx(-0.2)
