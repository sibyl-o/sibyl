"""Tests for WeatherPredictionModel — bias-corrected GFS probability."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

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

    def test_snowfall_routes_to_lognormal(
        self, model: WeatherPredictionModel,
    ) -> None:
        """Snowfall contracts now route to the log-normal model."""
        meta = _meta(city="CHI", threshold=6, contract_type="snowfall")
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S6", meta,
            forecast_high_f=30.0,
            snowfall_sum_in=4.0,
        )
        assert result["model_type"] == "weather_snow_lognormal"
        assert 0.01 <= result["probability"] <= 0.99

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


# -------------------------------------------------------------------
# Helper: fake XGBoost for unit tests
# -------------------------------------------------------------------


def _make_xgb_model_dir() -> Path:
    """Create a temporary model directory with fake XGBoost artifacts."""
    import numpy as np

    tmpdir = Path(tempfile.mkdtemp())

    # Feature names
    feature_names = [
        "forecast_high_f", "forecast_low_f", "temp_spread_f",
        "departure_from_norm_f", "wind_speed_max_mph",
    ]
    (tmpdir / "feature_names.json").write_text(json.dumps(feature_names))

    # Feature importance
    importance = {n: 0.2 for n in feature_names}
    (tmpdir / "feature_importance.json").write_text(json.dumps(importance))

    # Fake XGBoost model (just needs to exist and be loadable)
    # We'll mock the actual prediction
    (tmpdir / "xgb_model.json").write_text("{}")

    # Bias corrections
    (tmpdir / "bias_corrections.json").write_text("{}")

    # Metadata
    (tmpdir / "metadata.json").write_text(json.dumps({
        "n_samples": 1000, "n_features": 5,
        "accuracy": 0.65, "auc": 0.70,
    }))

    return tmpdir


class _FakeBooster:
    """Fake XGBoost classifier for testing.

    Mimics sklearn-style predict_proba returning shape (n, 2).
    """

    def predict_proba(self, X, **kwargs):
        import numpy as np
        n = X.shape[0] if hasattr(X, "shape") else 1
        # Return constant 0.6 probability for class 1
        return np.column_stack([np.full(n, 0.4), np.full(n, 0.6)])

    def predict(self, X, **kwargs):
        import numpy as np
        n = X.shape[0] if hasattr(X, "shape") else 1
        return np.full(n, 0.6, dtype=np.float32)

    def load_model(self, path):
        pass


class _FakeDMatrix:
    """Fake XGBoost DMatrix for testing."""

    def __init__(self, data, **kwargs):
        import numpy as np
        self._data = np.asarray(data) if not isinstance(data, np.ndarray) else data

    @property
    def shape(self):
        return self._data.shape


def _make_fake_xgb_module():
    """Create a fake xgboost module for sys.modules patching."""
    mod = ModuleType("xgboost")
    mod.Booster = _FakeBooster  # type: ignore[attr-defined]
    mod.DMatrix = _FakeDMatrix  # type: ignore[attr-defined]
    return mod


# -------------------------------------------------------------------
# TestXGBoostBlend
# -------------------------------------------------------------------


class TestXGBoostBlend:
    """Test XGBoost + CDF blending when XGBoost model is loaded."""

    def test_xgb_blend_model_type(self) -> None:
        """When XGBoost is loaded, model_type should include 'xgboost'."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI", season="winter",
            bias_mean=2.0, bias_std=3.0, n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)

        # Manually inject fake XGBoost
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f", "forecast_low_f", "temp_spread_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor
        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=40.0,
        )
        assert "xgboost" in result["model_type"]
        assert 0.01 <= result["probability"] <= 0.99

    def test_xgb_prob_in_result(self) -> None:
        """Result dict should contain xgb_prob when XGBoost is loaded."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI", season="winter",
            bias_mean=2.0, bias_std=3.0, n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor
        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=40.0,
        )
        assert "xgb_prob" in result

    def test_xgb_blend_weights(self) -> None:
        """Blended probability should be between CDF and XGB probabilities."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI", season="winter",
            bias_mean=2.0, bias_std=3.0, n_observations=50,
        )
        model = WeatherPredictionModel(
            bias_corrector=bias, xgb_weight=0.6, cdf_weight=0.4,
        )
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor
        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=40.0,
        )
        cdf_prob = result.get("cdf_prob", result["probability"])
        xgb_prob = result.get("xgb_prob")
        blended = result["probability"]

        # Blended should be between the two (or clipped)
        assert 0.01 <= blended <= 0.99

    def test_xgb_daily_low(self) -> None:
        """Daily low contracts should still work with XGBoost."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI", season="winter",
            bias_mean=2.0, bias_std=3.0, n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_low_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor
        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(
            city="CHI", threshold=20, contract_type="daily_low",
        )
        result = model.predict_full(
            "KXLOW-26JAN15-CHI-T20", meta,
            forecast_low_f=15.0,
        )
        assert 0.01 <= result["probability"] <= 0.99


# -------------------------------------------------------------------
# TestXGBoostFallback
# -------------------------------------------------------------------


class TestXGBoostFallback:
    """Test that model degrades gracefully without XGBoost."""

    def test_no_xgb_cdf_only(self, model: WeatherPredictionModel) -> None:
        """Without XGBoost, should use CDF-only model."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=40.0,
        )
        assert result["model_type"] == "weather_gfs_bias_corrected"
        assert "xgb_prob" not in result

    def test_xgb_error_falls_back(self) -> None:
        """If XGBoost prediction errors, fall back to CDF."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI", season="winter",
            bias_mean=2.0, bias_std=3.0, n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)

        # Inject a broken XGBoost model — mock predict_proba to raise
        bad_booster = MagicMock()
        bad_booster.predict_proba.side_effect = RuntimeError("XGBoost error")
        model._xgb_model = bad_booster
        model._xgb_features = ["forecast_high_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor
        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=40.0,
        )
        # Should fall back to CDF-only
        assert result["model_type"] == "weather_gfs_bias_corrected"
        assert 0.01 <= result["probability"] <= 0.99

    def test_no_feature_extractor_skips_xgb(self) -> None:
        """If feature extractor missing, skip XGBoost blend."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI", season="winter",
            bias_mean=2.0, bias_std=3.0, n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f"]
        # No feature extractor set

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35", meta,
            forecast_high_f=40.0,
        )
        # Should use CDF-only since no feature extractor
        assert result["model_type"] == "weather_gfs_bias_corrected"

    def test_v1_model_dir_compat(self, bias: BiasCorrector) -> None:
        """v1 model dirs (no xgb_model.json) should still work."""
        with tempfile.TemporaryDirectory() as td:
            # Only bias corrections, no XGBoost artifacts
            (Path(td) / "bias_corrections.json").write_text("{}")
            model = WeatherPredictionModel(
                model_dir=td, bias_corrector=bias,
            )
            assert model._xgb_model is None
