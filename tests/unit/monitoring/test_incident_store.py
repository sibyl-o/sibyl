"""Tests for IncidentStore (PG-backed, fully mocked — no real DB)."""

from __future__ import annotations

import json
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
    cur.fetchone.return_value = (42, 1, True)  # id, occurrence_count, inserted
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


def test_record_recurrence_reports_not_inserted(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (42, 5, False)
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
    cur.fetchone.return_value = (1, 2, False)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().record(
            signature_hash="s", signature_debug="d", event_type="drawdown",
            domain="crypto", entity=None, severity="critical", payload={},
        )
    sql, _ = cur.execute.call_args[0]
    # Severity update takes the MAX of stored vs incoming (escalate only).
    assert "severity = CASE" in sql
