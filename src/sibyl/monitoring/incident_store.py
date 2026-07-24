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
            cur.execute(
                "INSERT INTO incidents "
                "(signature_hash, signature_debug, event_type, domain, entity, "
                " severity, state, occurrence_count, payload) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'open', 1, %s::jsonb) "
                f"ON CONFLICT (signature_hash) WHERE state IN {_ACTIVE_STATES} "
                "DO UPDATE SET "
                "  occurrence_count = incidents.occurrence_count + 1, "
                "  last_seen_at = now(), "
                "  severity = CASE "
                "    WHEN EXCLUDED.severity = 'critical' OR incidents.severity = 'critical' "
                "      THEN 'critical' "
                "    WHEN EXCLUDED.severity = 'warning'  OR incidents.severity = 'warning' "
                "      THEN 'warning' "
                "    ELSE 'info' END "
                "RETURNING id, occurrence_count, (xmax = 0) AS inserted, state, severity",
                (
                    signature_hash, signature_debug, event_type, domain, entity,
                    severity, json.dumps(payload),
                ),
            )
            row = cur.fetchone()
            incident_id, count, inserted = int(row[0]), int(row[1]), bool(row[2])
            row_state, row_severity = str(row[3]), str(row[4])
        self._emit(
            incident_id=incident_id, inserted=inserted, state=row_state, severity=row_severity
        )
        return IncidentUpsert(id=incident_id, occurrence_count=count, inserted=inserted)
