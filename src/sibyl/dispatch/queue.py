"""DispatchQueue — backed by Postgres ``dispatch_tasks`` table (migration 019).

A "dispatcher" Claude session enqueues self-contained sub-task briefs;
one or more worker sessions claim them atomically and execute. Same
``SELECT ... FOR UPDATE SKIP LOCKED`` primitive as
:class:`sibyl.research.queue.ResearchQueue` — two workers running side
by side never claim the same row.

Reads ``DATABASE_URL`` / ``DB_*`` env via :mod:`sibyl.db`. No JSON
fallback — operational state must always go through PG.
"""

from __future__ import annotations

import json
import logging
import os
import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)

VALID_STATUSES = frozenset({"queued", "claimed", "in_progress", "completed", "failed", "cancelled"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})

# A task stuck in claimed/in_progress longer than this is presumed orphaned —
# its worker was SIGTERM'd mid-run (e.g. a deploy restart), leaving it claimed
# forever with no live worker to finish or fail it (dispatch #28 sat
# in_progress ~16h this way — flywheel audit #4/bonus). claimed_at age is the
# liveness proxy (mirrors ResearchQueue.reclaim_stale).
#
# It MUST exceed a LIVE worker's max wall-clock, or the sweep requeues a task
# that is still running — re-audit 2026-06-10 caught the old 2h default firing
# on live gmk workers (retry_count bumped, "requeued after orphaned claim"),
# which under two drainers would double-run the task. A single run can wait up
# to SIBYL_AUTODEV_MAX_WAIT_S (default 8h) on a rate-limit reset plus a ~30m CI
# watch, so default to that bound + a 2h safety margin and let the worker's own
# limit drive it. claimed_at is NOT heartbeated during a run, so this age is the
# only liveness signal — keep the margin generous. Explicit override wins.
_AUTODEV_MAX_WAIT_S = int(os.environ.get("SIBYL_AUTODEV_MAX_WAIT_S", str(8 * 3600)))
_STALE_CLAIM_TIMEOUT_S = int(
    os.environ.get("SIBYL_DISPATCH_STALE_TIMEOUT_S", str(_AUTODEV_MAX_WAIT_S + 2 * 3600))
)
_MAX_RETRIES = int(os.environ.get("SIBYL_DISPATCH_MAX_RETRIES", "3"))


@dataclass
class DispatchTask:
    """A row in ``dispatch_tasks``, post-deserialization."""

    dispatch_id: int
    parent_session: str
    subtask_brief: str
    payload: dict[str, Any]
    status: str
    priority: int
    retry_count: int
    created_at: datetime
    worker_session: str | None = None
    pr_url: str | None = None
    outcome: dict[str, Any] | None = None
    evidence_uri: str | None = None
    error_message: str | None = None
    claimed_at: datetime | None = None
    completed_at: datetime | None = None

    @classmethod
    def from_row(cls, row: tuple[Any, ...]) -> DispatchTask:
        return cls(
            dispatch_id=row[0],
            parent_session=row[1],
            worker_session=row[2],
            subtask_brief=row[3],
            payload=row[4] if isinstance(row[4], dict) else json.loads(row[4] or "{}"),
            status=row[5],
            priority=row[6],
            retry_count=row[7],
            pr_url=row[8],
            outcome=(row[9] if row[9] is None or isinstance(row[9], dict) else json.loads(row[9])),
            evidence_uri=row[10],
            error_message=row[11],
            created_at=row[12],
            claimed_at=row[13],
            completed_at=row[14],
        )


_COLUMNS = (
    "dispatch_id, parent_session, worker_session, subtask_brief, payload, "
    "status, priority, retry_count, pr_url, outcome, evidence_uri, "
    "error_message, created_at, claimed_at, completed_at"
)


class DispatchQueue:
    """Thin CRUD wrapper around the ``dispatch_tasks`` table."""

    def __init__(self) -> None:
        self._db = get_db()

    # ---- write side --------------------------------------------------

    def enqueue(
        self,
        *,
        parent_session: str,
        subtask_brief: str,
        payload: dict[str, Any] | None = None,
        priority: int = 5,
    ) -> int:
        """Insert a new task; return the assigned ``dispatch_id``."""
        if not parent_session:
            raise ValueError("parent_session must be non-empty")
        if not subtask_brief:
            raise ValueError("subtask_brief must be non-empty")
        if payload is not None and not isinstance(payload, dict):
            raise TypeError(f"payload must be dict, got {type(payload).__name__}")
        payload_json = json.dumps(payload or {})
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dispatch_tasks "
                "(parent_session, subtask_brief, payload, priority) "
                "VALUES (%s, %s, %s::jsonb, %s) RETURNING dispatch_id",
                (parent_session, subtask_brief, payload_json, priority),
            )
            (dispatch_id,) = cur.fetchone()
            logger.info(
                "enqueued dispatch %d parent=%s priority=%d",
                dispatch_id,
                parent_session,
                priority,
            )
            return int(dispatch_id)

    def claim_next(
        self,
        *,
        worker_session: str | None = None,
    ) -> DispatchTask | None:
        """Atomically claim the highest-priority queued task.

        Uses ``FOR UPDATE SKIP LOCKED`` so concurrent workers never
        collide. Returns ``None`` if no queued tasks exist.
        """
        worker_session = worker_session or _default_worker_id()
        # Opportunistically requeue orphaned claims before claiming. A worker
        # SIGTERM'd mid-run never frees its task; without this sweep it sits
        # in_progress forever (the dispatch #28 wedge). Best-effort — a sweep
        # failure must never block claiming live work.
        try:
            self.reclaim_stale()
        except Exception:  # noqa: BLE001
            logger.debug("reclaim_stale sweep failed", exc_info=True)
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_COLUMNS} FROM dispatch_tasks
                WHERE status = 'queued'
                ORDER BY priority DESC, created_at ASC
                LIMIT 1 FOR UPDATE SKIP LOCKED
                """
            )
            row = cur.fetchone()
            if row is None:
                return None
            task = DispatchTask.from_row(row)
            cur.execute(
                "UPDATE dispatch_tasks SET status='claimed', claimed_at=now(), "
                "worker_session=%s WHERE dispatch_id=%s",
                (worker_session, task.dispatch_id),
            )
            task.status = "claimed"
            task.worker_session = worker_session
            task.claimed_at = datetime.now(UTC)
            logger.info(
                "claimed dispatch %d parent=%s worker=%s",
                task.dispatch_id,
                task.parent_session,
                worker_session,
            )
            return task

    def mark_in_progress(self, dispatch_id: int) -> None:
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE dispatch_tasks SET status='in_progress' "
                "WHERE dispatch_id=%s AND status='claimed'",
                (dispatch_id,),
            )

    def complete(
        self,
        dispatch_id: int,
        *,
        outcome: dict[str, Any],
        pr_url: str | None = None,
        evidence_uri: str | None = None,
    ) -> None:
        """Mark task completed with structured outcome + PR URL."""
        if not isinstance(outcome, dict):
            raise TypeError(f"outcome must be dict, got {type(outcome).__name__}")
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE dispatch_tasks SET status='completed', completed_at=now(), "
                "outcome=%s::jsonb, pr_url=%s, evidence_uri=%s "
                "WHERE dispatch_id=%s AND status NOT IN ('completed','cancelled')",
                (json.dumps(outcome), pr_url, evidence_uri, dispatch_id),
            )
            if cur.rowcount == 0:
                raise RuntimeError(
                    f"dispatch {dispatch_id} not in claimable state "
                    "(already completed or cancelled?)"
                )
            logger.info("completed dispatch %d pr_url=%s", dispatch_id, pr_url or "(none)")

    def fail(
        self,
        dispatch_id: int,
        error_message: str,
        *,
        retry: bool = False,
    ) -> None:
        """Mark task failed; if ``retry``, requeue with retry_count+1."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            if retry:
                cur.execute(
                    "UPDATE dispatch_tasks SET status='queued', "
                    "retry_count=retry_count+1, worker_session=NULL, "
                    "claimed_at=NULL, error_message=%s "
                    "WHERE dispatch_id=%s",
                    (error_message, dispatch_id),
                )
                logger.warning("retrying dispatch %d: %s", dispatch_id, error_message)
            else:
                cur.execute(
                    "UPDATE dispatch_tasks SET status='failed', completed_at=now(), "
                    "error_message=%s WHERE dispatch_id=%s",
                    (error_message, dispatch_id),
                )
                logger.error("failed dispatch %d: %s", dispatch_id, error_message)

    def reclaim_stale(
        self,
        *,
        timeout_s: int = _STALE_CLAIM_TIMEOUT_S,
        max_retries: int = _MAX_RETRIES,
    ) -> list[int]:
        """Requeue (or dead-letter) tasks orphaned in claimed/in_progress.

        A task whose ``claimed_at`` is older than ``timeout_s`` while still
        non-terminal had its worker die mid-run (deploy SIGTERM, crash) — no
        live worker will ever complete or fail it. Requeue it while under the
        retry budget so a later worker picks it up; dead-letter to ``failed``
        once the budget is exhausted (so a poison task can't loop forever).
        Returns the reclaimed dispatch ids (requeued + dead-lettered).
        """
        reclaimed: list[int] = []
        with self._db.transaction() as conn, conn.cursor() as cur:
            # Dead-letter the over-budget orphans first (so the requeue pass
            # below doesn't bump them past the cap and immediately re-orphan).
            cur.execute(
                "UPDATE dispatch_tasks SET status='failed', completed_at=now(), "
                "error_message='reclaim_stale: orphaned claim exceeded retry budget' "
                "WHERE status IN ('claimed','in_progress') "
                "AND claimed_at < now() - (%s * interval '1 second') "
                "AND retry_count >= %s RETURNING dispatch_id",
                (timeout_s, max_retries),
            )
            dead = [r[0] for r in cur.fetchall()]
            cur.execute(
                "UPDATE dispatch_tasks SET status='queued', retry_count=retry_count+1, "
                "worker_session=NULL, claimed_at=NULL, "
                "error_message='reclaim_stale: requeued after orphaned claim' "
                "WHERE status IN ('claimed','in_progress') "
                "AND claimed_at < now() - (%s * interval '1 second') "
                "AND retry_count < %s RETURNING dispatch_id",
                (timeout_s, max_retries),
            )
            requeued = [r[0] for r in cur.fetchall()]
            reclaimed = requeued + dead
        if requeued:
            logger.warning("reclaim_stale requeued orphaned dispatch tasks: %s", requeued)
        if dead:
            logger.error("reclaim_stale dead-lettered over-budget orphans: %s", dead)
        return reclaimed

    def cancel(self, dispatch_id: int) -> None:
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE dispatch_tasks SET status='cancelled', completed_at=now() "
                "WHERE dispatch_id=%s AND status NOT IN ('completed','cancelled')",
                (dispatch_id,),
            )

    def merge_outcome(self, dispatch_id: int, patch: dict[str, Any]) -> None:
        """Shallow-merge ``patch`` into the task's ``outcome`` jsonb (top-level
        key replace) without touching status/timestamps.

        Used by idle-time reconcile (:mod:`sibyl.dispatch.reconcile`) to journal
        what it did to an already-terminal task's PR. Postgres ``||`` is a
        top-level merge, so the caller passes the *fully rebuilt* sub-object
        (e.g. ``{"reconcile": {...}}``). No-op on a missing dispatch_id.
        """
        if not isinstance(patch, dict):
            raise TypeError(f"patch must be dict, got {type(patch).__name__}")
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE dispatch_tasks "
                "SET outcome = COALESCE(outcome, '{}'::jsonb) || %s::jsonb "
                "WHERE dispatch_id=%s",
                (json.dumps(patch), dispatch_id),
            )

    # ---- read side ---------------------------------------------------

    def get(self, dispatch_id: int) -> DispatchTask | None:
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM dispatch_tasks WHERE dispatch_id=%s",
                (dispatch_id,),
            )
            row = cur.fetchone()
            return DispatchTask.from_row(row) if row else None

    def list_tasks(
        self,
        *,
        status: str | None = None,
        parent_session: str | None = None,
        limit: int = 50,
    ) -> list[DispatchTask]:
        if status is not None and status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status!r}")
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if parent_session is not None:
            clauses.append("parent_session = %s")
            params.append(parent_session)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM dispatch_tasks {where} ORDER BY created_at DESC LIMIT %s",
                (*params, limit),
            )
            return [DispatchTask.from_row(r) for r in cur.fetchall()]

    def stats(self, *, window_hours: int = 168) -> dict[str, int]:
        """Counts per status over the last ``window_hours``."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT status, COUNT(*) FROM dispatch_tasks
                WHERE created_at > now() - (%s || ' hours')::interval
                GROUP BY status
                """,
                (window_hours,),
            )
            return {status: int(count) for status, count in cur.fetchall()}


def _default_worker_id() -> str:
    """Stable worker id for logs: ``<host>:<pid>:<routine_or_user>``."""
    host = socket.gethostname()
    pid = os.getpid()
    routine = os.environ.get("ROUTINE") or os.environ.get("USER") or "unknown"
    return f"{host}:{pid}:{routine}"
