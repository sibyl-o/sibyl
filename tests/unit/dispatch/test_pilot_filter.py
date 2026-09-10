"""Pilot claim filter (proposal 2026-09-09 step 6) — ``DispatchQueue.claim_next``.

Same ``fake_db`` MagicMock harness as ``test_queue.py``: the contract under
test is the SQL the claim emits (the predicates live in the ``WHERE`` of the
``FOR UPDATE SKIP LOCKED`` query, so a rejected row is never locked), the
params threaded into it, the skipped-row enumeration + once-per-hour log
dedup, and the ``ack`` / ``cancel(reason=)`` / ``list_by_source`` write and
read sides. The SQL's SEMANTICS were proven against real Postgres on a temp
table before this file was written (regex-guarded ``::timestamptz`` cast,
``COALESCE`` fallback to ``created_at``, ``= ANY`` on ``payload->>'class'``).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from sibyl.dispatch import queue as q
from sibyl.dispatch.queue import (
    DEFAULT_MAX_TASK_AGE_DAYS,
    MAX_TASK_AGE_ENV,
    PILOT_CLASSES_ENV,
    SKIP_CLASS_NOT_IN_PILOT,
    SKIP_STALE_NEEDS_ACK,
    SKIP_UNCLASSIFIED,
    DispatchQueue,
    _claim_filter_sql,
    _max_task_age_days,
    _pilot_classes,
    _should_log_skip,
    skip_reason,
)

# ---------- harness (same shape as test_queue.py) ---------------------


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
        now if status in q.TERMINAL_STATUSES else None,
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


# ---------- env predicates -------------------------------------------


class TestEnvPredicates:
    def test_pilot_classes_unset_is_off(self, monkeypatch) -> None:
        monkeypatch.delenv(PILOT_CLASSES_ENV, raising=False)
        assert _pilot_classes() is None

    def test_pilot_classes_parses_comma_list(self, monkeypatch) -> None:
        monkeypatch.setenv(PILOT_CLASSES_ENV, " docs, tests ,lint,")
        assert _pilot_classes() == frozenset({"docs", "tests", "lint"})

    def test_pilot_classes_set_but_empty_is_a_pause(self, monkeypatch) -> None:
        """Set-to-nothing = filter ON with an empty set (nothing claims)."""
        monkeypatch.setenv(PILOT_CLASSES_ENV, "")
        assert _pilot_classes() == frozenset()

    def test_max_age_default_14(self, monkeypatch) -> None:
        monkeypatch.delenv(MAX_TASK_AGE_ENV, raising=False)
        assert _max_task_age_days() == DEFAULT_MAX_TASK_AGE_DAYS == 14.0

    @pytest.mark.parametrize("raw", ["0", "-3"])
    def test_max_age_nonpositive_disables(self, monkeypatch, raw) -> None:
        monkeypatch.setenv(MAX_TASK_AGE_ENV, raw)
        assert _max_task_age_days() is None

    def test_max_age_malformed_falls_back_to_default(self, monkeypatch, caplog) -> None:
        monkeypatch.setenv(MAX_TASK_AGE_ENV, "soon")
        with caplog.at_level(logging.WARNING):
            assert _max_task_age_days() == 14.0
        assert "invalid" in caplog.text

    def test_max_age_custom(self, monkeypatch) -> None:
        monkeypatch.setenv(MAX_TASK_AGE_ENV, "7")
        assert _max_task_age_days() == 7.0


# ---------- SQL composition ------------------------------------------


class TestClaimFilterSql:
    def test_both_off_is_legacy_query(self) -> None:
        assert _claim_filter_sql(None, None) == ("", [])

    def test_classes_only(self) -> None:
        sql, params = _claim_filter_sql(frozenset({"tests", "docs"}), None)
        assert "(payload->>'class') = ANY(%s)" in sql
        assert "acked_at" not in sql
        assert params == [["docs", "tests"]]  # sorted → deterministic SQL params

    def test_age_only(self) -> None:
        sql, params = _claim_filter_sql(None, 14.0)
        assert "payload->>'acked_at'" in sql
        assert "::timestamptz" in sql
        assert "created_at)" in sql  # COALESCE(... , created_at)
        assert "interval '1 day'" in sql
        assert params == [14.0]

    def test_cast_is_guarded_by_case(self) -> None:
        """A hand-edited non-ISO acked_at must not raise inside the claim: the
        cast sits in a CASE whose regex guard is evaluated first."""
        assert q._ACKED_AT_SQL.startswith("COALESCE(CASE WHEN (payload->>'acked_at') ~ ")
        assert "THEN (payload->>'acked_at')::timestamptz END" in q._ACKED_AT_SQL

    def test_both(self) -> None:
        sql, params = _claim_filter_sql(frozenset({"docs"}), 3.0)
        assert sql.index("ANY(%s)") < sql.index("acked_at")
        assert params == [["docs"], 3.0]


# ---------- skip reasons + log dedup ---------------------------------


class TestSkipReason:
    @pytest.mark.parametrize(
        ("task_class", "stale", "classes", "expected"),
        [
            ("docs", False, frozenset({"docs"}), None),
            (None, False, frozenset({"docs"}), SKIP_UNCLASSIFIED),
            ("", False, frozenset({"docs"}), SKIP_UNCLASSIFIED),
            ("ops", False, frozenset({"docs"}), f"{SKIP_CLASS_NOT_IN_PILOT}:ops"),
            ("docs", True, frozenset({"docs"}), SKIP_STALE_NEEDS_ACK),
            # class precedence over staleness: the fix is classification, not ack
            (None, True, frozenset({"docs"}), SKIP_UNCLASSIFIED),
            # filter OFF: only staleness can reject
            (None, False, None, None),
            (None, True, None, SKIP_STALE_NEEDS_ACK),
            ("anything", True, None, SKIP_STALE_NEEDS_ACK),
        ],
    )
    def test_table(self, task_class, stale, classes, expected) -> None:
        assert skip_reason(task_class, stale=stale, classes=classes) == expected


class TestSkipLogDedup:
    def setup_method(self) -> None:
        q._SKIP_LOG_STAMPS.clear()

    def test_once_per_hour_per_row_per_reason(self) -> None:
        assert _should_log_skip(7, "stale_needs_ack", now_mono=1000.0)
        assert not _should_log_skip(7, "stale_needs_ack", now_mono=1000.0 + 3599.0)
        assert _should_log_skip(7, "stale_needs_ack", now_mono=1000.0 + 3600.0)

    def test_reason_change_relogs(self) -> None:
        assert _should_log_skip(7, "unclassified", now_mono=0.0)
        assert _should_log_skip(7, "stale_needs_ack", now_mono=1.0)

    def test_rows_independent(self) -> None:
        assert _should_log_skip(1, "unclassified", now_mono=0.0)
        assert _should_log_skip(2, "unclassified", now_mono=0.0)


# ---------- claim_next end to end (mocked PG) -------------------------


@pytest.fixture(autouse=True)
def _clear_stamps():
    q._SKIP_LOG_STAMPS.clear()
    yield
    q._SKIP_LOG_STAMPS.clear()


def _claim_sql_and_params(mock_cursor):
    call = mock_cursor.execute.call_args_list[0]
    return call[0][0], call[0][1] if len(call[0]) > 1 else ()


class TestClaimNextFilter:
    def test_filter_off_and_age_disabled_is_legacy_behaviour(self, fake_db, monkeypatch) -> None:
        monkeypatch.delenv(PILOT_CLASSES_ENV, raising=False)
        monkeypatch.setenv(MAX_TASK_AGE_ENV, "0")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row()
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
        ):
            t = DispatchQueue().claim_next(worker_session="w")
        assert t is not None and t.status == "claimed"
        sql, params = _claim_sql_and_params(mock_cursor)
        assert "payload->>" not in sql
        assert "FOR UPDATE SKIP LOCKED" in sql
        assert params == ()
        # No enumeration query either: exactly SELECT + UPDATE.
        assert len(mock_cursor.execute.call_args_list) == 2

    def test_default_env_applies_only_the_age_gate(self, fake_db, monkeypatch) -> None:
        monkeypatch.delenv(PILOT_CLASSES_ENV, raising=False)
        monkeypatch.delenv(MAX_TASK_AGE_ENV, raising=False)
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        mock_cursor.fetchall.return_value = []
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
        ):
            assert DispatchQueue().claim_next() is None
        sql, params = _claim_sql_and_params(mock_cursor)
        assert "acked_at" in sql and "ANY(%s)" not in sql
        assert params == (14.0,)

    def test_filter_on_threads_classes_into_where(self, fake_db, monkeypatch) -> None:
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs,tests,lint")
        monkeypatch.setenv(MAX_TASK_AGE_ENV, "14")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row(payload={"class": "docs"})
        mock_cursor.fetchall.return_value = []
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
        ):
            t = DispatchQueue().claim_next(worker_session="w")
        assert t is not None
        sql, params = _claim_sql_and_params(mock_cursor)
        assert "WHERE status = 'queued'" in sql
        assert "(payload->>'class') = ANY(%s)" in sql
        assert "FOR UPDATE SKIP LOCKED" in sql
        assert params == (["docs", "lint", "tests"], 14.0)
        # The predicates precede ORDER BY/LIMIT — they are part of the locked
        # SELECT, not a post-filter.
        assert sql.index("ANY(%s)") < sql.index("ORDER BY")

    def test_skipped_rows_logged_with_reason(self, fake_db, monkeypatch, caplog) -> None:
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs,tests,lint")
        monkeypatch.setenv(MAX_TASK_AGE_ENV, "14")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None  # nothing claimable
        # enumeration: (dispatch_id, class, stale)
        mock_cursor.fetchall.return_value = [
            (3, None, False),  # unclassified
            (4, "ops", False),  # class not in pilot
            (2, "docs", True),  # stale
            (9, "docs", False),  # claimable — lost the ORDER BY race; not logged
        ]
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
            caplog.at_level(logging.WARNING, logger="sibyl.dispatch.queue"),
        ):
            assert DispatchQueue().claim_next() is None
        msgs = [r.getMessage() for r in caplog.records]
        assert any("dispatch 3: unclassified" in m for m in msgs)
        assert any("dispatch 4: class_not_in_pilot:ops" in m for m in msgs)
        assert any("dispatch 2: stale_needs_ack" in m for m in msgs)
        assert not any("dispatch 9" in m for m in msgs)
        # The enumeration is read-only: no FOR UPDATE on the visibility query.
        enum_sql = mock_cursor.execute.call_args_list[-1][0][0]
        assert "FOR UPDATE" not in enum_sql
        assert "payload->>'class'" in enum_sql

    def test_skip_log_is_deduped_across_claims(self, fake_db, monkeypatch, caplog) -> None:
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        mock_cursor.fetchall.return_value = [(3, None, False)]
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
            caplog.at_level(logging.WARNING, logger="sibyl.dispatch.queue"),
        ):
            dq = DispatchQueue()
            dq.claim_next()
            dq.claim_next()
        assert sum("dispatch 3: unclassified" in r.getMessage() for r in caplog.records) == 1

    def test_enumeration_failure_never_breaks_a_claim(self, fake_db, monkeypatch) -> None:
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row(payload={"class": "docs"})
        mock_db.get_connection.side_effect = RuntimeError("pg read replica down")
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
        ):
            t = DispatchQueue().claim_next(worker_session="w")
        assert t is not None and t.status == "claimed"

    def test_filter_on_still_enumerates_after_a_successful_claim(
        self, fake_db, monkeypatch, caplog
    ) -> None:
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = _task_row(dispatch_id=1, payload={"class": "docs"})
        mock_cursor.fetchall.return_value = [(4, "ops", False)]
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
            caplog.at_level(logging.WARNING, logger="sibyl.dispatch.queue"),
        ):
            assert DispatchQueue().claim_next(worker_session="w") is not None
        assert any("dispatch 4: class_not_in_pilot:ops" in r.getMessage() for r in caplog.records)


# ---------- ack / cancel(reason) / list_by_source --------------------


class TestAck:
    def test_ack_merges_acked_at_into_payload(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 1
        stamp = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            assert DispatchQueue().ack(7, now=stamp) is True
        sql, args = mock_cursor.execute.call_args[0]
        assert "payload = COALESCE(payload, '{}'::jsonb) || %s::jsonb" in sql
        assert "status NOT IN ('completed','failed','cancelled')" in sql
        assert json.loads(args[0]) == {"acked_at": "2026-09-10T12:00:00+00:00"}
        assert args[1] == 7

    def test_ack_terminal_or_missing_row_is_false(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 0
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            assert DispatchQueue().ack(404) is False


class TestCancelReason:
    def test_cancel_without_reason_is_unchanged(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().cancel(13)
        sql, args = mock_cursor.execute.call_args[0]
        assert "status='cancelled'" in sql and "error_message" not in sql
        assert args == (13,)

    def test_cancel_with_reason_records_it(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().cancel(13, reason="plan_superseded")
        sql, args = mock_cursor.execute.call_args[0]
        assert "status='cancelled'" in sql and "error_message=%s" in sql
        assert args == ("plan_superseded", 13)

    @pytest.mark.parametrize("reason", [None, "plan_superseded"])
    def test_cancel_excludes_every_terminal_status_including_failed(self, fake_db, reason) -> None:
        """A failed row already carries the error that ended it; overwriting
        that with `cancelled`/`plan_superseded` would erase why it died."""
        mock_db, mock_cursor = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().cancel(13, reason=reason)
        sql, _args = mock_cursor.execute.call_args[0]
        assert "status NOT IN ('completed','failed','cancelled')" in sql


class TestFailTransitionGuard:
    """`fail()` may only move a row OUT of claimed/in_progress (panel R1)."""

    @pytest.mark.parametrize("retry", [True, False])
    def test_fail_is_scoped_to_claimed_or_in_progress(self, fake_db, retry) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 1
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().fail(13, "boom", retry=retry)
        sql, _args = mock_cursor.execute.call_args[0]
        assert "status IN ('claimed','in_progress')" in sql

    def test_fail_retry_cannot_resurrect_a_cancelled_row(self, fake_db, caplog) -> None:
        """The resurrection path: `seed` cancels a superseded row, then the
        worker that had already been handed it errors and calls
        `fail(retry=True)`. Pre-fix that wrote `queued` back over the
        operator's decision. rowcount 0 = the UPDATE matched nothing."""
        mock_db, mock_cursor = fake_db
        mock_cursor.rowcount = 0  # the row is cancelled — no match
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            caplog.at_level(logging.WARNING, logger="sibyl.dispatch.queue"),
        ):
            DispatchQueue().fail(13, "worker died", retry=True)
        sql, _args = mock_cursor.execute.call_args[0]
        assert "status='queued'" in sql
        assert "status IN ('claimed','in_progress')" in sql
        msgs = " ".join(r.getMessage() for r in caplog.records)
        assert "did not transition" in msgs
        assert not any("retrying dispatch 13" in r.getMessage() for r in caplog.records)


class TestListBySource:
    def test_filters_on_payload_source(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchall.return_value = [_task_row(dispatch_id=5, payload={"source": "p.md"})]
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            rows = DispatchQueue().list_by_source("p.md")
        assert [r.dispatch_id for r in rows] == [5]
        sql, args = mock_cursor.execute.call_args[0]
        assert "payload->>'source' = %s" in sql
        assert args == ("p.md",)

    def test_no_limit_caps_supersession(self, fake_db) -> None:
        """Panel R15: a LIMIT here silently caps supersession — old-sha rows
        past the cap stay claimable and their task lines get re-seeded."""
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchall.return_value = []
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            DispatchQueue().list_by_source("p.md")
        sql, _args = mock_cursor.execute.call_args[0]
        assert "LIMIT" not in sql.upper()

    def test_empty_source_rejected(self, fake_db) -> None:
        mock_db, _ = fake_db
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            with pytest.raises(ValueError, match="source"):
                DispatchQueue().list_by_source("")
