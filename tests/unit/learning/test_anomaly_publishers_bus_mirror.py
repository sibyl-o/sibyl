"""W3 (2026-05-18) — anomaly publishers mirror to PgEventBus.

Until W3, drift / regime_change / alpha_decay all wrote to the
in-process ``AnomalyToTicketSubscriber`` only. If the subscriber was
unattached (the default in many code paths) the anomaly was lost.

W3 adds a parallel write to ``PgEventBus.publish_anomaly(...)`` so the
events also land in ``sibyl_events`` for cross-process replay + audit.

These tests pin the dual-write behavior end-to-end without requiring
PG by stubbing the bus singleton with a recording fake.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

# ─────────────────────────────────────────────────────────────────────
# Recording fakes
# ─────────────────────────────────────────────────────────────────────


class _RecordingSubscriber:
    """Captures (anomaly_type, payload) calls in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._next_ticket_id = 1

    def handle(self, anomaly_type: str, payload: dict[str, Any]) -> int:
        self.calls.append((anomaly_type, dict(payload)))
        tid = self._next_ticket_id
        self._next_ticket_id += 1
        return tid


class _RecordingBus:
    """Captures publish_anomaly calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def publish_anomaly(
        self,
        *,
        anomaly_type: str,
        payload: dict[str, Any],
        domain: str | None = None,
    ) -> None:
        self.calls.append(
            {"anomaly_type": anomaly_type, "payload": dict(payload), "domain": domain}
        )


@pytest.fixture()
def attached_subscriber(monkeypatch):
    sub = _RecordingSubscriber()
    from sibyl.learning import anomaly_to_ticket

    monkeypatch.setattr(anomaly_to_ticket, "_SUBSCRIBER", sub)
    yield sub
    monkeypatch.setattr(anomaly_to_ticket, "_SUBSCRIBER", None)


@pytest.fixture()
def attached_bus(monkeypatch):
    bus = _RecordingBus()
    from sibyl.learning import pg_event_bus

    monkeypatch.setattr(pg_event_bus, "_EVENT_BUS", bus)
    yield bus
    monkeypatch.setattr(pg_event_bus, "_EVENT_BUS", None)


# ─────────────────────────────────────────────────────────────────────
# Drift publisher
# ─────────────────────────────────────────────────────────────────────


class TestDriftDualWrite:
    def test_drift_writes_to_bus_and_subscriber(self, attached_subscriber, attached_bus):
        from sibyl.learning.drift_detector import CalibrationDriftDetector
        from sibyl.learning.settlement_bus import SettlementEvent

        det = CalibrationDriftDetector(model="m1", domain="equities")
        evt = SettlementEvent(
            contract_id="EQU-1",
            predicted_prob=0.6,
            outcome=False,
            realized_pnl_cents=-10,
            side="YES",
            domain="equities",
            settled_at=datetime.now(UTC),
        )
        det._publish_drift(evt)

        assert len(attached_subscriber.calls) == 1
        assert attached_subscriber.calls[0][0] == "drift_detected"

        assert len(attached_bus.calls) == 1
        assert attached_bus.calls[0]["anomaly_type"] == "drift_detected"
        assert attached_bus.calls[0]["domain"] == "equities"

    def test_drift_without_bus_still_writes_to_subscriber(self, attached_subscriber):
        from sibyl.learning.drift_detector import CalibrationDriftDetector
        from sibyl.learning.settlement_bus import SettlementEvent

        det = CalibrationDriftDetector(model="m1", domain="crypto")
        evt = SettlementEvent(
            contract_id="BTC-X",
            predicted_prob=0.4,
            outcome=True,
            realized_pnl_cents=5,
            side="NO",
            domain="crypto",
            settled_at=datetime.now(UTC),
        )
        det._publish_drift(evt)

        assert len(attached_subscriber.calls) == 1


# ─────────────────────────────────────────────────────────────────────
# Regime publisher
# ─────────────────────────────────────────────────────────────────────


class TestRegimePublisherDualWrite:
    def test_regime_publish_dual_write(self, attached_subscriber, attached_bus, tmp_path):
        from sibyl.learning.regime_transition_publisher import RegimeTransitionPublisher

        pub = RegimeTransitionPublisher(state_path=str(tmp_path / "regime_prior.json"))
        pub._publish(
            domain="equities",
            dimension="volatility",
            from_state="calm",
            to_state="trending",
            confidence=0.82,
        )

        assert len(attached_subscriber.calls) == 1
        assert attached_subscriber.calls[0][0] == "regime_change"
        assert attached_subscriber.calls[0][1]["from_state"] == "calm"

        assert len(attached_bus.calls) == 1
        assert attached_bus.calls[0]["anomaly_type"] == "regime_change"
        assert attached_bus.calls[0]["domain"] == "equities"


# ─────────────────────────────────────────────────────────────────────
# Alpha-decay publisher
# ─────────────────────────────────────────────────────────────────────


def _load_alpha_decay_watcher():
    """Load scripts/alpha_decay_watcher.py via importlib.

    The ``scripts/`` directory is not on sys.path under the full pytest
    suite, so a direct ``from scripts.alpha_decay_watcher import ...``
    fails order-dependently. Mirrors the loader pattern from
    ``tests/unit/scripts/test_alpha_decay_watcher.py``.
    """
    import importlib.util
    import sys
    from pathlib import Path

    if "alpha_decay_watcher" in sys.modules:
        return sys.modules["alpha_decay_watcher"]
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "alpha_decay_watcher", repo_root / "scripts" / "alpha_decay_watcher.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["alpha_decay_watcher"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestAlphaDecayDualWrite:
    def test_alpha_decay_dual_write(self, attached_subscriber, attached_bus):
        watcher = _load_alpha_decay_watcher()
        publish_decay = watcher.publish_decay

        verdict = {
            "domain": "crypto",
            "ic_delta": -0.04,
            "recent_ic": 0.02,
            "baseline_ic": 0.06,
            "recent_n": 120,
        }
        publish_decay(verdict)

        assert len(attached_subscriber.calls) == 1
        assert attached_subscriber.calls[0][0] == "alpha_decay"
        assert len(attached_bus.calls) == 1
        assert attached_bus.calls[0]["anomaly_type"] == "alpha_decay"
        assert attached_bus.calls[0]["domain"] == "crypto"


# ─────────────────────────────────────────────────────────────────────
# Audit checks — runtime singleton attachment
# ─────────────────────────────────────────────────────────────────────


class TestAttachmentAuditChecks:
    def test_subscriber_unattached_emits_warn(self, monkeypatch):
        from sibyl.auditing.checks.anomaly import check_anomaly_subscriber_attached
        from sibyl.learning import anomaly_to_ticket

        monkeypatch.setattr(anomaly_to_ticket, "_SUBSCRIBER", None)
        findings = check_anomaly_subscriber_attached()
        assert len(findings) == 1
        assert findings[0].severity == "warn"
        assert findings[0].ok is False

    def test_subscriber_attached_emits_info(self, monkeypatch):
        from sibyl.auditing.checks.anomaly import check_anomaly_subscriber_attached
        from sibyl.learning import anomaly_to_ticket

        monkeypatch.setattr(anomaly_to_ticket, "_SUBSCRIBER", _RecordingSubscriber())
        findings = check_anomaly_subscriber_attached()
        assert len(findings) == 1
        assert findings[0].severity == "info"
        assert findings[0].ok is True

    def test_bus_unattached_emits_warn(self, monkeypatch):
        from sibyl.auditing.checks.anomaly import check_anomaly_pg_event_bus_attached
        from sibyl.learning import pg_event_bus

        monkeypatch.setattr(pg_event_bus, "_EVENT_BUS", None)
        findings = check_anomaly_pg_event_bus_attached()
        assert len(findings) == 1
        assert findings[0].severity == "warn"
        assert findings[0].ok is False

    def test_bus_attached_emits_info(self, monkeypatch):
        from sibyl.auditing.checks.anomaly import check_anomaly_pg_event_bus_attached
        from sibyl.learning import pg_event_bus

        monkeypatch.setattr(pg_event_bus, "_EVENT_BUS", _RecordingBus())
        findings = check_anomaly_pg_event_bus_attached()
        assert len(findings) == 1
        assert findings[0].severity == "info"
        assert findings[0].ok is True


# ─────────────────────────────────────────────────────────────────────
# Singleton accessor invariants
# ─────────────────────────────────────────────────────────────────────


class TestPgEventBusSingletonAccessors:
    def test_get_returns_none_by_default(self):
        from sibyl.learning.pg_event_bus import (
            get_pg_event_bus,
            reset_pg_event_bus,
        )

        reset_pg_event_bus()
        assert get_pg_event_bus() is None

    def test_set_then_get_roundtrip(self):
        from sibyl.learning.pg_event_bus import (
            get_pg_event_bus,
            reset_pg_event_bus,
            set_pg_event_bus,
        )

        try:
            bus = _RecordingBus()
            set_pg_event_bus(bus)  # type: ignore[arg-type] — duck-typed test
            assert get_pg_event_bus() is bus
        finally:
            reset_pg_event_bus()

    def test_reset_clears(self):
        from sibyl.learning.pg_event_bus import (
            get_pg_event_bus,
            reset_pg_event_bus,
            set_pg_event_bus,
        )

        set_pg_event_bus(_RecordingBus())  # type: ignore[arg-type]
        reset_pg_event_bus()
        assert get_pg_event_bus() is None
