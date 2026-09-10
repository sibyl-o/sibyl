"""Pilot claim filter (proposal 2026-09-09 step 6) — ``DispatchQueue.claim_next``.

Same ``fake_db`` MagicMock harness as ``test_queue.py``: the contract under
test is the SQL the claim emits (the predicates live in the ``WHERE`` of the
``FOR UPDATE SKIP LOCKED`` query, so a rejected row is never locked), the
params threaded into it, the aggregated skipped-row visibility pass + the
once-per-hour per-row log dedup, and the ``ack`` / ``cancel(reason=)`` /
``list_by_source`` write and read sides.

The SQL's SEMANTICS need a real database, and one of them — that an
unparseable ``acked_at`` yields NULL instead of raising inside the claim —
is the whole point of migration 067. That lives in
``tests/integration/test_safe_timestamptz.py``, where Postgres' own parser
answers; a string-matching unit test could only re-assert the mistake.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from sibyl.dispatch import queue as q
from sibyl.dispatch.queue import (
    _ACKED_AT_SQL,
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
    _skip_reason_sql,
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

    @pytest.mark.parametrize("raw", ["soon", "nan", "NaN", "inf", "-inf", "Infinity"])
    def test_max_age_malformed_falls_back_to_default(self, monkeypatch, caplog, raw) -> None:
        """`float("nan")`/`float("inf")` do not raise (panel R16). `inf`
        disables the gate through a value that LOOKS configured, and `nan`
        makes every SQL comparison false so nothing is ever claimable."""
        monkeypatch.setenv(MAX_TASK_AGE_ENV, raw)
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
        assert "safe_timestamptz(" in sql
        assert "created_at)" in sql  # COALESCE(... , created_at)
        assert "interval '1 day'" in sql
        assert params == [14.0]

    def test_cast_goes_through_safe_timestamptz(self) -> None:
        """Panel R5: the old guard was a regex on the date PREFIX, which is
        not a parse — `2026-99-99T…` and `2024-02-30T…` both match it and
        both raise on the cast, inside the WHERE of a FOR UPDATE SKIP LOCKED,
        halting EVERY claim. Postgres' own parser decides now (migration
        067), and what it rejects is NULL → COALESCE → never acknowledged."""
        assert _ACKED_AT_SQL == "COALESCE(safe_timestamptz(payload->>'acked_at'), created_at)"
        assert "~ '^[0-9]{4}" not in _ACKED_AT_SQL  # the prefix regex is gone
        assert "::timestamptz" not in _ACKED_AT_SQL  # no bare cast in the claim

    def test_migration_067_defines_the_function_and_the_index(self) -> None:
        """The claim SQL is only safe if the function it names EXISTS."""
        from pathlib import Path

        mig = (
            Path(__file__).resolve().parents[3]
            / "migrations/versions/067_safe_timestamptz_and_dispatch_class_index.py"
        ).read_text(encoding="utf-8")
        assert "CREATE OR REPLACE FUNCTION safe_timestamptz(txt text)" in mig
        assert "EXCEPTION WHEN others THEN" in mig and "RETURN NULL" in mig
        # R9: the JSONB claim predicate needs an expression index to be sargable.
        assert "ON dispatch_tasks ((payload->>'class'))" in mig
        assert "WHERE status = 'queued'" in mig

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


class TestSkipReasonSql:
    """`_skip_reason_sql` must be `skip_reason` written in SQL (panel R4)."""

    def test_mirrors_the_python_precedence(self) -> None:
        sql = _skip_reason_sql(frozenset({"docs"}), "stale_expr")
        # class precedence first, staleness last, NULL = claimable
        assert sql.index(SKIP_UNCLASSIFIED) < sql.index(SKIP_CLASS_NOT_IN_PILOT)
        assert sql.index(SKIP_CLASS_NOT_IN_PILOT) < sql.index(SKIP_STALE_NEEDS_ACK)
        assert sql.endswith("ELSE NULL END")
        # an empty-string class is unclassified, same as a missing key
        assert "COALESCE(payload->>'class', '') = ''" in sql
        # the class rides into the reason string, as the Python does
        assert f"'{SKIP_CLASS_NOT_IN_PILOT}:' || (payload->>'class')" in sql

    def test_filter_off_leaves_only_the_stale_arm(self) -> None:
        sql = _skip_reason_sql(None, "stale_expr")
        assert SKIP_UNCLASSIFIED not in sql and SKIP_CLASS_NOT_IN_PILOT not in sql
        assert f"WHEN stale_expr THEN '{SKIP_STALE_NEEDS_ACK}'" in sql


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

    def test_stamps_older_than_the_window_are_pruned(self) -> None:
        """Panel R6: unbounded in the always-on listener, where
        `Restart=always` + `MemoryMax=4G` turns the OOM into a blip."""
        for did in range(500):
            _should_log_skip(did, "unclassified", now_mono=0.0)
        assert len(q._SKIP_LOG_STAMPS) == 500
        # One call an hour+ later evicts every stamp that can no longer
        # suppress anything (its own is re-added).
        _should_log_skip(999, "unclassified", now_mono=3600.0 + 1.0)
        assert set(q._SKIP_LOG_STAMPS) == {(999, "unclassified")}

    def test_a_live_stamp_is_not_pruned(self) -> None:
        _should_log_skip(1, "unclassified", now_mono=0.0)
        _should_log_skip(2, "unclassified", now_mono=3599.0)
        assert (1, "unclassified") in q._SKIP_LOG_STAMPS


# ---------- claim_next end to end (mocked PG) -------------------------


@pytest.fixture(autouse=True)
def _clear_stamps():
    # BOTH dedup stores: the per-row stamps and (S4) the per-reason summary
    # state. Module-level dicts leak across tests otherwise, and under random
    # ordering that turns a real regression into a flake.
    q._SKIP_LOG_STAMPS.clear()
    q._SKIP_SUMMARY_STATE.clear()
    yield
    q._SKIP_LOG_STAMPS.clear()
    q._SKIP_SUMMARY_STATE.clear()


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

    def test_skipped_rows_logged_with_counts_and_a_bounded_id_sample(
        self, fake_db, monkeypatch, caplog
    ) -> None:
        """Panel R4: counts are exact over the WHOLE queued set (the reason
        is computed in SQL and aggregated), only the id sample is bounded —
        so a pilot row behind 200 `ops` rows is no longer invisible."""
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs,tests,lint")
        monkeypatch.setenv(MAX_TASK_AGE_ENV, "14")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None  # nothing claimable
        # enumeration: (reason, count, oldest-id sample)
        mock_cursor.fetchall.return_value = [
            ("class_not_in_pilot:ops", 431, [4, 5, 6, 7, 8], ["ops"] * 5),
            ("stale_needs_ack", 2, [2, 11], ["docs", "tests"]),
            ("unclassified", 1, [3], [""]),
        ]
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
            caplog.at_level(logging.WARNING, logger="sibyl.dispatch.queue"),
        ):
            assert DispatchQueue().claim_next() is None
        msgs = [r.getMessage() for r in caplog.records]
        assert any("class_not_in_pilot:ops — 431 queued row(s)" in m for m in msgs)
        assert any("stale_needs_ack — 2 queued row(s)" in m for m in msgs)
        assert any("unclassified — 1 queued row(s)" in m for m in msgs)
        assert any("oldest: 4, 5, 6, 7, 8" in m for m in msgs)
        # the sampled ids also get their own greppable line
        assert any("dispatch 3: unclassified" in m for m in msgs)
        enum_sql = mock_cursor.execute.call_args_list[-1][0][0]
        # Read-only, aggregated, and NOT capped to a page of rows.
        assert "FOR UPDATE" not in enum_sql
        assert "COUNT(*)" in enum_sql and "GROUP BY reason" in enum_sql
        assert f"[1:{q._SKIP_SAMPLE_LIMIT}]" in enum_sql
        assert "LIMIT" not in enum_sql.upper()

    def test_the_per_row_skip_line_names_the_class(self, fake_db, monkeypatch, caplog) -> None:
        """Panel round 2, O4: the class rides the reason string for
        `class_not_in_pilot:<class>`, but NOT for `stale_needs_ack` — where it
        is exactly what says whether an `ack` would help. The class sample is
        aggregated with the SAME ordering as the id sample, so the two zip."""
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs,tests,lint")
        monkeypatch.setenv(MAX_TASK_AGE_ENV, "14")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        mock_cursor.fetchall.return_value = [
            ("stale_needs_ack", 2, [2, 11], ["docs", "tests"]),
            ("unclassified", 1, [3], [""]),
        ]
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
            caplog.at_level(logging.WARNING, logger="sibyl.dispatch.queue"),
        ):
            assert DispatchQueue().claim_next() is None
        msgs = [r.getMessage() for r in caplog.records]
        assert any("dispatch 2: stale_needs_ack (class=docs)" in m for m in msgs)
        assert any("dispatch 11: stale_needs_ack (class=tests)" in m for m in msgs)
        # An unclassified row has no class to name — say so, don't say "None".
        assert any("dispatch 3: unclassified (class=-)" in m for m in msgs)
        enum_sql = mock_cursor.execute.call_args_list[-1][0][0]
        assert enum_sql.count("ORDER BY created_at ASC, dispatch_id ASC") == 2
        assert "payload->>'class' AS task_class" in enum_sql

    def test_skip_log_is_deduped_across_claims(self, fake_db, monkeypatch, caplog) -> None:
        """Both lines are deduped — the per-row detail AND (panel round 2,
        S4) the per-reason COUNT summary."""
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        mock_cursor.fetchall.return_value = [("unclassified", 1, [3], [""])]
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
            caplog.at_level(logging.WARNING, logger="sibyl.dispatch.queue"),
        ):
            dq = DispatchQueue()
            dq.claim_next()
            dq.claim_next()
        msgs = [r.getMessage() for r in caplog.records]
        assert sum("dispatch 3: unclassified" in m for m in msgs) == 1
        # The summary used to fire unconditionally per reason per pass, and
        # `_log_skipped` runs on EVERY `claim_next` while the filter is on —
        # which the shipped paused state guarantees. At the listener's 300s
        # fallback poll that was ~860 warnings/day at three reasons, forever.
        assert sum("unclassified — 1 queued row(s)" in m for m in msgs) == 1

    def test_a_changed_count_re_emits_the_summary_immediately(
        self, fake_db, monkeypatch, caplog
    ) -> None:
        """A count is STATE, not an event: a change is news and must not have
        to wait out the dedup window. Silence means "nothing moved"."""
        monkeypatch.setenv(PILOT_CLASSES_ENV, "docs")
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = None
        passes = iter(
            [
                [("unclassified", 1, [3], [""])],
                [("unclassified", 1, [3], [""])],  # unchanged → suppressed
                [("unclassified", 2, [3, 9], ["", ""])],  # changed → emitted
            ]
        )
        mock_cursor.fetchall.side_effect = lambda: next(passes)
        with (
            patch("sibyl.dispatch.queue.get_db", return_value=mock_db),
            patch.object(DispatchQueue, "reclaim_stale"),
            caplog.at_level(logging.WARNING, logger="sibyl.dispatch.queue"),
        ):
            dq = DispatchQueue()
            for _ in range(3):
                dq.claim_next()
        msgs = [r.getMessage() for r in caplog.records]
        assert sum("unclassified — 1 queued row(s)" in m for m in msgs) == 1
        assert sum("unclassified — 2 queued row(s)" in m for m in msgs) == 1

    def test_the_summary_repeats_once_the_window_lapses(self) -> None:
        """The dedup is a window, not a mute: an unchanged count is said again
        every hour, so a long-stuck queue never goes permanently silent."""
        q._SKIP_SUMMARY_STATE.clear()
        try:
            assert q._should_log_summary("unclassified", 3, now_mono=1000.0)
            assert not q._should_log_summary("unclassified", 3, now_mono=1000.0 + 3599.0)
            assert q._should_log_summary("unclassified", 3, now_mono=1000.0 + 3600.0)
            # A different reason is tracked independently.
            assert q._should_log_summary("stale_needs_ack", 3, now_mono=1000.0 + 3600.0)
            # Lapsed entries are dropped rather than accumulating per reason.
            q._should_log_summary("unclassified", 3, now_mono=1000.0 + 7300.0)
            assert "stale_needs_ack" not in q._SKIP_SUMMARY_STATE
        finally:
            q._SKIP_SUMMARY_STATE.clear()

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
        mock_cursor.fetchall.return_value = [("class_not_in_pilot:ops", 1, [4])]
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


# ---------- the pre-migration startup probe (panel round 2, O6) -------


class TestClaimSchemaProbe:
    """`claim_next`'s WHERE calls `safe_timestamptz(text)`, created by
    migration 067. Both drivers are systemd-started — the listener with
    `Restart=always` and `WantedBy=default.target` — so a crash or a reboot
    between `git pull` and `sibyl db migrate` re-execs the NEW code against
    the OLD schema and every claim raises 42883. In the shipped paused state
    a dead driver and a healthy one are externally identical, so this probe
    is the only thing that says which."""

    def test_present_function_is_no_error(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = (True,)
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            assert q.claim_schema_error() is None
        sql = mock_cursor.execute.call_args[0][0]
        assert f"to_regprocedure('{q.CLAIM_SCHEMA_FUNCTION}')" in sql

    def test_missing_function_names_the_migration(self, fake_db) -> None:
        mock_db, mock_cursor = fake_db
        mock_cursor.fetchone.return_value = (False,)
        with patch("sibyl.dispatch.queue.get_db", return_value=mock_db):
            err = q.claim_schema_error()
        assert err is not None
        assert q.CLAIM_SCHEMA_MIGRATION in err
        assert "sibyl db migrate" in err
        # The S2 failure mode the probe exists to catch, said out loud.
        assert "alembic_version" in err

    def test_an_unreachable_database_also_refuses(self) -> None:
        """Fail CLOSED: a driver that cannot verify the schema must not go on
        to claim against it."""
        with patch("sibyl.dispatch.queue.get_db", side_effect=RuntimeError("no pg")):
            err = q.claim_schema_error()
        assert err is not None and "no pg" in err and "refusing to claim" in err
