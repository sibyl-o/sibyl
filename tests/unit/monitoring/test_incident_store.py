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
    )  # id, occurrence_count, inserted, state, severity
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
    assert res == IncidentUpsert(id=42, occurrence_count=1, inserted=True)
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
    cur.fetchone.return_value = (42, 2, False, "open", "critical")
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
    cur.fetchone.return_value = (42, 5, False, "open", "warning")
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
    cur.fetchone.return_value = (1, 2, False, "open", "critical")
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
    cur.fetchone.return_value = (7, 3, False, "investigating", "critical")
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
    cur.fetchone.return_value = (1, 1, True, "open", "critical")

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
    cur.fetchone.return_value = (1, 1, True, "open", "critical")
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
