"""Tests for BayesianUpdateSubscriber and improved on_observation()."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert
from sibyl.domains.economics.bayesian_update_subscriber import (
    BayesianUpdateSubscriber,
)
from sibyl.learning.settlement_bus import SettlementEvent


def _make_distributional_expert(
    n_features: int = 3,
    n_draws: int = 100,
) -> EconomicsBayesianExpert:
    """Create a distributional expert with controlled coefficients."""
    rng = np.random.RandomState(42)
    feature_names = [f"f{i}" for i in range(n_features)]
    regime_coef_draws = [rng.randn(n_draws, n_features) * 0.1 for _ in range(2)]
    regime_intercept_draws = [rng.randn(n_draws) * 0.1 for _ in range(2)]
    # Regime 0 has a positive intercept shift, regime 1 negative
    regime_intercept_draws[0] += 1.0
    regime_intercept_draws[1] -= 1.0

    transition_matrix = np.array([[0.95, 0.05], [0.05, 0.95]])

    return EconomicsBayesianExpert(
        model_type="stan_regime_switching_distributional",
        domain="economics",
        n_draws=n_draws,
        feature_names=feature_names,
        regime_coef_draws=regime_coef_draws,
        regime_intercept_draws=regime_intercept_draws,
        transition_matrix=transition_matrix,
        regime_sigma_coef_draws=[np.zeros((n_draws, n_features)) for _ in range(2)],
        regime_sigma_intercept_draws=[rng.randn(n_draws) * 0.1 - 1.0 for _ in range(2)],
        is_distributional=True,
    )


class TestOnObservationWithFeatures:
    """Test the improved on_observation with features/threshold/direction."""

    def test_distributional_update_shifts_regime_probs(self):
        expert = _make_distributional_expert()
        initial = expert.regime_probs.copy()

        # Threshold=0.0 is between regime means (+1.0 and -1.0),
        # giving differentiated likelihoods per regime.
        features = {"f0": 0.0, "f1": 0.0, "f2": 0.0}
        expert.on_observation(
            observed=1.0,
            predicted=0.5,
            features=features,
            indicator="GDP",
            threshold=0.0,
            direction="above",
        )
        updated = expert.regime_probs
        assert not np.allclose(initial, updated)
        assert abs(updated.sum() - 1.0) < 1e-6

    def test_distributional_update_consistency(self):
        """Multiple observations in same direction should reinforce."""
        expert = _make_distributional_expert()
        features = {"f0": 0.0, "f1": 0.0, "f2": 0.0}

        for _ in range(5):
            expert.on_observation(
                observed=1.0,
                predicted=0.6,
                features=features,
                indicator="GDP",
                threshold=0.0,
                direction="above",
            )

        # After 5 consistent observations, one regime should dominate
        probs = expert.regime_probs
        assert max(probs) > 0.6

    def test_fallback_without_features(self):
        """Without features, falls back to prediction-based proxy."""
        expert = _make_distributional_expert()
        initial = expert.regime_probs.copy()

        expert.on_observation(observed=1.0, predicted=0.7)
        updated = expert.regime_probs
        assert not np.allclose(initial, updated)
        assert abs(updated.sum() - 1.0) < 1e-6

    def test_fallback_without_threshold(self):
        """With features but no threshold, uses fallback."""
        expert = _make_distributional_expert()
        initial = expert.regime_probs.copy()

        expert.on_observation(
            observed=1.0,
            predicted=0.6,
            features={"f0": 1.0, "f1": 0.0, "f2": 0.0},
            indicator="RATE_CUTS",
        )
        updated = expert.regime_probs
        assert not np.allclose(initial, updated)

    def test_below_direction(self):
        expert = _make_distributional_expert()
        features = {"f0": 0.0, "f1": 0.0, "f2": 0.0}

        expert.on_observation(
            observed=1.0,
            predicted=0.5,
            features=features,
            indicator="GDP",
            threshold=3.0,
            direction="below",
        )
        probs = expert.regime_probs
        assert abs(probs.sum() - 1.0) < 1e-6


class TestBayesianUpdateSubscriber:
    """Test the SettlementBus subscriber integration."""

    def _make_mock_plugin(self):
        """Create a minimal mock plugin."""
        from sibyl.domains.economics.parser import EconomicsContractParser

        class MockPlugin:
            def __init__(self):
                self._parser = EconomicsContractParser()

            def get_parser(self):
                return self._parser

        return MockPlugin()

    def _make_mock_model(self, features=None):
        """Create a minimal mock model with optional cached features."""

        class MockModel:
            def __init__(self, cached_features):
                self._cached = cached_features

            def get_cached_features(self, contract_id):
                return self._cached

        return MockModel(features)

    def test_subscriber_updates_regime_probs(self):
        expert = _make_distributional_expert()
        plugin = self._make_mock_plugin()
        features = {"f0": 0.5, "f1": -0.3, "f2": 1.0}
        model = self._make_mock_model(features)

        sub = BayesianUpdateSubscriber(
            plugin=plugin,
            model=model,
            expert=expert,
        )

        initial = expert.regime_probs.copy()

        # Threshold=0.0 is between regime means for differentiated likelihoods
        event = SettlementEvent(
            contract_id="KXGDP-26Q1-T0.0",
            predicted_prob=0.6,
            outcome=True,
            realized_pnl_cents=50,
            side="buy",
            domain="economics",
            settled_at=datetime.now(UTC),
        )
        sub.on_settlement(event)

        assert not np.allclose(initial, expert.regime_probs)

    def test_subscriber_ignores_non_economics(self):
        expert = _make_distributional_expert()
        plugin = self._make_mock_plugin()
        model = self._make_mock_model(None)

        sub = BayesianUpdateSubscriber(
            plugin=plugin,
            model=model,
            expert=expert,
        )

        initial = expert.regime_probs.copy()
        event = SettlementEvent(
            contract_id="SOME-NFL-CONTRACT",
            predicted_prob=0.5,
            outcome=True,
            realized_pnl_cents=10,
            side="buy",
            domain="nfl",
            settled_at=datetime.now(UTC),
        )
        sub.on_settlement(event)
        assert np.allclose(initial, expert.regime_probs)

    def test_subscriber_handles_no_cached_features(self):
        """Falls back gracefully when no features cached."""
        expert = _make_distributional_expert()
        plugin = self._make_mock_plugin()
        model = self._make_mock_model(None)

        sub = BayesianUpdateSubscriber(
            plugin=plugin,
            model=model,
            expert=expert,
        )

        initial = expert.regime_probs.copy()
        event = SettlementEvent(
            contract_id="KXGDP-26Q1-T0.0",
            predicted_prob=0.6,
            outcome=False,
            realized_pnl_cents=-30,
            side="buy",
            domain="economics",
            settled_at=datetime.now(UTC),
        )
        sub.on_settlement(event)
        # Should still update via fallback
        assert not np.allclose(initial, expert.regime_probs)

    def test_subscriber_handles_unfitted_expert(self):
        """No crash when expert isn't fitted."""
        expert = EconomicsBayesianExpert(
            model_type="test",
            domain="economics",
        )
        plugin = self._make_mock_plugin()
        model = self._make_mock_model(None)

        sub = BayesianUpdateSubscriber(
            plugin=plugin,
            model=model,
            expert=expert,
        )

        event = SettlementEvent(
            contract_id="KXGDP-26Q1-T0.0",
            predicted_prob=0.5,
            outcome=True,
            realized_pnl_cents=0,
            side="buy",
            domain="economics",
            settled_at=datetime.now(UTC),
        )
        sub.on_settlement(event)  # Should not raise

    @pytest.mark.parametrize("side,predicted", [("yes", 0.2), ("no", 0.8)])
    def test_same_yes_forecast_has_same_posterior_for_either_trade_side(self, side, predicted):
        """A NO position's confidence must be flipped before pairing with a YES outcome."""
        expert = _make_distributional_expert()
        sub = BayesianUpdateSubscriber(
            plugin=self._make_mock_plugin(),
            model=self._make_mock_model(None),
            expert=expert,
        )
        event = SettlementEvent(
            contract_id="KXGDP-26Q1-T0.3",
            predicted_prob=predicted,
            outcome=True,
            realized_pnl_cents=0,
            side=side,
            domain="economics",
            settled_at=datetime.now(UTC),
        )
        sub.on_settlement(event)
        assert expert.regime_probs.tolist() == pytest.approx([0.2, 0.8])

    def test_unknown_probability_side_preserves_posterior(self):
        expert = _make_distributional_expert()
        initial = expert.regime_probs.copy()
        sub = BayesianUpdateSubscriber(
            plugin=self._make_mock_plugin(),
            model=self._make_mock_model(None),
            expert=expert,
        )
        event = SettlementEvent(
            contract_id="KXGDP-26Q1-T0.3",
            predicted_prob=0.8,
            outcome=True,
            realized_pnl_cents=0,
            side="no",
            side_known=False,
            domain="economics",
            settled_at=datetime.now(UTC),
        )
        sub.on_settlement(event)
        np.testing.assert_array_equal(expert.regime_probs, initial)


class TestPredictionCache:
    """Test the feature caching in EconomicsPredictionModel."""

    def test_cache_and_retrieve(self):
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir="")
        features = {"f0": 1.0, "f1": 2.0}
        model.cache_features("KXCPI-26MAR", features)

        cached = model.get_cached_features("KXCPI-26MAR")
        assert cached == features

    def test_cache_miss(self):
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir="")
        assert model.get_cached_features("NONEXISTENT") is None
