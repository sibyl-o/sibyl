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
import math
import os
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)

VALID_STATUSES = frozenset({"queued", "claimed", "in_progress", "completed", "failed", "cancelled"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})

# ---------------------------------------------------------------------------
# Pilot claim filter (proposal 2026-09-09 step 6 — minimal autonomy)
#
# Two claim-time predicates, both read from the environment AT CALL TIME (the
# same shape as ``worker._merge_approval_requests_enabled``) so an operator
# flips them without a code change and tests monkeypatch them without
# reloading the module.
#
# THE FLIP CHANNEL IS ``deploy/env/dispatch-pilot.env`` (panel R3), referenced
# by an ``EnvironmentFile=`` line placed AFTER ``EnvironmentFile=/etc/sibyl/env``
# in both driver units. It is NOT the unit's ``Environment=`` lines:
# ``systemd.exec(5)`` says "Settings from these files override settings made
# with Environment=", so an ``Environment=`` line loses to ``/etc/sibyl/env``
# no matter where in the unit it sits. Only a LATER ``EnvironmentFile=`` wins.
# That file ships with ``SIBYL_AUTODEV_PILOT_CLASSES=`` (empty = paused).
#
# 1. ``SIBYL_AUTODEV_PILOT_CLASSES`` — comma list of ``payload.class`` values
#    that are claimable. UNSET = filter OFF = the pre-pilot behaviour (every
#    queued row is claimable). SET = only rows whose ``payload.class`` is in
#    the set; a row with NO class is NOT claimable while the filter is on — a
#    task nobody classified is not pilot-safe. Set-but-empty is a deliberate
#    pause switch: the filter is on and the set is empty, so nothing claims.
# 2. ``SIBYL_AUTODEV_MAX_TASK_AGE_DAYS`` (default 14) — a row whose
#    ``payload.acked_at`` (falling back to ``created_at``) is older than this
#    is skipped as ``stale_needs_ack`` until ``sibyl dispatch ack <id>`` stamps
#    a fresh ``acked_at``. ``0`` or a negative value disables the gate.
#
# Both predicates are applied INSIDE the ``FOR UPDATE SKIP LOCKED`` claim query
# as SQL ``WHERE`` terms (the payload column is JSONB; migration 067 adds the
# ``(payload->>'class')`` expression index the class predicate needs to be
# sargable), NOT as a Python post-filter: a Python filter would take the row
# lock on a non-claimable row and hold it while deciding, and would have to
# release it back — the SQL form never locks a row it will not claim. Skipped
# rows are summarised by a separate read-only SELECT (no lock) that aggregates
# per REASON over the whole queued set, so the counts are exact and only the
# id sample is bounded — never silently, and never only the first page.
# ---------------------------------------------------------------------------

PILOT_CLASSES_ENV = "SIBYL_AUTODEV_PILOT_CLASSES"
MAX_TASK_AGE_ENV = "SIBYL_AUTODEV_MAX_TASK_AGE_DAYS"
DEFAULT_MAX_TASK_AGE_DAYS = 14.0

# The database object `claim_next`'s WHERE depends on, and the migration that
# creates it. Both drivers probe for the function at startup — see
# :func:`claim_schema_error`.
CLAIM_SCHEMA_FUNCTION = "safe_timestamptz(text)"
CLAIM_SCHEMA_MIGRATION = "067_safe_timestamptz_and_dispatch_class_index"

# Skip reasons (stable strings — they land in the journal and in tests).
SKIP_UNCLASSIFIED = "unclassified"
SKIP_CLASS_NOT_IN_PILOT = "class_not_in_pilot"
SKIP_STALE_NEEDS_ACK = "stale_needs_ack"

# The effective acknowledgement timestamp of a row, as SQL. ``acked_at`` is a
# JSON string written by ``ack``/``seed`` as an ISO-8601 UTC stamp. A
# hand-edited payload must NOT be able to raise inside the claim query: the
# cast lives in the ``WHERE`` of a ``SELECT … FOR UPDATE SKIP LOCKED``, so one
# bad row anywhere in the queued set halts EVERY claim fleet-wide, not just
# its own.
#
# The old guard was a regex on the date PREFIX, which is not a parse:
# ``2026-99-99T99:99:99+00:00`` and ``2024-02-30T00:00:00+00:00`` both match
# ``^\d{4}-\d{2}-\d{2}`` and both raise on the cast (panel R5). The parse now
# happens inside ``safe_timestamptz`` (migration 067), whose body is that cast
# wrapped in ``EXCEPTION WHEN others THEN RETURN NULL`` — Postgres' own parser
# decides, and anything it rejects is NULL. NULL then falls back through the
# ``COALESCE`` to ``created_at``: an unparseable stamp reads as NEVER
# acknowledged, which skips the row rather than claiming it early.
_ACKED_AT_SQL = "COALESCE(safe_timestamptz(payload->>'acked_at'), created_at)"

# Once-per-row-per-reason-per-hour log dedup for the per-row detail lines. In
# process (a oneshot worker logs each skipped row once per invocation; the
# long-running listener driver logs each once per hour). Keyed on
# (dispatch_id, reason) so a row whose reason CHANGES (unclassified → stale)
# is logged again.
_SKIP_LOG_INTERVAL_S = 3600.0
_SKIP_LOG_STAMPS: dict[tuple[int, str], float] = {}
# The per-REASON summary line is deduped on the same clock (panel round 2,
# S4). Round 1's only output was the per-row line, so the hourly dedup was
# the whole story; the aggregate summary that replaced it fires
# unconditionally per reason per pass, and `_log_skipped` runs on EVERY
# `claim_next` whenever the filter is on — which the shipped paused state
# (`classes = frozenset()`, which is not None) guarantees. At the listener's
# 300s fallback poll that is ~860 warnings/day at three reasons, forever, on
# a box where the journal is the only failure channel.
#
# A count is state, not an event, so the dedup is on the VALUE too: the line
# is emitted whenever the count CHANGES, however recently it was last
# logged. Silence therefore means "nothing moved", not "recently logged".
# reason -> (monotonic stamp of the last emit, the count it reported).
_SKIP_SUMMARY_STATE: dict[str, tuple[float, int]] = {}
# How many of the OLDEST skipped ids per reason the visibility pass names.
# The COUNTS are exact and unbounded; only the id sample is capped, so a
# flooded queue cannot turn the log into the flood (panel R4).
#
# OLDEST, deliberately — not highest-priority (panel round 2, O3, declined).
# Priority orders what gets CLAIMED; it says nothing about what is stuck. The
# signal this line exists to carry is staleness: a row that has been
# unclaimable for weeks is the one the operator has to act on (classify it,
# ack it, or cancel it), and a high-priority row filed this morning is not a
# problem yet. Ordering by priority would let one perpetually-oldest row be
# hidden forever behind newer high-priority arrivals — the exact invisibility
# R4 closed. The counts are exact for every reason either way.
_SKIP_SAMPLE_LIMIT = 5


def _pilot_classes() -> frozenset[str] | None:
    """The claimable pilot classes, or ``None`` when the filter is OFF (unset)."""
    raw = os.environ.get(PILOT_CLASSES_ENV)
    if raw is None:
        return None
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _max_task_age_days() -> float | None:
    """The re-acknowledgement horizon in days, or ``None`` when disabled.

    A malformed value falls back to the default rather than either crashing
    the claim path or silently disabling the gate. ``float()`` happily
    returns ``nan``/``inf`` for the strings ``"nan"``/``"inf"`` (panel R16),
    and neither is a horizon: ``inf`` disables the gate through a value that
    LOOKS configured, and ``nan`` makes every comparison in the SQL false, so
    nothing is ever claimable. :func:`math.isfinite` sends both to the same
    fallback as ``"soon"``.
    """
    raw = os.environ.get(MAX_TASK_AGE_ENV)
    if raw is None:
        return DEFAULT_MAX_TASK_AGE_DAYS
    try:
        days = float(raw)
    except ValueError:
        days = math.nan
    if not math.isfinite(days):
        logger.warning(
            "invalid %s=%r — using default %.0f", MAX_TASK_AGE_ENV, raw, DEFAULT_MAX_TASK_AGE_DAYS
        )
        return DEFAULT_MAX_TASK_AGE_DAYS
    return days if days > 0 else None


def _claim_filter_sql(
    classes: frozenset[str] | None, max_age_days: float | None
) -> tuple[str, list[Any]]:
    """Extra ``WHERE`` terms (leading ``AND …``) + their params for the claim."""
    clauses: list[str] = []
    params: list[Any] = []
    if classes is not None:
        clauses.append("AND (payload->>'class') = ANY(%s)")
        params.append(sorted(classes))
    if max_age_days is not None:
        clauses.append(f"AND {_ACKED_AT_SQL} >= now() - (%s * interval '1 day')")
        params.append(max_age_days)
    return (" ".join(clauses), params)


def skip_reason(
    task_class: str | None, *, stale: bool, classes: frozenset[str] | None
) -> str | None:
    """Why a queued row is not claimable under the pilot filter, or ``None``.

    Pure. Class precedence over staleness: an unclassified row's fix is
    ``seed``/classification, not ``ack``, so that is the reason to surface.

    This is also the ORACLE for :func:`_skip_reason_sql`, which computes the
    same answer in SQL so the visibility pass can aggregate; a test walks the
    truth table through both.
    """
    if classes is not None:
        if task_class is None or task_class == "":
            return SKIP_UNCLASSIFIED
        if task_class not in classes:
            return f"{SKIP_CLASS_NOT_IN_PILOT}:{task_class}"
    if stale:
        return SKIP_STALE_NEEDS_ACK
    return None


def _prune_skip_stamps(now_mono: float) -> None:
    """Drop stamps older than the dedup window.

    Panel R6: the listener driver is ``Restart=always`` with ``MemoryMax=4G``,
    so an unbounded dict grows until the OOM killer fires and systemd restarts
    the unit — which looks like a transient blip, not a leak. A stamp older
    than the window can never suppress anything again, so it is garbage by
    definition.
    """
    cutoff = now_mono - _SKIP_LOG_INTERVAL_S
    for key in [k for k, stamped in _SKIP_LOG_STAMPS.items() if stamped < cutoff]:
        del _SKIP_LOG_STAMPS[key]


def _should_log_skip(dispatch_id: int, reason: str, *, now_mono: float | None = None) -> bool:
    """True once per (row, reason) per :data:`_SKIP_LOG_INTERVAL_S`."""
    now_mono = time.monotonic() if now_mono is None else now_mono
    _prune_skip_stamps(now_mono)
    key = (dispatch_id, reason)
    last = _SKIP_LOG_STAMPS.get(key)
    if last is not None and (now_mono - last) < _SKIP_LOG_INTERVAL_S:
        return False
    _SKIP_LOG_STAMPS[key] = now_mono
    return True


def _should_log_summary(reason: str, count: int, *, now_mono: float | None = None) -> bool:
    """True once per reason per :data:`_SKIP_LOG_INTERVAL_S` — **or** as soon
    as ``count`` differs from the one last logged for that reason (panel
    round 2, S4).

    The count is the state the operator is being told about, so a change is
    news and must not wait out the window. An unchanged count inside the
    window is the same sentence again, and the driver would otherwise repeat
    it every fallback poll for the life of the process.
    """
    now_mono = time.monotonic() if now_mono is None else now_mono
    # GC on the same window as `_prune_skip_stamps`, and for the same reason:
    # the listener is `Restart=always` with `MemoryMax=4G`, and the reason set
    # is not bounded a priori (`class_not_in_pilot:<class>` carries whatever
    # string a payload holds). An entry older than the window can no longer
    # suppress anything, so it is garbage.
    cutoff = now_mono - _SKIP_LOG_INTERVAL_S
    for stale in [r for r, (stamped, _) in _SKIP_SUMMARY_STATE.items() if stamped < cutoff]:
        del _SKIP_SUMMARY_STATE[stale]
    previous = _SKIP_SUMMARY_STATE.get(reason)
    if previous is not None:
        stamped, previous_count = previous
        # Same boundary as `_should_log_skip`: exactly one window elapsed
        # re-emits.
        if previous_count == count and (now_mono - stamped) < _SKIP_LOG_INTERVAL_S:
            return False
    _SKIP_SUMMARY_STATE[reason] = (now_mono, count)
    return True


def _skip_reason_sql(classes: frozenset[str] | None, stale_sql: str) -> str:
    """``skip_reason`` as a SQL ``CASE``, so the visibility pass can AGGREGATE.

    Mirrors :func:`skip_reason` exactly, class precedence included. Computing
    the reason in SQL is what lets the enumeration return per-reason COUNTS
    over the WHOLE queued set instead of a bounded sample of rows (panel R4):
    output stays bounded, coverage stops being.
    """
    parts: list[str] = []
    if classes is not None:
        parts.append(f"WHEN COALESCE(payload->>'class', '') = '' THEN '{SKIP_UNCLASSIFIED}'")
        parts.append(
            "WHEN NOT ((payload->>'class') = ANY(%s)) "
            f"THEN '{SKIP_CLASS_NOT_IN_PILOT}:' || (payload->>'class')"
        )
    parts.append(f"WHEN {stale_sql} THEN '{SKIP_STALE_NEEDS_ACK}'")
    return "CASE " + " ".join(parts) + " ELSE NULL END"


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

        Pilot filter (see the module-level block above): when
        ``SIBYL_AUTODEV_PILOT_CLASSES`` is set, only rows whose
        ``payload.class`` is in the set are candidates; and (by default)
        rows not acknowledged within ``SIBYL_AUTODEV_MAX_TASK_AGE_DAYS`` are
        not. Both predicates are SQL ``WHERE`` terms of THIS query, so a row
        the filter rejects is never locked. Rejected rows are enumerated
        afterwards, outside the transaction, and logged with their reason.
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
        classes = _pilot_classes()
        max_age_days = _max_task_age_days()
        filter_sql, filter_params = _claim_filter_sql(classes, max_age_days)
        task: DispatchTask | None = None
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_COLUMNS} FROM dispatch_tasks
                WHERE status = 'queued'
                {filter_sql}
                ORDER BY priority DESC, created_at ASC
                LIMIT 1 FOR UPDATE SKIP LOCKED
                """,
                tuple(filter_params),
            )
            row = cur.fetchone()
            if row is not None:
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
        # Visibility, not control: after the claim transaction (no row lock
        # held), say WHICH queued rows the pilot filter rejected and why —
        # whether or not something was claimed. Best-effort: a failure here
        # must never turn a successful claim into an exception.
        if filter_sql:
            try:
                self._log_skipped(classes, max_age_days)
            except Exception:  # noqa: BLE001
                logger.debug("skipped-row enumeration failed", exc_info=True)
        return task

    def _log_skipped(self, classes: frozenset[str] | None, max_age_days: float | None) -> None:
        """Say which queued rows the pilot filter makes unclaimable, and why.

        Panel R4: the old pass enumerated the 200 highest-priority queued rows
        and logged each. A pilot row sitting behind 200 ``ops`` rows was never
        named at all, so "never silently" was false exactly when it mattered.

        The reason is computed IN SQL (:func:`_skip_reason_sql`) and
        aggregated, so this emits per-reason COUNTS over the WHOLE queued set
        every pass — bounded output, unbounded coverage — plus the
        :data:`_SKIP_SAMPLE_LIMIT` OLDEST ``dispatch_id``s per reason as the
        actionable handle. Those sampled ids also get an individual line,
        deduped once per row per reason per hour, carrying the row's ``class``
        (panel round 2, O4): the class rides the reason string for
        ``class_not_in_pilot:<class>`` but NOT for ``stale_needs_ack``, where
        it is what tells the operator whether an ``ack`` would even help.
        Read-only, no ``FOR UPDATE``.
        """
        stale_sql = (
            f"{_ACKED_AT_SQL} < now() - (%s * interval '1 day')"
            if max_age_days is not None
            else "FALSE"
        )
        reason_sql = _skip_reason_sql(classes, stale_sql)
        # Only the CASE carries placeholders (classes, then the stale
        # interval); the sample bound is a module constant interpolated into
        # the array slice, because a placeholder in a subscript has no
        # inferable type.
        params: list[Any] = []
        if classes is not None:
            params.append(sorted(classes))
        if max_age_days is not None:
            params.append(max_age_days)
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT reason, COUNT(*), "
                "(ARRAY_AGG(dispatch_id ORDER BY created_at ASC, dispatch_id ASC))"
                f"[1:{_SKIP_SAMPLE_LIMIT}], "
                # Same ORDER BY as the id sample, so the two arrays line up
                # element-for-element and zip into (id, class) pairs.
                "(ARRAY_AGG(COALESCE(task_class, '') ORDER BY created_at ASC, dispatch_id ASC))"
                f"[1:{_SKIP_SAMPLE_LIMIT}] "
                "FROM (SELECT dispatch_id, created_at, payload->>'class' AS task_class, "
                f"{reason_sql} AS reason "
                "FROM dispatch_tasks WHERE status = 'queued') s "
                "WHERE reason IS NOT NULL GROUP BY reason ORDER BY reason",
                tuple(params),
            )
            rows = cur.fetchall()
        for row in rows:
            reason, count, sample = row[0], row[1], row[2]
            class_sample = row[3] if len(row) > 3 else None
            ids = [int(i) for i in (sample or [])]
            # NOT `classes` — that name is the parameter, and shadowing it
            # here is how a filter set silently becomes a list of samples.
            sampled_classes = [str(c) for c in (class_sample or [])]
            if _should_log_summary(str(reason), int(count)):
                logger.warning(
                    "pilot filter: %s — %d queued row(s) not claimable (oldest: %s)",
                    reason,
                    int(count),
                    ", ".join(str(i) for i in ids) or "-",
                )
            for position, dispatch_id in enumerate(ids):
                if _should_log_skip(dispatch_id, str(reason)):
                    task_class = (
                        sampled_classes[position] if position < len(sampled_classes) else ""
                    )
                    logger.warning(
                        "pilot filter skipped dispatch %d: %s (class=%s)",
                        dispatch_id,
                        reason,
                        task_class or "-",
                    )

    def ack(self, dispatch_id: int, *, now: datetime | None = None) -> bool:
        """Stamp ``payload.acked_at`` so a stale row becomes claimable again.

        The proposal's "items older than N days needing re-acknowledgement":
        the operator re-reads the brief and vouches for it with
        ``sibyl dispatch ack <id>``. Only non-terminal rows can be acked.
        Returns True iff a row was stamped.
        """
        stamp = (now or datetime.now(UTC)).isoformat()
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE dispatch_tasks "
                "SET payload = COALESCE(payload, '{}'::jsonb) || %s::jsonb "
                "WHERE dispatch_id=%s AND status NOT IN ('completed','failed','cancelled')",
                (json.dumps({"acked_at": stamp}), dispatch_id),
            )
            acked = bool(cur.rowcount and cur.rowcount > 0)
        if acked:
            logger.info("acked dispatch %d at %s", dispatch_id, stamp)
        return acked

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
        """Mark task failed; if ``retry``, requeue with retry_count+1.

        **Transition guard** (panel R1, 2026-09-10): only a row currently in
        ``claimed``/``in_progress`` may transition. Without it,
        ``fail(retry=True)`` writes ``queued`` over ANY row — including one
        ``seed`` just cancelled ``plan_superseded``. That is a resurrection:
        the operator's reviewed plan no longer contains the task line, the
        cancel recorded that decision, and a late worker error would hand the
        line straight back to the next claimer. A terminal state is terminal.
        A no-op transition is logged rather than silently swallowed.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            if retry:
                cur.execute(
                    "UPDATE dispatch_tasks SET status='queued', "
                    "retry_count=retry_count+1, worker_session=NULL, "
                    "claimed_at=NULL, error_message=%s "
                    "WHERE dispatch_id=%s AND status IN ('claimed','in_progress')",
                    (error_message, dispatch_id),
                )
                changed = bool(cur.rowcount and cur.rowcount > 0)
                if changed:
                    logger.warning("retrying dispatch %d: %s", dispatch_id, error_message)
            else:
                cur.execute(
                    "UPDATE dispatch_tasks SET status='failed', completed_at=now(), "
                    "error_message=%s "
                    "WHERE dispatch_id=%s AND status IN ('claimed','in_progress')",
                    (error_message, dispatch_id),
                )
                changed = bool(cur.rowcount and cur.rowcount > 0)
                if changed:
                    logger.error("failed dispatch %d: %s", dispatch_id, error_message)
            if not changed:
                logger.warning(
                    "fail(dispatch=%d, retry=%s) did not transition — the row is not "
                    "claimed/in_progress (terminal or already requeued); left as is: %s",
                    dispatch_id,
                    retry,
                    error_message,
                )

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

    def cancel(self, dispatch_id: int, *, reason: str | None = None) -> None:
        """Cancel a task (terminal). ``reason`` — when given — is recorded in
        ``error_message`` so a cancelled row says WHY (e.g. ``plan_superseded``
        from ``sibyl dispatch seed``), not just that it was.

        Excludes EVERY terminal status, ``failed`` included (panel R1): a
        failed row already carries the error that ended it, and overwriting
        that with ``cancelled``/``plan_superseded`` would erase why the task
        actually died.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            if reason is None:
                cur.execute(
                    "UPDATE dispatch_tasks SET status='cancelled', completed_at=now() "
                    "WHERE dispatch_id=%s AND status NOT IN ('completed','failed','cancelled')",
                    (dispatch_id,),
                )
            else:
                cur.execute(
                    "UPDATE dispatch_tasks SET status='cancelled', completed_at=now(), "
                    "error_message=%s "
                    "WHERE dispatch_id=%s AND status NOT IN ('completed','failed','cancelled')",
                    (reason, dispatch_id),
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

    def list_by_source(self, source: str) -> list[DispatchTask]:
        """EVERY row (any status) whose ``payload.source`` is ``source`` — the
        seed command's idempotency + supersession lookup for one plan file.

        Deliberately UNLIMITED (panel R15): a ``LIMIT`` here caps supersession
        silently. A plan whose history exceeds the cap would leave old-sha
        rows uncancelled AND re-seed lines the cap hid, and the caller has no
        way to tell a truncated answer from a complete one. One plan file's
        row history is bounded by how many times a human committed that plan.
        """
        if not source:
            raise ValueError("source must be non-empty")
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM dispatch_tasks "
                "WHERE payload->>'source' = %s ORDER BY created_at DESC",
                (source,),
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


def claim_schema_error() -> str | None:
    """``None`` when the claim path's database dependency is present; one
    actionable line when it is not (panel round 2, O6).

    ``claim_next``'s ``WHERE`` calls ``safe_timestamptz(text)``, which
    migration :data:`CLAIM_SCHEMA_MIGRATION` creates. Both drivers are
    started by systemd — the listener with ``Restart=always`` and
    ``WantedBy=default.target`` — so a crash or a reboot between ``git pull``
    and ``sibyl db migrate`` re-execs the NEW code against the OLD schema and
    every claim raises ``42883``. That is pre-existing for every migration in
    this repo, but this is the first one on the CLAIM path, and in the
    shipped paused state a dead driver and a healthy one look identical from
    outside: nothing pages either way.

    So the drivers probe once at startup, BEFORE the first claim, and refuse
    to run rather than flapping tracebacks. A probe that cannot reach the
    database at all is also a refusal — a driver that cannot read the queue
    cannot work, and guessing "probably fine" is the one answer that could
    let it claim against a schema it never verified.
    """
    try:
        db = get_db()
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT to_regprocedure('{CLAIM_SCHEMA_FUNCTION}') IS NOT NULL")
            (present,) = cur.fetchone()
    except Exception as exc:  # noqa: BLE001 — refuse to claim, never guess
        return (
            f"could not verify the dispatch claim schema ({CLAIM_SCHEMA_FUNCTION}): {exc} — "
            "refusing to claim"
        )
    if present:
        return None
    return (
        f"{CLAIM_SCHEMA_FUNCTION} is missing: migration {CLAIM_SCHEMA_MIGRATION} has not been "
        "applied to this database (a colliding revision id can stamp alembic_version without "
        "running it). Run `sibyl db migrate` and check `alembic_version`; refusing to claim "
        "until then, because every claim would raise 42883."
    )


def _default_worker_id() -> str:
    """Stable worker id for logs: ``<host>:<pid>:<routine_or_user>``."""
    host = socket.gethostname()
    pid = os.getpid()
    routine = os.environ.get("ROUTINE") or os.environ.get("USER") or "unknown"
    return f"{host}:{pid}:{routine}"
