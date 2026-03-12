"""Tests for Crypto Bayesian expert."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.bayesian_expert import BayesianExpert


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# Subset of crypto features that a Bayesian logistic would use
_CRYPTO_FEATURES = [
    "log_return_1d",
    "volatility_20d",
    "rsi_14",
    "momentum_7d",
    "volume_ratio",
    "fear_greed",
    "yield_curve",
    "btc_dominance",
]


def _make_crypto_expert(
    n_draws: int = 100,
    seed: int = 42,
) -> BayesianExpert:
    """Create a BayesianExpert with crypto-domain synthetic draws."""
    rng = np.random.default_rng(seed)
    n_features = len(_CRYPTO_FEATURES)

    return BayesianExpert(
        model_type="brms_logistic",
        domain="crypto",
        n_draws=n_draws,
        feature_names=_CRYPTO_FEATURES,
        intercept_draws=rng.normal(0, 0.3, size=n_draws),
        coef_draws=rng.normal(0, 0.8, size=(n_draws, n_features)),
        diagnostics={"rhat_max": 1.01, "ess_bulk_min": 700},
    )


def _make_features() -> dict[str, float]:
    return {
        "log_return_1d": 0.02,
        "volatility_20d": 0.45,
        "rsi_14": 55.0,
        "momentum_7d": 0.05,
        "volume_ratio": 1.2,
        "fear_greed": 65.0,
        "yield_curve": 0.5,
        "btc_dominance": 0.52,
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestCryptoBayesianPredict:
    def test_predict_returns_probability(self):
        expert = _make_crypto_expert()
        prob = expert.predict_single(_make_features(), _CRYPTO_FEATURES)
        assert 0.0 <= prob <= 1.0

    def test_predict_batch(self):
        expert = _make_crypto_expert()
        X = np.random.default_rng(42).normal(0, 1, size=(5, len(_CRYPTO_FEATURES)))
        probs = expert.predict_proba(X)
        assert probs.shape == (5,)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)

    def test_no_random_effects(self):
        """Crypto has no team-level random effects."""
        expert = _make_crypto_expert()
        assert len(expert.random_effects) == 0


class TestCryptoUncertainty:
    def test_credible_interval_bounds(self):
        expert = _make_crypto_expert()
        lo, hi = expert.credible_interval(_make_features(), _CRYPTO_FEATURES)
        assert 0.0 <= lo <= hi <= 1.0

    def test_credible_interval_width_positive(self):
        expert = _make_crypto_expert()
        lo, hi = expert.credible_interval(_make_features(), _CRYPTO_FEATURES)
        assert hi - lo > 0.0

    def test_uncertainty_for_kelly_scaling(self):
        """CI width can be used as uncertainty signal for Kelly sizing."""
        expert = _make_crypto_expert()
        features = _make_features()
        lo, hi = expert.credible_interval(features, _CRYPTO_FEATURES)
        ci_width = hi - lo

        # CI width should be positive and at most 1
        assert 0.0 < ci_width <= 1.0

        # Wider CI → less confident → should scale Kelly down
        # This is just testing the interface — actual Kelly scaling is elsewhere
        confidence = max(0.0, 1.0 - ci_width)
        assert 0.0 <= confidence < 1.0


class TestCryptoPersistence:
    def test_save_load_roundtrip(self, tmp_path: Path):
        expert = _make_crypto_expert(n_draws=30)
        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")

        assert loaded.is_fitted
        assert loaded.domain == "crypto"
        assert loaded.model_type == "brms_logistic"

    def test_save_load_predictions_match(self, tmp_path: Path):
        expert = _make_crypto_expert()
        features = _make_features()
        p_before = expert.predict_single(features, _CRYPTO_FEATURES)

        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")
        p_after = loaded.predict_single(features, _CRYPTO_FEATURES)

        np.testing.assert_almost_equal(p_before, p_after, decimal=10)
