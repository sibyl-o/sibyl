"""Tests for precipitation and snowfall probability models."""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather.data.bias_correction import BiasCorrector, CityBias
from sibyl.domains.weather.model import (
    WeatherPredictionModel,
    _lognormal_exceedance,
    _precip_probability,
    _snow_p_zero_from_temp,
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
def model(bias: BiasCorrector) -> WeatherPredictionModel:
    return WeatherPredictionModel(bias_corrector=bias)


def _meta(
    city: str = "CHI",
    target_date: str = "2026-01-15",
    threshold: float = 6.0,
    contract_type: str = "snowfall",
) -> ContractMetadata:
    """Build weather contract metadata for snow/precip tests."""
    prefix = "KXSNOW" if contract_type == "snowfall" else "KXRAIN"
    suffix = f"S{threshold}" if contract_type == "snowfall" else f"R{threshold}"
    return ContractMetadata(
        domain="weather",
        contract_type=contract_type,
        raw_id=f"{prefix}-26JAN15-{city}-{suffix}",
        extra={
            "city": city,
            "target_date": target_date,
            "threshold": threshold,
            "year": 2026,
            "game_key": f"{target_date}-{city}-{contract_type}-{suffix}",
        },
    )


# -------------------------------------------------------------------
# TestLognormalExceedance
# -------------------------------------------------------------------


class TestLognormalExceedance:
    def test_zero_threshold_returns_one(self) -> None:
        assert _lognormal_exceedance(0, 0.0, 1.0) == 1.0

    def test_negative_threshold_returns_one(self) -> None:
        assert _lognormal_exceedance(-5, 0.0, 1.0) == 1.0

    def test_high_threshold_low_probability(self) -> None:
        # mu_ln=0 → median=1.0. P(X > 100) should be very low
        prob = _lognormal_exceedance(100, 0.0, 0.5)
        assert prob < 0.01

    def test_median_threshold_near_half(self) -> None:
        # P(X > median) should be ~0.5
        import math

        median = math.exp(1.0)  # mu_ln=1.0 → median=e
        prob = _lognormal_exceedance(median, 1.0, 0.5)
        assert 0.45 <= prob <= 0.55


# -------------------------------------------------------------------
# TestPrecipProbability
# -------------------------------------------------------------------


class TestPrecipProbability:
    def test_zero_forecast_low_probability(self) -> None:
        """No precip forecast → low probability of exceeding any threshold."""
        prob = _precip_probability(1.0, 0.0, 0.8)
        assert prob == 0.01  # Clamped minimum

    def test_zero_threshold_with_forecast(self) -> None:
        """Threshold ≤ 0 with non-zero forecast → high probability."""
        prob = _precip_probability(0.0, 1.0, 0.3)
        # P(X > 0) = 1 - p_zero = 0.7, but log-normal always > 0
        assert prob > 0.5

    def test_high_p_zero(self) -> None:
        """Very dry conditions → low probability."""
        prob = _precip_probability(1.0, 0.5, 0.95)
        assert prob < 0.1

    def test_clamped_range(self) -> None:
        """Output should always be in [0.01, 0.99]."""
        for p_zero in [0.0, 0.5, 1.0]:
            for forecast in [0.0, 0.1, 1.0, 5.0]:
                prob = _precip_probability(1.0, forecast, p_zero)
                assert 0.01 <= prob <= 0.99

    def test_p_zero_clamped(self) -> None:
        """p_zero outside [0,1] should be clamped."""
        prob_low = _precip_probability(1.0, 0.5, -0.5)
        prob_high = _precip_probability(1.0, 0.5, 1.5)
        assert 0.01 <= prob_low <= 0.99
        assert 0.01 <= prob_high <= 0.99


# -------------------------------------------------------------------
# TestSnowfallPrediction
# -------------------------------------------------------------------


class TestSnowfallPrediction:
    def test_snowfall_with_data(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        meta = _meta(city="CHI", threshold=6.0, contract_type="snowfall")
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S6",
            meta,
            snowfall_sum_in=4.0,
            forecast_high_f=30.0,
        )
        assert result["model_type"] == "weather_snow_lognormal"
        assert 0.01 <= result["probability"] <= 0.99

    def test_snowfall_no_data(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        meta = _meta(city="CHI", threshold=6.0, contract_type="snowfall")
        result = model.predict_full("KXSNOW-26JAN15-CHI-S6", meta)
        assert result["confidence"] == 0.0
        assert result["skip_reason"] == "no_snowfall_forecast"

    def test_snowfall_warm_temp_gate(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Warm forecast → high p_zero via logistic gate → low snowfall probability."""
        meta = _meta(city="CHI", threshold=1.0, contract_type="snowfall")
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S1",
            meta,
            snowfall_sum_in=2.0,
            forecast_high_f=50.0,  # Well above midpoint (35°F for CHI)
        )
        # Logistic: 1/(1+exp(-(50-35)/3)) ≈ 0.993
        assert result["p_zero"] > 0.99
        assert result["probability"] < 0.1

    def test_snowfall_cold_temp(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Cold forecast → low p_zero via logistic gate → snow very likely.

        The logistic gate now always uses temperature when forecast_high is
        available, replacing the old precip_probability_max-based p_zero.
        """
        meta = _meta(city="CHI", threshold=1.0, contract_type="snowfall")
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S1",
            meta,
            snowfall_sum_in=3.0,
            forecast_high_f=25.0,  # Well below midpoint (35°F for CHI)
            precip_probability_max=80.0,
        )
        # Logistic: 1/(1+exp(-(25-35)/3)) = 1/(1+exp(10/3)) ≈ 0.034
        assert result["p_zero"] < 0.05

    def test_snowfall_no_temp_uses_precip_prob(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Without forecast_high, falls back to precip_probability_max for p_zero."""
        meta = _meta(city="CHI", threshold=1.0, contract_type="snowfall")
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S1",
            meta,
            snowfall_sum_in=3.0,
            # No forecast_high_f → uses precip_probability_max
            precip_probability_max=80.0,
        )
        assert result["p_zero"] == pytest.approx(0.2)  # 1 - 80/100

    def test_snowfall_confidence(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Snowfall predictions always have lower confidence (0.4)."""
        meta = _meta(city="CHI", threshold=6.0, contract_type="snowfall")
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S6",
            meta,
            snowfall_sum_in=4.0,
            forecast_high_f=30.0,
        )
        assert result["confidence"] == 0.4

    def test_heavy_snow_forecast(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Heavy snowfall forecast → higher probability of exceeding threshold."""
        meta_low = _meta(city="CHI", threshold=2.0, contract_type="snowfall")
        result_low = model.predict_full(
            "KXSNOW-26JAN15-CHI-S2",
            meta_low,
            snowfall_sum_in=8.0,
            forecast_high_f=25.0,
        )

        meta_high = _meta(city="CHI", threshold=12.0, contract_type="snowfall")
        result_high = model.predict_full(
            "KXSNOW-26JAN15-CHI-S12",
            meta_high,
            snowfall_sum_in=8.0,
            forecast_high_f=25.0,
        )

        # Lower threshold → easier to exceed → higher probability
        assert result_low["probability"] > result_high["probability"]


# -------------------------------------------------------------------
# TestPrecipitationPrediction
# -------------------------------------------------------------------


class TestPrecipitationPrediction:
    def test_precipitation_with_data(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        meta = _meta(city="CHI", threshold=1.0, contract_type="precipitation")
        result = model.predict_full(
            "KXRAIN-26JAN15-CHI-R1",
            meta,
            precip_sum_in=0.5,
        )
        assert result["model_type"] == "weather_precip_lognormal"
        assert 0.01 <= result["probability"] <= 0.99

    def test_precipitation_no_data(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        meta = _meta(city="CHI", threshold=1.0, contract_type="precipitation")
        result = model.predict_full("KXRAIN-26JAN15-CHI-R1", meta)
        assert result["confidence"] == 0.0
        assert result["skip_reason"] == "no_precip_forecast"

    def test_precipitation_with_prob(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Uses precip_probability_max to set p_zero."""
        meta = _meta(city="CHI", threshold=0.5, contract_type="precipitation")
        result = model.predict_full(
            "KXRAIN-26JAN15-CHI-R05",
            meta,
            precip_sum_in=1.0,
            precip_probability_max=90.0,
        )
        assert result["p_zero"] == pytest.approx(0.1)  # 1 - 90/100

    def test_dry_forecast(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Zero precip forecast → low probability."""
        meta = _meta(city="CHI", threshold=0.5, contract_type="precipitation")
        result = model.predict_full(
            "KXRAIN-26JAN15-CHI-R05",
            meta,
            precip_sum_in=0.0,
        )
        assert result["probability"] == 0.01

    def test_precipitation_confidence(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Precipitation predictions always have lower confidence (0.4)."""
        meta = _meta(city="CHI", threshold=1.0, contract_type="precipitation")
        result = model.predict_full(
            "KXRAIN-26JAN15-CHI-R1",
            meta,
            precip_sum_in=0.5,
        )
        assert result["confidence"] == 0.4


# -------------------------------------------------------------------
# TestLogisticSnowGate
# -------------------------------------------------------------------


class TestLogisticSnowGate:
    """Tests for the smooth logistic snow temperature gate."""

    def test_at_midpoint_is_half(self) -> None:
        """At midpoint temperature, P(no snow) = 0.5."""
        assert _snow_p_zero_from_temp(36.0, midpoint=36.0) == pytest.approx(0.5)

    def test_warm_near_one(self) -> None:
        """Well above midpoint → P(no snow) ≈ 1.0."""
        assert _snow_p_zero_from_temp(50.0, midpoint=36.0) > 0.99

    def test_cold_near_zero(self) -> None:
        """Well below midpoint → P(no snow) ≈ 0.0 → snow very likely."""
        assert _snow_p_zero_from_temp(20.0, midpoint=36.0) < 0.01

    def test_monotonic(self) -> None:
        """p_zero should increase monotonically with temperature."""
        temps = [10.0, 20.0, 30.0, 35.0, 40.0, 50.0]
        p_zeros = [_snow_p_zero_from_temp(t) for t in temps]
        for i in range(len(p_zeros) - 1):
            assert p_zeros[i] < p_zeros[i + 1]

    def test_city_specific_midpoints(self) -> None:
        """Denver snows at higher temps; Atlanta needs colder air."""
        from sibyl.domains.weather.model import _SNOW_MIDPOINT_F

        assert _SNOW_MIDPOINT_F["DEN"] > _SNOW_MIDPOINT_F["ATL"]

    def test_scale_parameter(self) -> None:
        """Smaller scale → sharper transition."""
        # At midpoint+3, default scale=3: p ≈ 0.73
        # With scale=1: p ≈ 0.95
        p_wide = _snow_p_zero_from_temp(39.0, midpoint=36.0, scale=3.0)
        p_sharp = _snow_p_zero_from_temp(39.0, midpoint=36.0, scale=1.0)
        assert p_sharp > p_wide
