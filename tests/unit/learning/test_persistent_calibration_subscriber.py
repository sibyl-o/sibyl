"""Tests for PersistentCalibrationSubscriber — closes the online
recalibration loop that was scaffolding pre-2026-04-23."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.learning.persistent_calibration_subscriber import (
    PersistentCalibrationSubscriber,
)
from sibyl.learning.settlement_bus import SettlementEvent


def _make_event(domain: str, predicted: float = 0.7, outcome: bool = True) -> SettlementEvent:
    return SettlementEvent(
        contract_id="X1",
        predicted_prob=predicted,
        outcome=outcome,
        realized_pnl_cents=100,
        side="YES",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


def _mk_plugin(has_tracker_attr: bool = True):
    """Make a plugin whose get_model() returns a model with or without
    the calibration_tracker attribute."""
    plugin = MagicMock()
    model = MagicMock(spec=["calibration_tracker"] if has_tracker_attr else [])
    if has_tracker_attr:
        model.calibration_tracker = None
    plugin.get_model.return_value = model
    return plugin, model


class TestPersistentCalibrationSubscriber:
    def test_initializes_tracker_lazily_on_first_event(self, tmp_path: Path):
        plugin, model = _mk_plugin()
        sub = PersistentCalibrationSubscriber(
            plugin_by_domain={"crypto": plugin},
            data_dir=tmp_path,
        )
        # Prior state: attribute exists but is None (model init default).
        # The subscriber pre-populates it during construction.
        assert isinstance(model.calibration_tracker, BayesianCalibrationTracker)

        sub.on_settlement(_make_event("crypto", predicted=0.72, outcome=True))
        assert model.calibration_tracker.n_updates == 1

    def test_ignores_event_for_unknown_domain(self, tmp_path: Path):
        plugin, model = _mk_plugin()
        sub = PersistentCalibrationSubscriber(
            plugin_by_domain={"crypto": plugin},
            data_dir=tmp_path,
        )
        sub.on_settlement(_make_event("nfl"))
        # Crypto tracker should remain at 0 updates.
        assert model.calibration_tracker.n_updates == 0

    def test_persists_to_disk_after_settlement(self, tmp_path: Path):
        plugin, model = _mk_plugin()
        sub = PersistentCalibrationSubscriber(
            plugin_by_domain={"nfl": plugin},
            data_dir=tmp_path,
        )
        sub.on_settlement(_make_event("nfl", predicted=0.65, outcome=True))
        path = tmp_path / "calibration" / "nfl.json"
        assert path.exists(), "tracker state should persist after on_settlement"
        restored = BayesianCalibrationTracker.load(path)
        assert restored.n_updates == 1

    def test_restores_tracker_from_disk_on_init(self, tmp_path: Path):
        # Write a tracker with prior state and point the subscriber at it.
        priors = BayesianCalibrationTracker()
        priors.on_settlement(_make_event("mlb", predicted=0.5, outcome=True))
        priors.on_settlement(_make_event("mlb", predicted=0.5, outcome=False))
        (tmp_path / "calibration").mkdir()
        priors.save(tmp_path / "calibration" / "mlb.json")

        plugin, model = _mk_plugin()
        PersistentCalibrationSubscriber(
            plugin_by_domain={"mlb": plugin},
            data_dir=tmp_path,
        )
        # Loaded tracker should have the 2 prior updates, not start fresh.
        assert model.calibration_tracker.n_updates == 2

    def test_skips_domains_whose_model_lacks_tracker_attr(self, tmp_path: Path):
        plugin, model = _mk_plugin(has_tracker_attr=False)
        sub = PersistentCalibrationSubscriber(
            plugin_by_domain={"weather": plugin},
            data_dir=tmp_path,
        )
        # Must not raise, must not create a disk file for this domain.
        sub.on_settlement(_make_event("weather"))
        assert not (tmp_path / "calibration" / "weather.json").exists()
