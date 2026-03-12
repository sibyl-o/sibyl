"""Tests for BayesianCalibrationTracker — per-bucket Beta posteriors."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.learning.settlement_bus import SettlementEvent


def _event(predicted_prob: float = 0.65, outcome: bool = True) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=500,
        side="YES",
        domain="crypto",
        settled_at=datetime.now(UTC),
    )


class TestBetaUpdates:
    def test_initial_state_is_uniform_prior(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=2.0)
        assert tracker.n_updates == 0
        for i in range(10):
            assert tracker.buckets[i]["alpha"] == 2.0
            assert tracker.buckets[i]["beta"] == 2.0

    def test_positive_outcome_increments_alpha(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=2.0)
        tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        bucket_6 = tracker.buckets[6]
        assert bucket_6["alpha"] == 3.0
        assert bucket_6["beta"] == 2.0

    def test_negative_outcome_increments_beta(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=2.0)
        tracker.on_settlement(_event(predicted_prob=0.65, outcome=False))
        bucket_6 = tracker.buckets[6]
        assert bucket_6["alpha"] == 2.0
        assert bucket_6["beta"] == 3.0

    def test_update_count_tracks_settlements(self):
        tracker = BayesianCalibrationTracker()
        tracker.on_settlement(_event())
        tracker.on_settlement(_event())
        tracker.on_settlement(_event())
        assert tracker.n_updates == 3

    def test_prob_1_0_maps_to_last_bucket(self):
        tracker = BayesianCalibrationTracker(n_buckets=10)
        tracker.on_settlement(_event(predicted_prob=1.0, outcome=True))
        assert tracker.buckets[9]["alpha"] == 3.0

    def test_prob_0_0_maps_to_first_bucket(self):
        tracker = BayesianCalibrationTracker(n_buckets=10)
        tracker.on_settlement(_event(predicted_prob=0.0, outcome=False))
        assert tracker.buckets[0]["beta"] == 3.0


class TestAdjustedProb:
    def test_returns_raw_prob_when_insufficient_observations(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, min_observations=10)
        for _ in range(5):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        assert tracker.adjusted_prob(0.65) == 0.65

    def test_returns_posterior_mean_when_sufficient_observations(self):
        tracker = BayesianCalibrationTracker(
            n_buckets=10,
            prior_strength=2.0,
            min_observations=10,
        )
        for _ in range(8):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(4):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=False))
        adjusted = tracker.adjusted_prob(0.65)
        assert abs(adjusted - 0.625) < 1e-6

    def test_well_calibrated_model_preserves_probs(self):
        tracker = BayesianCalibrationTracker(
            n_buckets=10,
            prior_strength=2.0,
            min_observations=10,
        )
        for _ in range(65):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(35):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=False))
        adjusted = tracker.adjusted_prob(0.65)
        assert abs(adjusted - 0.65) < 0.02


class TestECE:
    def test_ece_is_zero_for_perfect_calibration(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=0.0)
        for _ in range(25):
            tracker.on_settlement(_event(predicted_prob=0.55, outcome=True))
            tracker.on_settlement(_event(predicted_prob=0.55, outcome=False))
        ece = tracker.ece()
        assert ece < 0.05 + 1e-9

    def test_ece_increases_with_miscalibration(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=0.0)
        for _ in range(50):
            tracker.on_settlement(_event(predicted_prob=0.95, outcome=True))
            tracker.on_settlement(_event(predicted_prob=0.95, outcome=False))
        ece = tracker.ece()
        assert ece > 0.2


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=2.0)
        for _ in range(15):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(5):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=False))

        save_path = tmp_path / "calibration_state.json"
        tracker.save(save_path)
        assert save_path.exists()

        loaded = BayesianCalibrationTracker.load(save_path)
        assert loaded.n_updates == tracker.n_updates
        assert loaded.buckets[6]["alpha"] == tracker.buckets[6]["alpha"]
        assert loaded.buckets[6]["beta"] == tracker.buckets[6]["beta"]
        assert loaded.adjusted_prob(0.65) == tracker.adjusted_prob(0.65)

    def test_save_produces_valid_json(self, tmp_path: Path):
        tracker = BayesianCalibrationTracker()
        tracker.on_settlement(_event())
        save_path = tmp_path / "calibration_state.json"
        tracker.save(save_path)
        data = json.loads(save_path.read_text())
        assert "buckets" in data
        assert "n_updates" in data
        assert "n_buckets" in data
