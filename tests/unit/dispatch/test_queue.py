"""Tests for DispatchQueue (PG-backed, mocked).

Mirrors :mod:`tests.unit.research.test_queue` — same fake_db harness,
same coverage pattern (constants, dataclass deserialization, enqueue
validation, atomic claim, terminal transitions, read side).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from sibyl.dispatch.queue import (
    TERMINAL_STATUSES,
    VALID_STATUSES,
    DispatchQueue,
    DispatchTask,
    _default_worker_id,
)

# ---------- helpers ---------------------------------------------------


def _task_row(
    dispatch_id: int = 1,
    parent_session: str = "test:parent",
    worker_session: str | None = None,
    subtask_brief: str = "do the thing",
    payload: dict | None = None,
    status: str = "queued",
    priority: int = 5,
    retry_count: int = 0,
    pr_url: str | None = None,
    outcome: dict | None = None,
    evidence_uri: str | None = None,
    error_message: str | None = None,
) -> tuple:
    """Build a row tuple matching queue._COLUMNS."""
    now = datetime.now(UTC)
    return (
        dispatch_id,
        parent_session,
        worker_session,
        subtask_brief,
        payload if payload is not None else {},
        status,
        priority,
        retry_count,
        pr_url,
        outcome,
        evidence_uri,
        error_message,
        now,
        now if status != "queued" else None,
        now if status in TERMINAL_STATUSES else None,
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
    def test_valid_statuses_complete(self) -> None:
        assert {
            "queued",
            "claimed",
            "in_progress",
            "completed",
            "failed",
            "cancelled",
        }.issubset(VALID_STATUSES)

    def test_terminal_subset(self) -> None:
        assert TERMINAL_STATUSES.issubset(VALID_STATUSES)
        assert TERMINAL_STATUSES == {"completed", "failed", "cancelled"}


# ---------- DispatchTask dataclass -----------------------------------


class TestTaskDeserialization:
    def test_from_row_dict_payload(self) -> None:
        row = _task_row(payload={"foo": "bar"})
        t = DispatchTask.from_row(row)
        assert t.dispatch_id == 1
        assert t.parent_session == "test:parent"
        assert t.payload == {"foo": "bar"}
        assert t.status == "queued"

    def test_from_row_string_payload(self) -> None:
        """psycopg2 may return JSONB as a string in some configurations."""
        row = list(_task_row())
        row[4] = json.dumps({"path": "src/sibyl/"})
        t = DispatchTask.from_row(tuple(row))
        assert t.payload == {"path": "src/sibyl/"}

    def test_from_row_null_outcome(self) -> None:
        t = DispatchTask.from_row(_task_row(outcome=None))
        assert t.outcome is None

    def test_from_row_dict_outcome(self) -> None:
        t = DispatchTask.from_row(_task_row(outcome={"summary": "ok"}, status="completed"))
        assert t.outcome == {"summary": "ok"}

    def test_pr_url_populated(self) -> None:
        t = DispatchTask.from_row(_task_row(pr_url="https://example.com/pr/1"))
        assert t.pr_url == "https://example.com/pr/1"


# ---------- enqueue ---------------------------------------------------


class TestEnqueue:
    def test_empty_parent_session_raises(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            q = DispatchQueue()
            with pytest.raises(ValueError, match="parent_session"):
                q.enqueue(parent_session="", subtask_brief="x")

    def test_empty_brief_raises(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            q = DispatchQueue()
            with pytest.raises(ValueError, match="subtask_brief"):
                q.enqueue(parent_session="p", subtask_brief="")

    def test_non_dict_payload_raises(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            q = DispatchQueue()
            with pytest.raises(TypeError, match="payload must be dict"):
                q.enqueue(parent_session="p", subtask_brief="x", payload=["not a dict"])  # type: ignore[arg-type]

    def test_enqueue_returns_dispatch_id(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = (42,)
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            q = DispatchQueue()
            did = q.enqueue(
                parent_session="dispatcher:1",
                subtask_brief="fix bug X",
                payload={"hint": "file.py:42"},
                priority=7,
            )
        assert did == 42
        sql = mock_cursor.execute.call_args[0][0]
        assert "INSERT INTO dispatch_tasks" in sql
        assert "RETURNING dispatch_id" in sql
        args = mock_cursor.execute.call_args[0][1]
        assert args[0] == "dispatcher:1"
        assert args[1] == "fix bug X"
        assert json.loads(args[2]) == {"hint": "file.py:42"}
        assert args[3] == 7

    def test_enqueue_default_payload_is_empty_object(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = (1,)
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().enqueue(parent_session="p", subtask_brief="x")
        args = mock_cursor.execute.call_args[0][1]
        assert json.loads(args[2]) == {}


# ---------- claim_next ------------------------------------------------


class TestClaimNext:
    def test_returns_none_when_queue_empty(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            q = DispatchQueue()
            assert q.claim_next() is None

    def test_uses_skip_locked(self, fake_db) -> None:
        """SELECT ... FOR UPDATE SKIP LOCKED prevents concurrent workers from racing."""
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row()
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),  # isolate from opportunistic sweep
        ):
            DispatchQueue().claim_next()
        first_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "FOR UPDATE SKIP LOCKED" in first_sql

    def test_orders_by_priority_then_created(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row()
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
        ):
            DispatchQueue().claim_next()
        first_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "ORDER BY priority DESC, created_at ASC" in first_sql

    def test_marks_claimed_with_worker_session(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row()
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
        ):
            t = DispatchQueue().claim_next(worker_session="worker-1")
        assert t is not None
        assert t.status == "claimed"
        assert t.worker_session == "worker-1"
        update_sql = mock_cursor.execute.call_args_list[1][0][0]
        assert "UPDATE dispatch_tasks" in update_sql
        assert "status='claimed'" in update_sql

    def test_default_worker_session_used_when_none(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row()
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            t = DispatchQueue().claim_next()
        assert t is not None
        assert t.worker_session  # populated with host:pid:user


# ---------- complete / fail / cancel ---------------------------------


class TestTerminalTransitions:
    def test_complete_writes_outcome_and_pr_url(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 1
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().complete(
                7,
                outcome={"summary": "ok", "commit": "abc123"},
                pr_url="https://example/pr/1",
                evidence_uri="git:branch@abc123",
            )
        sql, args = mock_cursor.execute.call_args[0]
        assert "status='completed'" in sql
        assert json.loads(args[0]) == {"summary": "ok", "commit": "abc123"}
        assert args[1] == "https://example/pr/1"
        assert args[2] == "git:branch@abc123"
        assert args[3] == 7

    def test_complete_rejects_non_dict_outcome(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            with pytest.raises(TypeError, match="outcome must be dict"):
                DispatchQueue().complete(7, outcome="result string")  # type: ignore[arg-type]

    def test_complete_idempotency_guard(self, fake_db) -> None:
        """If the row was already completed/cancelled, complete() raises."""
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 0
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            with pytest.raises(RuntimeError, match="not in claimable state"):
                DispatchQueue().complete(7, outcome={"x": 1})

    def test_fail_terminal(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 1  # the row WAS claimed/in_progress (fail()'s guard)
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().fail(11, "claude exited 1")
        sql = mock_cursor.execute.call_args[0][0]
        assert "status='failed'" in sql

    def test_fail_with_retry_requeues(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 1
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().fail(11, "transient", retry=True)
        sql = mock_cursor.execute.call_args[0][0]
        assert "status='queued'" in sql
        assert "retry_count=retry_count+1" in sql
        assert "worker_session=NULL" in sql

    def test_cancel(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().cancel(13)
        sql = mock_cursor.execute.call_args[0][0]
        assert "status='cancelled'" in sql


# ---------- read-side ------------------------------------------------


class TestReadSide:
    def test_get_returns_task(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row(dispatch_id=99)
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            t = DispatchQueue().get(99)
        assert t is not None
        assert t.dispatch_id == 99

    def test_get_returns_none_for_missing(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            assert DispatchQueue().get(999_999) is None

    def test_list_with_filters(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchall.return_value = [_task_row(dispatch_id=i) for i in range(1, 4)]
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            results = DispatchQueue().list_tasks(
                status="queued", parent_session="dispatcher:1", limit=10
            )
        assert len(results) == 3
        sql, args = mock_cursor.execute.call_args[0]
        assert "WHERE status = %s AND parent_session = %s" in sql
        assert args == ("queued", "dispatcher:1", 10)

    def test_list_invalid_status_rejected(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            with pytest.raises(ValueError, match="invalid status"):
                DispatchQueue().list_tasks(status="bogus")

    def test_stats_groups_by_status(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchall.return_value = [
            ("queued", 4),
            ("completed", 7),
            ("failed", 1),
        ]
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            s = DispatchQueue().stats(window_hours=168)
        assert s == {"queued": 4, "completed": 7, "failed": 1}


# ---------- worker id helper -----------------------------------------


class TestWorkerId:
    def test_default_worker_id_uses_routine_env(self, monkeypatch) -> None:
        monkeypatch.setenv("ROUTINE", "dispatch-worker")
        wid = _default_worker_id()
        assert "dispatch-worker" in wid
        assert ":" in wid  # host:pid:routine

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


class TestReclaimStale:
    """Orphaned claimed/in_progress tasks (worker SIGTERM'd mid-run) must be
    requeued, not stuck forever — the dispatch #28 wedge (flywheel audit bonus)."""

    def test_requeues_orphans_under_budget(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        # 1st fetchall = dead-letter pass (none); 2nd = requeue pass (id 28).
        mock_cursor.fetchall.side_effect = [[], [(28,)]]
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            reclaimed = DispatchQueue().reclaim_stale()
        assert reclaimed == [28]
        # The requeue UPDATE resets status + bumps retry_count + clears claim.
        requeue_sql = mock_cursor.execute.call_args_list[-1][0][0]
        assert "status='queued'" in requeue_sql
        assert "retry_count=retry_count+1" in requeue_sql
        assert "claimed_at=NULL" in requeue_sql
        assert "IN ('claimed','in_progress')" in requeue_sql

    def test_dead_letters_over_budget(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        # Dead-letter pass returns id 99; requeue pass returns none.
        mock_cursor.fetchall.side_effect = [[(99,)], []]
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            reclaimed = DispatchQueue().reclaim_stale()
        assert reclaimed == [99]
        dead_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "status='failed'" in dead_sql
        assert "retry_count >= %s" in dead_sql

    def test_timeout_and_budget_params_threaded(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchall.side_effect = [[], []]
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().reclaim_stale(timeout_s=600, max_retries=5)
        # Both passes get (timeout_s, max_retries).
        for call in mock_cursor.execute.call_args_list:
            assert call[0][1] == (600, 5)

    def test_default_stale_timeout_exceeds_worker_max_wait(self) -> None:
        """The reclaim sweep must never requeue a still-running worker: the
        default stale timeout has to exceed a live run's max wall-clock, with a
        margin for the CI watch (re-audit 2026-06-10 — the old 2h default fired
        on live gmk workers mid rate-limit-wait)."""
        from sibyl.dispatch import queue as q

        assert q._STALE_CLAIM_TIMEOUT_S > q._AUTODEV_MAX_WAIT_S
        assert q._STALE_CLAIM_TIMEOUT_S - q._AUTODEV_MAX_WAIT_S >= 1800

    def test_claim_next_sweeps_stale_first(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None  # empty queue
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale") as m,
        ):
            DispatchQueue().claim_next()
        m.assert_called_once()

    def test_claim_next_survives_reclaim_failure(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale", side_effect=RuntimeError("pg down")),
        ):
            # A sweep failure must not break claiming.
            assert DispatchQueue().claim_next() is None
