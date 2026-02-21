"""Tests for WeatherPredictionModel — bias-corrected GFS probability."""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather.data.bias_correction import BiasCorrector, CityBias
from sibyl.domains.weather.model import WeatherPredictionModel, _normal_cdf

# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def bias() -> BiasCorrector:
    corrector = BiasCorrector()
    # Set known bias for CHI winter: GFS overestimates by 2°F, σ=3°F
    corrector._biases["CHI"]["winter"] = CityBias(
        city="CHI", season="winter",
        bias_mean=2.0, bias_std=3.0, n_observations=50,
    )
    # Set known bias for PHX summer: GFS underestimates by 3°F, σ=4°F
    corrector._biases["PHX"]["summer"] = CityBias(
        city="PHX", season="summer",
        bias_mean=-3.0, bias_std=4.0, n_observations=80,
    )
    return corrector


@pytest.fixture
def model(bias: BiasCorrector) -> WeatherPredictionModel:
    return WeatherPredictionModel(bias_corrector=bias)


def _meta(
    city: str = "CHI",
    target_date: str = "2026-01-15",
    threshold: int = 35,
    contract_type: str = "daily_high",
) -> ContractMetadata:
    return ContractMetadata(
        domain="weather",
        contract_type=contract_type,
        raw_id=f"KXHIGH-26JAN15-{city}-T{threshold}",
        extra={
            "city": city,
            "target_date": target_date,
            "threshold": threshold,
            "year": 2026,
            "game_key": f"{target_date}-{city}-{contract_type}-T{threshold}",
        },
    )


# -------------------------------------------------------------------
# TestNormalCDF
# -------------------------------------------------------------------


class TestNormalCDF:
    def test_at_zero(self) -> None:
        assert abs(_normal_cdf(0.0) - 0.5) < 1e-10

    def test_at_positive(self) -> None:
        # P(Z < 1.96) ≈ 0.975
        assert abs(_normal_cdf(1.96) - 0.975) < 0.001

    def test_at_negative(self) -> None:
        # P(Z < -1.96) ≈ 0.025
        assert abs(_normal_cdf(-1.96) - 0.025) < 0.001

    def test_symmetry(self) -> None:
        assert abs(_normal_cdf(1.0) + _normal_cdf(-1.0) - 1.0) < 1e-10


# -------------------------------------------------------------------
# TestDailyHighPrediction
# -------------------------------------------------------------------


class TestDailyHighPrediction:
    def test_forecast_above_threshold(
        self, model: WeatherPredictionModel,
    ) -> None:
        """GFS says 40°F, threshold is 35°F → high probability of exceeding."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=40.0,
        )
        assert result["probability"] > 0.5
        assert result["confidence"] > 0
        assert result["model_type"] == "weather_gfs_bias_corrected"

    def test_forecast_below_threshold(
        self, model: WeatherPredictionModel,
    ) -> None:
        """GFS says 25°F, threshold is 35°F → low probability."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=25.0,
        )
        assert result["probability"] < 0.5

    def test_bias_correction_applied(
        self, model: WeatherPredictionModel,
    ) -> None:
        """CHI winter bias=+2°F → forecast of 37 corrected to 35."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=37.0,
        )
        # After correction: 37 - 2 = 35, exactly at threshold → P ≈ 0.5
        assert 0.40 <= result["probability"] <= 0.60
        assert result["corrected_temp"] == pytest.approx(35.0)

    def test_probability_clamped(
        self, model: WeatherPredictionModel,
    ) -> None:
        """Extreme forecasts should be clamped to [0.01, 0.99]."""
        meta = _meta(city="CHI", threshold=35)
        # Very high forecast → P close to 1 but clamped
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=100.0,
        )
        assert result["probability"] <= 0.99


# -------------------------------------------------------------------
# TestDailyLowPrediction
# -------------------------------------------------------------------


class TestDailyLowPrediction:
    def test_forecast_well_below(
        self, model: WeatherPredictionModel,
    ) -> None:
        """GFS low forecast = 15°F, threshold = 20°F → high prob of being below."""
        meta = _meta(
            city="CHI", threshold=20,
            contract_type="daily_low",
            target_date="2026-01-15",
        )
        result = model.predict_full(
            "KXLOW-26JAN15-CHI-T20", meta,
            forecast_low_f=15.0,
        )
        # Low is 15, threshold 20, so P(low < 20) should be high
        assert result["probability"] > 0.5

    def test_forecast_well_above(
        self, model: WeatherPredictionModel,
    ) -> None:
        """GFS low forecast = 30°F, threshold = 20°F → low prob of being below."""
        meta = _meta(
            city="CHI", threshold=20,
            contract_type="daily_low",
            target_date="2026-01-15",
        )
        result = model.predict_full(
            "KXLOW-26JAN15-CHI-T20", meta,
            forecast_low_f=30.0,
        )
        assert result["probability"] < 0.5


# -------------------------------------------------------------------
# TestFilters
# -------------------------------------------------------------------


class TestFilters:
    def test_unreliable_city(
        self, model: WeatherPredictionModel,
    ) -> None:
        """SFO (marine layer) → no prediction."""
        meta = _meta(city="SFO", threshold=65)
        result = model.predict_full(
            "KXHIGH-26JAN15-SFO-T65", meta,
            forecast_high_f=60.0,
        )
        assert result["confidence"] == 0.0
        assert result["skip_reason"] == "unreliable_city"

    def test_no_forecast_data(
        self, model: WeatherPredictionModel,
    ) -> None:
        """No forecast → no prediction."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full("KXHIGH-26JAN15-CHI-T35", meta)
        assert result["confidence"] == 0.0
        assert result["skip_reason"] == "no_forecast_data"

    def test_snowfall_not_supported(
        self, model: WeatherPredictionModel,
    ) -> None:
        meta = _meta(city="CHI", threshold=6, contract_type="snowfall")
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S6", meta,
            forecast_high_f=30.0,
        )
        assert result["confidence"] == 0.0
        assert result["skip_reason"] == "snowfall_not_supported"

    def test_missing_metadata(
        self, model: WeatherPredictionModel,
    ) -> None:
        """Missing city/date → no prediction."""
        meta = ContractMetadata(
            domain="weather", contract_type="daily_high",
            raw_id="KXHIGH-BAD", extra={},
        )
        result = model.predict_full("KXHIGH-BAD", meta)
        assert result["skip_reason"] == "missing_metadata"


# -------------------------------------------------------------------
# TestConfidence
# -------------------------------------------------------------------


class TestConfidence:
    def test_extreme_prediction_higher_confidence(
        self, model: WeatherPredictionModel,
    ) -> None:
        """Very high/low probability should have higher confidence."""
        meta_extreme = _meta(city="CHI", threshold=0)
        result_extreme = model.predict_full(
            "KXHIGH-26JAN15-CHI-T0", meta_extreme,
            forecast_high_f=40.0,
        )

        meta_mid = _meta(city="CHI", threshold=35)
        result_mid = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta_mid,
            forecast_high_f=37.0,
        )

        assert result_extreme["confidence"] > result_mid["confidence"]


# -------------------------------------------------------------------
# TestPredict (simple interface)
# -------------------------------------------------------------------


class TestPredict:
    def test_predict_returns_float(
        self, model: WeatherPredictionModel,
    ) -> None:
        meta = _meta(city="CHI", threshold=35)
        prob = model.predict(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=40.0,
        )
        assert isinstance(prob, float)
        assert 0.0 <= prob <= 1.0
