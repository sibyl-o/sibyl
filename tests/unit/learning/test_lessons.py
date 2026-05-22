"""Tests for LessonsStore — the cross-side knowledge-sharing surface."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from sibyl.learning.lessons import VALID_KINDS, Lesson, LessonsStore


def _row(
    *,
    id: int = 1,
    source: str = "mac:claude-code",
    kind: str = "session_debrief",
    domain: str | None = "infra",
    summary: str = "test lesson",
    detail: dict | None = None,
    links: dict | None = None,
    confidence: float | None = 0.8,
    superseded_by: int | None = None,
) -> tuple:
    return (
        id,
        datetime(2026, 4, 26, 12, 0, 0, tzinfo=UTC),
        source,
        kind,
        domain,
        summary,
        detail if detail is not None else {"k": "v"},
        links,
        confidence,
        superseded_by,
    )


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


# ---- Lesson dataclass + from_row ----------------------------------


class TestLessonDataclass:
    def test_from_row_dict_detail(self) -> None:
        row = _row(detail={"commits": ["abc"], "loc": 870})
        lesson = Lesson.from_row(row)
        assert lesson.id == 1
        assert lesson.source == "mac:claude-code"
        assert lesson.kind == "session_debrief"
        assert lesson.detail == {"commits": ["abc"], "loc": 870}

    def test_from_row_string_detail_parsed_as_json(self) -> None:
        # PG psycopg2 sometimes returns JSONB as string depending on driver
        row = (
            1,
            datetime(2026, 4, 26, tzinfo=UTC),
            "mac:claude-code",
            "session_debrief",
            "infra",
            "x",
            json.dumps({"a": 1}),  # string, not dict
            None,
            None,
            None,
        )
        lesson = Lesson.from_row(row)
        assert lesson.detail == {"a": 1}

    def test_to_dict_serializes_datetime(self) -> None:
        lesson = Lesson.from_row(_row())
        d = lesson.to_dict()
        assert d["created_at"] == "2026-04-26T12:00:00+00:00"
        assert d["source"] == "mac:claude-code"
        assert d["detail"] == {"k": "v"}


# ---- write -------------------------------------------------------


class TestWrite:
    def test_minimal_write(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (42,)
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            store = LessonsStore()
            lid = store.write(
                source="mac:claude-code",
                kind="session_debrief",
                summary="ship anomaly subscriber",
                detail={"commit": "f0ab6135"},
            )
        assert lid == 42
        sql, args = cur.execute.call_args[0]
        assert "INSERT INTO lessons" in sql
        assert args[0] == "mac:claude-code"
        assert args[1] == "session_debrief"
        assert args[2] is None  # domain
        assert args[3] == "ship anomaly subscriber"

    def test_full_write_with_links_and_confidence(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (7,)
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().write(
                source="auto:tournament",
                kind="auto_promotion",
                domain="equities",
                summary="auto-promoted equities_v8d",
                detail={"DSR": 0.71, "streak": 5, "ic_delta": 0.025},
                links={"audit_id": 12345, "model_id": "equities_v8d"},
                confidence=0.92,
            )
        args = cur.execute.call_args[0][1]
        assert args[2] == "equities"
        assert json.loads(args[5]) == {
            "audit_id": 12345,
            "model_id": "equities_v8d",
        }
        assert args[6] == 0.92

    def test_invalid_kind_raises(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            store = LessonsStore()
            with pytest.raises(ValueError, match="invalid kind"):
                store.write(
                    source="mac:claude-code",
                    kind="not_a_real_kind",
                    summary="x",
                    detail={},
                )

    def test_non_dict_detail_raises(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            store = LessonsStore()
            with pytest.raises(TypeError, match="detail must be dict"):
                store.write(
                    source="mac:claude-code",
                    kind="session_debrief",
                    summary="x",
                    detail="oops",  # type: ignore[arg-type]
                )

    def test_empty_summary_raises(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            store = LessonsStore()
            with pytest.raises(ValueError, match="summary is required"):
                store.write(
                    source="x",
                    kind="manual",
                    summary="",
                    detail={},
                )

    def test_confidence_out_of_range_raises(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            store = LessonsStore()
            with pytest.raises(ValueError, match="confidence must be in"):
                store.write(
                    source="x",
                    kind="manual",
                    summary="x",
                    detail={},
                    confidence=1.5,
                )

    def test_non_dict_links_raises(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            store = LessonsStore()
            with pytest.raises(TypeError, match="links must be dict"):
                store.write(
                    source="x",
                    kind="manual",
                    summary="x",
                    detail={},
                    links="oops",  # type: ignore[arg-type]
                )


# ---- get + list_recent ---------------------------------------------


class TestRead:
    def test_get_returns_lesson(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = _row(id=99)
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            lesson = LessonsStore().get(99)
        assert lesson is not None
        assert lesson.id == 99

    def test_get_returns_none_when_missing(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = None
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            assert LessonsStore().get(123456) is None

    def test_list_recent_default_filters(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(id=1), _row(id=2)]
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            lessons = LessonsStore().list_recent()
        assert len(lessons) == 2
        sql = cur.execute.call_args[0][0]
        assert "created_at >= %s" in sql
        assert "ORDER BY created_at DESC" in sql
        assert "superseded_by IS NULL" in sql  # default include_superseded=False

    def test_list_recent_kind_filter(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(kind="anomaly")]
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().list_recent(kinds=["anomaly", "auto_promotion"])
        sql = cur.execute.call_args[0][0]
        assert "kind = ANY(%s)" in sql

    def test_list_recent_invalid_kind_raises(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            with pytest.raises(ValueError, match="invalid kind"):
                LessonsStore().list_recent(kinds=["not_a_kind"])

    def test_list_recent_source_like_pattern(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = []
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().list_recent(sources=["gmk:%"])
        sql = cur.execute.call_args[0][0]
        # LIKE composition for wildcard sources
        assert "source LIKE %s" in sql
        # And the param contains the wildcard pattern
        params = cur.execute.call_args[0][1]
        assert "gmk:%" in params

    def test_list_recent_source_exact(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = []
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().list_recent(sources=["mac:claude-code"])
        sql = cur.execute.call_args[0][0]
        # No wildcard → ANY() composition
        assert "source = ANY(%s)" in sql

    def test_list_recent_domain_filter(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = []
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().list_recent(domain="equities")
        sql = cur.execute.call_args[0][0]
        assert "domain = %s" in sql

    def test_list_recent_include_superseded(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = []
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().list_recent(include_superseded=True)
        sql = cur.execute.call_args[0][0]
        # Default WHERE clause should NOT include the superseded filter
        assert "superseded_by IS NULL" not in sql

    def test_list_recent_days_translates_to_cutoff(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = []
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().list_recent(days=30)
        params = cur.execute.call_args[0][1]
        cutoff = params[0]
        # Roughly 30 days ago, within a few seconds
        expected = datetime.now(UTC) - timedelta(days=30)
        assert abs((cutoff - expected).total_seconds()) < 5


# ---- supersede -----------------------------------------------------


class TestSupersede:
    def test_supersede_sets_pointer(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 1
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().supersede(old_id=10, new_id=42)
        sql, args = cur.execute.call_args[0]
        assert "UPDATE lessons SET superseded_by = %s" in sql
        assert args[0] == 42
        assert args[1] == 10

    def test_supersede_already_set_raises(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 0
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            with pytest.raises(RuntimeError, match="not found or already superseded"):
                LessonsStore().supersede(old_id=99, new_id=100)


# ---- lookup_by_topic (L1 consult layer) ----------------------------


class TestLookupByTopic:
    """Audit 2026-05-21 L1: topic-search for consult-on-incident sites."""

    def test_lookup_runs_ilike_query(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(summary="reconciliation_escalation tripped")]
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            rows = LessonsStore().lookup_by_topic("reconciliation_escalation", limit=5)
        sql, args = cur.execute.call_args.args
        assert "summary ILIKE %s" in sql
        assert "ORDER BY created_at DESC LIMIT %s" in sql
        assert args[0] == "%reconciliation_escalation%"
        assert args[-1] == 5
        assert len(rows) == 1

    def test_lookup_empty_topic_short_circuits(self, fake_db) -> None:
        db, cur = fake_db
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            assert LessonsStore().lookup_by_topic("") == []
        cur.execute.assert_not_called()

    def test_lookup_excludes_superseded_by_default(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = []
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().lookup_by_topic("daily_loss")
        sql, _ = cur.execute.call_args.args
        assert "superseded_by IS NULL" in sql

    def test_lookup_includes_superseded_when_requested(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = []
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            LessonsStore().lookup_by_topic("daily_loss", include_superseded=True)
        sql, _ = cur.execute.call_args.args
        assert "superseded_by IS NULL" not in sql


class TestModuleLookupByTopic:
    """The module-level best-effort wrapper used by KillSwitch/FlashCrash."""

    def test_wrapper_returns_dicts_on_success(self, fake_db) -> None:
        from sibyl.learning import lessons as lessons_mod

        db, cur = fake_db
        cur.fetchall.return_value = [_row(summary="reconciliation_escalation tripped")]
        with patch("sibyl.learning.lessons.get_db", return_value=db):
            out = lessons_mod.lookup_by_topic("reconciliation_escalation")
        assert len(out) == 1
        assert out[0]["summary"] == "reconciliation_escalation tripped"
        assert "id" in out[0]
        assert "summary" in out[0]

    def test_wrapper_returns_empty_on_db_failure(self) -> None:
        """No PG / table missing / network glitch must not propagate."""
        from sibyl.learning import lessons as lessons_mod

        with patch(
            "sibyl.learning.lessons.LessonsStore",
            side_effect=RuntimeError("no db"),
        ):
            assert lessons_mod.lookup_by_topic("any") == []


# ---- VALID_KINDS sanity --------------------------------------------


class TestKindEnum:
    def test_kinds(self) -> None:
        """8 kinds since auto_clear was added for the halt scrubber (W7)."""
        assert VALID_KINDS == frozenset(
            {
                "session_debrief",
                "routine_outcome",
                "anomaly",
                "auto_promotion",
                "auto_deprecation",
                "auto_clear",
                "manual",
                "synthesis",
            }
        )
