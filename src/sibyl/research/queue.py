"""Research queue — backed by Postgres ``research_queue`` table (migration 008).

Producer drops tickets, claude-routine workers claim them, outcomes get
written back. Concurrency is safe via ``SELECT ... FOR UPDATE SKIP
LOCKED`` so two workers running side-by-side never claim the same row.

Reads ``DATABASE_URL`` / ``DB_*`` env via :mod:`sibyl.db`. No JSON
fallback (unlike ``models.registry``) — this is operational state and
must always go through PG.
"""

from __future__ import annotations

import json
import logging
import os
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)

VALID_KINDS = frozenset(
    {
        "AUDIT",
        "HYPOTHESIS",
        "TOURNAMENT_RUN",
        "EXPLAIN",
        "SENTIMENT_LABEL",
        "ADVERSARIAL_VALIDATION",
        # SSL #5: failure-driven micro-tasks emitted by service_health digest
        # (one ticket per failed systemd unit / stale data source).
        "OPS_TICKET",
        # Prompt-optimization ticket: consumed by sibyl.optim.queue_consumer,
        # which runs run_optimization for payload["artifact_key"] and opens a
        # draft PR for human review. See src/sibyl/optim/.
        "PROMPT_OPTIMIZE",
    }
)
VALID_STATUSES = frozenset({"queued", "claimed", "in_progress", "completed", "failed", "cancelled"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


@dataclass
class Ticket:
    """A row in research_queue, post-deserialization."""

    ticket_id: int
    kind: str
    payload: dict[str, Any]
    status: str
    priority: int
    retry_count: int
    created_at: datetime
    claimed_at: datetime | None = None
    completed_at: datetime | None = None
    claimed_by: str | None = None
    outcome: dict[str, Any] | None = None
    evidence_uri: str | None = None
    error_message: str | None = None
    caused_by_lesson_id: int | None = None

    @classmethod
    def from_row(cls, row: tuple[Any, ...]) -> Ticket:
        return cls(
            ticket_id=row[0],
            kind=row[1],
            payload=row[2] if isinstance(row[2], dict) else json.loads(row[2] or "{}"),
            status=row[3],
            priority=row[4],
            retry_count=row[5],
            created_at=row[6],
            claimed_at=row[7],
            completed_at=row[8],
            claimed_by=row[9],
            outcome=(
                row[10] if row[10] is None or isinstance(row[10], dict) else json.loads(row[10])
            ),
            evidence_uri=row[11],
            error_message=row[12],
            caused_by_lesson_id=row[13] if len(row) > 13 else None,
        )


_COLUMNS = (
    "ticket_id, kind, payload, status, priority, retry_count, created_at, "
    "claimed_at, completed_at, claimed_by, outcome, evidence_uri, error_message, "
    "caused_by_lesson_id"
)


class ResearchQueue:
    """Thin CRUD wrapper around the ``research_queue`` table."""

    def __init__(self) -> None:
        self._db = get_db()

    # ---- write side --------------------------------------------------

    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        priority: int = 5,
        caused_by_lesson_id: int | None = None,
    ) -> int:
        """Insert a new ticket; return the assigned ticket_id.

        ``caused_by_lesson_id`` is the FK back to the lesson that
        motivated this ticket (set by the weekly synthesizer when it
        spawns HYPOTHESIS tickets, anomaly subscriber when a settlement
        loss triggers an audit, etc.). Lets the tournament close the
        loop by writing a follow-up lesson with the symmetric
        ``caused_by_ticket_id`` pointer.
        """
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r} (valid: {sorted(VALID_KINDS)})")
        if not isinstance(payload, dict):
            raise TypeError(f"payload must be dict, got {type(payload).__name__}")
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO research_queue (kind, payload, priority, caused_by_lesson_id) "
                "VALUES (%s, %s::jsonb, %s, %s) RETURNING ticket_id",
                (kind, json.dumps(payload), priority, caused_by_lesson_id),
            )
            (ticket_id,) = cur.fetchone()
            logger.info(
                "enqueued ticket %d kind=%s priority=%d caused_by_lesson=%s",
                ticket_id,
                kind,
                priority,
                caused_by_lesson_id,
            )
            return int(ticket_id)

    def claim_next(
        self,
        kinds: Iterable[str] | None = None,
        *,
        worker_id: str | None = None,
    ) -> Ticket | None:
        """Atomically claim the highest-priority queued ticket of given kinds.

        Uses ``FOR UPDATE SKIP LOCKED`` so concurrent workers never
        collide. Returns ``None`` if no queued tickets match.
        """
        worker_id = worker_id or _default_worker_id()
        kind_filter = list(kinds) if kinds is not None else sorted(VALID_KINDS)
        if not kind_filter:
            return None
        for k in kind_filter:
            if k not in VALID_KINDS:
                raise ValueError(f"invalid kind: {k!r}")
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_COLUMNS} FROM research_queue
                WHERE status = 'queued' AND kind = ANY(%s)
                ORDER BY priority DESC, created_at ASC
                LIMIT 1 FOR UPDATE SKIP LOCKED
                """,
                (kind_filter,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            ticket = Ticket.from_row(row)
            cur.execute(
                "UPDATE research_queue SET status='claimed', claimed_at=now(), "
                "claimed_by=%s WHERE ticket_id=%s",
                (worker_id, ticket.ticket_id),
            )
            ticket.status = "claimed"
            ticket.claimed_by = worker_id
            ticket.claimed_at = datetime.now(UTC)
            logger.info(
                "claimed ticket %d kind=%s worker=%s", ticket.ticket_id, ticket.kind, worker_id
            )
            return ticket

    def mark_in_progress(self, ticket_id: int) -> None:
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE research_queue SET status='in_progress' "
                "WHERE ticket_id=%s AND status='claimed'",
                (ticket_id,),
            )

    def complete(
        self,
        ticket_id: int,
        outcome: dict[str, Any],
        *,
        evidence_uri: str | None = None,
    ) -> None:
        """Mark ticket completed with structured outcome."""
        if not isinstance(outcome, dict):
            raise TypeError(f"outcome must be dict, got {type(outcome).__name__}")
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE research_queue SET status='completed', completed_at=now(), "
                "outcome=%s::jsonb, evidence_uri=%s "
                "WHERE ticket_id=%s AND status NOT IN ('completed','cancelled')",
                (json.dumps(outcome), evidence_uri, ticket_id),
            )
            if cur.rowcount == 0:
                raise RuntimeError(
                    f"ticket {ticket_id} not in claimable state (already completed or cancelled?)"
                )
            logger.info("completed ticket %d evidence=%s", ticket_id, evidence_uri or "(none)")

    def fail(
        self,
        ticket_id: int,
        error_message: str,
        *,
        retry: bool = False,
    ) -> None:
        """Mark ticket failed; if ``retry``, requeue with retry_count+1."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            if retry:
                cur.execute(
                    "UPDATE research_queue SET status='queued', "
                    "retry_count=retry_count+1, claimed_by=NULL, claimed_at=NULL, "
                    "error_message=%s WHERE ticket_id=%s",
                    (error_message, ticket_id),
                )
                logger.warning("retrying ticket %d: %s", ticket_id, error_message)
            else:
                cur.execute(
                    "UPDATE research_queue SET status='failed', completed_at=now(), "
                    "error_message=%s WHERE ticket_id=%s",
                    (error_message, ticket_id),
                )
                logger.error("failed ticket %d: %s", ticket_id, error_message)

    def cancel(self, ticket_id: int) -> None:
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE research_queue SET status='cancelled', completed_at=now() "
                "WHERE ticket_id=%s AND status NOT IN ('completed','cancelled')",
                (ticket_id,),
            )

    # ---- read side ---------------------------------------------------

    def get(self, ticket_id: int) -> Ticket | None:
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM research_queue WHERE ticket_id=%s",
                (ticket_id,),
            )
            row = cur.fetchone()
            return Ticket.from_row(row) if row else None

    def list_tickets(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[Ticket]:
        if status is not None and status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status!r}")
        if kind is not None and kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r}")
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if kind is not None:
            clauses.append("kind = %s")
            params.append(kind)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM research_queue {where} ORDER BY created_at DESC LIMIT %s",
                (*params, limit),
            )
            return [Ticket.from_row(r) for r in cur.fetchall()]

    def stats(self, *, window_hours: int = 168) -> dict[str, dict[str, int]]:
        """Counts per kind+status over the last ``window_hours``."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT kind, status, COUNT(*) FROM research_queue
                WHERE created_at > now() - (%s || ' hours')::interval
                GROUP BY kind, status
                """,
                (window_hours,),
            )
            out: dict[str, dict[str, int]] = {}
            for kind, status, count in cur.fetchall():
                out.setdefault(kind, {})[status] = int(count)
            return out

    def recent_outcomes(
        self,
        kind: str | None = None,
        *,
        hours: int = 24,
    ) -> list[Ticket]:
        if kind is not None and kind not in VALID_KINDS:
            raise ValueError(f"invalid kind: {kind!r}")
        clauses = ["completed_at > now() - (%s || ' hours')::interval"]
        params: list[Any] = [hours]
        if kind is not None:
            clauses.append("kind = %s")
            params.append(kind)
        where = " AND ".join(clauses)
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM research_queue WHERE {where} ORDER BY completed_at DESC",
                tuple(params),
            )
            return [Ticket.from_row(r) for r in cur.fetchall()]


def _default_worker_id() -> str:
    """Stable worker id for logs: ``<host>:<pid>:<routine_or_user>``."""
    host = socket.gethostname()
    pid = os.getpid()
    routine = os.environ.get("ROUTINE") or os.environ.get("USER") or "unknown"
    return f"{host}:{pid}:{routine}"
