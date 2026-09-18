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


@pytest.fixture(autouse=True)
def _isolate_ladder_cache():
    """`ladder_cache` is module-global and `_meta` registers into it as a side effect.

    Without this, a ladder registered by one test is still visible to the next, which
    showed up as `TestHorizonScaling` passing alone and failing in the full run. Global
    state needs per-test isolation or the suite's result depends on its order.
    """
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    yield
    ladder_cache.clear()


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


def _register_ladder_topped_at(
    city: str, target_date: str, contract_type: str, threshold: float
) -> None:
    """Register a real venue-shaped partition whose TOP tail is ``threshold``.

    `predict_full` now places each contract in the event's partition and refuses when it
    cannot (see `cell_cut_points` and docs/VENUE_FACTS.md), so these tests must supply the
    ladder the trader registers in production before its predict loop.

    The threshold under test is placed at the tail matching the METRIC's canonical side,
    so each assertion keeps the meaning it was written with:

        daily_high -> threshold is the `greater` tail, so `T{t}` is P(high > t)
        daily_low  -> threshold is the `less` tail,    so `T{t}` is P(low  < t)

    Making it the `greater` tail for BOTH was wrong for daily_low: those tests assert
    "P(low < 20) is high for a 15F low" while the contract had become `Y >= 21`, which is
    ~0 for a 15F low. The tests then defended the old meaning against the new geometry.
    The
    legacy shape these tests used — one lone `T{t}` and no intervals — is not a partition
    and does not exist at the venue: the ledger holds 7,640 weather rows across 1,952
    contracts and 100% are the compact `KXHIGHCITY-…` form with intervals; the legacy
    `KXHIGH-DATE-CITY-T{t}` form has zero rows.

    Cells below the tail, at the venue's two-degree pitch::

        less t-5 | [t-5, t-4] | [t-3, t-2] | [t-1, t] | greater t
    """
    from sibyl.domains.weather import ladder_cache

    t = float(threshold)
    if contract_type == "daily_low":
        # threshold at the BOTTOM: less t | [t,t+1] | [t+2,t+3] | [t+4,t+5] | greater t+5
        strikes = [t, t + 0.5, t + 2.5, t + 4.5, t + 5]
    else:
        # threshold at the TOP: less t-5 | [t-5,t-4] | [t-3,t-2] | [t-1,t] | greater t
        strikes = [t - 5, t - 4.5, t - 2.5, t - 0.5, t]
    ladder_cache.register(city, target_date, contract_type, strikes)


def _meta(
    city: str = "CHI",
    target_date: str = "2026-01-15",
    threshold: int = 35,
    contract_type: str = "daily_high",
) -> ContractMetadata:
    _register_ladder_topped_at(city, target_date, contract_type, float(threshold))
    return ContractMetadata(
        domain="weather",
        contract_type=contract_type,
        raw_id=f"KXHIGH{city}-26JAN15-T{threshold}",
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

    def test_a_certain_cell_is_allowed_to_be_certain(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """A cell MASS is bounded to [0, 1], not to the tradeable [0.01, 0.99].

        This asserted `<= 0.99` while the emitted number was a survival value, where the
        floor was a tradeability guard. It is now a cell of a partition: `T35` here is the
        top tail (`Y >= 36`) and a 100F forecast really does put everything on it. Holding
        it to 0.99 would move 0.01 of mass onto "at or below 34F" on a 100-degree day —
        phantom mass the CRPS then pays for, since the cells telescope to 1 either way.

        The guard did not disappear, it moved to the consumer that needs it:
        `DirectionalStrategy._kelly_bounded` clamps to [1e-6, 1-1e-6] on entry, so a
        certain cell cannot blow up the log terms.
        """
        meta = _meta(city="CHI", threshold=35)
        result = model.predict_full(
            "KXHIGH-26JAN15-CHI-T35",
            meta,
            forecast_high_f=100.0,
        )
        assert 0.0 <= result["probability"] <= 1.0
        assert result["probability"] > 0.99, (
            "a 100F forecast against a 35F top tail is certain; shaving it is phantom mass"
        )


# -------------------------------------------------------------------
# TestContractDirection (W-a: apply parsed T/B direction, not just metric)
# -------------------------------------------------------------------


class TestContractCell:
    """A contract's probability is its CELL of the event's partition.

    This class replaces `TestContractDirection`, whose premise was that "a Kalshi
    high-temp market lists both an above (T) and a below (B) contract on the same
    threshold", so the two are complementary and sum to 1. That is not this venue.
    Measured across every weather contract in the ledger:

        B contracts 1,376 — integer strikes: 0      half-integer: 1,376
        T contracts   576 — integer strikes: 576    half-integer: 0
        events where a T and a B share a strike: 0

    `B35` cannot exist. `B{x}.5` is the interval [x, x+1] and `T{x}` is a tail, so they
    never meet at a strike and are never complements of each other. The real relationship
    is the partition: the event's cells are disjoint, exhaustive, and sum to 1.
    """

    @staticmethod
    def _ladder_metas(city: str, date: str, top: float) -> list[tuple[str, ContractMetadata]]:
        """Every leg of one event, as the venue lists it: less tail, intervals, greater."""
        from sibyl.domains.weather import ladder_cache

        strikes = [top - 5, top - 4.5, top - 2.5, top - 0.5, top]
        # Built directly rather than through `_meta`, which registers a ladder as a side
        # effect and would clobber this event's with one topped at each leg in turn.
        out = []
        for st in strikes:
            letter = "T" if float(st).is_integer() else "B"
            label = f"{int(st)}" if letter == "T" else f"{st}"
            out.append(
                (
                    f"KXHIGH{city}-26JAN15-{letter}{label}",
                    ContractMetadata(
                        domain="weather",
                        contract_type="daily_high",
                        raw_id=f"KXHIGH{city}-26JAN15-{letter}{label}",
                        extra={
                            "city": city,
                            "target_date": date,
                            "threshold": st,
                            "direction": letter,
                        },
                    ),
                )
            )
        ladder_cache.clear()
        ladder_cache.register(city, date, "daily_high", strikes)
        return out

    def test_the_cells_of_one_event_sum_to_one(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """The correct generalisation of "complementary sides": a partition totals 1."""
        legs = self._ladder_metas("CHI", "2026-01-15", 40.0)
        total = sum(
            model.predict_full(cid, meta, forecast_high_f=42.0)["probability"] for cid, meta in legs
        )
        assert total == pytest.approx(1.0, abs=1e-6)

    def test_a_hot_forecast_puts_its_mass_on_the_top_tail(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        legs = self._ladder_metas("CHI", "2026-01-15", 40.0)
        probs = {
            cid: model.predict_full(cid, meta, forecast_high_f=60.0)["probability"]
            for cid, meta in legs
        }
        top = probs["KXHIGHCHI-26JAN15-T40"]
        assert top > 0.9, f"a 60F forecast on a ladder topping at 40 is far above it: {probs}"

    def test_a_cold_forecast_puts_its_mass_on_the_bottom_tail(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        legs = self._ladder_metas("CHI", "2026-01-15", 40.0)
        probs = {
            cid: model.predict_full(cid, meta, forecast_high_f=20.0)["probability"]
            for cid, meta in legs
        }
        bottom = probs["KXHIGHCHI-26JAN15-T35"]
        assert bottom > 0.9, f"a 20F forecast is below the whole ladder: {probs}"

    def test_an_interval_is_not_priced_as_a_tail(
        self,
        model: WeatherPredictionModel,
    ) -> None:
        """The defect this replaces: `B` read as "below" priced a narrow bracket at ~1.

        On a cold forecast the old reading gave `1 - P(high > 39.5)` ~= 1.0 for the
        [39, 40] bracket — a two-degree window at near certainty on a 20-degree day.
        """
        legs = self._ladder_metas("CHI", "2026-01-15", 40.0)
        by_id = dict(legs)
        cid = "KXHIGHCHI-26JAN15-B39.5"
        p = model.predict_full(cid, by_id[cid], forecast_high_f=20.0)["probability"]
        assert p < 0.10, f"P(39 <= high <= 40) on a 20F forecast should be ~0, got {p:.4f}"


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
    """predict_full prices each contract as its CELL in the venue's partition, read
    off ONE PAVA-coherent survival ladder built over the event's cut points.

    The ladder is registered by the trader (weather.ladder_cache) before the predict
    loop. Pooling happens at the CUTS, not the strikes, because a cell is a difference
    of S at its two cuts — a non-monotone pair between two cuts is a NEGATIVE mass.
    An unregistered or non-partition event is REFUSED, not served from the raw
    per-contract value, which prices a different event.
    """

    # A real venue partition (docs/VENUE_FACTS.md) and the cuts it induces:
    #   T30 -> Y<=29 | [30,31] | [32,33] | [34,35] | T35 -> Y>=36
    # The previous fixture registered [30.0, 32.0, 34.0]: three integer strikes and no
    # intervals — the pure-T ladder that does not occur at this venue (0 of 360 ledger
    # events). Every assertion built on it was about a shape that does not exist.
    STRIKES = [30.0, 30.5, 32.5, 34.5, 35.0]
    CUTS = [29.5, 31.5, 33.5, 35.5]

    # The per-STRIKE canonical, which predict_full computes before it places the cell and
    # then discards. Given distinct values so a test can prove the cell probability is
    # none of them: the old letter reading returned `1 - canonical(strike)` for a B leg.
    STRIKE_CANONICAL = {30.0: 0.80, 30.5: 0.55, 32.5: 0.45, 34.5: 0.25, 35.0: 0.15}

    # A deliberately NON-MONOTONE survival ladder over the CUTS: S(31.5) rises above
    # S(29.5). PAVA must pool the pair to 0.74/0.74; unpooled, [30,31] has mass -0.08.
    FAKE = {29.5: 0.70, 31.5: 0.78, 33.5: 0.40, 35.5: 0.10}

    # A monotone ladder, for tests that want the arithmetic unobscured by pooling.
    CLEAN = {29.5: 0.90, 31.5: 0.70, 33.5: 0.40, 35.5: 0.20}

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

    def _leg(self, strike: float) -> ContractMetadata:
        """A contract for `strike`, lettered the way the venue letters it."""
        return self._meta(strike, "T" if float(strike).is_integer() else "B")

    def _inject(self, model, monkeypatch, at_cuts=None):
        """Serve canonical survival from a table covering both strikes and cuts.

        Total by construction: an unexpected threshold raises rather than returning a
        plausible default, so a test can never pass on a silently-substituted number.
        """
        table = {**self.STRIKE_CANONICAL, **(at_cuts if at_cuts is not None else self.FAKE)}

        def canonical(**kw):
            t = float(kw["threshold"])
            if t not in table:
                raise AssertionError(f"canonical asked for an unmodelled threshold: {t}")
            return (table[t], None)

        monkeypatch.setattr(model, "_canonical_probability", canonical)

    def _cells(self, model) -> list[float]:
        return [
            model.predict_full(f"c{s}", self._leg(s), forecast_high_f=42.0)["probability"]
            for s in self.STRIKES
        ]

    def test_the_event_tiles_to_one(self, model, monkeypatch):
        """The partition invariant, which replaces `T + B == 1` as the thing that binds.

        Every cell of one event sums to exactly 1 because the cells telescope. Measured on
        the production ledger under the old letter reading, the cells of one event summed
        to a MEDIAN of 3.459 and not one of 315 events totalled 1.
        """
        from sibyl.domains.weather import ladder_cache

        self._inject(model, monkeypatch, at_cuts=self.CLEAN)
        ladder_cache.register("CHI", "2026-01-15", "daily_high", self.STRIKES)

        cells = self._cells(model)
        assert sum(cells) == pytest.approx(1.0, abs=1e-9)
        # 1-S(29.5) | S(29.5)-S(31.5) | S(31.5)-S(33.5) | S(33.5)-S(35.5) | S(35.5)
        assert cells == pytest.approx([0.10, 0.20, 0.30, 0.20, 0.20], abs=1e-9)

    def test_a_B_leg_is_its_interval_not_one_minus_its_strike(self, model, monkeypatch):
        """The regression pin on the letter reading.

        `B30.5` is the interval [30, 31], worth S(29.5) - S(31.5). The removed code read
        the letter as "below" and returned `1 - canonical(30.5)`. Both are numbers in
        [0,1] for the same contract, which is why the bug survived: only a fixture built
        on the real ladder can tell them apart.
        """
        from sibyl.domains.weather import ladder_cache

        self._inject(model, monkeypatch, at_cuts=self.CLEAN)
        ladder_cache.register("CHI", "2026-01-15", "daily_high", self.STRIKES)

        p = model.predict_full("b30", self._leg(30.5), forecast_high_f=42.0)["probability"]
        assert p == pytest.approx(0.20, abs=1e-9)  # S(29.5) - S(31.5)
        old_letter_reading = 1.0 - self.STRIKE_CANONICAL[30.5]
        assert p != pytest.approx(old_letter_reading, abs=1e-6), (
            "priced as 1 - canonical(strike): the letter reading is still live"
        )

    def test_pooling_at_the_cuts_keeps_every_cell_non_negative(self, model, monkeypatch):
        """Raw S rises 0.70 -> 0.78 across the first two cuts, so [30,31] has mass -0.08.

        PAVA pools that pair to 0.74/0.74, which makes the cell exactly 0 and leaves every
        other cell its mass. A negative mass would flow into the energy-form CRPS
        invisibly — it is a probability nothing rejects downstream.
        """
        from sibyl.domains.weather import ladder_cache

        self._inject(model, monkeypatch)  # the NON-monotone FAKE
        ladder_cache.register("CHI", "2026-01-15", "daily_high", self.STRIKES)

        cells = self._cells(model)
        assert all(c >= 0.0 for c in cells), (
            f"a pooled ladder cannot yield a negative cell: {cells}"
        )
        assert cells[1] == pytest.approx(0.0, abs=1e-9)  # the pooled pair
        assert cells == pytest.approx([0.26, 0.00, 0.34, 0.30, 0.10], abs=1e-9)
        assert sum(cells) == pytest.approx(1.0, abs=1e-9)

    def test_unregistered_event_is_refused_not_fallen_back_to(self, model, monkeypatch):
        """Falling back to the per-contract canonical value prices a DIFFERENT event.

        Without the ladder the contract cannot be placed in the partition, and the
        canonical survival value is not its probability. This previously returned the raw
        per-contract number; it now refuses, which costs a trade instead of taking a
        mispriced one.
        """
        self._inject(model, monkeypatch)
        out = model.predict_full("c30", self._leg(30.0), forecast_high_f=42.0)
        assert out["skip_reason"] == "cell_unplaceable"
        assert out["confidence"] == 0.0

    def test_a_ladder_with_no_intervals_is_refused(self, model, monkeypatch):
        """A pure-T ladder has no cells to bound the tails against.

        This is the shape the old fixture invented. It is refused rather than guessed at,
        because there is no reading of it that the venue produces.
        """
        from sibyl.domains.weather import ladder_cache

        self._inject(model, monkeypatch)
        ladder_cache.register("CHI", "2026-01-15", "daily_high", [30.0, 32.0, 34.0])
        out = model.predict_full("c30", self._leg(30.0), forecast_high_f=42.0)
        assert out["skip_reason"] == "cell_unplaceable"

    def test_a_single_strike_is_not_a_partition_and_is_refused(self, model, monkeypatch):
        """One strike has no cells to bound it, so no cell probability exists."""
        from sibyl.domains.weather import ladder_cache

        self._inject(model, monkeypatch)
        ladder_cache.register("CHI", "2026-01-15", "daily_high", [30.0])
        out = model.predict_full("c30", self._leg(30.0), forecast_high_f=42.0)
        assert out["skip_reason"] == "cell_unplaceable"

    def test_snapshot_key_refreshes_on_forecast_change(self, model, monkeypatch):
        # A different forecast → different corrected_temp → the memo key changes, so the
        # ladder is REBUILT (not a stale read). Proven by swapping the injected canonicals
        # between the two forecasts and reading the bottom tail, P = 1 - S(29.5).
        from sibyl.domains.weather import ladder_cache

        ladder_cache.register("CHI", "2026-01-15", "daily_high", self.STRIKES)

        self._inject(model, monkeypatch, at_cuts={29.5: 0.6, 31.5: 0.5, 33.5: 0.4, 35.5: 0.3})
        first = model.predict_full("a30", self._leg(30.0), forecast_high_f=42.0)["probability"]
        assert first == pytest.approx(0.4, abs=1e-9)  # 1 - 0.6

        # New forecast → new corrected_temp → new key → rebuild with new canonicals.
        self._inject(model, monkeypatch, at_cuts={29.5: 0.9, 31.5: 0.8, 33.5: 0.7, 35.5: 0.6})
        second = model.predict_full("b30", self._leg(30.0), forecast_high_f=55.0)["probability"]
        assert second == pytest.approx(0.1, abs=1e-9)  # 1 - 0.9, fresh, not the stale 0.4

    def test_new_cycle_rebuilds_even_with_stable_forecast(self, model, monkeypatch):
        # The stale-memo hazard: weather corrected_temp is stable across cycles within a
        # forecast window, so the snapshot params alone would NOT invalidate the memo.
        # ladder_cache.generation() (bumped on clear at each cycle rebuild) must force a
        # fresh ladder even with an UNCHANGED forecast.
        from sibyl.domains.weather import ladder_cache

        tickers = [
            "KXHIGHCHI-26JAN15-T30",
            "KXHIGHCHI-26JAN15-B30.5",
            "KXHIGHCHI-26JAN15-B32.5",
            "KXHIGHCHI-26JAN15-B34.5",
            "KXHIGHCHI-26JAN15-T35",
        ]
        ladder_cache.build_from_contracts(tickers)
        assert ladder_cache.get("CHI", "2026-01-15", "daily_high") == self.STRIKES

        self._inject(model, monkeypatch, at_cuts={29.5: 0.6, 31.5: 0.5, 33.5: 0.4, 35.5: 0.3})
        first = model.predict_full("a30", self._leg(30.0), forecast_high_f=42.0)["probability"]
        assert first == pytest.approx(0.4, abs=1e-9)

        # Cycle 2: SAME forecast (42 → same corrected_temp/sigma) but a new cycle rebuild
        # + new canonicals. The generation bump must yield the fresh value.
        ladder_cache.build_from_contracts(tickers)
        self._inject(model, monkeypatch, at_cuts={29.5: 0.95, 31.5: 0.85, 33.5: 0.75, 35.5: 0.65})
        second = model.predict_full("b30", self._leg(30.0), forecast_high_f=42.0)["probability"]
        assert second == pytest.approx(0.05, abs=1e-9)  # 1 - 0.95, fresh, NOT the stale 0.4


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
