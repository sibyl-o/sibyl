"""Tests for ManipulationDetector — composite manipulation detection.

Covers:
- ManipulationConfig defaults and overrides
- Individual sub-detectors: wash trade, spoofing, concentration
- Composite alert triggering (2-of-3 pattern)
- Min-trades gate
- Edge cases (no IDs, empty data, single participant)
"""

from __future__ import annotations

import pytest

from sibyl.monitoring.manipulation_detector import (
    ManipulationAlert,
    ManipulationConfig,
    ManipulationDetector,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestManipulationConfig:
    def test_defaults(self) -> None:
        cfg = ManipulationConfig()
        assert cfg.wash_trade_window == 50
        assert cfg.wash_trade_threshold == 0.3
        assert cfg.spoof_cancel_ratio == 0.8
        assert cfg.spoof_window == 100
        assert cfg.concentration_threshold == 0.6
        assert cfg.min_trades == 20

    def test_custom_values(self) -> None:
        cfg = ManipulationConfig(
            wash_trade_window=100,
            wash_trade_threshold=0.5,
            spoof_cancel_ratio=0.9,
            min_trades=10,
        )
        assert cfg.wash_trade_window == 100
        assert cfg.wash_trade_threshold == 0.5
        assert cfg.spoof_cancel_ratio == 0.9
        assert cfg.min_trades == 10

    def test_frozen(self) -> None:
        cfg = ManipulationConfig()
        with pytest.raises(AttributeError):
            cfg.min_trades = 5  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Wash trade sub-detector
# ---------------------------------------------------------------------------


class TestWashTrade:
    def _make_detector(self, **kwargs) -> ManipulationDetector:
        return ManipulationDetector(ManipulationConfig(min_trades=1, **kwargs))

    def test_no_round_trips_zero_score(self) -> None:
        """Different participants on each side → no wash trading."""
        det = self._make_detector()
        det.update_trade(50, 10, "yes", participant_id="A")
        det.update_trade(50, 10, "no", participant_id="B")
        assert det._wash_trade_score() == 0.0

    def test_round_trip_detected(self) -> None:
        """Same participant on both sides → wash volume."""
        det = self._make_detector()
        det.update_trade(50, 10, "yes", participant_id="A")
        det.update_trade(50, 10, "no", participant_id="A")
        # min(10, 10) / 20 = 0.5
        assert det._wash_trade_score() == pytest.approx(0.5)

    def test_partial_round_trip(self) -> None:
        """Asymmetric volumes: only the min counts."""
        det = self._make_detector()
        det.update_trade(50, 20, "yes", participant_id="A")
        det.update_trade(50, 5, "no", participant_id="A")
        # min(20, 5) / 25 = 0.2
        assert det._wash_trade_score() == pytest.approx(0.2)

    def test_no_participant_ids_zero(self) -> None:
        """Without participant IDs, wash score is always 0."""
        det = self._make_detector()
        det.update_trade(50, 10, "yes")
        det.update_trade(50, 10, "no")
        assert det._wash_trade_score() == 0.0


# ---------------------------------------------------------------------------
# Spoofing sub-detector
# ---------------------------------------------------------------------------


class TestSpoofing:
    def _make_detector(self, **kwargs) -> ManipulationDetector:
        return ManipulationDetector(ManipulationConfig(min_trades=1, **kwargs))

    def test_no_cancels_zero_score(self) -> None:
        det = self._make_detector()
        det.update_order_event("submit", 50, 10)
        det.update_order_event("fill", 50, 10)
        assert det._spoof_score() == 0.0

    def test_high_cancel_ratio(self) -> None:
        det = self._make_detector()
        for _ in range(10):
            det.update_order_event("submit", 50, 10)
        for _ in range(9):
            det.update_order_event("cancel", 50, 10)
        # 9/10 = 0.9
        assert det._spoof_score() == pytest.approx(0.9)

    def test_all_cancels(self) -> None:
        det = self._make_detector()
        for _ in range(5):
            det.update_order_event("submit", 50, 10)
            det.update_order_event("cancel", 50, 10)
        # 5/5 = 1.0
        assert det._spoof_score() == pytest.approx(1.0)

    def test_no_events_zero(self) -> None:
        det = self._make_detector()
        assert det._spoof_score() == 0.0

    def test_no_submits_zero(self) -> None:
        """Cancel events without any submit → 0 (avoid div-by-zero)."""
        det = self._make_detector()
        det.update_order_event("cancel", 50, 10)
        assert det._spoof_score() == 0.0


# ---------------------------------------------------------------------------
# Concentration sub-detector
# ---------------------------------------------------------------------------


class TestConcentration:
    def _make_detector(self, **kwargs) -> ManipulationDetector:
        return ManipulationDetector(ManipulationConfig(min_trades=1, **kwargs))

    def test_single_participant_hhi_one(self) -> None:
        """Single participant → HHI = 1.0."""
        det = self._make_detector()
        det.update_trade(50, 100, "yes", participant_id="A")
        assert det._concentration_score() == pytest.approx(1.0)

    def test_two_equal_participants(self) -> None:
        """Two equal participants → HHI = 0.5."""
        det = self._make_detector()
        det.update_trade(50, 50, "yes", participant_id="A")
        det.update_trade(50, 50, "yes", participant_id="B")
        assert det._concentration_score() == pytest.approx(0.5)

    def test_many_participants_low_hhi(self) -> None:
        """Many equal participants → HHI ≈ 1/N."""
        det = self._make_detector()
        for i in range(10):
            det.update_trade(50, 10, "yes", participant_id=f"P{i}")
        assert det._concentration_score() == pytest.approx(0.1)

    def test_no_ids_zero(self) -> None:
        det = self._make_detector()
        det.update_trade(50, 10, "yes")
        assert det._concentration_score() == 0.0


# ---------------------------------------------------------------------------
# Composite check
# ---------------------------------------------------------------------------


class TestCompositeCheck:
    def test_below_min_trades_returns_none(self) -> None:
        """Below min_trades → no alert regardless of signals."""
        det = ManipulationDetector(ManipulationConfig(min_trades=20))
        # Only 5 trades
        for _ in range(5):
            det.update_trade(50, 10, "yes", participant_id="A")
        assert det.check() is None

    def test_no_signals_returns_none(self) -> None:
        """Clean data → no alert."""
        det = ManipulationDetector(ManipulationConfig(min_trades=5))
        for i in range(10):
            det.update_trade(50, 10, "yes", participant_id=f"P{i}")
        alert = det.check()
        assert alert is None

    def test_single_signal_warning(self) -> None:
        """One signal → warning severity."""
        det = ManipulationDetector(
            ManipulationConfig(
                min_trades=2,
                concentration_threshold=0.5,
            )
        )
        # All volume from one participant → HHI = 1.0 > 0.5
        det.update_trade(50, 10, "yes", participant_id="A")
        det.update_trade(50, 10, "yes", participant_id="A")
        alert = det.check()
        assert alert is not None
        assert alert.severity == "warning"
        assert alert.alert_type == "concentration"

    def test_two_signals_critical(self) -> None:
        """Two signals → critical severity."""
        det = ManipulationDetector(
            ManipulationConfig(
                min_trades=2,
                wash_trade_threshold=0.3,
                concentration_threshold=0.5,
            )
        )
        # Same participant both sides (wash) AND all volume from one participant (concentration)
        det.update_trade(50, 10, "yes", participant_id="A")
        det.update_trade(50, 10, "no", participant_id="A")
        alert = det.check()
        assert alert is not None
        assert alert.severity == "critical"
        assert alert.alert_type == "composite"
        assert "wash_trade" in alert.details["signals_active"]
        assert "concentration" in alert.details["signals_active"]

    def test_all_three_signals_critical(self) -> None:
        """All 3 signals → critical with score."""
        det = ManipulationDetector(
            ManipulationConfig(
                min_trades=2,
                wash_trade_threshold=0.3,
                spoof_cancel_ratio=0.5,
                concentration_threshold=0.5,
            )
        )
        # Wash + concentration: one participant both sides
        det.update_trade(50, 10, "yes", participant_id="A")
        det.update_trade(50, 10, "no", participant_id="A")
        # Spoofing: high cancel ratio
        for _ in range(10):
            det.update_order_event("submit", 50, 10)
            det.update_order_event("cancel", 50, 10)

        alert = det.check()
        assert alert is not None
        assert alert.severity == "critical"
        assert len(alert.details["signals_active"]) == 3
        assert 0.0 < alert.score <= 1.0

    def test_alert_details_populated(self) -> None:
        """Alert should include all sub-scores in details."""
        det = ManipulationDetector(
            ManipulationConfig(min_trades=2, concentration_threshold=0.5)
        )
        det.update_trade(50, 10, "yes", participant_id="A")
        det.update_trade(50, 10, "yes", participant_id="A")
        alert = det.check()
        assert alert is not None
        assert "wash_trade_score" in alert.details
        assert "spoof_score" in alert.details
        assert "concentration_score" in alert.details


# ---------------------------------------------------------------------------
# ManipulationAlert
# ---------------------------------------------------------------------------


class TestManipulationAlert:
    def test_frozen(self) -> None:
        alert = ManipulationAlert(
            alert_type="wash_trade",
            severity="warning",
            score=0.5,
            details={},
        )
        with pytest.raises(AttributeError):
            alert.severity = "critical"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_empty_detector_check(self) -> None:
        """Fresh detector with no data → None."""
        det = ManipulationDetector()
        assert det.check() is None

    def test_config_property(self) -> None:
        cfg = ManipulationConfig(min_trades=10)
        det = ManipulationDetector(cfg)
        assert det.config is cfg

    def test_window_eviction(self) -> None:
        """Trades older than window should be evicted."""
        det = ManipulationDetector(
            ManipulationConfig(wash_trade_window=5, min_trades=1)
        )
        # Fill window with clean trades
        for i in range(10):
            det.update_trade(50, 10, "yes", participant_id=f"P{i}")
        # Only last 5 trades in window, all different participants
        assert det._wash_trade_score() == 0.0
