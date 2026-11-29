"""Tests for IncidentIngress (the brain). Store + projector are mocked."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from sibyl.monitoring.incident_ingress import IncidentIngress
from sibyl.monitoring.incident_store import IncidentUpsert

_TS = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)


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
    # P1c.1: plain recurrences are silent (docs/superpowers/plans/2026-07-29-incident-p1c1-noise-reduction.md)
    # — a recurrence only ever reaches the slot-claim/project step when it
    # also carries a pending escalation, so this exercises that path.
    store.record.return_value = IncidentUpsert(
        id=1,
        occurrence_count=2,
        inserted=False,
        pending_escalation=True,
        last_escalated_at=_TS,
        severity="critical",
    )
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
    # P1c.1: plain recurrences are silent (docs/superpowers/plans/2026-07-29-incident-p1c1-noise-reduction.md)
    assert projector.project.call_args[0][0]["action"] == "recurrence"


def test_recovery_event_schedules_close():
    store, projector = MagicMock(), MagicMock()
    store.active_incidents.return_value = [9]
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


def test_recovery_closes_every_active_row_of_the_fault():
    """Volatile-text signatures (pre-canonicalization) could fork several open
    rows for one fault; a LIMIT-1 close orphaned the older ones forever
    (incident id 3501, 2026-07-30). Recovery must schedule a close on ALL."""
    store, projector = MagicMock(), MagicMock()
    store.active_incidents.return_value = [7, 9, 12]
    store.schedule_close.return_value = True
    IncidentIngress(store, projector).handle(
        event_type="paper_daemon_recovered",
        message="ok",
        severity="info",
        domain=None,
        entity=None,
        details={},
    )
    assert [c.args[0] for c in store.schedule_close.call_args_list] == [7, 9, 12]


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


class TestTransitionGatedRecurrence:
    """P1c.1: a recurrence projects ONLY when it carries a pending severity
    escalation AND wins the durable flap-guard slot; otherwise it is silent."""

    def test_plain_recurrence_is_silent_and_does_not_claim(self):
        store, projector = MagicMock(), MagicMock()
        store.record.return_value = IncidentUpsert(
            id=1, occurrence_count=2, inserted=False, pending_escalation=False
        )
        IncidentIngress(store, projector).handle(
            event_type="ledger_drift",
            message="d",
            severity="warning",
            domain="crypto",
            entity="k",
            details={},
        )
        assert projector.project.call_args_list == []  # nothing projected
        store.claim_projection_slot.assert_not_called()  # slot untouched

    def test_escalation_claims_projects_and_clears(self):
        store, projector = MagicMock(), MagicMock()
        store.record.return_value = IncidentUpsert(
            id=1,
            occurrence_count=3,
            inserted=False,
            pending_escalation=True,
            last_escalated_at=_TS,
            severity="critical",
        )
        store.claim_projection_slot.return_value = True
        projector.project.return_value = True
        IncidentIngress(store, projector).handle(
            event_type="ledger_drift",
            message="d",
            severity="critical",
            domain="crypto",
            entity="k",
            details={},
        )
        action = projector.project.call_args[0][0]
        assert action["transition"] == "severity_escalated"
        assert action["severity"] == "critical"
        store.clear_pending_escalation.assert_called_once_with(1, _TS)

    def test_projector_failure_leaves_marker(self):
        store, projector = MagicMock(), MagicMock()
        store.record.return_value = IncidentUpsert(
            id=1,
            occurrence_count=3,
            inserted=False,
            pending_escalation=True,
            last_escalated_at=_TS,
            severity="critical",
        )
        store.claim_projection_slot.return_value = True
        projector.project.return_value = False  # composite partial failure
        IncidentIngress(store, projector).handle(
            event_type="ledger_drift",
            message="d",
            severity="critical",
            domain="crypto",
            entity="k",
            details={},
        )
        store.clear_pending_escalation.assert_not_called()  # marker survives for the drain

    def test_lost_claim_leaves_marker_and_does_not_project(self):
        store, projector = MagicMock(), MagicMock()
        store.record.return_value = IncidentUpsert(
            id=1,
            occurrence_count=3,
            inserted=False,
            pending_escalation=True,
            last_escalated_at=_TS,
            severity="critical",
        )
        store.claim_projection_slot.return_value = False  # lost the race
        IncidentIngress(store, projector).handle(
            event_type="ledger_drift",
            message="d",
            severity="critical",
            domain="crypto",
            entity="k",
            details={},
        )
        assert projector.project.call_args_list == []
        store.clear_pending_escalation.assert_not_called()

    def test_bare_projector_none_return_counts_as_success(self):
        store, projector = MagicMock(), MagicMock()
        store.record.return_value = IncidentUpsert(
            id=1,
            occurrence_count=3,
            inserted=False,
            pending_escalation=True,
            last_escalated_at=_TS,
            severity="critical",
        )
        store.claim_projection_slot.return_value = True
        projector.project.return_value = None  # DryRun/bare projector
        IncidentIngress(store, projector).handle(
            event_type="ledger_drift",
            message="d",
            severity="critical",
            domain="crypto",
            entity="k",
            details={},
        )
        store.clear_pending_escalation.assert_called_once_with(1, _TS)  # None maps to success

    def test_new_incident_path_unchanged(self):
        store, projector = MagicMock(), MagicMock()
        store.record.return_value = IncidentUpsert(id=1, occurrence_count=1, inserted=True)
        IncidentIngress(store, projector).handle(
            event_type="ledger_drift",
            message="d",
            severity="critical",
            domain="crypto",
            entity="k",
            details={},
        )
        assert projector.project.call_args[0][0]["action"] == "open"


def test_recovery_pairs_are_full_clear_semantics():
    """Pin the close-ALL invariant (panel 2026-07-30): the recovery branch
    schedules a close on EVERY active row of the paired fault, which is only
    sound when the recovery event means "fault type fully clear in this
    domain" — i.e. its producer fires solely on a transition to all-healthy.
    Adding a pair? Confirm the producer's semantics, then extend this set.
    A partial/per-entity recovery needs a signature-targeted close instead."""
    from sibyl.monitoring import incident_policy as policy

    FULL_CLEAR_CONFIRMED = {
        # paper_daemon_watchdog fires paper_daemon_recovered only in its
        # all-healthy branch (scripts/paper_daemon_watchdog.py::main).
        "paper_daemon_down",
        # flip_write_watch fires flip_write_recovered only when the domain's LATEST
        # flip attempt succeeded, i.e. its whole failure streak is cleared
        # (scripts/flip_write_watch.py::_evaluate; #2427).
        "flip_write_failed",
        # single_look_canary fires single_look_unstuck only on a run whose weather shadow
        # lane is NOT stuck; the FREEZE keeps at most one weather shadow θ, so that is the
        # domain's full clear (RSI S3a-2a).
        "single_look_stuck",
        # ... and single_look_paper_unstuck only on a run whose weather paper_active lane
        # is NOT stuck; at most one paper_active θ per domain, so the same (RSI S3a-2a).
        "single_look_paper_stuck",
        # scripts/incident_sweep.py fires incident_projection_recovered only on a sweep
        # that attempted GitHub closes and saw none fail (no domain, one fault).
        "incident_projection_failed",
    }
    assert set(policy.RECOVERY_PAIRS) == FULL_CLEAR_CONFIRMED, (
        "RECOVERY_PAIRS gained an entry whose recovery semantics have not "
        "been confirmed full-clear — see the invariant comment in "
        "incident_ingress.py's recovery branch before extending this set"
    )
