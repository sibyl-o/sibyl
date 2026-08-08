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


class TestFromObservations:
    def test_builds_tracker_matching_empirical_rate(self):
        # Bucket [0.6,0.7): 100 obs, 30% positive → adjusted_prob ≈ 0.30, not 0.65.
        probs = [0.65] * 100
        labels = [1] * 30 + [0] * 70
        t = BayesianCalibrationTracker.from_observations(probs, labels, min_observations=10)
        assert t.n_updates == 100
        adj = t.adjusted_prob(0.65)
        assert 0.27 < adj < 0.34  # posterior mean near the 0.30 empirical rate

    def test_sparse_bucket_returns_raw(self):
        # Only 3 obs in the bucket (< min_observations) → returns raw unchanged.
        t = BayesianCalibrationTracker.from_observations([0.65] * 3, [1, 0, 1], min_observations=10)
        assert t.adjusted_prob(0.65) == 0.65

    def test_length_mismatch_raises(self):
        import pytest

        with pytest.raises(ValueError):
            BayesianCalibrationTracker.from_observations([0.5, 0.6], [1])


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


class TestYesSpaceBuckets:
    """#1682 — a NO trade's evidence must land in the YES-space bucket.

    Raw pairing put a winning NO trade (P(NO)=0.8, NO settles) in the 0.8
    bucket as a MISS (outcome False -> beta), teaching the recalibration
    layer that confident predictions fail — live corrupted evidence on every
    NO trade, feeding adjusted_prob back into decisioning.
    """

    def test_no_trade_evidence_lands_in_yes_space_bucket(self) -> None:
        from datetime import UTC, datetime

        from sibyl.learning.settlement_bus import SettlementEvent

        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=0.0, min_observations=0)
        tracker.on_settlement(
            SettlementEvent(
                contract_id="T-NO",
                predicted_prob=0.8,  # P(NO)
                outcome=False,  # contract settled NO -> the trade WON
                realized_pnl_cents=100,
                side="no",
                domain="nfl",
                settled_at=datetime.now(UTC),
            )
        )
        # YES-space: p_yes = 1-0.8, outcome False -> beta in p_yes's bucket.
        # Computed from the same expression the code evaluates (1.0 - 0.8 is
        # 0.19999…, one bucket below a literal 0.2 — float boundary).
        low_bucket = tracker._bucket_for(1.0 - 0.8)
        high_bucket = tracker._bucket_for(0.8)
        assert tracker.buckets[low_bucket]["beta"] >= 1.0
        # The 0.8 bucket must be untouched (raw pairing put the miss THERE).
        assert tracker.buckets[high_bucket]["beta"] == 0.0

    def test_side_unknown_is_skipped(self) -> None:
        from datetime import UTC, datetime

        from sibyl.learning.settlement_bus import SettlementEvent

        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=0.0, min_observations=0)
        tracker.on_settlement(
            SettlementEvent(
                contract_id="T-U",
                predicted_prob=0.8,
                outcome=False,
                realized_pnl_cents=0,
                side="no",
                domain="nfl",
                settled_at=datetime.now(UTC),
                side_known=False,
            )
        )
        assert tracker.n_updates == 0
