"""Tests for IncidentIngress (the brain). Store + projector are mocked."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.monitoring.incident_ingress import IncidentIngress
from sibyl.monitoring.incident_store import IncidentUpsert


def test_info_severity_is_ignored():
    store, projector = MagicMock(), MagicMock()
    IncidentIngress(store, projector).handle(
        event_type="system",
        message="fyi",
        severity="info",
        domain=None,
        entity=None,
        details={},
    )
    store.record.assert_not_called()
    projector.project.assert_not_called()


def test_new_incident_projects_open():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=1, occurrence_count=1, inserted=True)
    store.active_incident.return_value = None
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift",
        message="d",
        severity="critical",
        domain="crypto",
        entity="k",
        details={},
    )
    assert projector.project.call_args[0][0]["action"] == "open"
    store.claim_projection_slot.assert_not_called()  # inserts always project


def test_recurrence_projects_only_when_slot_claimed():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=1, occurrence_count=2, inserted=False)
    store.active_incident.return_value = None
    store.claim_projection_slot.return_value = False  # coalesced
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift",
        message="d",
        severity="critical",
        domain="crypto",
        entity="k",
        details={},
    )
    projector.project.assert_not_called()

    store.claim_projection_slot.return_value = True  # slot won
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift",
        message="d",
        severity="critical",
        domain="crypto",
        entity="k",
        details={},
    )
    assert projector.project.call_args[0][0]["action"] == "recurrence"


def test_recovery_event_schedules_close():
    store, projector = MagicMock(), MagicMock()
    store.active_incident.return_value = 9
    store.schedule_close.return_value = True
    IncidentIngress(store, projector).handle(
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
    # drawdown is allowlisted AND inhibited by kill_switch (risk_breach is now
    # dropped by the event-type allowlist BEFORE inhibition, so it no longer
    # exercises this path — use drawdown to test inhibition genuinely).
    IncidentIngress(store, projector).handle(
        event_type="drawdown",
        message="breach",
        severity="critical",
        domain="crypto",
        entity=None,
        details={},
    )
    store.record.assert_not_called()
    projector.project.assert_not_called()


def test_non_incident_event_type_is_dropped():
    # A routine risk-gate rejection (risk_breach) is actionable severity but is
    # NOT an incident — it must never reach the store or the projector, even with
    # no active inhibitor (OPS: the 48-issue flood, 2026-07).
    store, projector = MagicMock(), MagicMock()
    store.active_incident.return_value = None
    IncidentIngress(store, projector).handle(
        event_type="risk_breach",
        message="liquidity block: spread_too_wide (12 > 8) (contract: kxmlbgame25jul27ladnym-lad)",
        severity="warning",
        domain=None,
        entity=None,
        details={},
    )
    store.record.assert_not_called()
    projector.project.assert_not_called()


def test_unknown_event_type_still_records_fail_open():
    # An AlertManager free-text title (event_type == title) is not on the
    # allowlist but must NOT be dropped — a genuinely-new incident source fails
    # OPEN so it is never silently lost.
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=7, occurrence_count=1, inserted=True)
    store.active_incident.return_value = None
    IncidentIngress(store, projector).handle(
        event_type="Signal Correlation Degraded",
        message="model discrimination degraded: pearson r=0.02",
        severity="warning",
        domain=None,
        entity=None,
        details={},
    )
    store.record.assert_called_once()
    assert projector.project.call_args[0][0]["action"] == "open"


def test_hooks_are_fail_soft():
    store, projector = MagicMock(), MagicMock()
    store.record.side_effect = RuntimeError("PG down")
    # Must NOT raise — the alert path is sacrosanct.
    IncidentIngress(store, projector).webhook_hook("ledger_drift", "d", "critical", {})
