"""Tests for ResearchQueue (PG-backed, mocked)."""

from __future__ import annotations

import json
import time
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
    # reclaim_stale (now called opportunistically at the top of claim_next)
    # does `[int(r[0]) for r in cur.fetchall()]`; default to empty so the
    # comprehension is clean. Read-side tests override this as needed.
    mock_cursor.fetchall.return_value = []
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

    def test_deactivated_kinds_not_in_valid_kinds(self) -> None:
        # ADR-021 Phase 0: SENTIMENT_LABEL + ADVERSARIAL_VALIDATION are
        # DEACTIVATED (zero producers / zero consumers). They must not be
        # enqueueable any longer.
        assert "SENTIMENT_LABEL" not in VALID_KINDS
        assert "ADVERSARIAL_VALIDATION" not in VALID_KINDS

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

    @pytest.mark.parametrize("kind", ["SENTIMENT_LABEL", "ADVERSARIAL_VALIDATION"])
    def test_deactivated_kinds_rejected_on_enqueue(self, fake_db, kind: str) -> None:
        # ADR-021 Phase 0: these two kinds are deactivated, so enqueue() must
        # reject them exactly like any other unknown kind.
        mock_db, _ = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            with pytest.raises(ValueError, match="invalid kind"):
                q.enqueue(kind, {"x": 1})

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
            # Suppress the opportunistic reclaim so we assert the pure claim
            # statements (reclaim is covered by TestReclaimStale below).
            q._last_reclaim_monotonic = time.monotonic()
            q.claim_next(kinds=["AUDIT"])
        first_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "FOR UPDATE SKIP LOCKED" in first_sql

    def test_marks_claimed_with_worker_id(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row()
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q._last_reclaim_monotonic = time.monotonic()  # suppress opportunistic reclaim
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

    def test_payload_domain_scopes_the_claim(self, fake_db) -> None:
        """Per-domain runners only claim their own tickets (the wrong-domain leak fix)."""
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row()
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q._last_reclaim_monotonic = time.monotonic()  # suppress opportunistic reclaim
            q.claim_next(kinds=["TOURNAMENT_RUN"], payload_domain="equities")
        sql, params = mock_cursor.execute.call_args_list[0][0]
        assert "payload->>'domain'" in sql  # SELECT carries the domain predicate
        assert params["domain"] == "equities"
        assert params["kinds"] == ["TOURNAMENT_RUN"]

    def test_no_payload_domain_passes_null_filter(self, fake_db) -> None:
        """Omitting payload_domain → NULL → unfiltered (back-compat for non-domain runners)."""
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row()
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q._last_reclaim_monotonic = time.monotonic()
            q.claim_next(kinds=["AUDIT"])
        _sql, params = mock_cursor.execute.call_args_list[0][0]
        assert params["domain"] is None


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
        mock_cursor.fetchone.return_value = ("queued", 1)  # under budget → requeued
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q.fail(11, "transient", retry=True)
        sql = mock_cursor.execute.call_args[0][0]
        # New CASE-based budget guard: requeue or dead-letter by retry_count.
        assert "retry_count = retry_count + 1" in sql
        assert "'queued'" in sql
        assert "'failed'" in sql

    def test_retry_budget_guard_in_sql(self, fake_db) -> None:
        """fail(retry=True) must check the budget in SQL (the missing guard
        behind the 50x/430x retry storms)."""
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = ("queued", 1)
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            ResearchQueue().fail(11, "transient", retry=True)
        sql, params = mock_cursor.execute.call_args[0]
        assert "retry_count + 1 >= %(cap)s" in sql
        from sibyl.research.queue import _MAX_RETRIES

        assert params["cap"] == _MAX_RETRIES
        assert params["tid"] == 11

    def test_retry_budget_override(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = ("queued", 1)
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            ResearchQueue().fail(11, "transient", retry=True, max_retries=7)
        assert mock_cursor.execute.call_args[0][1]["cap"] == 7

    def test_release_requeues_without_consuming_budget(self, fake_db) -> None:
        """release() requeues a claimed ticket WITHOUT touching retry_count, so a
        capacity-stop can't dead-letter a good ticket (re-audit 2026-06-10)."""
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            ResearchQueue().release(11, note="register_failed:max_active")
        sql, args = mock_cursor.execute.call_args[0]
        assert "status='queued'" in sql
        assert "claimed_by=NULL" in sql and "claimed_at=NULL" in sql
        # Crucially, it does NOT bump retry_count (vs fail(retry=True)).
        assert "retry_count" not in sql
        # Panel 2026-08-05: release may only undo an ACTIVE hold — never
        # resurrect a ticket another worker completed/failed after a reclaim.
        assert "status IN ('claimed', 'in_progress')" in sql
        assert args == ("register_failed:max_active", 11)

    def test_release_noop_when_status_changed_underneath(self, fake_db, caplog) -> None:
        import logging

        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 0  # ticket was reclaimed/completed meanwhile
        with (
            patch("sibyl.research.queue.get_db", return_value=mock_db),
            caplog.at_level(logging.WARNING, logger="sibyl.research.queue"),
        ):
            ResearchQueue().release(11, note="x")
        assert any("release no-op" in r.message for r in caplog.records)

    def test_dead_letter_logs_error_when_budget_exhausted(self, fake_db, caplog) -> None:
        """When the SQL returns status='failed' (budget hit), log an error so
        the storm is visible instead of silently requeuing forever."""
        import logging

        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = ("failed", 3)  # budget exhausted
        with (
            patch("sibyl.research.queue.get_db", return_value=mock_db),
            caplog.at_level(logging.ERROR, logger="sibyl.research.queue"),
        ):
            ResearchQueue().fail(11, "register_failed:max_active", retry=True)
        assert any("dead-lettered" in r.message for r in caplog.records)

    def test_under_budget_logs_retry_not_error(self, fake_db, caplog) -> None:
        import logging

        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = ("queued", 1)
        with (
            patch("sibyl.research.queue.get_db", return_value=mock_db),
            caplog.at_level(logging.WARNING, logger="sibyl.research.queue"),
        ):
            ResearchQueue().fail(11, "transient", retry=True)
        assert any("retrying ticket" in r.message for r in caplog.records)
        assert not any("dead-lettered" in r.message for r in caplog.records)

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


# ---- reclaim_stale (crashed-worker recovery) ------------------------


class TestReclaimStale:
    """ResearchQueue.reclaim_stale: recover tickets orphaned by a crashed
    consumer (stuck in claimed/in_progress). Two UPDATEs in one txn —
    dead-letter exhausted poison tickets first, then re-queue budgeted ones.
    """

    def _q(self, mock_db):
        q = ResearchQueue()
        # Don't let the opportunistic path in claim_next interfere — these
        # tests call reclaim_stale() directly.
        q._last_reclaim_monotonic = time.monotonic()
        return q

    def test_two_statements_dead_letter_before_requeue(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            self._q(mock_db).reclaim_stale()
        # Exactly two UPDATEs, dead-letter first.
        assert mock_cursor.execute.call_count == 2
        dead_sql = mock_cursor.execute.call_args_list[0][0][0]
        requeue_sql = mock_cursor.execute.call_args_list[1][0][0]
        assert "status = 'failed'" in dead_sql
        assert "status = 'queued'" in requeue_sql

    def test_requeue_sql_shape_matches_fail_retry(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            self._q(mock_db).reclaim_stale()
        requeue_sql = mock_cursor.execute.call_args_list[1][0][0]
        assert "status = 'queued'" in requeue_sql
        assert "retry_count = q.retry_count + 1" in requeue_sql
        assert "claimed_by = NULL" in requeue_sql
        assert "claimed_at = NULL" in requeue_sql
        assert "FOR UPDATE SKIP LOCKED" in requeue_sql
        # Re-queue must NEVER stamp completed_at (the row is going back to live).
        assert "completed_at" not in requeue_sql

    def test_dead_letter_sql_shape(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            self._q(mock_db).reclaim_stale()
        dead_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "status = 'failed'" in dead_sql
        assert "retry_count >= %(max_retries)s" in dead_sql
        assert "completed_at = now()" in dead_sql
        assert "FOR UPDATE SKIP LOCKED" in dead_sql
        assert "dead-lettered" in dead_sql

    def test_both_statements_use_skip_locked(self, fake_db) -> None:
        """Concurrency invariant: never steal a row a live worker holds."""
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            self._q(mock_db).reclaim_stale()
        for call in mock_cursor.execute.call_args_list:
            assert "FOR UPDATE SKIP LOCKED" in call[0][0]

    def test_both_statements_have_outer_where_status_recheck(self, fake_db) -> None:
        """Transition-atomicity: a row that moved between subselect and
        UPDATE becomes a no-op."""
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            self._q(mock_db).reclaim_stale()
        for call in mock_cursor.execute.call_args_list:
            assert "q.status IN ('claimed', 'in_progress')" in call[0][0]

    def test_per_status_timeouts_in_requeue(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            self._q(mock_db).reclaim_stale(claimed_timeout_s=600, in_progress_timeout_s=3600)
        requeue_sql, requeue_params = mock_cursor.execute.call_args_list[1][0]
        assert "status = 'claimed'" in requeue_sql
        assert "status = 'in_progress'" in requeue_sql
        assert requeue_params["claimed_timeout_s"] == 600
        assert requeue_params["in_progress_timeout_s"] == 3600

    def test_returns_id_lists(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        # First fetchall (dead-letter) -> [11, 12]; second (requeue) -> [21, 22, 23].
        mock_cursor.fetchall.side_effect = [[(11,), (12,)], [(21,), (22,), (23,)]]
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            result = self._q(mock_db).reclaim_stale()
        assert result == {"dead_lettered": [11, 12], "requeued": [21, 22, 23]}

    def test_respects_limit_param(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            self._q(mock_db).reclaim_stale(limit=5)
        for call in mock_cursor.execute.call_args_list:
            sql, params = call[0]
            assert "LIMIT %(limit)s" in sql
            assert params["limit"] == 5

    def test_env_default_knobs_used(self, fake_db, monkeypatch) -> None:
        """reclaim_stale() with no kwargs uses the module-constant defaults."""
        mock_db, mock_cursor = fake_db
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            self._q(mock_db).reclaim_stale()
        # Default max_retries=3, claimed=600, in_progress=3600 (module consts).
        dead_params = mock_cursor.execute.call_args_list[0][0][1]
        requeue_params = mock_cursor.execute.call_args_list[1][0][1]
        assert dead_params["max_retries"] == 3
        assert requeue_params["claimed_timeout_s"] == 600
        assert requeue_params["in_progress_timeout_s"] == 3600


class TestClaimNextOpportunisticReclaim:
    """claim_next runs a throttled, fail-soft reclaim_stale before claiming."""

    def test_reclaim_fires_when_throttle_elapsed(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None  # empty queue
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q._last_reclaim_monotonic = 0.0  # forces elapsed >> throttle
            with patch.object(
                q, "reclaim_stale", return_value={"requeued": [], "dead_lettered": []}
            ) as spy:
                q.claim_next(kinds=["AUDIT"])
            spy.assert_called_once()
            assert q._last_reclaim_monotonic > 0.0  # stamp updated

    def test_reclaim_suppressed_within_throttle(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q._last_reclaim_monotonic = time.monotonic()  # just ran → within throttle
            with patch.object(q, "reclaim_stale") as spy:
                q.claim_next(kinds=["AUDIT"])
            spy.assert_not_called()

    def test_reclaim_error_does_not_block_claim(self, fake_db) -> None:
        """A reclaim failure must never stop a consumer from claiming work."""
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row(kind="AUDIT")
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            q._last_reclaim_monotonic = 0.0
            with patch.object(q, "reclaim_stale", side_effect=RuntimeError("pg down")):
                t = q.claim_next(kinds=["AUDIT"])
        assert t is not None
        assert t.status == "claimed"

    def test_claim_still_issues_its_own_select_and_update(self, fake_db) -> None:
        """Reclaim is additive — the claim SELECT + UPDATE are unchanged."""
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _ticket_row(kind="AUDIT")
        with patch("sibyl.research.queue.get_db", return_value=mock_db):
            q = ResearchQueue()
            with patch.object(
                q, "reclaim_stale", return_value={"requeued": [], "dead_lettered": []}
            ):
                q.claim_next(kinds=["AUDIT"])
        # With reclaim stubbed, the only executes are the claim SELECT + UPDATE.
        select_sql = mock_cursor.execute.call_args_list[0][0][0]
        update_sql = mock_cursor.execute.call_args_list[1][0][0]
        assert "status = 'queued'" in select_sql
        assert "FOR UPDATE SKIP LOCKED" in select_sql
        assert "status='claimed'" in update_sql
