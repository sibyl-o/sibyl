"""PG-backed dedup + rate-window store for AnomalyToTicketSubscriber.

Migration 020 created the ``anomaly_dedup`` table. This module is the
thin CRUD wrapper. The subscriber falls back to its in-memory state
machines when PG is unavailable — this store's failure modes are
intentionally soft (each query returns a "best-effort" answer and
swallows transient errors) so a flapping PG never silences anomaly
routing entirely.

Three operations the subscriber needs:

* ``is_recently_seen(key, window_s)`` — for the dedup decision.
* ``count_in_window(window_s)`` — for the rate-limit decision.
* ``record(key, ticket_id, kind, origin, payload)`` — after a
  successful enqueue.

All three are stateless on the Python side — the store holds only a
reference to :class:`sibyl.db.SibylDatabase`. Multiple subscriber
instances sharing one PG instance see the same dedup truth, which is
the point of the migration.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


class PgDedupStore:
    """Thin wrapper around the ``anomaly_dedup`` table.

    Constructed lazily by :class:`AnomalyToTicketSubscriber` — passing
    ``db=None`` causes ``__init__`` to resolve :func:`sibyl.db.get_db`
    on first use; tests can pass a mock ``db`` that exposes
    ``transaction()`` + ``get_connection()`` + ``fetch_one()``.
    """

    def __init__(self, db: Any | None = None, *, disabled: bool = False) -> None:
        self._db = db
        self._disabled = disabled

    @classmethod
    def disabled_for_tests(cls) -> PgDedupStore:
        """Return a store whose queries all return None (no PG lookup).

        Test fixtures use this so the subscriber exercises its in-memory
        fallback path without ever attempting a real ``get_db()``
        connection — even an immediate ``OperationalError`` would be
        slow on CI machines without PG.
        """
        return cls(disabled=True)

    # ── lazy init ───────────────────────────────────────────────────

    def _resolve_db(self) -> Any | None:
        if self._disabled:
            return None
        if self._db is not None:
            return self._db
        try:
            from sibyl.db import get_db
        except Exception:  # noqa: BLE001
            return None
        try:
            self._db = get_db()
        except Exception:  # noqa: BLE001
            logger.debug("PgDedupStore: get_db() failed; PG unavailable", exc_info=True)
            return None
        return self._db

    # ── queries ─────────────────────────────────────────────────────

    def is_recently_seen(self, key: str, window_s: int) -> bool | None:
        """True iff ``key`` was enqueued inside the last ``window_s`` seconds.

        Returns None if PG is unavailable (caller should fall back to
        in-memory dedup). True/False are positive answers from PG.
        """
        db = self._resolve_db()
        if db is None:
            return None
        try:
            with db.get_connection() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                      FROM anomaly_dedup
                     WHERE dedup_key = %s
                       AND enqueued_at > now() - (%s * interval '1 second')
                     LIMIT 1
                    """,
                    (key, window_s),
                )
                row = cur.fetchone()
                return row is not None
        except Exception:  # noqa: BLE001
            logger.debug("PgDedupStore.is_recently_seen failed", exc_info=True)
            return None

    def count_in_window(self, window_s: int) -> int | None:
        """Count of enqueues in the last ``window_s`` seconds.

        Returns None if PG is unavailable (caller falls back).
        """
        db = self._resolve_db()
        if db is None:
            return None
        try:
            with db.get_connection() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COUNT(*)
                      FROM anomaly_dedup
                     WHERE enqueued_at > now() - (%s * interval '1 second')
                    """,
                    (window_s,),
                )
                row = cur.fetchone()
                return int(row[0]) if row else 0
        except Exception:  # noqa: BLE001
            logger.debug("PgDedupStore.count_in_window failed", exc_info=True)
            return None

    def record(
        self,
        *,
        key: str,
        ticket_id: int | None,
        kind: str | None = None,
        origin: str | None = None,
        payload: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Persist a successful enqueue. Returns True on write, False on failure.

        Upserts on ``dedup_key`` — re-recording the same key bumps
        ``enqueued_at`` (so a stale row from yesterday resets the
        24h window, matching the in-memory dict's overwrite semantics).
        """
        db = self._resolve_db()
        if db is None:
            return False
        when = now or datetime.now(UTC)
        try:
            with db.transaction() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO anomaly_dedup
                        (dedup_key, enqueued_at, ticket_id, kind, origin, payload)
                    VALUES
                        (%s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (dedup_key) DO UPDATE SET
                        enqueued_at = EXCLUDED.enqueued_at,
                        ticket_id   = EXCLUDED.ticket_id,
                        kind        = EXCLUDED.kind,
                        origin      = EXCLUDED.origin,
                        payload     = EXCLUDED.payload
                    """,
                    (
                        key,
                        when,
                        ticket_id,
                        kind,
                        origin,
                        json.dumps(payload) if payload is not None else None,
                    ),
                )
            return True
        except Exception:  # noqa: BLE001
            logger.debug("PgDedupStore.record failed", exc_info=True)
            return False
