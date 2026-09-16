"""Tests for DriftGate risk layer — scales positions when drift detected."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.learning.pg_event_bus import _deserialize_settlement, _serialize_settlement
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import Side
from sibyl.monitoring.alert_manager import AlertLevel
from sibyl.research.queue import VALID_KINDS
from sibyl.risk.drift_gate import DriftGate
from sibyl.trading.signal import Signal


class _FakeQueue:
    """ResearchQueue double that enforces the REAL VALID_KINDS, so a wrong
    ``kind`` (the original #1079 bug) surfaces as a test failure instead of a
    silently-swallowed no-op."""

    def __init__(self) -> None:
        self.enqueued: list[dict] = []

    def list_tickets(self, *, kind=None, status=None, limit=50):
        return []

    def enqueue(self, kind, payload, *, priority=5, caused_by_lesson_id=None):
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r}")
        self.enqueued.append({"kind": kind, "payload": payload, "priority": priority})
        return len(self.enqueued)


def _signal() -> Signal:
    return Signal(
        contract_id="TEST-01",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
    )


class TestNoDrift:
    def test_no_side_mix_cannot_reduce_sizing_or_enqueue_retrain(self):
        """The bus wire's side-relative confidence must stay coherent at the gate."""
        detector = CalibrationDriftDetector(delta=0.01)
        bus = SettlementBus()
        bus.subscribe(detector)
        queue = _FakeQueue()
        gate = DriftGate(detector=detector, research_queue=queue)

        for i in range(200):
            event = SettlementEvent(
                contract_id=f"game-{i}",
                predicted_prob=0.9,
                outcome=i < 100,
                realized_pnl_cents=100,
                side="yes" if i < 100 else "no",
                domain="nfl",
                settled_at=datetime(2026, 9, 15, tzinfo=UTC),
            )
            bus.publish(_deserialize_settlement(_serialize_settlement(event)))

        result = gate.check(_signal())
        assert result.scale == 1.0
        assert result.is_drifting is False
        assert queue.enqueued == []

    def test_approved_with_scale_1(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = False
        gate = DriftGate(detector=detector)
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 1.0
        assert result.is_drifting is False

    def test_reason_is_no_drift(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = False
        gate = DriftGate(detector=detector)
        result = gate.check(_signal())
        assert result.reason == "no_drift"


class TestDriftActive:
    def test_approved_but_scaled(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector)
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 0.5
        assert result.is_drifting is True

    def test_fires_alert_once_per_episode(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        alert_mgr = MagicMock()
        fake_queue = _FakeQueue()

        # Inject a real-validating queue (NOT a blanket mock) so the RETRAIN kind
        # is checked against the live VALID_KINDS — the #1079 regression guard.
        gate = DriftGate(detector=detector, alert_manager=alert_mgr, research_queue=fake_queue)

        gate.check(_signal())
        gate.check(_signal())

        assert alert_mgr.alert.call_count == 1
        call_args = alert_mgr.alert.call_args
        assert call_args[0][0] == AlertLevel.WARNING
        assert "Drift" in call_args[0][1]

        # exactly one RETRAIN ticket actually enqueued (kind validated against VALID_KINDS)
        assert len(fake_queue.enqueued) == 1
        assert fake_queue.enqueued[0]["kind"] == "RETRAIN"
        assert fake_queue.enqueued[0]["payload"]["trigger"] == "drift_gate"
        assert fake_queue.enqueued[0]["payload"]["domain"]

    def test_alert_resets_when_drift_clears(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        alert_mgr = MagicMock()
        gate = DriftGate(detector=detector, alert_manager=alert_mgr)

        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate.check(_signal())
        assert alert_mgr.alert.call_count == 1

        detector.is_drifting = False
        gate.check(_signal())

        detector.is_drifting = True
        gate.check(_signal())
        assert alert_mgr.alert.call_count == 2

    def test_no_alert_manager_does_not_raise(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector, alert_manager=None)
        result = gate.check(_signal())
        assert result.is_drifting is True


# ============================================================
# Exception handling
# ============================================================


class TestExceptionHandling:
    """DriftGate.check() fails open on exception."""

    def test_detector_exception_returns_no_scale(self):
        """Exception in detector → approved with scale=1.0 (fail-open)."""
        from unittest.mock import PropertyMock

        detector = MagicMock(spec=CalibrationDriftDetector)
        type(detector).is_drifting = PropertyMock(side_effect=RuntimeError("boom"))
        gate = DriftGate(detector=detector)
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 1.0
        assert result.reason == "drift_check_error"

    def test_detector_value_error_returns_no_scale(self):
        """ValueError in detector → approved with scale=1.0."""
        from unittest.mock import PropertyMock

        detector = MagicMock(spec=CalibrationDriftDetector)
        type(detector).is_drifting = PropertyMock(side_effect=ValueError("corrupt state"))
        gate = DriftGate(detector=detector)
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 1.0
        assert result.is_drifting is False


# ============================================================
# Custom scale_factor override
# ============================================================


class TestCustomScaleFactor:
    """DriftGate with explicit scale_factor overrides detector."""

    def test_custom_scale_factor_used(self):
        """When scale_factor provided, it overrides detector.scale_factor."""
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector, scale_factor=0.3)
        result = gate.check(_signal())
        assert result.scale == 0.3

    def test_none_scale_factor_uses_detector(self):
        """When scale_factor=None, falls back to detector.scale_factor."""
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.7
        detector._n_updates = 100
        gate = DriftGate(detector=detector, scale_factor=None)
        result = gate.check(_signal())
        assert result.scale == 0.7
