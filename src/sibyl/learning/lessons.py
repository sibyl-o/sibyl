"""Cross-side lessons store — Mac sessions + gmk routines write here.

The two halves of the brain (Mac-side Claude Code, gmk-side OpenClaw +
claude-routines) didn't have a shared place to record what each
iteration learned. This module is the thin CRUD wrapper around the
``lessons`` table (migration 011).

Conventions:

* ``source`` follows ``<host>:<actor>`` — e.g. ``mac:claude-code``,
  ``gmk:07-research-audit``, ``auto:tournament``,
  ``auto:anomaly_subscriber``.
* ``kind`` is one of seven enum values (see :data:`VALID_KINDS`).
* ``detail`` is JSONB — schema-on-read.
* ``links`` carries pointers to the canonical source row
  (``audit_id``, ``ticket_id``, ``commit``, ``session_id``); lessons
  stay summaries, not duplicate data.
* ``superseded_by`` self-FK preserves the chain when a synthesis
  lesson aggregates raw lessons (never DELETE).

Usage::

    >>> from sibyl.learning.lessons import LessonsStore
    >>> LessonsStore().write(
    ...     source="mac:claude-code",
    ...     kind="session_debrief",
    ...     summary="OpenClaw chat-ops × portal integration shipped",
    ...     detail={"commits": ["a61c54a4", ...], "loc": 870},
    ...     domain="infra",
    ...     links={"session_id": "...", "branch": "main"},
    ... )
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)


VALID_KINDS = frozenset(
    {
        "session_debrief",  # Claude Code session ended (Mac)
        "routine_outcome",  # claude-routine completed (gmk cron)
        "anomaly",  # AnomalyToTicketSubscriber enqueued a ticket
        "auto_promotion",  # tournament auto-promoted a challenger
        "auto_deprecation",  # auto-deprecation event (future)
        "auto_clear",  # halt scrubber cleared a stale halt (W7)
        "manual",  # operator-written
        "synthesis",  # weekly synthesizer aggregating raw lessons
    }
)


@dataclass
class Lesson:
    """A row in the ``lessons`` table, post-deserialization."""

    id: int
    created_at: datetime
    source: str
    kind: str
    summary: str
    detail: dict[str, Any]
    domain: str | None = None
    links: dict[str, Any] | None = None
    confidence: float | None = None
    superseded_by: int | None = None
    caused_by_ticket_id: int | None = None

    @classmethod
    def from_row(cls, row: tuple[Any, ...]) -> Lesson:
        return cls(
            id=row[0],
            created_at=row[1],
            source=row[2],
            kind=row[3],
            domain=row[4],
            summary=row[5],
            detail=row[6] if isinstance(row[6], dict) else json.loads(row[6] or "{}"),
            links=(row[7] if row[7] is None or isinstance(row[7], dict) else json.loads(row[7])),
            confidence=row[8],
            superseded_by=row[9],
            caused_by_ticket_id=row[10] if len(row) > 10 else None,
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe serialization for API responses."""
        return {
            "id": self.id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "source": self.source,
            "kind": self.kind,
            "domain": self.domain,
            "summary": self.summary,
            "detail": self.detail,
            "links": self.links,
            "confidence": self.confidence,
            "superseded_by": self.superseded_by,
            "caused_by_ticket_id": self.caused_by_ticket_id,
        }


_COLUMNS = (
    "id, created_at, source, kind, domain, summary, detail, links, confidence, "
    "superseded_by, caused_by_ticket_id"
)


class LessonsStore:
    """Thin CRUD wrapper around the ``lessons`` table."""

    def __init__(self) -> None:
        self._db = get_db()

    def write(
        self,
        *,
        source: str,
        kind: str,
        summary: str,
        detail: dict[str, Any],
        domain: str | None = None,
        links: dict[str, Any] | None = None,
        confidence: float | None = None,
        caused_by_ticket_id: int | None = None,
    ) -> int:
        """Insert a lesson row; return the new id.

        Best-effort schema validation: kind must be in VALID_KINDS,
        confidence (if set) must be in [0, 1]. PG also enforces these
        via CHECK constraints — this raises before the DB roundtrip.

        ``caused_by_ticket_id`` closes the learning loop: when the
        tournament (or any consumer) finishes a HYPOTHESIS ticket and
        writes a lesson summarizing the outcome, this FK points back to
        the ticket that motivated it. Symmetric with
        ``ResearchQueue.enqueue(..., caused_by_lesson_id=...)``.
        """
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r} (valid: {sorted(VALID_KINDS)})")
        if not isinstance(detail, dict):
            raise TypeError(f"detail must be dict, got {type(detail).__name__}")
        if not summary:
            raise ValueError("summary is required (one-line headline)")
        if confidence is not None and not (0.0 <= float(confidence) <= 1.0):
            raise ValueError(f"confidence must be in [0, 1], got {confidence}")
        if links is not None and not isinstance(links, dict):
            raise TypeError(f"links must be dict, got {type(links).__name__}")

        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO lessons "
                "(source, kind, domain, summary, detail, links, confidence, caused_by_ticket_id) "
                "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s) "
                "RETURNING id",
                (
                    source,
                    kind,
                    domain,
                    summary,
                    json.dumps(detail),
                    json.dumps(links) if links is not None else None,
                    confidence,
                    caused_by_ticket_id,
                ),
            )
            (lesson_id,) = cur.fetchone()
            logger.info(
                "lesson written: id=%d source=%s kind=%s domain=%s",
                lesson_id,
                source,
                kind,
                domain or "(none)",
            )

        # Sidecar: mirror into LanceDB for semantic search. Best-effort —
        # PG is the source of truth, the index is just an accelerator for
        # the weekly synthesizer + sibyl_lessons_search MCP tool.
        try:
            from sibyl.learning.lessons_vector import index_lesson

            index_lesson(
                lesson_id=int(lesson_id),
                source=source,
                kind=kind,
                domain=domain,
                summary=summary,
                detail=detail,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("lessons_vector index skipped: %s", exc)

        return int(lesson_id)

    def get(self, lesson_id: int) -> Lesson | None:
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM lessons WHERE id = %s",
                (lesson_id,),
            )
            row = cur.fetchone()
            return Lesson.from_row(row) if row else None

    def list_recent(
        self,
        *,
        kinds: Iterable[str] | None = None,
        sources: Iterable[str] | None = None,
        domain: str | None = None,
        days: int = 7,
        limit: int = 200,
        include_superseded: bool = False,
    ) -> list[Lesson]:
        """Return newest-first lessons matching the filters.

        Filters compose with AND. ``sources`` accepts SQL LIKE patterns
        (e.g. ``"gmk:%"``) which is the typical Mac-querying-gmk shape.
        """
        clauses: list[str] = ["created_at >= %s"]
        params: list[Any] = [datetime.now(UTC) - timedelta(days=days)]

        if kinds is not None:
            kind_list = list(kinds)
            for k in kind_list:
                if k not in VALID_KINDS:
                    raise ValueError(f"invalid kind: {k!r}")
            clauses.append("kind = ANY(%s)")
            params.append(kind_list)

        if sources is not None:
            source_list = list(sources)
            # If any pattern contains '%', use LIKE OR composition; else IN.
            if any("%" in s for s in source_list):
                like_clauses = " OR ".join(["source LIKE %s"] * len(source_list))
                clauses.append(f"({like_clauses})")
                params.extend(source_list)
            else:
                clauses.append("source = ANY(%s)")
                params.append(source_list)

        if domain is not None:
            clauses.append("domain = %s")
            params.append(domain)

        if not include_superseded:
            clauses.append("superseded_by IS NULL")

        where = " AND ".join(clauses)
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM lessons WHERE {where} ORDER BY created_at DESC LIMIT %s",
                (*params, limit),
            )
            return [Lesson.from_row(r) for r in cur.fetchall()]

    def lookup_by_topic(
        self,
        topic: str,
        *,
        limit: int = 5,
        include_superseded: bool = False,
    ) -> list[Lesson]:
        """Topic-search lookup for consult-on-incident contexts (L1).

        Audit 2026-05-21 L1 (Lessons consult layer): kill_switch trips +
        flash_crash detections should pull the N most recent matching
        lessons so the operator (or the OpenClaw advisor) sees historical
        context inline with the incident, rather than after a manual
        lookup. The match is a case-insensitive substring against
        ``summary`` — best-effort recall; the keyword shape covers
        ``reason`` strings emitted by KillSwitch and FlashCrashDetector.

        Phase 1 (this method): keyword ILIKE search via PG. Phase 2 (RAG
        embedding) deferred until volume justifies — current operational
        lessons table is small enough that keyword recall is fine.

        Args:
            topic: Substring matched ILIKE against ``summary``. Operator
                typically passes a kill-switch reason string
                (``"reconciliation_escalation"``, ``"daily_loss"``) or
                a flash-crash type.
            limit: Max rows returned.
            include_superseded: When False (default), excludes lessons
                aggregated into newer ones by the weekly synthesizer.

        Returns:
            Newest-first list of matching Lesson rows. Empty if the topic
            has no historical context.
        """
        if not topic:
            return []
        clauses = ["summary ILIKE %s"]
        params: list[Any] = [f"%{topic}%"]
        if not include_superseded:
            clauses.append("superseded_by IS NULL")
        where = " AND ".join(clauses)
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM lessons WHERE {where} ORDER BY created_at DESC LIMIT %s",
                (*params, limit),
            )
            return [Lesson.from_row(r) for r in cur.fetchall()]

    def supersede(self, old_id: int, new_id: int) -> None:
        """Point ``old_id`` at ``new_id`` (synthesis aggregation).

        Raises if either id doesn't exist.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE lessons SET superseded_by = %s WHERE id = %s AND superseded_by IS NULL",
                (new_id, old_id),
            )
            if cur.rowcount == 0:
                raise RuntimeError(
                    f"cannot supersede lesson {old_id}: not found or already superseded"
                )
            logger.info("lesson %d superseded by %d", old_id, new_id)


def lookup_by_topic(topic: str, *, limit: int = 5) -> list[dict[str, Any]]:
    """Module-level best-effort wrapper for L1 consult-on-incident sites.

    Audit 2026-05-21 L1: KillSwitch._trigger and FlashCrashDetector trip
    paths consult this to surface historical context. Wrapped so that
    any failure (no PG, table missing, network glitch) returns an empty
    list rather than propagating — the consult is informational, never
    load-bearing.

    Returns dict-form (Lesson.to_dict) so callers don't need to import
    the Lesson class.
    """
    try:
        store = LessonsStore()
        return [lesson.to_dict() for lesson in store.lookup_by_topic(topic, limit=limit)]
    except Exception:
        logger.debug("lessons lookup_by_topic failed for topic=%r", topic, exc_info=True)
        return []
