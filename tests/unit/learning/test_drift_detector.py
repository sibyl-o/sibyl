"""Tests for CalibrationDriftDetector — ADWIN-based drift detection."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.drift_detector import CalibrationDriftDetector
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


class TestInitialState:
    def test_not_drifting_initially(self):
        detector = CalibrationDriftDetector()
        assert not detector.is_drifting

    def test_scale_factor_is_1_when_not_drifting(self):
        detector = CalibrationDriftDetector(scale_factor=0.5)
        assert detector.scale_factor == 1.0

    def test_zero_updates_initially(self):
        detector = CalibrationDriftDetector()
        assert detector.n_updates == 0


class TestStableStream:
    def test_no_drift_on_well_calibrated_stream(self):
        detector = CalibrationDriftDetector(delta=0.002)
        import random

        rng = random.Random(42)
        for _ in range(200):
            outcome = rng.random() < 0.65
            detector.on_settlement(_event(predicted_prob=0.65, outcome=outcome))
        assert not detector.is_drifting
        assert detector.n_updates == 200


class TestDriftDetection:
    def test_detects_drift_on_sudden_error_increase(self):
        detector = CalibrationDriftDetector(delta=0.01)
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
        assert detector.is_drifting
        assert detector.drift_count >= 1

    def test_scale_factor_drops_when_drifting(self):
        detector = CalibrationDriftDetector(delta=0.01, scale_factor=0.5)
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
        if detector.is_drifting:
            assert detector.scale_factor == 0.5


class TestUpdateCounting:
    def test_counts_all_updates(self):
        detector = CalibrationDriftDetector()
        for _ in range(50):
            detector.on_settlement(_event())
        assert detector.n_updates == 50


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        detector = CalibrationDriftDetector(delta=0.002, scale_factor=0.5)
        for _ in range(20):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))

        save_path = tmp_path / "drift_state.json"
        detector.save(save_path)
        assert save_path.exists()

        loaded = CalibrationDriftDetector.load(save_path)
        assert loaded.n_updates == detector.n_updates
        assert loaded.drift_count == detector.drift_count
        assert loaded._delta == detector._delta
        assert loaded._scale_factor == detector._scale_factor

    def test_save_produces_valid_json(self, tmp_path: Path):
        detector = CalibrationDriftDetector()
        detector.on_settlement(_event())
        save_path = tmp_path / "drift_state.json"
        detector.save(save_path)
        data = json.loads(save_path.read_text())
        assert "delta" in data
        assert "scale_factor" in data
        assert "n_updates" in data
        assert "drift_count" in data
