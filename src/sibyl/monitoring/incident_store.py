"""IncidentStore — PG source-of-truth CRUD for the incidents table.

Mirrors the ChatActions idiom: module-level get_db() singleton, %s params,
fail-soft event_hook fired after the SQL transition commits.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)

EventHook = Callable[[dict[str, Any]], None]

_ACTIVE_STATES = "('open', 'investigating', 'draft_pending_review')"


@dataclass(frozen=True)
class IncidentUpsert:
    id: int
    occurrence_count: int
    inserted: bool  # True = new incident row, False = recurrence bump


class IncidentStore:
    def __init__(self, *, event_hook: EventHook | None = None) -> None:
        self._db = get_db()
        self._event_hook = event_hook

    def _emit(self, **fields: Any) -> None:
        if self._event_hook is None:
            return
        try:
            self._event_hook({"event": "incident_state_change", **fields})
        except Exception:  # noqa: BLE001 — never break SQL path on a hook bug
            logger.warning("incident event_hook raised", exc_info=True)

    def record(
        self,
        *,
        signature_hash: str,
        signature_debug: str,
        event_type: str,
        domain: str | None,
        entity: str | None,
        severity: str,
        payload: dict[str, Any],
    ) -> IncidentUpsert:
        """Insert a new incident OR bump an existing active one (atomic)."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            # NOTE: last_projected_at=now() here is INTENT-to-project (the recurrence
            # rate-limit cursor), NOT proof a projection succeeded. P1b's real GitHub
            # projection MUST gate issue creation on `github_issue_number IS NULL`, never
            # on last_projected_at — a crash between this commit and the external write
            # would otherwise permanently suppress the issue.
            cur.execute(
                "INSERT INTO incidents "
                "(signature_hash, signature_debug, event_type, domain, entity, "
                " severity, state, occurrence_count, last_projected_at, payload) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'open', 1, now(), %s::jsonb) "
                f"ON CONFLICT (signature_hash) WHERE state IN {_ACTIVE_STATES} "
                "DO UPDATE SET "
                "  occurrence_count = incidents.occurrence_count + 1, "
                "  last_seen_at = now(), "
                "  recovery_pending_since = NULL, "
                "  severity = CASE "
                "    WHEN EXCLUDED.severity = 'critical' OR incidents.severity = 'critical' "
                "      THEN 'critical' "
                "    WHEN EXCLUDED.severity = 'warning'  OR incidents.severity = 'warning' "
                "      THEN 'warning' "
                "    ELSE 'info' END "
                "RETURNING id, occurrence_count, (xmax = 0) AS inserted, state, severity",
                (
                    signature_hash,
                    signature_debug,
                    event_type,
                    domain,
                    entity,
                    severity,
                    json.dumps(payload),
                ),
            )
            row = cur.fetchone()
            incident_id, count, inserted = int(row[0]), int(row[1]), bool(row[2])
            row_state, row_severity = str(row[3]), str(row[4])
        self._emit(
            incident_id=incident_id, inserted=inserted, state=row_state, severity=row_severity
        )
        return IncidentUpsert(id=incident_id, occurrence_count=count, inserted=inserted)

    def claim_projection_slot(self, incident_id: int, window_seconds: float) -> bool:
        """Atomically claim the projection slot for a recurrence (durable coalesce).

        Returns True if this caller won the slot (project now), False if a prior
        projection is still within ``window_seconds`` (coalesce). Race-safe across
        processes: two concurrent claims can never both return True.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET last_projected_at = now() "
                "WHERE id = %s AND (last_projected_at IS NULL "
                "OR last_projected_at < now() - (%s * interval '1 second')) "
                "RETURNING id",
                (incident_id, window_seconds),
            )
            return cur.fetchone() is not None

    def schedule_close(self, incident_id: int) -> bool:
        """Recovery seen — SCHEDULE a close (hysteresis). Any later fault cancels it."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET recovery_pending_since = now() "
                f"WHERE id=%s AND state IN {_ACTIVE_STATES}",
                (incident_id,),
            )
            changed: bool = cur.rowcount > 0
        if changed:
            self._emit(incident_id=incident_id, state="recovery_pending")
        return changed

    def due_closes(self, stability_seconds: int) -> list[int]:
        """Ids whose scheduled close has been stable for the window (no re-fault)."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM incidents "
                f"WHERE state IN {_ACTIVE_STATES} "
                "AND recovery_pending_since IS NOT NULL "
                "AND recovery_pending_since < now() - (%s * interval '1 second')",
                (stability_seconds,),
            )
            return [int(r[0]) for r in cur.fetchall()]

    def close(self, incident_id: int, *, close_reason: str) -> bool:
        """Mark resolved. Guarded so only an active row transitions (idempotent)."""
        if close_reason not in {"auto_resolved", "operator_resolved", "superseded"}:
            raise ValueError(f"bad close_reason: {close_reason!r}")
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET state='resolved', close_reason=%s, "
                "recovery_pending_since=NULL "
                f"WHERE id=%s AND state IN {_ACTIVE_STATES}",
                (close_reason, incident_id),
            )
            changed: bool = cur.rowcount > 0
        if changed:
            self._emit(incident_id=incident_id, state="resolved", close_reason=close_reason)
        return changed

    def active_incident(self, event_type: str, domain: str | None) -> int | None:
        """Id of an active incident of this (event_type, domain), for inhibition."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM incidents "
                "WHERE event_type=%s AND domain IS NOT DISTINCT FROM %s "
                f"AND state IN {_ACTIVE_STATES} "
                "ORDER BY id DESC LIMIT 1",
                (event_type, domain),
            )
            row = cur.fetchone()
            return int(row[0]) if row else None
