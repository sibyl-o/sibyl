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
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)

# ---- stale-claim reclaim knobs ---------------------------------------
#
# A consumer that crashes / is SIGKILLed (e.g. the claude_cli
# process-group-kill timeout path) after claim_next() but before
# complete()/fail() leaves its ticket stuck in 'claimed' or 'in_progress'
# forever — claim_next only ever selects status='queued', so the row is
# silently lost. reclaim_stale() recovers such rows. Defaults read once
# at import; reclaim_stale() args default to these so env + call-site
# override both work.
_CLAIMED_TIMEOUT_S = int(os.environ.get("SIBYL_RESEARCH_CLAIMED_TIMEOUT_S", "600"))
_IN_PROGRESS_TIMEOUT_S = int(os.environ.get("SIBYL_RESEARCH_IN_PROGRESS_TIMEOUT_S", "3600"))
_MAX_RETRIES = int(os.environ.get("SIBYL_RESEARCH_MAX_RETRIES", "3"))
_RECLAIM_THROTTLE_S = int(os.environ.get("SIBYL_RESEARCH_RECLAIM_THROTTLE_S", "60"))
_RECLAIM_LIMIT = int(os.environ.get("SIBYL_RESEARCH_RECLAIM_LIMIT", "100"))

VALID_KINDS = frozenset(
    {
        "AUDIT",
        "HYPOTHESIS",
        "TOURNAMENT_RUN",
        "EXPLAIN",
        # ADR-021 Phase 0 (measurement-first flywheel cleanup): "SENTIMENT_LABEL"
        # and "ADVERSARIAL_VALIDATION" are DEACTIVATED — they have zero producers
        # and zero consumers, so the only effect of keeping them enqueueable was a
        # misleading "supported ticket kind" surface. Removing them from the
        # frozenset makes enqueue() reject them (see ValueError below). The names
        # are intentionally preserved in this comment, not deleted: re-add a kind
        # here the moment a real producer + consumer ship.
        # SSL #5: failure-driven micro-tasks emitted by service_health digest
        # (one ticket per failed systemd unit / stale data source).
        "OPS_TICKET",
        # Prompt-optimization ticket: consumed by sibyl.optim.queue_consumer,
        # which runs run_optimization for payload["artifact_key"] and opens a
        # draft PR for human review. See src/sibyl/optim/.
        "PROMPT_OPTIMIZE",
        # Drift-driven retrain ticket: emitted by risk.drift_gate on first
        # ADWIN calibration-drift alert per episode; consumed by
        # sibyl.research.retrain_consumer (sibyl-retrain-consumer.timer), which
        # dispatches `sibyl autopilot retrain --domain <domain>`. Closes the
        # drift → retrain → shadow-promotion loop.
        "RETRAIN",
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
        # Monotonic stamp throttling the opportunistic reclaim_stale() call
        # at the top of claim_next(); per-process, resets on restart (fine —
        # reclaim is idempotent). See claim_next() / reclaim_stale().
        self._last_reclaim_monotonic: float = 0.0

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
        payload_domain: str | None = None,
    ) -> Ticket | None:
        """Atomically claim the highest-priority queued ticket of given kinds.

        Uses ``FOR UPDATE SKIP LOCKED`` so concurrent workers never
        collide. Returns ``None`` if no queued tickets match.

        ``payload_domain`` scopes the claim to tickets whose ``payload->>'domain'``
        matches (legacy tickets with no ``domain`` field stay claimable by anyone).
        Per-domain runners pass this so a runner never claims another domain's ticket
        and burns a retry on it — the leak that dead-lettered equities TOURNAMENT_RUN
        tickets at ``retry_count`` cap when 7 runners shared one unfiltered pool.
        """
        worker_id = worker_id or _default_worker_id()
        kind_filter = list(kinds) if kinds is not None else sorted(VALID_KINDS)
        if not kind_filter:
            return None
        for k in kind_filter:
            if k not in VALID_KINDS:
                raise ValueError(f"invalid kind: {k!r}")
        # Opportunistic self-healing: throttled reclaim of crashed-worker
        # claims so the queue recovers whenever ANY consumer polls (the
        # sibyl-research-reclaim.timer is the authoritative path when the
        # whole fleet is dead). Runs in its OWN committed transaction
        # (reclaim_stale opens its own) BEFORE the claim below, and is
        # fail-soft — a reclaim error must never block claiming work.
        now_m = time.monotonic()
        if now_m - self._last_reclaim_monotonic >= _RECLAIM_THROTTLE_S:
            self._last_reclaim_monotonic = now_m
            try:
                self.reclaim_stale()
            except Exception:  # noqa: BLE001 — reclaim is best-effort; never block claim
                logger.warning("opportunistic reclaim_stale failed (continuing)", exc_info=True)
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_COLUMNS} FROM research_queue
                WHERE status = 'queued' AND kind = ANY(%(kinds)s)
                  AND (
                    %(domain)s IS NULL
                    OR COALESCE(payload->>'domain', '') IN ('', %(domain)s)
                  )
                ORDER BY priority DESC, created_at ASC
                LIMIT 1 FOR UPDATE SKIP LOCKED
                """,
                {"kinds": kind_filter, "domain": payload_domain},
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
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """Mark ticket failed; if ``retry``, requeue UNTIL the retry budget.

        ``retry=True`` requeues (retry_count+1) only while ``retry_count`` is
        below ``max_retries``; once the budget is exhausted the ticket is
        terminal-failed (``status='failed'``) instead of requeued. Before this
        guard, ``fail(retry=True)`` requeued unconditionally, so a caller that
        kept failing the same ticket spun it forever — the 50x/430x/43x retry
        storms the flywheel audit found (e.g. hypothesis_to_tournament on a
        non-retryable register_failed, EXPLAIN on a transient LLM outage). The
        budget is SHARED with ``reclaim_stale`` (same ``_MAX_RETRIES`` /
        ``SIBYL_RESEARCH_MAX_RETRIES``) so a ticket can't dodge it by mixing
        explicit and crashed-worker failures. ``retry=False`` always
        terminal-fails immediately.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            if retry:
                # Atomic budget check: requeue only while retry_count+1 <
                # max_retries, else dead-letter to 'failed'. Evaluated in SQL
                # against the live row so concurrent claims can't race past it.
                cur.execute(
                    "UPDATE research_queue SET "
                    "  retry_count = retry_count + 1, "
                    "  error_message = %(msg)s, "
                    "  status = CASE WHEN retry_count + 1 >= %(cap)s "
                    "                THEN 'failed' ELSE 'queued' END, "
                    "  claimed_by = CASE WHEN retry_count + 1 >= %(cap)s "
                    "                    THEN claimed_by ELSE NULL END, "
                    "  claimed_at = CASE WHEN retry_count + 1 >= %(cap)s "
                    "                    THEN claimed_at ELSE NULL END, "
                    "  completed_at = CASE WHEN retry_count + 1 >= %(cap)s "
                    "                      THEN now() ELSE completed_at END "
                    "WHERE ticket_id = %(tid)s "
                    "RETURNING status, retry_count",
                    {"msg": error_message, "cap": max_retries, "tid": ticket_id},
                )
                row = cur.fetchone()
                if row is not None and row[0] == "failed":
                    logger.error(
                        "ticket %d dead-lettered after %d retries (budget %d): %s",
                        ticket_id,
                        row[1],
                        max_retries,
                        error_message,
                    )
                else:
                    logger.warning("retrying ticket %d: %s", ticket_id, error_message)
            else:
                cur.execute(
                    "UPDATE research_queue SET status='failed', completed_at=now(), "
                    "error_message=%s WHERE ticket_id=%s",
                    (error_message, ticket_id),
                )
                logger.error("failed ticket %d: %s", ticket_id, error_message)

    def release(self, ticket_id: int, *, note: str = "") -> None:
        """Return a claimed ticket to the queue WITHOUT consuming retry budget.

        For a transient *no-progress, not-our-fault* stop — e.g. the tournament
        is at capacity, so the ticket simply cannot register until a slot frees
        on the next weekly prune. Unlike ``fail(retry=True)``, this does NOT
        increment ``retry_count``, so a daily capacity-stop can't dead-letter a
        perfectly-good ticket before a slot ever frees (re-audit 2026-06-10: the
        capacity path called ``fail(retry=True)`` and, after the #840 budget
        guard, dead-lettered the oldest convertible hypothesis in ~3 days).
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            # Status predicate (panel 2026-08-05): an unconditional update could
            # resurrect a ticket another worker completed/failed after a stale
            # reclaim handed it over — release() may only undo an ACTIVE hold.
            cur.execute(
                "UPDATE research_queue SET status='queued', claimed_by=NULL, "
                "claimed_at=NULL, error_message=%s "
                "WHERE ticket_id=%s AND status IN ('claimed', 'in_progress')",
                (note or None, ticket_id),
            )
            if cur.rowcount == 0:
                logger.warning(
                    "release no-op for ticket %d — status changed underneath (reclaimed "
                    "or terminal); nothing overwritten",
                    ticket_id,
                )
                return
        logger.info("released ticket %d back to queue (no budget consumed): %s", ticket_id, note)

    def cancel(self, ticket_id: int) -> None:
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE research_queue SET status='cancelled', completed_at=now() "
                "WHERE ticket_id=%s AND status NOT IN ('completed','cancelled')",
                (ticket_id,),
            )

    def reclaim_stale(
        self,
        *,
        claimed_timeout_s: int = _CLAIMED_TIMEOUT_S,
        in_progress_timeout_s: int = _IN_PROGRESS_TIMEOUT_S,
        max_retries: int = _MAX_RETRIES,
        limit: int = _RECLAIM_LIMIT,
    ) -> dict[str, list[int]]:
        """Recover tickets stuck in 'claimed'/'in_progress' after a worker crash.

        A consumer that dies (crash / SIGKILL / host reboot) between
        ``claim_next`` and ``complete``/``fail`` leaves its ticket stuck —
        ``claim_next`` only selects ``status='queued'``, so the row is
        silently orphaned. This recovers them in ONE transaction:

        1. **Dead-letter** rows whose ``retry_count`` already hit
           ``max_retries`` → ``status='failed'`` (a TERMINAL status, so
           ``claim_next`` never re-selects them). Evaluated FIRST so a
           boundary ticket is failed exactly once, not requeued one extra
           time. Bounds the poison-ticket loop (a ticket that always kills
           its worker crashes at most ``max_retries`` times then exits).
        2. **Re-queue** stale-but-budgeted rows using the exact
           ``fail(retry=True)`` write-shape (``status='queued'``,
           ``retry_count+1``, ``claimed_by``/``claimed_at`` NULL; never
           touches ``completed_at``).

        Per-status timeouts: a row stuck in ``claimed`` means the worker
        died before ``mark_in_progress`` (short leash, default 600s); an
        ``in_progress`` row must tolerate a genuine long run (long leash,
        default 3600s). ``retry_count`` is SHARED with ``fail(retry=True)``
        — one attempt budget, so a ticket that fails-with-retry then
        crashes dead-letters sooner (intended "too many attempts" semantics).

        Concurrency: three independent guards — the age fence on
        ``claimed_at``, ``FOR UPDATE SKIP LOCKED`` on the candidate
        subselect (a live worker holding the row is skipped; two
        reclaimers never grab the same row), and an outer-WHERE status
        re-check (a row that transitioned between subselect and UPDATE
        becomes a no-op). Idempotent and safe to call concurrently from
        both the opportunistic ``claim_next`` path and the timer.

        Returns ``{"requeued": [...], "dead_lettered": [...]}`` ticket-id lists.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            # STATEMENT 1 — dead-letter exhausted poison tickets first.
            cur.execute(
                """
                UPDATE research_queue q
                SET status = 'failed',
                    completed_at = now(),
                    claimed_by = NULL,
                    claimed_at = NULL,
                    error_message = 'dead-lettered: stale claim exceeded max_retries ('
                        || q.retry_count || '); presumed crashed worker'
                FROM (
                    SELECT ticket_id
                    FROM research_queue
                    WHERE status IN ('claimed', 'in_progress')
                      AND retry_count >= %(max_retries)s
                      AND claimed_at IS NOT NULL
                      AND claimed_at < now() - make_interval(secs => %(claimed_timeout_s)s)
                    ORDER BY claimed_at ASC
                    LIMIT %(limit)s
                    FOR UPDATE SKIP LOCKED
                ) AS picked
                WHERE q.ticket_id = picked.ticket_id
                  AND q.status IN ('claimed', 'in_progress')
                RETURNING q.ticket_id
                """,
                {
                    "max_retries": max_retries,
                    "claimed_timeout_s": claimed_timeout_s,
                    "limit": limit,
                },
            )
            dead_lettered = [int(r[0]) for r in cur.fetchall()]
            # STATEMENT 2 — re-queue stale claims that still have budget.
            cur.execute(
                """
                UPDATE research_queue q
                SET status = 'queued',
                    retry_count = q.retry_count + 1,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    error_message = 'reclaimed: stale ' || q.status || ' claim by '
                        || COALESCE(q.claimed_by, '?')
                        || ' (held past timeout, presumed crashed worker)'
                FROM (
                    SELECT ticket_id
                    FROM research_queue
                    WHERE status IN ('claimed', 'in_progress')
                      AND retry_count < %(max_retries)s
                      AND claimed_at IS NOT NULL
                      AND (
                            (
                                status = 'claimed'
                                AND claimed_at
                                    < now() - make_interval(secs => %(claimed_timeout_s)s)
                            )
                         OR (
                                status = 'in_progress'
                                AND claimed_at
                                    < now() - make_interval(secs => %(in_progress_timeout_s)s)
                            )
                      )
                    ORDER BY claimed_at ASC
                    LIMIT %(limit)s
                    FOR UPDATE SKIP LOCKED
                ) AS picked
                WHERE q.ticket_id = picked.ticket_id
                  AND q.status IN ('claimed', 'in_progress')
                RETURNING q.ticket_id
                """,
                {
                    "max_retries": max_retries,
                    "claimed_timeout_s": claimed_timeout_s,
                    "in_progress_timeout_s": in_progress_timeout_s,
                    "limit": limit,
                },
            )
            requeued = [int(r[0]) for r in cur.fetchall()]
        if dead_lettered or requeued:
            logger.info(
                "reclaim_stale: requeued=%d dead_lettered=%d (claimed_to=%ds in_progress_to=%ds)",
                len(requeued),
                len(dead_lettered),
                claimed_timeout_s,
                in_progress_timeout_s,
            )
        return {"requeued": requeued, "dead_lettered": dead_lettered}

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
