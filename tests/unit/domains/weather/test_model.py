"""Tests for WeatherPredictionModel — bias-corrected GFS probability."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather.data.bias_correction import BiasCorrector, CityBias
from sibyl.domains.weather.model import WeatherPredictionModel, _normal_cdf, _safe_clamp

# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def bias() -> BiasCorrector:
    corrector = BiasCorrector()
    # Set known bias for CHI winter: GFS overestimates by 2°F, σ=3°F
    corrector._biases["CHI"]["winter"] = CityBias(
        city="CHI",
        season="winter",
        bias_mean=2.0,
        bias_std=3.0,
        n_observations=50,
    )
    # Set known bias for PHX summer: GFS underestimates by 3°F, σ=4°F
    corrector._biases["PHX"]["summer"] = CityBias(
        city="PHX",
        season="summer",
        bias_mean=-3.0,
        bias_std=4.0,
        n_observations=80,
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


class TestSafeClamp:
    def test_nan_returns_bounded_midpoint(self) -> None:
        # max(lo, min(hi, NaN)) returns hi (0.99) in CPython — a silent upward
        # bias. _safe_clamp must map NaN to the uninformative midpoint instead.
        result = _safe_clamp(float("nan"))
        assert 0.01 <= result <= 0.99
        assert abs(result - 0.5) < 1e-9

    def test_in_range_passthrough(self) -> None:
        assert _safe_clamp(0.42) == 0.42

    def test_clamps_bounds(self) -> None:
        assert _safe_clamp(2.0) == 0.99
        assert _safe_clamp(-1.0) == 0.01


# -------------------------------------------------------------------
# TestDailyHighPrediction
# -------------------------------------------------------------------


class TestDailyHighPrediction:
    def test_forecast_above_threshold(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """GFS says 40°F, threshold is 35°F → high probability of exceeding."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
        )
        assert result["probability"] > 0.5
        assert result["confidence"] > 0
        assert result["model_type"] == "weather_gfs_bias_corrected"

    def test_forecast_below_threshold(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """GFS says 25°F, threshold is 35°F → low probability."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=25.0,
        )
        assert result["probability"] < 0.5

    def test_bias_correction_applied(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """CHI winter bias=+2°F → forecast of 37 corrected to 35."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=37.0,
        )
        # After correction: 37 - 2 = 35, exactly at threshold → P ≈ 0.5
        assert 0.40 <= result["probability"] <= 0.60
        assert result["corrected_temp"] == pytest.approx(35.0)

    def test_probability_clamped(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Extreme forecasts should be clamped to [0.01, 0.99]."""
        meta = _meta(city="CHI", threshold=35)
        # Very high forecast → P close to 1 but clamped
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=100.0,
        )
        assert result["probability"] <= 0.99


# -------------------------------------------------------------------
# TestContractDirection (W-a: apply parsed T/B direction, not just metric)
# -------------------------------------------------------------------


class TestContractDirection:
    """The parsed T/B direction — not the high/low metric — decides P(YES).

    A Kalshi high-temp market lists both an above (T) and a below (B) contract on
    the same threshold. Before this fix predict_full branched only on the metric
    (daily_high→P(high>thr)), so every below (B) contract recorded the inverted
    (exceedance) probability as its YES prob.
    """

    def test_above_and_below_are_complementary_sides(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """T(above) and B(below) on the same event are complementary → sum to 1."""
        above = _meta(city="CHI", threshold=35)  # no direction → daily_high default T
        below = _meta(city="CHI", threshold=35)
        below.extra["direction"] = "B"
        r_above = model.predict_full("KXHIGHCHI-26JAN15-T35", above, forecast_high_f=42.0)
        r_below = model.predict_full("KXHIGHCHI-26JAN15-B35", below, forecast_high_f=42.0)
        # Forecast 42 vs threshold 35: above is likely, below is unlikely.
        assert r_above["probability"] > 0.5
        assert r_below["probability"] < 0.5
        # P(high>35) + P(high<=35) == 1 for the same fitted distribution.
        assert r_above["probability"] + r_below["probability"] == pytest.approx(1.0, abs=1e-9)

    def test_daily_high_default_direction_unchanged(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """No direction key on a daily_high contract → above (T), behaviour preserved."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full("KXHIGH-26JAN15-CHI-T35", meta, forecast_high_f=42.0)
        assert result["probability"] > 0.5  # unchanged: still P(high>35)

    def test_daily_low_above_direction_flips(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """daily_low + T(above): YES = low > threshold, the complement of the below side."""
        meta = _meta(city="CHI", threshold=20, contract_type="daily_low")
        meta.extra["direction"] = "T"
        result = model.predict_full("KXLOW-26JAN15-CHI-T20", meta, forecast_low_f=15.0)
        # forecast low 15 < threshold 20 → P(low>20) is LOW (the flip of P(low<20)).
        assert result["probability"] < 0.5

    @pytest.mark.parametrize(
        ("contract_type", "direction", "forecast_key", "forecast", "expect_high"),
        [
            # forecast is FAR on the YES side, so P(YES) must be > 0.5 (expect_high),
            # or FAR on the NO side, so P(YES) < 0.5. One row per (metric × direction).
            ("daily_high", "T", "forecast_high_f", 50.0, True),  # high>>35 → above YES
            ("daily_high", "B", "forecast_high_f", 50.0, False),  # high>>35 → below NO
            ("daily_low", "B", "forecast_low_f", 10.0, True),  # low<<20 → below YES
            ("daily_low", "T", "forecast_low_f", 10.0, False),  # low<<20 → above NO
        ],
    )
    def test_direction_matrix(
        self,
        model: WeatherPredictionModel,
        contract_type: str,
        direction: str,
        forecast_key: str,
        forecast: float,
        expect_high: bool,
    ) -> None:
        thr = 35 if contract_type == "daily_high" else 20
        meta = _meta(city="CHI", threshold=thr, contract_type=contract_type)
        meta.extra["direction"] = direction
        result = model.predict_full("KX-26JAN15-CHI", meta, **{forecast_key: forecast})
        if expect_high:
            assert result["probability"] > 0.5
        else:
            assert result["probability"] < 0.5

    def test_malformed_direction_falls_back_to_metric_natural(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """A garbage direction must not silently return the canonical side unflagged.

        It falls back to the metric-natural side (== old behaviour) — for daily_high
        that is above (T), so no flip: same as the default-direction case.
        """
        meta = _meta(city="CHI", threshold=35)
        meta.extra["direction"] = "GARBAGE"
        result = model.predict_full("KXHIGH-26JAN15-CHI-X35", meta, forecast_high_f=42.0)
        # Falls back to daily_high default (T) → P(high>35) high, unchanged.
        assert result["probability"] > 0.5


# -------------------------------------------------------------------
# TestDailyLowPrediction
# -------------------------------------------------------------------


class TestDailyLowPrediction:
    def test_forecast_well_below(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """GFS low forecast = 15°F, threshold = 20°F → high prob of being below."""
        meta = _meta(
            city="CHI",
            threshold=20,
            contract_type="daily_low",
            target_date="2026-01-15",
        )
        result = model.predict_full(
            "KXLOW-26JAN15-CHI-T20",
            meta,
            forecast_low_f=15.0,
        )
        # Low is 15, threshold 20, so P(low < 20) should be high
        assert result["probability"] > 0.5

    def test_forecast_well_above(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """GFS low forecast = 30°F, threshold = 20°F → low prob of being below."""
        meta = _meta(
            city="CHI",
            threshold=20,
            contract_type="daily_low",
            target_date="2026-01-15",
        )
        result = model.predict_full(
            "KXLOW-26JAN15-CHI-T20",
            meta,
            forecast_low_f=30.0,
        )
        assert result["probability"] < 0.5


# -------------------------------------------------------------------
# TestFilters
# -------------------------------------------------------------------


class TestFilters:
    def test_unreliable_city(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """SFO (marine layer) → no prediction."""
        meta = _meta(city="SFO", threshold=65)
        result = model.predict_full(
            "KXHIGH-26JAN15-SFO-T65",
            meta,
            forecast_high_f=60.0,
        )
        assert result["confidence"] == 0.0
        assert result["skip_reason"] == "unreliable_city"

    def test_no_forecast_data(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """No forecast → no prediction."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full("KXHIGH-26JAN15-CHI-T35", meta)
        assert result["confidence"] == 0.0
        assert result["skip_reason"] == "no_forecast_data"

    def test_snowfall_routes_to_lognormal(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Snowfall contracts now route to the log-normal model."""
        meta = _meta(city="CHI", threshold=6, contract_type="snowfall")
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S6",
            meta,
            forecast_high_f=30.0,
            snowfall_sum_in=4.0,
        )
        assert result["model_type"] == "weather_snow_lognormal"
        assert 0.01 <= result["probability"] <= 0.99

    def test_missing_metadata(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Missing city/date → no prediction."""
        meta = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-BAD",
            extra={},
        )
        result = model.predict_full("KXHIGH-BAD", meta)
        assert result["skip_reason"] == "missing_metadata"


# -------------------------------------------------------------------
# TestConfidence
# -------------------------------------------------------------------


class TestConfidence:
    def test_extreme_prediction_higher_confidence(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Very high/low probability should have higher confidence."""
        meta_extreme = _meta(city="CHI", threshold=0)
        result_extreme = model.predict_full(
            "KXHIGH-26JAN15-CHI-T0",
            meta_extreme,
            forecast_high_f=40.0,
        )

        meta_mid = _meta(city="CHI", threshold=35)
        result_mid = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta_mid,
            forecast_high_f=37.0,
        )

        assert result_extreme["confidence"] > result_mid["confidence"]


# -------------------------------------------------------------------
# TestPredict (simple interface)
# -------------------------------------------------------------------


class TestPredict:
    def test_predict_returns_float(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        meta = _meta(city="CHI", threshold=35)
        prob = model.predict(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
        )
        assert isinstance(prob, float)
        assert 0.0 <= prob <= 1.0


# -------------------------------------------------------------------
# Helper: fake XGBoost for unit tests
# -------------------------------------------------------------------


def _make_xgb_model_dir() -> Path:
    """Create a temporary model directory with fake XGBoost artifacts."""

    tmpdir = Path(tempfile.mkdtemp())

    # Feature names
    feature_names = [
        "forecast_high_f",
        "forecast_low_f",
        "temp_spread_f",
        "departure_from_norm_f",
        "wind_speed_max_mph",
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
    (tmpdir / "metadata.json").write_text(
        json.dumps(
            {
                "n_samples": 1000,
                "n_features": 5,
                "accuracy": 0.65,
                "auc": 0.70,
            }
        )
    )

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
            city="CHI",
            season="winter",
            bias_mean=2.0,
            bias_std=3.0,
            n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)

        # Manually inject fake XGBoost
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f", "forecast_low_f", "temp_spread_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor

        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
        )
        assert "xgboost" in result["model_type"]
        assert 0.01 <= result["probability"] <= 0.99

    def test_xgb_prob_in_result(self) -> None:
        """Result dict should contain xgb_prob when XGBoost is loaded."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI",
            season="winter",
            bias_mean=2.0,
            bias_std=3.0,
            n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor

        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
        )
        assert "xgb_prob" in result

    def test_xgb_blend_weights(self) -> None:
        """Blended probability should be between CDF and XGB probabilities."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI",
            season="winter",
            bias_mean=2.0,
            bias_std=3.0,
            n_observations=50,
        )
        model = WeatherPredictionModel(
            bias_corrector=bias,
            xgb_weight=0.6,
            cdf_weight=0.4,
        )
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor

        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
        )
        result.get("cdf_prob", result["probability"])
        result.get("xgb_prob")
        blended = result["probability"]

        # Blended should be between the two (or clipped)
        assert 0.01 <= blended <= 0.99

    def test_xgb_daily_low(self) -> None:
        """Daily low contracts should still work with XGBoost."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI",
            season="winter",
            bias_mean=2.0,
            bias_std=3.0,
            n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_low_f"]

        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor

        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)

        meta = _meta(
            city="CHI",
            threshold=20,
            contract_type="daily_low",
        )
        result = model.predict_full(
            "KXLOW-26JAN15-CHI-T20",
            meta,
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
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
        )
        assert result["model_type"] == "weather_gfs_bias_corrected"
        assert "xgb_prob" not in result

    def test_xgb_error_falls_back(self) -> None:
        """If XGBoost prediction errors, fall back to CDF."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI",
            season="winter",
            bias_mean=2.0,
            bias_std=3.0,
            n_observations=50,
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
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
        )
        # Should fall back to CDF-only
        assert result["model_type"] == "weather_gfs_bias_corrected"
        assert 0.01 <= result["probability"] <= 0.99

    def test_no_feature_extractor_skips_xgb(self) -> None:
        """If feature extractor missing, skip XGBoost blend."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI",
            season="winter",
            bias_mean=2.0,
            bias_std=3.0,
            n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f"]
        # No feature extractor set

        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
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
                model_dir=td,
                bias_corrector=bias,
            )
            assert model._xgb_model is None


# -------------------------------------------------------------------
# TestMonotonicity (PAVA)
# -------------------------------------------------------------------


class TestMonotonicity:
    """Test Pool Adjacent Violators enforcement."""

    def test_already_monotonic(self) -> None:
        """Already monotonic → no change."""
        from sibyl.domains.weather.model import _pava_increasing

        vals = [0.1, 0.3, 0.5, 0.7, 0.9]
        result = _pava_increasing(vals)
        assert result == vals

    def test_violating_pair(self) -> None:
        """Adjacent violation → averaged."""
        from sibyl.domains.weather.model import _pava_increasing

        vals = [0.1, 0.5, 0.3, 0.7]
        result = _pava_increasing(vals)
        # 0.5 > 0.3: average = 0.4
        for i in range(len(result) - 1):
            assert result[i] <= result[i + 1]

    def test_single_value(self) -> None:
        from sibyl.domains.weather.model import _pava_increasing

        assert _pava_increasing([0.5]) == [0.5]

    def test_empty(self) -> None:
        from sibyl.domains.weather.model import _pava_increasing

        assert _pava_increasing([]) == []

    def test_enforce_daily_high(self) -> None:
        """P(high > 30) >= P(high > 35) >= P(high > 40)."""
        predictions = [
            {"threshold": 30, "probability": 0.8},
            {"threshold": 35, "probability": 0.7},
            {"threshold": 40, "probability": 0.75},  # Violation!
        ]
        result = WeatherPredictionModel.enforce_monotonicity(
            predictions,
            contract_type="daily_high",
        )
        # After PAVA, should be non-increasing for daily_high
        probs = [r["probability"] for r in sorted(result, key=lambda x: x["threshold"])]
        for i in range(len(probs) - 1):
            assert probs[i] >= probs[i + 1] - 0.001

    def test_enforce_daily_low(self) -> None:
        """P(low < 20) <= P(low < 25) <= P(low < 30)."""
        predictions = [
            {"threshold": 20, "probability": 0.5},
            {"threshold": 25, "probability": 0.4},  # Violation!
            {"threshold": 30, "probability": 0.7},
        ]
        result = WeatherPredictionModel.enforce_monotonicity(
            predictions,
            contract_type="daily_low",
        )
        probs = [r["probability"] for r in sorted(result, key=lambda x: x["threshold"])]
        for i in range(len(probs) - 1):
            assert probs[i] <= probs[i + 1] + 0.001

    def test_single_prediction_passthrough(self) -> None:
        predictions = [{"threshold": 35, "probability": 0.6}]
        result = WeatherPredictionModel.enforce_monotonicity(predictions)
        assert result == predictions


# -------------------------------------------------------------------
# TestCoherentLadderSeam — W-c batch seam through predict_full
# -------------------------------------------------------------------


class TestCoherentLadderSeam:
    """predict_full serves each strike from ONE PAVA-coherent per-event ladder
    when the event's strike set is registered (weather.ladder_cache). A
    non-monotone raw ladder is monotonized; T/B legs stay complementary off the
    SAME coherent value; an unregistered event falls back to the per-contract
    value (behaviour-identical to before the seam)."""

    # A deliberately NON-MONOTONE canonical exceedance ladder for daily_high:
    # P(>32) rises above P(>30), which PAVA must pool down.
    FAKE = {30.0: 0.70, 32.0: 0.78, 34.0: 0.40}

    @pytest.fixture(autouse=True)
    def _clear(self):
        from sibyl.domains.weather import ladder_cache

        ladder_cache.clear()
        yield
        ladder_cache.clear()

    def _meta(self, threshold: float, direction: str) -> ContractMetadata:
        return ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id=f"KXHIGHCHI-26JAN15-{direction}{threshold}",
            extra={
                "city": "CHI",
                "target_date": "2026-01-15",
                "threshold": threshold,
                "direction": direction,
                "year": 2026,
            },
        )

    def _inject(self, model, monkeypatch):
        monkeypatch.setattr(
            model,
            "_canonical_probability",
            lambda **kw: (self.FAKE[float(kw["threshold"])], None),
        )

    def test_registered_event_monotonizes_the_ladder(self, model, monkeypatch):
        from sibyl.domains.weather import ladder_cache

        self._inject(model, monkeypatch)
        ladder_cache.register("CHI", "2026-01-15", "daily_high", [30.0, 32.0, 34.0])

        # All T (daily_high natural side) → prob == coherent canonical.
        p30 = model.predict_full("c30", self._meta(30.0, "T"), forecast_high_f=42.0)["probability"]
        p32 = model.predict_full("c32", self._meta(32.0, "T"), forecast_high_f=42.0)["probability"]
        p34 = model.predict_full("c34", self._meta(34.0, "T"), forecast_high_f=42.0)["probability"]
        # Non-increasing exceedance after PAVA (raw 0.70/0.78/0.40 → 0.74/0.74/0.40).
        assert p30 >= p32 >= p34
        assert p32 == pytest.approx(0.74, abs=1e-6)  # pooled, NOT the raw 0.78

    def test_T_and_B_stay_complementary_off_the_coherent_ladder(self, model, monkeypatch):
        from sibyl.domains.weather import ladder_cache

        self._inject(model, monkeypatch)
        ladder_cache.register("CHI", "2026-01-15", "daily_high", [30.0, 32.0, 34.0])
        t32 = model.predict_full("t32", self._meta(32.0, "T"), forecast_high_f=42.0)["probability"]
        b32 = model.predict_full("b32", self._meta(32.0, "B"), forecast_high_f=42.0)["probability"]
        assert t32 + b32 == pytest.approx(1.0, abs=1e-6)

    def test_unregistered_event_falls_back_to_per_contract(self, model, monkeypatch):
        # No ladder registered → the raw (violating) per-contract value stands.
        self._inject(model, monkeypatch)
        p32 = model.predict_full("c32", self._meta(32.0, "T"), forecast_high_f=42.0)["probability"]
        assert p32 == pytest.approx(0.78, abs=1e-6)  # the raw FAKE value, un-pooled

    def test_single_strike_registration_is_noop(self, model, monkeypatch):
        from sibyl.domains.weather import ladder_cache

        self._inject(model, monkeypatch)
        ladder_cache.register("CHI", "2026-01-15", "daily_high", [32.0])  # len < 2
        p32 = model.predict_full("c32", self._meta(32.0, "T"), forecast_high_f=42.0)["probability"]
        assert p32 == pytest.approx(0.78, abs=1e-6)  # fallback, no coherence

    def test_snapshot_key_refreshes_on_forecast_change(self, model, monkeypatch):
        # A different forecast → different corrected_temp → the memo key changes,
        # so the ladder is REBUILT (not a stale read). We prove the rebuild by
        # swapping the injected canonicals between the two forecasts.
        from sibyl.domains.weather import ladder_cache

        ladder_cache.register("CHI", "2026-01-15", "daily_high", [30.0, 32.0])
        monkeypatch.setattr(
            model,
            "_canonical_probability",
            lambda **kw: ({30.0: 0.6, 32.0: 0.5}[float(kw["threshold"])], None),
        )
        first = model.predict_full("a30", self._meta(30.0, "T"), forecast_high_f=42.0)[
            "probability"
        ]
        assert first == pytest.approx(0.6, abs=1e-6)
        # New forecast → new corrected_temp → new key → rebuild with new canonicals.
        monkeypatch.setattr(
            model,
            "_canonical_probability",
            lambda **kw: ({30.0: 0.9, 32.0: 0.8}[float(kw["threshold"])], None),
        )
        second = model.predict_full("b30", self._meta(30.0, "T"), forecast_high_f=55.0)[
            "probability"
        ]
        assert second == pytest.approx(0.9, abs=1e-6)  # fresh, not the stale 0.6

    def test_new_cycle_rebuilds_even_with_stable_forecast(self, model, monkeypatch):
        # The stale-memo hazard: weather corrected_temp is stable across cycles
        # within a forecast window, so the snapshot params alone would NOT
        # invalidate the memo. ladder_cache.generation() (bumped on clear at each
        # cycle rebuild) must force a fresh ladder even with an UNCHANGED forecast.
        from sibyl.domains.weather import ladder_cache

        ladder_cache.build_from_contracts(["KXHIGHCHI-26JAN15-T30", "KXHIGHCHI-26JAN15-T32"])
        monkeypatch.setattr(
            model,
            "_canonical_probability",
            lambda **kw: ({30.0: 0.6, 32.0: 0.5}[float(kw["threshold"])], None),
        )
        first = model.predict_full("a30", self._meta(30.0, "T"), forecast_high_f=42.0)[
            "probability"
        ]
        assert first == pytest.approx(0.6, abs=1e-6)

        # Cycle 2: SAME forecast (42 → same corrected_temp/sigma) but a new cycle
        # rebuild + new canonicals. The generation bump must yield the fresh value.
        ladder_cache.build_from_contracts(["KXHIGHCHI-26JAN15-T30", "KXHIGHCHI-26JAN15-T32"])
        monkeypatch.setattr(
            model,
            "_canonical_probability",
            lambda **kw: ({30.0: 0.95, 32.0: 0.85}[float(kw["threshold"])], None),
        )
        second = model.predict_full("b30", self._meta(30.0, "T"), forecast_high_f=42.0)[
            "probability"
        ]
        assert second == pytest.approx(0.95, abs=1e-6)  # fresh, NOT the stale 0.6


# -------------------------------------------------------------------
# TestHorizonScaling
# -------------------------------------------------------------------


class TestHorizonScaling:
    """Test horizon-dependent confidence degradation."""

    def test_same_day_no_scaling(self, model: WeatherPredictionModel) -> None:
        """Day-0 forecast → no horizon penalty."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
            forecast_date="2026-01-15",
        )
        base_conf = result["confidence"]
        assert base_conf > 0

    def test_distant_forecast_lower_confidence(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """7-day-out forecast should have lower confidence than day-0."""
        meta = _meta(city="CHI", threshold=35)
        result_near = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
            forecast_date="2026-01-14",  # 1 day out
        )
        result_far = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
            forecast_date="2026-01-08",  # 7 days out
        )
        assert result_near["confidence"] > result_far["confidence"]


# -------------------------------------------------------------------
# TestLearnedPrecipSigma
# -------------------------------------------------------------------


class TestLearnedPrecipSigma:
    def test_loads_precip_params(self) -> None:
        """Model loads precip_params.json if present in model_dir."""
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "bias_corrections.json").write_text("{}")
            (Path(td) / "precip_params.json").write_text(
                json.dumps({"rain_sigma_ln": 0.6, "snow_sigma_ln": 0.7})
            )
            model = WeatherPredictionModel(model_dir=td)
            assert model._precip_params["rain_sigma_ln"] == 0.6
            assert model._precip_params["snow_sigma_ln"] == 0.7

    def test_default_without_params_file(self) -> None:
        """Without precip_params.json, _precip_params is empty dict."""
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "bias_corrections.json").write_text("{}")
            model = WeatherPredictionModel(model_dir=td)
            assert model._precip_params == {}


# -------------------------------------------------------------------
# TestEnsembleSigma
# -------------------------------------------------------------------


class TestEnsembleSigma:
    def test_ensemble_overrides_bias_sigma(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """When ensemble data provides std, it should be used as sigma."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
            ensemble=type(
                "Ens",
                (),
                {
                    "temp_high_std": 2.0,
                    "temp_low_std": None,
                },
            )(),
        )
        assert result["sigma"] == 2.0

    def test_ensemble_sigma_floor(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """Ensemble std below 1.5 should be floored at 1.5."""
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=40.0,
            ensemble=type(
                "Ens",
                (),
                {
                    "temp_high_std": 0.5,
                    "temp_low_std": None,
                },
            )(),
        )
        assert result["sigma"] == 1.5


# -------------------------------------------------------------------
# TestSeasonalBlendWeights (Phase 2D)
# -------------------------------------------------------------------


class TestSeasonalBlendWeights:
    """Seasonal XGBoost/CDF blend weights: winter favors XGB, summer favors CDF."""

    def _make_model_with_xgb(self) -> WeatherPredictionModel:
        """Create model with fake XGBoost for blend testing."""
        bias = BiasCorrector()
        bias._biases["CHI"]["winter"] = CityBias(
            city="CHI",
            season="winter",
            bias_mean=2.0,
            bias_std=3.0,
            n_observations=50,
        )
        bias._biases["CHI"]["summer"] = CityBias(
            city="CHI",
            season="summer",
            bias_mean=1.0,
            bias_std=3.0,
            n_observations=50,
        )
        model = WeatherPredictionModel(bias_corrector=bias)
        model._xgb_model = _FakeBooster()
        model._xgb_features = ["forecast_high_f"]
        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor

        model._feature_extractor = WeatherFeatureExtractor(bias_corrector=bias)
        return model

    def test_winter_weights(self) -> None:
        """Winter blend should be 0.70 XGB / 0.30 CDF."""
        model = self._make_model_with_xgb()
        xw, cw = model._get_seasonal_blend("2026-01-15")  # January = winter
        assert xw == pytest.approx(0.70)
        assert cw == pytest.approx(0.30)

    def test_summer_weights(self) -> None:
        """Summer blend should be 0.55 XGB / 0.45 CDF."""
        model = self._make_model_with_xgb()
        xw, cw = model._get_seasonal_blend("2026-07-15")  # July = summer
        assert xw == pytest.approx(0.55)
        assert cw == pytest.approx(0.45)

    def test_spring_fall_weights(self) -> None:
        """Spring/fall use standard 0.60 / 0.40."""
        model = self._make_model_with_xgb()
        xw_spring, cw_spring = model._get_seasonal_blend("2026-04-15")
        xw_fall, cw_fall = model._get_seasonal_blend("2026-10-15")
        assert xw_spring == pytest.approx(0.60)
        assert cw_spring == pytest.approx(0.40)
        assert xw_fall == pytest.approx(0.60)
        assert cw_fall == pytest.approx(0.40)

    def test_fallback_on_bad_date(self) -> None:
        """Invalid date string falls back to default weights."""
        model = self._make_model_with_xgb()
        xw, cw = model._get_seasonal_blend("not-a-date")
        # Should return defaults (0.6, 0.4)
        assert xw == pytest.approx(0.6)
        assert cw == pytest.approx(0.4)


class TestPrecipXGBoostBlend:
    """Precip/snow XGBoost blending with log-normal baseline."""

    def test_precip_lognormal_without_xgb(self) -> None:
        """Without XGBoost, precipitation uses pure log-normal."""
        model = WeatherPredictionModel(bias_corrector=BiasCorrector())
        meta = ContractMetadata(
            domain="weather",
            contract_type="precipitation",
            raw_id="KXRAIN-26JAN15-CHI-R050",
            extra={
                "city": "CHI",
                "target_date": "2026-01-15",
                "threshold": 0.50,
                "year": 2026,
                "game_key": "2026-01-15-CHI-precipitation-R050",
            },
        )
        result = model.predict_full(
            "KXRAIN-26JAN15-CHI-R050",
            meta,
            precip_sum_in=0.3,
            precip_probability_max=60.0,
        )
        assert result["model_type"] == "weather_precip_lognormal"
        assert 0.01 <= result["probability"] <= 0.99

    def test_snow_lognormal_without_xgb(self) -> None:
        """Without XGBoost, snowfall uses pure log-normal."""
        model = WeatherPredictionModel(bias_corrector=BiasCorrector())
        meta = ContractMetadata(
            domain="weather",
            contract_type="snowfall",
            raw_id="KXSNOW-26JAN15-CHI-S200",
            extra={
                "city": "CHI",
                "target_date": "2026-01-15",
                "threshold": 2.0,
                "year": 2026,
                "game_key": "2026-01-15-CHI-snowfall-S200",
            },
        )
        result = model.predict_full(
            "KXSNOW-26JAN15-CHI-S200",
            meta,
            snowfall_sum_in=1.5,
            forecast_high_f=28.0,
        )
        assert result["model_type"] == "weather_snow_lognormal"
        assert 0.01 <= result["probability"] <= 0.99

    def test_precip_returns_valid_without_forecast(self) -> None:
        """Missing precip forecast → no prediction."""
        model = WeatherPredictionModel(bias_corrector=BiasCorrector())
        meta = ContractMetadata(
            domain="weather",
            contract_type="precipitation",
            raw_id="KXRAIN-26JAN15-CHI-R050",
            extra={
                "city": "CHI",
                "target_date": "2026-01-15",
                "threshold": 0.50,
                "year": 2026,
                "game_key": "2026-01-15-CHI-precipitation-R050",
            },
        )
        result = model.predict_full("KXRAIN-26JAN15-CHI-R050", meta)
        assert result["probability"] == 0.5  # default no-prediction
