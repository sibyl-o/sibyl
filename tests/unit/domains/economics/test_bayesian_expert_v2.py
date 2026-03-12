"""Tests for economics Bayesian expert v2 (distributional model)."""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path

import numpy as np
import pytest

from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert


def _make_expert(
    n_features: int = 3,
    n_draws: int = 100,
    distributional: bool = False,
) -> EconomicsBayesianExpert:
    """Create a test expert with random coefficients."""
    rng = np.random.RandomState(42)
    feature_names = [f"f{i}" for i in range(n_features)]

    regime_coef_draws = [rng.randn(n_draws, n_features) * 0.1 for _ in range(2)]
    regime_intercept_draws = [rng.randn(n_draws) * 0.1 for _ in range(2)]
    transition_matrix = np.array([[0.95, 0.05], [0.05, 0.95]])

    kwargs: dict = {
        "model_type": "stan_regime_switching",
        "domain": "economics",
        "n_draws": n_draws,
        "feature_names": feature_names,
        "regime_coef_draws": regime_coef_draws,
        "regime_intercept_draws": regime_intercept_draws,
        "transition_matrix": transition_matrix,
    }

    if distributional:
        kwargs["regime_sigma_coef_draws"] = [
            rng.randn(n_draws, n_features) * 0.05 for _ in range(2)
        ]
        kwargs["regime_sigma_intercept_draws"] = [
            rng.randn(n_draws) * 0.1 - 1.0
            for _ in range(2)  # Negative → small sigma
        ]
        kwargs["is_distributional"] = True
        kwargs["model_type"] = "stan_regime_switching_distributional"

    return EconomicsBayesianExpert(**kwargs)


class TestBasicFunctionality:
    def test_is_fitted(self):
        expert = _make_expert()
        assert expert.is_fitted

    def test_not_fitted_empty(self):
        expert = EconomicsBayesianExpert(
            model_type="stan_regime_switching",
            domain="economics",
        )
        assert not expert.is_fitted

    def test_regime_probs_default(self):
        expert = _make_expert()
        probs = expert.regime_probs
        assert len(probs) == 2
        assert abs(sum(probs) - 1.0) < 0.01

    def test_regime_names(self):
        expert = _make_expert()
        assert expert.regime_names == ["hawkish", "dovish"]


class TestPredictSingle:
    def test_basic_prediction(self):
        expert = _make_expert()
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        prob = expert.predict_single(features, ["f0", "f1", "f2"])
        assert 0.01 <= prob <= 0.99

    def test_prediction_clamped(self):
        expert = _make_expert()
        features = {"f0": 0.0, "f1": 0.0, "f2": 0.0}
        prob = expert.predict_single(features, ["f0", "f1", "f2"])
        assert 0.01 <= prob <= 0.99

    def test_unfitted_raises(self):
        expert = EconomicsBayesianExpert(
            model_type="stan_regime_switching",
            domain="economics",
        )
        with pytest.raises(ValueError, match="not been loaded"):
            expert.predict_single({"f0": 1.0}, ["f0"])


class TestCredibleInterval:
    def test_interval_contains_mean(self):
        expert = _make_expert()
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        mean = expert.predict_single(features, ["f0", "f1", "f2"])
        lo, hi = expert.credible_interval(features, ["f0", "f1", "f2"])
        assert lo <= mean <= hi

    def test_interval_width(self):
        expert = _make_expert()
        features = {"f0": 0.0, "f1": 0.0, "f2": 0.0}
        lo, hi = expert.credible_interval(features, ["f0", "f1", "f2"])
        assert hi > lo
        assert hi - lo < 1.0  # Shouldn't be wider than [0, 1]


class TestDistributional:
    def test_is_distributional_true(self):
        expert = _make_expert(distributional=True)
        assert expert.is_distributional

    def test_is_distributional_false(self):
        expert = _make_expert(distributional=False)
        assert not expert.is_distributional

    def test_predict_distribution(self):
        expert = _make_expert(distributional=True)
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        mu, sigma = expert.predict_distribution(features, ["f0", "f1", "f2"])
        assert isinstance(mu, float)
        assert isinstance(sigma, float)
        assert sigma > 0  # Sigma must be positive

    def test_predict_distribution_not_loaded_raises(self):
        expert = _make_expert(distributional=False)
        with pytest.raises(ValueError, match="Distributional model not loaded"):
            expert.predict_distribution({"f0": 1.0}, ["f0"])

    def test_predict_bracket_above(self):
        expert = _make_expert(distributional=True)
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        p = expert.predict_bracket(features, ["f0", "f1", "f2"], lower=0.0)
        assert 0.01 <= p <= 0.99

    def test_predict_bracket_below(self):
        expert = _make_expert(distributional=True)
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        p = expert.predict_bracket(features, ["f0", "f1", "f2"], upper=5.0)
        assert 0.01 <= p <= 0.99

    def test_predict_bracket_range(self):
        expert = _make_expert(distributional=True)
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        p = expert.predict_bracket(features, ["f0", "f1", "f2"], lower=-10.0, upper=10.0)
        assert p > 0.5  # Wide bracket around mu → high probability

    def test_predict_bracket_complement(self):
        expert = _make_expert(distributional=True)
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        p_above = expert.predict_bracket(features, ["f0", "f1", "f2"], lower=0.0)
        p_below = expert.predict_bracket(features, ["f0", "f1", "f2"], upper=0.0)
        # Should approximately sum to 1 (with clamping margins)
        assert abs(p_above + p_below - 1.0) < 0.05

    def test_predict_bracket_no_bounds(self):
        expert = _make_expert(distributional=True)
        features = {"f0": 0.0, "f1": 0.0, "f2": 0.0}
        p = expert.predict_bracket(features, ["f0", "f1", "f2"])
        assert abs(p - 0.5) < 0.01


class TestNormalCdf:
    def test_at_mean(self):
        p = EconomicsBayesianExpert._normal_cdf(0.0, 0.0, 1.0)
        assert abs(p - 0.5) < 0.001

    def test_far_right(self):
        p = EconomicsBayesianExpert._normal_cdf(10.0, 0.0, 1.0)
        assert p > 0.999

    def test_far_left(self):
        p = EconomicsBayesianExpert._normal_cdf(-10.0, 0.0, 1.0)
        assert p < 0.001

    def test_zero_sigma(self):
        assert EconomicsBayesianExpert._normal_cdf(5.0, 3.0, 0.0) == 1.0
        assert EconomicsBayesianExpert._normal_cdf(2.0, 3.0, 0.0) == 0.0


class TestOnObservation:
    def test_regime_probs_update(self):
        expert = _make_expert()
        initial = expert.regime_probs.copy()
        # Use predicted=0.7 so fallback proxy differentiates regimes
        expert.on_observation(observed=1.0, predicted=0.7)
        updated = expert.regime_probs
        # Should have shifted (hawkish gets more weight with Y=1)
        assert not np.allclose(initial, updated)

    def test_multiple_observations(self):
        expert = _make_expert()
        for _ in range(5):
            expert.on_observation(observed=1.0, predicted=0.7)
        # Hawkish regime should dominate after observing all 1s
        assert expert.regime_probs[0] > expert.regime_probs[1]

    def test_unfitted_noop(self):
        expert = EconomicsBayesianExpert(
            model_type="stan_regime_switching",
            domain="economics",
        )
        expert.on_observation(observed=1.0, predicted=0.5)
        # Should not crash


class TestSaveLoad:
    def test_roundtrip_logistic(self, tmp_path):
        expert = _make_expert()
        expert.save(tmp_path / "bayesian")
        loaded = EconomicsBayesianExpert.load(tmp_path / "bayesian")
        assert loaded.is_fitted
        assert not loaded.is_distributional
        assert loaded._feature_names == expert._feature_names

        # Predictions should match
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        orig_pred = expert.predict_single(features, ["f0", "f1", "f2"])
        loaded_pred = loaded.predict_single(features, ["f0", "f1", "f2"])
        assert abs(orig_pred - loaded_pred) < 1e-6

    def test_roundtrip_distributional(self, tmp_path):
        expert = _make_expert(distributional=True)
        expert.save(tmp_path / "bayesian")
        loaded = EconomicsBayesianExpert.load(tmp_path / "bayesian")
        assert loaded.is_fitted
        assert loaded.is_distributional

        # Distribution predictions should match
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        orig_mu, orig_sigma = expert.predict_distribution(features, ["f0", "f1", "f2"])
        loaded_mu, loaded_sigma = loaded.predict_distribution(features, ["f0", "f1", "f2"])
        assert abs(orig_mu - loaded_mu) < 1e-6
        assert abs(orig_sigma - loaded_sigma) < 1e-6

    def test_load_nonexistent_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            EconomicsBayesianExpert.load(tmp_path / "nonexistent")

    def test_save_unfitted_raises(self, tmp_path):
        expert = EconomicsBayesianExpert(
            model_type="stan_regime_switching",
            domain="economics",
        )
        with pytest.raises(ValueError, match="Cannot save unfitted"):
            expert.save(tmp_path / "bayesian")

    def test_posterior_json_structure(self, tmp_path):
        expert = _make_expert(distributional=True)
        expert.save(tmp_path / "bayesian")

        with open(tmp_path / "bayesian" / "posterior.json") as f:
            data = json.load(f)

        assert data["model_type"] == "stan_regime_switching_distributional"
        assert data["domain"] == "economics"
        assert data["version"] == 2
        assert data["is_distributional"] is True
        assert data["n_regimes"] == 2
        assert len(data["regimes"]) == 2
        assert "sigma_regimes" in data
        assert len(data["sigma_regimes"]) == 2
        assert data["feature_names"] == ["f0", "f1", "f2"]

    def test_transition_matrix_preserved(self, tmp_path):
        expert = _make_expert()
        expert.save(tmp_path / "bayesian")
        loaded = EconomicsBayesianExpert.load(tmp_path / "bayesian")
        assert loaded._transition_matrix is not None
        assert np.allclose(expert._transition_matrix, loaded._transition_matrix)


class TestBatchPrediction:
    def test_predict_proba_shape(self):
        expert = _make_expert()
        X = np.random.randn(10, 3)
        probs = expert.predict_proba(X)
        assert probs.shape == (10,)
        assert all(0.01 <= p <= 0.99 for p in probs)

    def test_predict_proba_unfitted_raises(self):
        expert = EconomicsBayesianExpert(
            model_type="stan_regime_switching",
            domain="economics",
        )
        with pytest.raises(ValueError):
            expert.predict_proba(np.array([[1.0, 2.0, 3.0]]))
