"""Tests for Economics Bayesian expert and model integration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_integration_macro(n: int = 90) -> dict[str, pd.DataFrame]:
    """FRED frames covering every series the integration expert declares."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    ts = pd.to_datetime(dates, utc=True)
    return {
        "DFF": pd.DataFrame({"timestamp": ts, "value": [5.33] * n}),
        "DGS10": pd.DataFrame({"timestamp": ts, "value": [4.5] * n}),
        "DGS2": pd.DataFrame({"timestamp": ts, "value": [4.2] * n}),
        "VIXCLS": pd.DataFrame({"timestamp": ts, "value": [18.0] * n}),
        "DTWEXBGS": pd.DataFrame({"timestamp": ts, "value": [104.0] * n}),
    }


def _make_economics_expert(
    n_draws: int = 100,
    seed: int = 42,
) -> EconomicsBayesianExpert:
    """Create an EconomicsBayesianExpert with synthetic posterior draws."""
    rng = np.random.default_rng(seed)

    # 17 economics features
    feature_names = [
        "fed_funds_rate",
        "yield_10y",
        "yield_2y",
        "yield_curve",
        "rate_momentum",
        "vix",
        "vix_change_7d",
        "vix_level",
        "days_to_fomc",
        "is_fomc_week",
        "days_to_cpi",
        "post_fomc_hours",
        "dxy",
        "dxy_change_30d",
        "rate_trend_90d",
        "prior_value",
        "surprise_direction",
    ]
    n_features = len(feature_names)

    # Regime 0 (hawkish): positive rate coefficients
    coef_0 = rng.normal(0.3, 0.2, size=(n_draws, n_features))
    intercept_0 = rng.normal(0.5, 0.3, size=n_draws)

    # Regime 1 (dovish): negative rate coefficients
    coef_1 = rng.normal(-0.3, 0.2, size=(n_draws, n_features))
    intercept_1 = rng.normal(-0.3, 0.3, size=n_draws)

    # Transition matrix: sticky regimes
    transition = np.array([[0.9, 0.1], [0.15, 0.85]])

    return EconomicsBayesianExpert(
        model_type="stan_regime_switching",
        domain="economics",
        n_draws=n_draws,
        feature_names=feature_names,
        regime_coef_draws=[coef_0, coef_1],
        regime_intercept_draws=[intercept_0, intercept_1],
        transition_matrix=transition,
        regime_probs=np.array([0.5, 0.5]),
        diagnostics={"rhat_max": 1.01, "ess_bulk_min": 600},
    )


def _make_features() -> dict[str, float]:
    """Create sample economics features."""
    return {
        "fed_funds_rate": 4.5,
        "yield_10y": 4.2,
        "yield_2y": 4.0,
        "yield_curve": 0.2,
        "rate_momentum": -0.25,
        "vix": 18.0,
        "vix_change_7d": -1.5,
        "vix_level": 1.0,
        "days_to_fomc": 15.0,
        "is_fomc_week": 0.0,
        "days_to_cpi": 8.0,
        "post_fomc_hours": 360.0,
        "dxy": 104.5,
        "dxy_change_30d": 1.2,
        "rate_trend_90d": -0.15,
        "prior_value": 3.4,
        "surprise_direction": 0.0,
    }


# ---------------------------------------------------------------------------
# Tests: Regime-switching prediction
# ---------------------------------------------------------------------------


class TestEconomicsBayesianPredict:
    def test_predict_single_returns_probability(self):
        expert = _make_economics_expert()
        prob = expert.predict_single(_make_features(), [])
        assert 0.01 <= prob <= 0.99

    def test_predict_proba_batch(self):
        expert = _make_economics_expert()
        X = np.random.default_rng(42).normal(0, 1, size=(5, 17))
        probs = expert.predict_proba(X)
        assert probs.shape == (5,)
        assert np.all(probs >= 0.01)
        assert np.all(probs <= 0.99)

    def test_predict_unfitted_raises(self):
        expert = EconomicsBayesianExpert()
        with pytest.raises(ValueError, match="has not been loaded"):
            expert.predict_single(_make_features(), [])

    def test_predict_deterministic(self):
        expert = _make_economics_expert()
        features = _make_features()
        p1 = expert.predict_single(features, [])
        p2 = expert.predict_single(features, [])
        assert p1 == p2


class TestEconomicsRegimeProperties:
    def test_regime_probs_sum_to_one(self):
        expert = _make_economics_expert()
        np.testing.assert_almost_equal(expert.regime_probs.sum(), 1.0)

    def test_regime_names(self):
        expert = _make_economics_expert()
        assert expert.regime_names == ["hawkish", "dovish"]

    def test_is_fitted(self):
        expert = _make_economics_expert()
        assert expert.is_fitted is True

    def test_not_fitted_default(self):
        expert = EconomicsBayesianExpert()
        assert expert.is_fitted is False


# ---------------------------------------------------------------------------
# Tests: Online updating
# ---------------------------------------------------------------------------


class TestEconomicsOnObservation:
    def test_on_observation_updates_regime_probs(self):
        expert = _make_economics_expert()
        initial_probs = expert.regime_probs.copy()

        # Observe a hawkish outcome (rate hike: Y=1)
        expert.on_observation(observed=1.0, predicted=0.6)

        # Regime probs should shift toward hawkish (regime 0)
        updated_probs = expert.regime_probs
        assert not np.allclose(initial_probs, updated_probs)
        # Hawkish regime should be upweighted
        assert updated_probs[0] > initial_probs[0]

    def test_on_observation_dovish_shift(self):
        expert = _make_economics_expert()
        initial_probs = expert.regime_probs.copy()

        # Observe a dovish outcome (no rate hike: Y=0)
        expert.on_observation(observed=0.0, predicted=0.6)

        updated_probs = expert.regime_probs
        # Dovish regime should be upweighted
        assert updated_probs[1] > initial_probs[1]

    def test_multiple_observations_converge(self):
        expert = _make_economics_expert()

        # Feed 10 hawkish observations
        for _ in range(10):
            expert.on_observation(observed=1.0, predicted=0.6)

        # Hawkish regime should dominate
        assert expert.regime_probs[0] > 0.7

    def test_regime_probs_always_sum_to_one(self):
        expert = _make_economics_expert()
        for _ in range(20):
            expert.on_observation(observed=float(np.random.randint(2)), predicted=0.5)
            np.testing.assert_almost_equal(expert.regime_probs.sum(), 1.0)

    def test_on_observation_unfitted_is_noop(self):
        expert = EconomicsBayesianExpert()
        expert.on_observation(1.0, 0.5)  # Should not raise


# ---------------------------------------------------------------------------
# Tests: Credible interval
# ---------------------------------------------------------------------------


class TestEconomicsCredibleInterval:
    def test_credible_interval_bounds(self):
        expert = _make_economics_expert()
        lo, hi = expert.credible_interval(_make_features(), [])
        assert 0.0 <= lo <= hi <= 1.0

    def test_credible_interval_contains_mean(self):
        expert = _make_economics_expert()
        features = _make_features()
        mean_prob = expert.predict_single(features, [])
        lo, hi = expert.credible_interval(features, [], alpha=0.05)
        # Mean should be within CI (allowing for numerical edge cases)
        assert lo <= mean_prob + 0.01
        assert hi >= mean_prob - 0.01


# ---------------------------------------------------------------------------
# Tests: Persistence
# ---------------------------------------------------------------------------


class TestEconomicsBayesianPersistence:
    def test_save_load_roundtrip(self, tmp_path: Path):
        expert = _make_economics_expert(n_draws=50)
        expert.save(tmp_path / "model")
        loaded = EconomicsBayesianExpert.load(tmp_path / "model")

        assert loaded.is_fitted
        assert loaded.n_draws == 50
        assert loaded.model_type == "stan_regime_switching"
        assert loaded.domain == "economics"
        np.testing.assert_almost_equal(loaded.regime_probs.sum(), 1.0)

    def test_save_load_predictions_match(self, tmp_path: Path):
        expert = _make_economics_expert()
        features = _make_features()
        p_before = expert.predict_single(features, [])

        expert.save(tmp_path / "model")
        loaded = EconomicsBayesianExpert.load(tmp_path / "model")
        p_after = loaded.predict_single(features, [])

        np.testing.assert_almost_equal(p_before, p_after, decimal=10)

    def test_save_unfitted_raises(self, tmp_path: Path):
        expert = EconomicsBayesianExpert()
        with pytest.raises(ValueError, match="Cannot save unfitted"):
            expert.save(tmp_path / "model")

    def test_load_preserves_transition_matrix(self, tmp_path: Path):
        expert = _make_economics_expert()
        expert.save(tmp_path / "model")
        loaded = EconomicsBayesianExpert.load(tmp_path / "model")
        assert loaded._transition_matrix is not None
        np.testing.assert_almost_equal(
            loaded._transition_matrix,
            expert._transition_matrix,
        )


# ---------------------------------------------------------------------------
# Tests: Model integration
# ---------------------------------------------------------------------------


class TestEconomicsModelIntegration:
    def test_model_predict_without_bayesian(self):
        """EconomicsPredictionModel works without Bayesian expert."""
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel()
        meta = ContractMetadata(
            domain="economics",
            contract_type="rate_cuts",
            raw_id="KXRATE-26-CUTS",
            extra={"indicator": "RATE_CUTS", "threshold": 3},
        )
        result = model.predict_full("KXRATE-26-CUTS", meta)
        assert 0.0 < result["probability"] < 1.0
        assert result["model_type"] == "rule_based"

    def test_model_predict_with_bayesian(self, tmp_path: Path):
        """EconomicsPredictionModel integrates Bayesian expert.

        Macro data is supplied deliberately. This test used to pass *without*
        it: every feature was NaN, and the expert's ``max(0.01, min(0.99, NaN))``
        clamp returned 0.99, so the blend looked healthy while actually folding
        in a laundered maximum-confidence number. The expert now abstains on
        starved features (see ``test_bayesian_nan_fail_closed.py``), so
        exercising the blend requires real inputs — which a real prediction has.
        """
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.economics.model import EconomicsPredictionModel

        # Create a Bayesian artifact in the model dir
        expert = _make_economics_expert(n_draws=20)
        bayesian_dir = tmp_path / "bayesian"
        expert.save(bayesian_dir)

        model = EconomicsPredictionModel(model_dir=str(tmp_path))
        assert model._bayesian_expert is not None

        meta = ContractMetadata(
            domain="economics",
            contract_type="rate_cuts",
            raw_id="KXRATE-26-CUTS",
            extra={"indicator": "RATE_CUTS", "threshold": 3},
        )
        result = model.predict_full(
            "KXRATE-26-CUTS",
            meta,
            macro=_make_integration_macro(),
            as_of=datetime(2024, 3, 15, tzinfo=UTC),
            prior_value=2.0,
            prior_surprise=0.1,
        )
        assert 0.0 < result["probability"] < 1.0
        assert result["model_type"] == "rule_based+bayesian"
        assert "bayesian_prob" in result

    def test_model_falls_back_to_rule_based_when_features_are_starved(self, tmp_path: Path):
        """Fail-closed abstention, not a laundered 0.99, when FRED is missing.

        The daily FRED ingest returns ``[]`` on HTTP error, so this is the
        realistic outage shape. The Bayesian blend must drop out and the model
        must degrade to the rule-based estimator.
        """
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.economics.model import EconomicsPredictionModel

        expert = _make_economics_expert(n_draws=20)
        expert.save(tmp_path / "bayesian")

        model = EconomicsPredictionModel(model_dir=str(tmp_path))
        meta = ContractMetadata(
            domain="economics",
            contract_type="rate_cuts",
            raw_id="KXRATE-26-CUTS",
            extra={"indicator": "RATE_CUTS", "threshold": 3},
        )
        result = model.predict_full("KXRATE-26-CUTS", meta)  # no macro => all NaN

        assert result["model_type"] == "rule_based", "starved Bayesian output was blended in"
        assert "bayesian_prob" not in result
        # The defect signature was a near-ceiling probability manufactured from
        # nothing. (The residual 0.14 here is the distribution model's default
        # mu/sigma prior, not a laundered NaN.)
        assert result["probability"] < 0.9, (
            "starved prediction landed in the maximum-confidence zone the old "
            "min/max clamp produced"
        )

        # And the prediction now carries the keys that let PredictionQualityGate
        # veto it — before this fix economics was invisible to that gate.
        from sibyl.risk.prediction_quality_gate import PredictionQualityGate

        decision = PredictionQualityGate().check(result, context={})
        assert decision.details.get("nan_ratio") == "BLOCKED"
