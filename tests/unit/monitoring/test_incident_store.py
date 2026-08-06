"""Tests for IncidentStore (PG-backed, fully mocked — no real DB)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sibyl.monitoring.incident_store import IncidentStore, IncidentUpsert


@pytest.fixture
def fake_db():
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db = MagicMock()
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    db.get_connection.return_value.__enter__.return_value = conn
    db.get_connection.return_value.__exit__.return_value = False
    return db, cur


def test_record_new_incident_reports_inserted(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (
        42,
        1,
        True,
        "open",
        "critical",
        False,
        None,
    )  # id, occurrence_count, inserted, state, severity, pending_escalation, last_escalated_at
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        store = IncidentStore()
        res = store.record(
            signature_hash="abc",
            signature_debug="ledger_drift|crypto|kraken|drift <n>",
            event_type="ledger_drift",
            domain="crypto",
            entity="kraken",
            severity="critical",
            payload={"message": "drift 3.50"},
        )
    assert res == IncidentUpsert(
        id=42,
        occurrence_count=1,
        inserted=True,
        pending_escalation=False,
        last_escalated_at=None,
        severity="critical",
    )
    sql, args = cur.execute.call_args[0]
    assert "INSERT INTO incidents" in sql
    assert "ON CONFLICT (signature_hash) WHERE state IN" in sql
    assert "occurrence_count = incidents.occurrence_count + 1" in sql
    assert "(xmax = 0)" in sql
    assert args[0] == "abc"  # signature_hash first
    assert json.loads(args[-1]) == {"message": "drift 3.50"}  # payload last, json.dumps'd


def test_record_do_update_cancels_pending_close(fake_db):
    """A new fault (recurrence bump) must cancel any scheduled close (I3).

    schedule_close()'s docstring promises "Any later fault cancels it" — the
    DO UPDATE SET must clear recovery_pending_since, else due_closes() would
    auto-close an incident that just re-faulted.
    """
    db, cur = fake_db
    cur.fetchone.return_value = (42, 2, False, "open", "critical", False, None)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().record(
            signature_hash="abc",
            signature_debug="d",
            event_type="ledger_drift",
            domain="crypto",
            entity="kraken",
            severity="critical",
            payload={},
        )
    sql, _ = cur.execute.call_args[0]
    assert "recovery_pending_since = NULL" in sql


def test_record_recurrence_reports_not_inserted(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (42, 5, False, "open", "warning", False, None)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        res = IncidentStore().record(
            signature_hash="abc",
            signature_debug="x",
            event_type="ledger_drift",
            domain="crypto",
            entity="kraken",
            severity="warning",
            payload={},
        )
    assert res.inserted is False
    assert res.occurrence_count == 5


def test_record_escalates_severity_not_downgrades(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (1, 2, False, "open", "critical", False, None)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().record(
            signature_hash="s",
            signature_debug="d",
            event_type="drawdown",
            domain="crypto",
            entity=None,
            severity="critical",
            payload={},
        )
    sql, _ = cur.execute.call_args[0]
    # Severity update takes the MAX of stored vs incoming (escalate only).
    assert "severity = CASE" in sql
    assert "EXCLUDED.severity" in sql and "incidents.severity" in sql  # consults both sides


def test_record_fires_event_hook_with_returned_state_and_severity(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (7, 3, False, "investigating", "critical", False, None)
    events = []
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore(event_hook=events.append).record(
            signature_hash="s",
            signature_debug="d",
            event_type="ledger_drift",
            domain="crypto",
            entity="kraken",
            severity="warning",
            payload={},
        )
    assert len(events) == 1
    evt = events[0]
    assert evt["incident_id"] == 7 and evt["inserted"] is False
    assert evt["state"] == "investigating"  # from RETURNING, not hardcoded "open"
    assert evt["severity"] == "critical"  # escalated value from DB, not input "warning"


def test_record_event_hook_failure_does_not_break_write(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (1, 1, True, "open", "critical", False, None)

    def bad_hook(_evt):
        raise RuntimeError("hook broken")

    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore(event_hook=bad_hook).record(
            signature_hash="s",
            signature_debug="d",
            event_type="x",
            domain="d",
            entity="e",
            severity="critical",
            payload={},
        )  # must not raise


def test_schedule_close_sets_recovery_pending_and_guards_active(fake_db):
    db, cur = fake_db
    cur.rowcount = 1
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        ok = IncidentStore().schedule_close(7)
    assert ok is True
    sql, args = cur.execute.call_args[0]
    assert "UPDATE incidents SET recovery_pending_since = now()" in sql
    assert "WHERE id=%s AND state IN" in sql
    assert args == (7,)


def test_schedule_close_returns_false_when_no_row(fake_db):
    db, cur = fake_db
    cur.rowcount = 0
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().schedule_close(7) is False


def test_due_closes_reads_pending_older_than_window(fake_db):
    db, cur = fake_db
    cur.fetchall.return_value = [(3,), (9,)]
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        ids = IncidentStore().due_closes(stability_seconds=120)
    assert ids == [3, 9]
    sql, args = cur.execute.call_args[0]
    assert "recovery_pending_since < now() - " in sql
    assert args == (120,)


def test_ttl_due_closes_reads_stale_active_with_no_pending_recovery(fake_db):
    # OPS 2026-07: one-shot event types (audit findings, etc.) never get a
    # paired recovery event, so recovery_pending_since stays NULL and they never
    # reach due_closes() — the tracker accumulates forever. ttl_due_closes is
    # the spec §7.6 TTL/manual-close fallback: close active incidents unseen for
    # the window (recovery_pending_since NULL, so it never double-handles a
    # recovery-scheduled row).
    db, cur = fake_db
    cur.fetchall.return_value = [(5,), (6,)]
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        ids = IncidentStore().ttl_due_closes(ttl_seconds=259200)
    assert ids == [5, 6]
    sql, args = cur.execute.call_args[0]
    assert "recovery_pending_since IS NULL" in sql
    assert "last_seen_at < now() -" in sql
    assert args[0] == 259200


def test_ttl_due_closes_excludes_recovery_paired_event_types(fake_db):
    """Recovery-paired faults must NEVER be TTL-closed (panel review, #1544).

    A fault WITH a registered recovery event (today `paper_daemon_down`) is
    closed by the recovery path — absence of re-fire does NOT mean it recovered.
    TTL-closing it would mark a still-down daemon "resolved" the moment its
    alert went quiet for the window. TTL is the designated closer only for types
    that have NO recovery mechanism (spec §7.6), so the query must exclude the
    recovery-paired set.
    """
    from sibyl.monitoring import incident_policy as policy

    db, cur = fake_db
    cur.fetchall.return_value = []
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().ttl_due_closes(ttl_seconds=259200)
    sql, args = cur.execute.call_args[0]
    assert "event_type" in sql, "query must filter on event_type"
    # The recovery-paired types are passed as a bound param, not interpolated.
    excluded = args[1]
    assert set(excluded) == set(policy.RECOVERY_PAIRS), (
        f"must exclude exactly the recovery-paired faults, got {excluded}"
    )
    assert "paper_daemon_down" in excluded


def test_close_marks_resolved_with_reason(fake_db):
    db, cur = fake_db
    cur.rowcount = 1
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        ok = IncidentStore().close(7, close_reason="auto_resolved")
    assert ok is True
    sql, args = cur.execute.call_args[0]
    assert "SET state='resolved', close_reason=%s" in sql
    assert args[0] == "auto_resolved"


def test_active_incident_returns_id_or_none(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (5,)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().active_incident("kill_switch", "crypto") == 5
    cur.fetchone.return_value = None
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().active_incident("kill_switch", "crypto") is None


def test_close_accepts_ttl_expired_reason(fake_db):
    """TTL-expiry gets its OWN close_reason (migration 059).

    Reusing `auto_resolved` made "we observed recovery" and "we stopped hearing
    anything" indistinguishable in the DB — poisoning MTTR/postmortem queries and
    masking the TTL sweep's own blind spot.
    """
    db, cur = fake_db
    cur.rowcount = 1
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().close(7, close_reason="ttl_expired") is True
    _, args = cur.execute.call_args[0]
    assert args[0] == "ttl_expired"


def test_close_rejects_invalid_reason(fake_db):
    db, cur = fake_db
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        with pytest.raises(ValueError):
            IncidentStore().close(7, close_reason="bogus")


def test_close_accepts_operator_and_superseded_reasons(fake_db):
    db, cur = fake_db
    cur.rowcount = 1
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().close(7, close_reason="operator_resolved") is True
        assert IncidentStore().close(8, close_reason="superseded") is True


def test_close_returns_false_when_no_active_row(fake_db):
    db, cur = fake_db
    cur.rowcount = 0
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().close(7, close_reason="auto_resolved") is False


def test_due_closes_empty_when_none_pending(fake_db):
    db, cur = fake_db
    cur.fetchall.return_value = []
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().due_closes(stability_seconds=120) == []


def test_active_states_constant_matches_migration_index_predicate():
    from sibyl.monitoring.incident_store import _ACTIVE_STATES

    mig = Path("migrations/versions/056_incidents.py").read_text()
    # The ux_incidents_open_sig partial index predicate must contain exactly the
    # states in the code constant _ACTIVE_STATES — a desync silently defeats dedup.
    for state in ("open", "investigating", "draft_pending_review"):
        assert state in _ACTIVE_STATES
        assert state in mig
    assert "ux_incidents_open_sig" in mig


def test_record_stamps_last_projected_at_on_insert(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (1, 1, True, "open", "critical", False, None)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().record(
            signature_hash="s",
            signature_debug="d",
            event_type="ledger_drift",
            domain="crypto",
            entity="k",
            severity="critical",
            payload={},
        )
    sql, _ = cur.execute.call_args[0]
    assert "last_projected_at" in sql
    # set on INSERT VALUES (now()), NOT reset on the DO UPDATE bump branch
    assert sql.count("last_projected_at") == 1


def test_claim_projection_slot_true_when_row_returned(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (7,)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().claim_projection_slot(7, 3600.0) is True
    sql, args = cur.execute.call_args[0]
    assert "UPDATE incidents SET last_projected_at = now()" in sql
    assert "last_projected_at IS NULL" in sql and "interval '1 second'" in sql
    assert args == (7, 3600.0)


def test_claim_projection_slot_false_when_coalesced(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = None
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().claim_projection_slot(7, 3600.0) is False


# --- P1b: GitHub projection + reconcile helpers ---


def test_get_returns_dict_with_fixed_column_order(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (
        7,
        "abc",
        "ledger_drift|crypto|kraken",
        "critical",
        "crypto",
        "open",
        None,
        123,
        0,
        None,
        {"message": "raw with numbers 0.005", "details": {}},
    )
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        inc = IncidentStore().get(7)
    assert inc == {
        "id": 7,
        "signature_hash": "abc",
        "signature_debug": "ledger_drift|crypto|kraken",
        "severity": "critical",
        "domain": "crypto",
        "state": "open",
        "close_reason": None,
        "gh_issue_number": 123,
        "reopen_count": 0,
        "muted_until": None,
        # payload carries the RAW, number-preserving message so the GitHub
        # projection can render values that signature_debug has collapsed to
        # `<n>` (#1721). It is LAST deliberately: this row is unpacked
        # positionally, so appending is the only safe way to extend it.
        "payload": {"message": "raw with numbers 0.005", "details": {}},
    }
    sql, args = cur.execute.call_args[0]
    assert "SELECT id, signature_hash, signature_debug, severity, domain, state" in sql
    assert "close_reason" in sql and "gh_issue_number" in sql and "reopen_count" in sql
    assert "payload" in sql
    assert "muted_until" in sql
    assert "FROM incidents WHERE id=%s" in sql
    assert args == (7,)


def test_get_returns_none_when_missing(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = None
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().get(999) is None


def test_set_muted_until_updates_column(fake_db):
    from datetime import UTC, datetime

    db, cur = fake_db
    until = datetime(2026, 7, 28, 9, 0, tzinfo=UTC)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().set_muted_until(7, until)
    sql, args = cur.execute.call_args[0]
    assert "UPDATE incidents SET muted_until=%s WHERE id=%s" in sql
    assert args == (until, 7)


def test_set_gh_issue_number_updates_number_and_synced_at(fake_db):
    db, cur = fake_db
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        result = IncidentStore().set_gh_issue_number(7, 99)
    assert result is None
    sql, args = cur.execute.call_args[0]
    assert "UPDATE incidents SET gh_issue_number=%s, gh_last_synced_at=now()" in sql
    assert "WHERE id=%s" in sql
    assert args == (99, 7)


def test_increment_reopen_count_updates_row(fake_db):
    db, cur = fake_db
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        result = IncidentStore().increment_reopen_count(7)
    assert result is None
    sql, args = cur.execute.call_args[0]
    assert "UPDATE incidents SET reopen_count = reopen_count + 1" in sql
    assert "WHERE id = %s" in sql
    assert args == (7,)


def test_incidents_needing_issue_returns_active_null_rows(fake_db):
    db, cur = fake_db
    cur.fetchall.return_value = [(1, "sig1"), (2, "sig2")]
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        rows = IncidentStore().incidents_needing_issue()
    assert rows == [
        {"id": 1, "signature_hash": "sig1"},
        {"id": 2, "signature_hash": "sig2"},
    ]
    sql = cur.execute.call_args[0][0]
    assert "state IN" in sql
    assert "gh_issue_number IS NULL" in sql


def test_incidents_needing_issue_empty(fake_db):
    db, cur = fake_db
    cur.fetchall.return_value = []
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().incidents_needing_issue() == []


def test_active_with_issue_returns_active_numbered_rows(fake_db):
    db, cur = fake_db
    cur.fetchall.return_value = [(3, 111), (4, 222)]
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        rows = IncidentStore().active_with_issue()
    assert rows == [
        {"id": 3, "gh_issue_number": 111},
        {"id": 4, "gh_issue_number": 222},
    ]
    sql = cur.execute.call_args[0][0]
    assert "state IN" in sql
    assert "gh_issue_number IS NOT NULL" in sql


def test_active_with_issue_empty(fake_db):
    db, cur = fake_db
    cur.fetchall.return_value = []
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().active_with_issue() == []


def test_closed_with_issue_returns_bounded_rows_no_time_predicate(fake_db):
    """No gh_last_synced_at time-bound: that column reflects last create/reopen,
    NOT close, so filtering on recency would let an old orphaned closed-PG/
    open-GH issue permanently escape re-close. Bounded by LIMIT instead."""
    db, cur = fake_db
    cur.fetchall.return_value = [(5, 333)]
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        rows = IncidentStore().closed_with_issue()
    assert rows == [{"id": 5, "gh_issue_number": 333}]
    sql = cur.execute.call_args[0][0]
    assert "state IN ('resolved', 'closed')" in sql
    assert "gh_issue_number IS NOT NULL" in sql
    assert "gh_last_synced_at" not in sql
    assert "ORDER BY id DESC LIMIT 500" in sql


def test_closed_with_issue_empty(fake_db):
    db, cur = fake_db
    cur.fetchall.return_value = []
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().closed_with_issue() == []


def test_most_recent_closed_returns_dict(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (9, 444, "auto_resolved")
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        result = IncidentStore().most_recent_closed("abc")
    assert result == {"id": 9, "gh_issue_number": 444, "close_reason": "auto_resolved"}
    sql, args = cur.execute.call_args[0]
    assert "WHERE signature_hash=%s AND state IN ('resolved', 'closed')" in sql
    assert "ORDER BY id DESC LIMIT 1" in sql
    assert args == ("abc",)


def test_most_recent_closed_returns_none_when_no_prior(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = None
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().most_recent_closed("abc") is None


def test_mark_operator_resolved_true_when_row_changed(fake_db):
    db, cur = fake_db
    cur.rowcount = 1
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().mark_operator_resolved(7) is True
    sql, args = cur.execute.call_args[0]
    assert "SET state='resolved', close_reason='operator_resolved'" in sql
    assert "WHERE id=%s AND state IN" in sql
    assert args == (7,)


def test_mark_operator_resolved_false_when_no_active_row(fake_db):
    db, cur = fake_db
    cur.rowcount = 0
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().mark_operator_resolved(7) is False


def test_mark_operator_resolved_fires_event_hook(fake_db):
    db, cur = fake_db
    cur.rowcount = 1
    events = []
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore(event_hook=events.append).mark_operator_resolved(7)
    assert len(events) == 1
    assert events[0]["state"] == "resolved"
    assert events[0]["close_reason"] == "operator_resolved"


def test_active_liveness_incidents_selects_only_liveness_rows(fake_db):
    """The supersede sweep needs active liveness incidents + their unit sets."""
    db, cur = fake_db
    cur.fetchall.return_value = [(3, "system|||unit liveness failed_units=a.service", 42)]
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        rows = IncidentStore().active_liveness_incidents()
    assert rows == [
        {
            "id": 3,
            "signature_debug": "system|||unit liveness failed_units=a.service",
            "gh_issue_number": 42,
        }
    ]
    sql, _ = cur.execute.call_args[0]
    assert "signature_debug LIKE" in sql, "must filter to the liveness family in SQL"
    assert "state IN" in sql


def test_unknown_event_type_counts_excludes_the_allowlist(fake_db):
    """Fail-open guardrail: surface active incidents whose type is NOT allowlisted."""
    db, cur = fake_db
    cur.fetchall.return_value = [("Signal Correlation Degraded", 2)]
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        rows = IncidentStore().unknown_event_type_counts(["system", "ledger_drift"])
    assert rows == [("Signal Correlation Degraded", 2)]
    sql, args = cur.execute.call_args[0]
    assert "event_type != ALL(%s)" in sql
    assert args[0] == ["system", "ledger_drift"]


def test_unknown_event_type_counts_defaults_to_the_policy_allowlist(fake_db):
    from sibyl.monitoring import incident_policy as policy

    db, cur = fake_db
    cur.fetchall.return_value = []
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().unknown_event_type_counts()
    _, args = cur.execute.call_args[0]
    assert set(args[0]) == set(policy.INCIDENT_EVENT_TYPES)


def test_record_refreshes_payload_but_never_erases_it(fake_db):
    """`payload` is NOT NULL DEFAULT '{}'. A producer that omits it must not
    blank a rich payload and silently kill observed values on every future
    recurrence comment (#1721 panel finding).
    """
    db, cur = fake_db
    cur.fetchone.return_value = (1, 1, True, "open", "warning", None, None)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().record(
            signature_hash="h",
            signature_debug="d",
            event_type="model_degradation",
            domain=None,
            entity=None,
            severity="warning",
            payload={"message": "r=0.005"},
        )
    sql = cur.execute.call_args[0][0]
    # Refreshed on re-fire...
    assert "payload = CASE WHEN EXCLUDED.payload" in sql
    # ...but an empty incoming payload falls back to the stored one.
    assert "THEN incidents.payload ELSE EXCLUDED.payload END" in sql
