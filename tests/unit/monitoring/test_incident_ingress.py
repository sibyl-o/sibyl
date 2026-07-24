"""Tests for IncidentIngress (the brain). Store + projector are mocked."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.monitoring.incident_ingress import IncidentIngress
from sibyl.monitoring.incident_store import IncidentUpsert


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _ingress(store, projector, clock):
    return IncidentIngress(store, projector, rate_limit_seconds=60.0, clock=clock)


def test_info_severity_is_ignored():
    store, projector = MagicMock(), MagicMock()
    _ingress(store, projector, _Clock()).handle(
        event_type="system",
        message="fyi",
        severity="info",
        domain=None,
        entity=None,
        details={},
    )
    store.record.assert_not_called()
    projector.project.assert_not_called()


def test_new_actionable_incident_records_and_projects_open():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=1, occurrence_count=1, inserted=True)
    store.active_incident.return_value = None
    _ingress(store, projector, _Clock()).handle(
        event_type="ledger_drift",
        message="drift 3.5",
        severity="critical",
        domain="crypto",
        entity="kraken",
        details={},
    )
    store.record.assert_called_once()
    action = projector.project.call_args[0][0]
    assert action["action"] == "open"
    assert action["inserted"] is True


def test_recurrence_within_window_is_coalesced_not_reprojected():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=1, occurrence_count=2, inserted=False)
    store.active_incident.return_value = None
    clock = _Clock()
    ing = _ingress(store, projector, clock)
    ing.handle(
        event_type="ledger_drift",
        message="d",
        severity="critical",
        domain="crypto",
        entity="kraken",
        details={},
    )
    projector.project.reset_mock()
    clock.t = 5.0  # within the 60s window
    ing.handle(
        event_type="ledger_drift",
        message="d",
        severity="critical",
        domain="crypto",
        entity="kraken",
        details={},
    )
    projector.project.assert_not_called()  # coalesced


def test_recovery_event_schedules_close():
    store, projector = MagicMock(), MagicMock()
    store.active_incident.return_value = 9
    store.schedule_close.return_value = True
    _ingress(store, projector, _Clock()).handle(
        event_type="paper_daemon_recovered",
        message="ok",
        severity="info",
        domain="crypto",
        entity=None,
        details={},
    )
    store.schedule_close.assert_called_once_with(9)


def test_inhibited_event_is_not_recorded():
    store, projector = MagicMock(), MagicMock()
    store.active_incident.return_value = 3  # an active kill_switch exists
    _ingress(store, projector, _Clock()).handle(
        event_type="risk_breach",
        message="breach",
        severity="critical",
        domain="crypto",
        entity=None,
        details={},
    )
    store.record.assert_not_called()
    projector.project.assert_not_called()


def test_hooks_are_fail_soft():
    store, projector = MagicMock(), MagicMock()
    store.record.side_effect = RuntimeError("PG down")
    # Must NOT raise — the alert path is sacrosanct.
    _ingress(store, projector, _Clock()).webhook_hook("ledger_drift", "d", "critical", {})
