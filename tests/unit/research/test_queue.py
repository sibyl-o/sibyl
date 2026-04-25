"""Tests for ResearchQueue (PG-backed, mocked)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from sibyl.research.queue import (
    TERMINAL_STATUSES,
    VALID_KINDS,
    VALID_STATUSES,
    ResearchQueue,
    Ticket,
    _default_worker_id,
)

# ---------- helpers ---------------------------------------------------


def _ticket_row(
    ticket_id: int = 1,
    kind: str = "AUDIT",
    payload: dict | None = None,
    status: str = "queued",
    priority: int = 5,
    retry_count: int = 0,
    claimed_by: str | None = None,
    outcome: dict | None = None,
    evidence_uri: str | None = None,
    error_message: str | None = None,
) -> tuple:
    """Build a row tuple matching the column order in queue._COLUMNS."""
    now = datetime.now(UTC)
    return (
        ticket_id,
        kind,
        payload if payload is not None else {"path": "src/sibyl/risk/"},
        status,
        priority,
        retry_count,
        now,
        now if status != "queued" else None,
        now if status in TERMINAL_STATUSES else None,
        claimed_by,
        outcome,
        evidence_uri,
        error_message,
    )


@pytest.fixture
def fake_db():
    """Mock SibylDatabase with cursor + transaction context managers."""
    mock_cursor = MagicMock()
    mock_conn = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mock_conn.cursor.return_value.__exit__.return_value = False

    mock_db = MagicMock()
    mock_db.transaction.return_value.__enter__.return_value = mock_conn
    mock_db.transaction.return_value.__exit__.return_value = False
    mock_db.get_connection.return_value.__enter__.return_value = mock_conn
    mock_db.get_connection.return_value.__exit__.return_value = False
    return mock_db, mock_cursor


# ---------- constants -------------------------------------------------


class TestConstants:
    def test_valid_kinds_complete(self) -> None:
        assert "AUDIT" in VALID_KINDS
        assert "HYPOTHESIS" in VALID_KINDS
        assert "TOURNAMENT_RUN" in VALID_KINDS
        assert "EXPLAIN" in VALID_KINDS
        assert "SENTIMENT_LABEL" in VALID_KINDS
        assert "ADVERSARIAL_VALIDATION" in VALID_KINDS

    def test_valid_statuses_complete(self) -> None:
        assert {"queued", "claimed", "in_progress", "completed", "failed", "cancelled"}.issubset(
            VALID_STATUSES
        )

    def test_terminal_subset(self) -> None:
        assert TERMINAL_STATUSES.issubset(VALID_STATUSES)
        assert TERMINAL_STATUSES == {"completed", "failed", "cancelled"}


# ---------- Ticket dataclass -----------------------------------------


class TestTicketDeserialization:
    def test_from_row_dict_payload(self) -> None:
        row = _ticket_row(payload={"foo": "bar"})
        t = Ticket.from_row(row)
        assert t.ticket_id == 1
        assert t.kind == "AUDIT"
        assert t.payload == {"foo": "bar"}
        assert t.status == "queued"

    def test_from_row_string_payload(self) -> None:
        """psycopg2 may return JSONB as a string in some configurations."""
        row = list(_ticket_row())
        row[2] = json.dumps({"path": "src/sibyl/"})
        t = Ticket.from_row(tuple(row))
        assert t.payload == {"path": "src/sibyl/"}

    def test_from_row_null_outcome(self) -> None:
        t = Ticket.from_row(_ticket_row(outcome=None))
        assert t.outcome is None

    def test_from_row_dict_outcome(self) -> None:
        t = Ticket.from_row(_ticket_row(outcome={"findings": 3}, status="completed"))
        assert t.outcome == {"findings": 3}


# ---------- enqueue ---------------------------------------------------


class TestEnqueue:
    def test_invalid_kind_raises(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            with pytest.raises(ValueError, match="invalid kind"):
                q.enqueue("BOGUS", {"x": 1})

    def test_non_dict_payload_raises(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            with pytest.raises(TypeError, match="payload must be dict"):
                q.enqueue("AUDIT", ["not a dict"])  # type: ignore[arg-type]

    def test_enqueue_returns_ticket_id(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = (42,)
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            tid = q.enqueue("AUDIT", {"path": "src/sibyl/risk/"}, priority=7)
        assert tid == 42
        sql = mock_cursor.execute.call_args[0][0]
        assert "INSERT INTO research_queue" in sql
        assert "RETURNING ticket_id" in sql
        args = mock_cursor.execute.call_args[0][1]
        assert args[0] == "AUDIT"
        assert json.loads(args[1]) == {"path": "src/sibyl/risk/"}
        assert args[2] == 7


# ---------- claim_next ------------------------------------------------


class TestClaimNext:
    def test_returns_none_when_queue_empty(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            assert q.claim_next() is None

    def test_returns_none_for_empty_kinds(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            assert q.claim_next(kinds=[]) is None

    def test_invalid_kind_raises(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            with pytest.raises(ValueError, match="invalid kind"):
                q.claim_next(kinds=["BOGUS"])

    def test_uses_skip_locked(self, fake_db) -> None:
        """SELECT ... FOR UPDATE SKIP LOCKED prevents concurrent workers from racing."""
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row()
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q.claim_next(kinds=["AUDIT"])
        first_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "FOR UPDATE SKIP LOCKED" in first_sql

    def test_marks_claimed_with_worker_id(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row()
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            t = q.claim_next(kinds=["AUDIT"], worker_id="07-research-audit.sh")
        assert t is not None
        assert t.status == "claimed"
        assert t.claimed_by == "07-research-audit.sh"
        update_sql = mock_cursor.execute.call_args_list[1][0][0]
        assert "UPDATE research_queue" in update_sql
        assert "status='claimed'" in update_sql

    def test_default_worker_id_used_when_none(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row()
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            t = q.claim_next(kinds=["AUDIT"])
        assert t is not None
        assert t.claimed_by  # populated with hostname:pid:user


# ---------- complete / fail / cancel ---------------------------------


class TestTerminalTransitions:
    def test_complete_writes_outcome_and_evidence(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 1
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q.complete(7, {"findings_count": 2}, evidence_uri="data/research/audit_7.json")
        sql, args = mock_cursor.execute.call_args[0]
        assert "status='completed'" in sql
        assert json.loads(args[0]) == {"findings_count": 2}
        assert args[1] == "data/research/audit_7.json"
        assert args[2] == 7

    def test_complete_rejects_non_dict_outcome(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            with pytest.raises(TypeError, match="outcome must be dict"):
                q.complete(7, "result string")  # type: ignore[arg-type]

    def test_complete_idempotency_guard(self, fake_db) -> None:
        """If the row was already completed/cancelled, complete() raises."""
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 0
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            with pytest.raises(RuntimeError, match="not in claimable state"):
                q.complete(7, {"x": 1})

    def test_fail_terminal(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q.fail(11, "claude exited 1")
        sql = mock_cursor.execute.call_args[0][0]
        assert "status='failed'" in sql

    def test_fail_with_retry_requeues(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q.fail(11, "transient", retry=True)
        sql = mock_cursor.execute.call_args[0][0]
        assert "status='queued'" in sql
        assert "retry_count=retry_count+1" in sql

    def test_cancel(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q.cancel(13)
        sql = mock_cursor.execute.call_args[0][0]
        assert "status='cancelled'" in sql


# ---------- read-side ------------------------------------------------


class TestReadSide:
    def test_get_returns_ticket(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row(ticket_id=99)
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            t = q.get(99)
        assert t is not None
        assert t.ticket_id == 99

    def test_get_returns_none_for_missing(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            assert q.get(999_999) is None

    def test_list_with_filters(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchall.return_value = [_ticket_row(ticket_id=i) for i in range(1, 4)]
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            results = q.list_tickets(status="queued", kind="AUDIT", limit=10)
        assert len(results) == 3
        sql, args = mock_cursor.execute.call_args[0]
        assert "WHERE status = %s AND kind = %s" in sql
        assert args == ("queued", "AUDIT", 10)

    def test_list_invalid_status_rejected(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            with pytest.raises(ValueError, match="invalid status"):
                q.list_tickets(status="bogus")

    def test_stats_groups_by_kind_status(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchall.return_value = [
            ("AUDIT", "completed", 8),
            ("AUDIT", "queued", 2),
            ("HYPOTHESIS", "completed", 3),
        ]
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            s = q.stats(window_hours=168)
        assert s["AUDIT"] == {"completed": 8, "queued": 2}
        assert s["HYPOTHESIS"] == {"completed": 3}

    def test_recent_outcomes_filtered_by_kind(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchall.return_value = [_ticket_row(status="completed", ticket_id=1)]
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            results = q.recent_outcomes(kind="AUDIT", hours=48)
        assert len(results) == 1
        sql, args = mock_cursor.execute.call_args[0]
        assert "kind = %s" in sql
        assert args == (48, "AUDIT")


# ---------- worker id helper -----------------------------------------


class TestWorkerId:
    def test_default_worker_id_uses_routine_env(self, monkeypatch) -> None:
        monkeypatch.setenv("ROUTINE", "07-research-audit")
        wid = _default_worker_id()
        assert "07-research-audit" in wid
        assert ":" in wid  # host:pid:routine format

    def test_default_worker_id_falls_back_to_user(self, monkeypatch) -> None:
        monkeypatch.delenv("ROUTINE", raising=False)
        monkeypatch.setenv("USER", "dro")
        wid = _default_worker_id()
        assert "dro" in wid

    def test_default_worker_id_unknown_when_no_env(self, monkeypatch) -> None:
        monkeypatch.delenv("ROUTINE", raising=False)
        monkeypatch.delenv("USER", raising=False)
        wid = _default_worker_id()
        assert "unknown" in wid
