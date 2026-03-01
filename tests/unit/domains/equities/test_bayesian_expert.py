"""Tests for EquitiesBayesianExpert."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sibyl.domains.equities.bayesian_expert import EquitiesBayesianExpert

# -- Fixtures ----------------------------------------------------------------

FEATURE_NAMES = ["vix", "yield_10y", "yield_2y", "yield_curve"]
N_DRAWS = 50


def _make_expert(
    n_draws: int = N_DRAWS,
    n_features: int = 4,
    feature_names: list[str] | None = None,
) -> EquitiesBayesianExpert:
    """Create a fitted expert with synthetic posterior draws."""
    rng = np.random.default_rng(42)
    fnames = feature_names or FEATURE_NAMES[:n_features]

    regime_coef_draws = [
        rng.standard_normal((n_draws, n_features)) * 0.5
        for _ in range(2)
    ]
    regime_intercept_draws = [
        rng.standard_normal(n_draws) * 0.3
        for _ in range(2)
    ]
    transition_matrix = np.array([[0.95, 0.05], [0.08, 0.92]])

    return EquitiesBayesianExpert(
        model_type="stan_regime_switching",
        domain="equities",
        n_draws=n_draws,
        feature_names=fnames,
        regime_coef_draws=regime_coef_draws,
        regime_intercept_draws=regime_intercept_draws,
        transition_matrix=transition_matrix,
    )


def _make_posterior_json(
    path,
    n_draws: int = N_DRAWS,
    feature_names: list[str] | None = None,
) -> None:
    """Write a synthetic posterior.json to the given directory."""
    fnames = feature_names or FEATURE_NAMES
    rng = np.random.default_rng(42)

    regimes = []
    for _ in range(2):
        rd: dict = {"intercept": rng.standard_normal(n_draws).tolist()}
        for fname in fnames:
            rd[fname] = (rng.standard_normal(n_draws) * 0.5).tolist()
        regimes.append(rd)

    artifact = {
        "model_type": "stan_regime_switching",
        "domain": "equities",
        "version": 1,
        "n_draws": n_draws,
        "n_regimes": 2,
        "regime_names": ["risk_on", "risk_off"],
        "feature_names": fnames,
        "regimes": regimes,
        "transition_matrix": [[0.95, 0.05], [0.08, 0.92]],
        "regime_probs": [0.5, 0.5],
        "diagnostics": {"rhat_max": 1.002, "n_divergent": 0},
    }

    path.mkdir(parents=True, exist_ok=True)
    with open(path / "posterior.json", "w") as f:
        json.dump(artifact, f)


# -- Tests -------------------------------------------------------------------


class TestRegimeNames:
    def test_regime_names(self) -> None:
        expert = _make_expert()
        assert expert.regime_names == ["risk_on", "risk_off"]


class TestIsFitted:
    def test_fitted_with_draws(self) -> None:
        expert = _make_expert()
        assert expert.is_fitted

    def test_not_fitted_when_empty(self) -> None:
        expert = EquitiesBayesianExpert()
        assert not expert.is_fitted


class TestPredictSingle:
    def test_output_in_range(self) -> None:
        expert = _make_expert()
        features = {name: 0.0 for name in FEATURE_NAMES}
        prob = expert.predict_single(features, FEATURE_NAMES)
        assert 0.01 <= prob <= 0.99

    def test_nonzero_features_change_prediction(self) -> None:
        expert = _make_expert()
        zero_feat = {name: 0.0 for name in FEATURE_NAMES}
        high_feat = {name: 3.0 for name in FEATURE_NAMES}

        prob_zero = expert.predict_single(zero_feat, FEATURE_NAMES)
        prob_high = expert.predict_single(high_feat, FEATURE_NAMES)
        # Probabilities should differ with different inputs
        assert prob_zero != prob_high

    def test_unfitted_raises(self) -> None:
        expert = EquitiesBayesianExpert()
        with pytest.raises(ValueError, match="has not been loaded"):
            expert.predict_single({"vix": 0.0}, ["vix"])


class TestPredictProba:
    def test_batch_prediction(self) -> None:
        expert = _make_expert()
        X = np.zeros((5, 4))
        probs = expert.predict_proba(X)
        assert probs.shape == (5,)
        assert np.all(probs >= 0.01) and np.all(probs <= 0.99)


class TestCredibleInterval:
    def test_returns_tuple(self) -> None:
        expert = _make_expert()
        features = {name: 0.0 for name in FEATURE_NAMES}
        lower, upper = expert.credible_interval(features, FEATURE_NAMES)
        assert lower <= upper
        assert 0.0 <= lower <= 1.0
        assert 0.0 <= upper <= 1.0

    def test_unfitted_raises(self) -> None:
        expert = EquitiesBayesianExpert()
        with pytest.raises(ValueError, match="has not been loaded"):
            expert.credible_interval({"vix": 0.0}, ["vix"])


class TestOnObservation:
    def test_updates_regime_probs(self) -> None:
        expert = _make_expert()
        initial_probs = expert.regime_probs.copy()

        # Observing outperformance should shift toward risk_on
        expert.on_observation(observed=1.0, predicted=0.6)
        updated_probs = expert.regime_probs

        # risk_on (k=0) expects outperformance, so its probability should increase
        assert updated_probs[0] > initial_probs[0]

    def test_underperformance_shifts_to_risk_off(self) -> None:
        expert = _make_expert()
        initial_probs = expert.regime_probs.copy()

        expert.on_observation(observed=0.0, predicted=0.6)
        updated_probs = expert.regime_probs

        # risk_off (k=1) expects underperformance, so its probability should increase
        assert updated_probs[1] > initial_probs[1]

    def test_noop_when_unfitted(self) -> None:
        expert = EquitiesBayesianExpert()
        # Should not raise
        expert.on_observation(observed=1.0, predicted=0.5)


class TestSaveLoad:
    def test_roundtrip(self, tmp_path) -> None:
        expert = _make_expert()
        save_path = tmp_path / "bayesian"
        expert.save(save_path)

        loaded = EquitiesBayesianExpert.load(save_path)
        assert loaded.is_fitted
        assert loaded.regime_names == ["risk_on", "risk_off"]
        assert loaded.feature_names == FEATURE_NAMES

        # Predictions should match
        features = {name: 0.5 for name in FEATURE_NAMES}
        orig_prob = expert.predict_single(features, FEATURE_NAMES)
        loaded_prob = loaded.predict_single(features, FEATURE_NAMES)
        assert abs(orig_prob - loaded_prob) < 1e-10

    def test_load_from_json(self, tmp_path) -> None:
        bayesian_dir = tmp_path / "bayesian"
        _make_posterior_json(bayesian_dir)

        expert = EquitiesBayesianExpert.load(bayesian_dir)
        assert expert.is_fitted
        assert expert.n_draws == N_DRAWS
        assert expert.domain == "equities"

    def test_load_missing_raises(self, tmp_path) -> None:
        with pytest.raises(FileNotFoundError):
            EquitiesBayesianExpert.load(tmp_path / "nonexistent")

    def test_save_unfitted_raises(self, tmp_path) -> None:
        expert = EquitiesBayesianExpert()
        with pytest.raises(ValueError, match="Cannot save unfitted"):
            expert.save(tmp_path / "bayesian")


class TestDiagnostics:
    def test_diagnostics_preserved_after_load(self, tmp_path) -> None:
        bayesian_dir = tmp_path / "bayesian"
        _make_posterior_json(bayesian_dir)

        expert = EquitiesBayesianExpert.load(bayesian_dir)
        diag = expert.diagnostics
        assert diag["rhat_max"] == 1.002
        assert diag["n_divergent"] == 0
