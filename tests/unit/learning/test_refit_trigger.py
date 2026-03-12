"""Tests for BayesianRefitTrigger — Beta posterior refit recommendations."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.refit_trigger import (
    BayesianRefitTrigger,
    RefitTrigger,
)
from sibyl.learning.settlement_bus import SettlementEvent


def _event(
    domain: str = "nfl",
    predicted_prob: float = 0.65,
    outcome: bool = True,
) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=100,
        side="YES",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


class TestInit:
    def test_default_construction(self):
        trigger = BayesianRefitTrigger(domain="nfl", model_name="nfl_elo")
        assert trigger.domain == "nfl"
        assert trigger.model_name == "nfl_elo"
        assert trigger._n_observations == 0

    def test_initial_posterior_is_prior(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            prior_strength=5.0,
        )
        assert trigger.posterior_mean == 0.5  # 5/(5+5)

    def test_implements_protocol(self):
        trigger = BayesianRefitTrigger(domain="nfl", model_name="nfl_elo")
        assert isinstance(trigger, RefitTrigger)


class TestDomainFiltering:
    def test_ignores_other_domains(self):
        trigger = BayesianRefitTrigger(domain="nfl", model_name="nfl_elo")
        trigger.on_settlement(_event(domain="crypto"))
        assert trigger._n_observations == 0

    def test_processes_matching_domain(self):
        trigger = BayesianRefitTrigger(domain="nfl", model_name="nfl_elo")
        trigger.on_settlement(_event(domain="nfl"))
        assert trigger._n_observations == 1


class TestAccuracyTracking:
    def test_correct_prediction_increments_alpha(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            prior_strength=5.0,
        )
        trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        assert trigger._alpha == 6.0
        assert trigger._beta == 5.0

    def test_incorrect_prediction_increments_beta(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            prior_strength=5.0,
        )
        trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        assert trigger._alpha == 5.0
        assert trigger._beta == 6.0

    def test_posterior_converges_with_data(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            prior_strength=5.0,
        )
        # 60% accuracy over 100 observations
        for _ in range(60):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        for _ in range(40):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        # Posterior should be close to 0.6
        assert abs(trigger.posterior_mean - 0.6) < 0.05


class TestShouldRefit:
    def test_not_triggered_below_min_observations(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            accuracy_threshold=0.55,
            min_observations=30,
        )
        # All wrong but only 5 observations
        for _ in range(5):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        assert not trigger.should_refit()

    def test_triggered_on_low_accuracy(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            accuracy_threshold=0.55,
            min_observations=10,
            prior_strength=2.0,
        )
        # Very poor accuracy
        for _ in range(2):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        for _ in range(18):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        assert trigger.should_refit()

    def test_not_triggered_on_good_accuracy(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            accuracy_threshold=0.52,
            min_observations=10,
            prior_strength=2.0,
        )
        for _ in range(30):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        for _ in range(10):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        assert not trigger.should_refit()

    def test_recommendation_has_correct_fields(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            accuracy_threshold=0.55,
            min_observations=5,
            prior_strength=1.0,
        )
        for _ in range(10):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        rec = trigger.get_recommendation()
        assert rec is not None
        assert rec.domain == "nfl"
        assert rec.model_name == "nfl_elo"
        assert rec.n_observations == 10
        assert "accuracy posterior" in rec.reason

    def test_no_recommendation_when_good(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            accuracy_threshold=0.52,
            min_observations=5,
            prior_strength=2.0,
        )
        for _ in range(20):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        assert trigger.get_recommendation() is None


class TestReset:
    def test_reset_clears_observations(self):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            prior_strength=5.0,
        )
        for _ in range(10):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        trigger.reset()
        assert trigger._n_observations == 0
        assert trigger._alpha == 5.0
        assert trigger._beta == 5.0
        assert trigger.posterior_mean == 0.5


class TestDriftDetectorIntegration:
    def test_triggers_on_drift_detection(self):
        class FakeDrift:
            is_drifting = True

        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            accuracy_threshold=0.30,
            min_observations=5,
            drift_detector=FakeDrift(),
        )
        # Good accuracy but drift detected
        for _ in range(10):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        assert trigger.should_refit()
        rec = trigger.get_recommendation()
        assert "drift" in rec.reason

    def test_no_trigger_without_drift(self):
        class FakeDrift:
            is_drifting = False

        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            accuracy_threshold=0.30,
            min_observations=5,
            drift_detector=FakeDrift(),
        )
        for _ in range(10):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        assert not trigger.should_refit()


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        trigger = BayesianRefitTrigger(
            domain="nfl",
            model_name="nfl_elo",
            accuracy_threshold=0.55,
            min_observations=20,
            prior_strength=3.0,
        )
        for _ in range(15):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        for _ in range(5):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))

        save_path = tmp_path / "refit.json"
        trigger.save(save_path)
        loaded = BayesianRefitTrigger.load(save_path)

        assert loaded.domain == "nfl"
        assert loaded.model_name == "nfl_elo"
        assert loaded._n_observations == 20
        assert loaded._alpha == trigger._alpha
        assert loaded._beta == trigger._beta
        assert abs(loaded.posterior_mean - trigger.posterior_mean) < 1e-10

    def test_save_produces_valid_json(self, tmp_path: Path):
        trigger = BayesianRefitTrigger(domain="nfl", model_name="nfl_elo")
        save_path = tmp_path / "refit.json"
        trigger.save(save_path)
        data = json.loads(save_path.read_text())
        assert data["domain"] == "nfl"
        assert data["model_name"] == "nfl_elo"
