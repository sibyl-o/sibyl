"""IncidentStore — PG source-of-truth CRUD for the incidents table.

Mirrors the ChatActions idiom: module-level get_db() singleton, %s params,
fail-soft event_hook fired after the SQL transition commits.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sibyl.db import get_db
from sibyl.monitoring import incident_policy as policy
from sibyl.monitoring.incident_signature import LIVENESS_SIG_LIKE

logger = logging.getLogger(__name__)

EventHook = Callable[[dict[str, Any]], None]

_ACTIVE_STATES = "('open', 'investigating', 'draft_pending_review')"


@dataclass(frozen=True)
class IncidentUpsert:
    id: int
    occurrence_count: int
    inserted: bool  # True = new incident row, False = recurrence bump
    pending_escalation: bool = False
    last_escalated_at: datetime | None = None
    severity: str = "warning"  # post-upsert (monotonically escalated) severity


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
            # projection MUST gate issue creation on `gh_issue_number IS NULL`, never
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
                # payload carries the RAW (number-preserving) message. Refresh it
                # on every re-fire: for a measurement alert the numbers ARE the
                # content, and a body frozen at first-fire would report
                # `r=0.005, n=20` while the live reading is `r=0.091, n=46`
                # (#1721). signature_debug/the dedup key are untouched.
                # Refresh, but NEVER erase. The column is `NOT NULL DEFAULT
                # '{}'`, so a producer that omits payload (or a backfill/manual
                # caller) would otherwise overwrite a rich payload with `{}` and
                # silently blank the observed values on every future recurrence
                # comment — a data loss with no error anywhere.
                "  payload = CASE WHEN EXCLUDED.payload = '{}'::jsonb "
                "                 THEN incidents.payload ELSE EXCLUDED.payload END, "
                "  last_seen_at = now(), "
                "  recovery_pending_since = NULL, "
                "  severity = CASE "
                "    WHEN EXCLUDED.severity = 'critical' OR incidents.severity = 'critical' "
                "      THEN 'critical' "
                "    WHEN EXCLUDED.severity = 'warning'  OR incidents.severity = 'warning' "
                "      THEN 'warning' "
                "    ELSE 'info' END, "
                # P1c.1: escalation detected IN the same statement (old row =
                # incidents.*, incoming = EXCLUDED.*) — rank info=0/warning=1/
                # critical=2. Marker is sticky (OR) until a successful
                # projection clears it via clear_pending_escalation.
                # KEEP IN SYNC: this rank CASE and the last_escalated_at CASE
                # directly below both mirror scripts/incident_replay_harness.py's
                # _SEVERITY_RANK (info=0/warning=1/critical=2) — a change to any
                # one of these three without the other two silently desyncs the
                # harness's simulated escalation ratchet from the real store's.
                "  pending_escalation = incidents.pending_escalation OR ( "
                "    CASE EXCLUDED.severity WHEN 'critical' THEN 2 "
                "         WHEN 'warning' THEN 1 ELSE 0 END > "
                "    CASE incidents.severity WHEN 'critical' THEN 2 "
                "         WHEN 'warning' THEN 1 ELSE 0 END), "
                # KEEP IN SYNC: same rank CASE as pending_escalation above and
                # scripts/incident_replay_harness.py's _SEVERITY_RANK — see that
                # comment for why all three copies must move together.
                "  last_escalated_at = CASE WHEN ( "
                "    CASE EXCLUDED.severity WHEN 'critical' THEN 2 "
                "         WHEN 'warning' THEN 1 ELSE 0 END > "
                "    CASE incidents.severity WHEN 'critical' THEN 2 "
                "         WHEN 'warning' THEN 1 ELSE 0 END) "
                "    THEN now() ELSE incidents.last_escalated_at END "
                "RETURNING id, occurrence_count, (xmax = 0) AS inserted, state, severity, "
                "  pending_escalation, last_escalated_at",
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
            pending_escalation, last_escalated_at = bool(row[5]), row[6]
        self._emit(
            incident_id=incident_id, inserted=inserted, state=row_state, severity=row_severity
        )
        return IncidentUpsert(
            id=incident_id,
            occurrence_count=count,
            inserted=inserted,
            pending_escalation=pending_escalation,
            last_escalated_at=last_escalated_at,
            severity=row_severity,
        )

    def claim_projection_slot(self, incident_id: int, window_seconds: float) -> bool:
        """Atomically claim the projection slot for a recurrence (durable coalesce).

        Returns True if this caller won the slot (project now), False if a prior
        projection is still within ``window_seconds`` (coalesce). Race-safe across
        processes: two concurrent claims can never both return True.

        Invariant: last_projected_at advances ONLY on real projection attempts
        (P1c.1 — plain recurrences no longer touch it); nothing else may read it.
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

    def clear_pending_escalation(self, incident_id: int, as_of: datetime | None) -> bool:
        """CAS-clear the escalation marker after a fully-successful projection.

        Guarded on ``last_escalated_at = as_of`` so an escalation landing
        BETWEEN the projector's success and this clear survives (it re-stamps
        last_escalated_at, the CAS misses, the marker drains next recurrence).
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET pending_escalation = FALSE "
                "WHERE id = %s AND pending_escalation "
                "AND last_escalated_at IS NOT DISTINCT FROM %s",
                (incident_id, as_of),
            )
            changed: bool = cur.rowcount > 0
        if not changed:
            # Forensics: a stale anchor (a newer escalation landed since the
            # projection started) or an already-absent marker are both
            # expected/benign, but worth a debug breadcrumb when diagnosing
            # why a marker outlives what looks like a successful projection.
            logger.debug(
                "clear_pending_escalation: CAS refused (stale/absent anchor) for incident %s",
                incident_id,
            )
        return changed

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

    def ttl_due_closes(self, ttl_seconds: int) -> list[int]:
        """Ids of active incidents unseen for the TTL window — the spec §7.6
        TTL/manual-close fallback.

        A one-shot event type (audit findings, and any fault with no REGISTERED
        recovery event) never gets `schedule_close` called, so
        `recovery_pending_since` stays NULL and `due_closes` never returns it —
        the tracker accumulates forever (OPS 2026-07 flood). This closes any
        active incident whose `last_seen_at` is older than the TTL AND which has
        no recovery close already scheduled (`recovery_pending_since IS NULL`, so
        it never double-handles a row the faster recovery/stability path owns). A
        still-firing condition keeps bumping `last_seen_at` and stays open.

        Faults WITH a registered recovery event are EXCLUDED: for those the
        recovery path is the designated closer, and quiet != recovered — TTL
        would mark a still-down `paper_daemon_down` "resolved" the moment its
        alert stopped re-firing (panel review, #1544). TTL therefore only retires
        types that have no recovery mechanism at all, which is exactly the
        fallback spec §7.6 describes.
        """
        recovery_paired = sorted(policy.RECOVERY_PAIRS)
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM incidents "
                f"WHERE state IN {_ACTIVE_STATES} "
                "AND recovery_pending_since IS NULL "
                "AND last_seen_at < now() - (%s * interval '1 second') "
                "AND event_type != ALL(%s)",
                (ttl_seconds, recovery_paired),
            )
            return [int(r[0]) for r in cur.fetchall()]

    def active_liveness_incidents(self) -> list[dict[str, Any]]:
        """Active unit-liveness incidents + their signatures — the supersede pass.

        The failed-unit SET is already encoded in ``signature_debug`` (see
        ``incident_signature.parse_liveness_signature``), so the sweep can compare
        sets with no extra column. Narrowed in SQL to the liveness family so the
        scan stays proportional to that family, not the table.

        The LIKE pattern is the module-level ``LIVENESS_SIG_LIKE``, anchored on
        the ``|`` field separator, so it shares one definition with the parser —
        a bare ``%failed_units=%`` also matched incidents whose free-text message
        merely quoted a liveness line.
        """
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, signature_debug, gh_issue_number FROM incidents "
                f"WHERE state IN {_ACTIVE_STATES} "
                "AND signature_debug LIKE %s "
                "ORDER BY id",
                (LIVENESS_SIG_LIKE,),
            )
            return [
                {"id": int(r[0]), "signature_debug": r[1], "gh_issue_number": r[2]}
                for r in cur.fetchall()
            ]

    def unknown_event_type_counts(
        self, known: Sequence[str] | None = None
    ) -> list[tuple[str, int]]:
        """Active-incident counts for event types NOT on the policy allowlist.

        The ingress deliberately fails OPEN for unrecognized event types so a
        genuinely-new incident source is never silently dropped (AlertManager
        uses free-text alert titles as ``event_type``). That trade needs a
        VISIBILITY counterpart or the gap is only discoverable by reading
        per-event logs — this is the guardrail's read side, surfaced by the
        sweep. Creation VOLUME is already bounded by reconcile's ``max_creates``.
        """
        allow = list(known) if known is not None else sorted(policy.INCIDENT_EVENT_TYPES)
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT event_type, count(*) FROM incidents "
                f"WHERE state IN {_ACTIVE_STATES} "
                "AND event_type != ALL(%s) "
                "GROUP BY event_type ORDER BY count(*) DESC, event_type",
                (allow,),
            )
            return [(str(r[0]), int(r[1])) for r in cur.fetchall()]

    def close(self, incident_id: int, *, close_reason: str) -> bool:
        """Mark resolved. Guarded so only an active row transitions (idempotent)."""
        if close_reason not in {"auto_resolved", "operator_resolved", "superseded", "ttl_expired"}:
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

    def active_incidents(self, event_type: str, domain: str | None) -> list[int]:
        """ALL active ids of this (event_type, domain), oldest first.

        Recovery must close EVERY open row of its fault, not just the newest:
        volatile-text signatures (pre-canonicalization) forked multiple open
        rows for one fault, and the LIMIT-1 close left the older ones open
        forever — recovery-paired types are TTL-excluded, so nothing else ever
        retires them (incident id 3501, 2026-07-30).
        """
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM incidents "
                "WHERE event_type=%s AND domain IS NOT DISTINCT FROM %s "
                f"AND state IN {_ACTIVE_STATES} "
                "ORDER BY id",
                (event_type, domain),
            )
            return [int(r[0]) for r in cur.fetchall()]

    def latest_incidents(self, event_type: str) -> list[dict[str, Any]]:
        """Per domain, the LATEST incident of ``event_type``, in any state: ``id``,
        ``domain``, ``state``, ``active`` (open, investigating or draft_pending_review),
        ``closing`` (its recovery close is scheduled), ``close_reason`` (None while it is
        not closed) and ``payload``.

        The incident store is the TRUTH for a producer that pages and recovers (#2427
        round 3): whether a domain's incident is open, whether its close is scheduled,
        and, in ``payload`` (refreshed by every re-fire), what it was last paged for. An
        operator's close shows here as an inactive latest row (``operator_resolved``); a
        close the sweep made after a recovery as ``auto_resolved``.
        """
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (domain) id, domain, state, "
                f"state IN {_ACTIVE_STATES} AS active, "
                "recovery_pending_since IS NOT NULL AS closing, payload, close_reason "
                "FROM incidents WHERE event_type = %s "
                "ORDER BY domain, id DESC",
                (event_type,),
            )
            return [
                {
                    "id": int(r[0]),
                    "domain": r[1],
                    "state": r[2],
                    "active": bool(r[3]),
                    "closing": bool(r[4]),
                    "payload": r[5] if isinstance(r[5], dict) else json.loads(r[5] or "{}"),
                    "close_reason": r[6],
                }
                for r in cur.fetchall()
            ]

    def get(self, incident_id: int) -> dict[str, Any] | None:
        """Full row snapshot for the projector/reconcile (fixed column order)."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, signature_hash, signature_debug, severity, domain, state, "
                "close_reason, gh_issue_number, reopen_count, muted_until, payload "
                "FROM incidents WHERE id=%s",
                (incident_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "id": int(row[0]),
                "signature_hash": row[1],
                "signature_debug": row[2],
                "severity": row[3],
                "domain": row[4],
                "state": row[5],
                "close_reason": row[6],
                "gh_issue_number": row[7],
                "reopen_count": row[8],
                "muted_until": row[9],
                # JSONB -> dict via psycopg2; `or {}` guards the NOT NULL
                # DEFAULT '{}' and any legacy row.
                "payload": row[10] or {},
            }

    def set_muted_until(self, incident_id: int, until: datetime) -> None:
        """Suppress Slack notices for this incident until ``until``.

        PG recording and the GitHub projection are completely unaffected —
        only SlackProjector reads this column (P1c)."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET muted_until=%s WHERE id=%s",
                (until, incident_id),
            )

    def set_gh_issue_number(self, incident_id: int, number: int) -> None:
        """Stamp the adopted/created GitHub issue number (idempotency anchor)."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET gh_issue_number=%s, gh_last_synced_at=now() WHERE id=%s",
                (number, incident_id),
            )

    def increment_reopen_count(self, incident_id: int) -> None:
        """Bump reopen_count — telemetry for the D4 auto-reopen path (spec Decision D).

        Deliberately carries NO `state IN {_ACTIVE_STATES}` guard, unlike
        `schedule_close`/`close`/`mark_operator_resolved` above. Do NOT "fix" this by
        copying the sibling guard: a reopen counter's legitimate pre-state is a
        *closed* incident — `incident_projector_github.py::ensure_issue`'s D4
        recurrence branch calls this exactly when `most_recent_closed()` found a
        closed row to reopen. An active-state guard here would silently no-op every
        legitimate increment. Tracked in issue #1566.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET reopen_count = reopen_count + 1 WHERE id = %s",
                (incident_id,),
            )

    def incidents_needing_issue(self) -> list[dict[str, Any]]:
        """Active incidents with no GitHub issue yet — reconcile's create pass."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, signature_hash FROM incidents "
                f"WHERE state IN {_ACTIVE_STATES} AND gh_issue_number IS NULL"
            )
            return [{"id": int(r[0]), "signature_hash": r[1]} for r in cur.fetchall()]

    def active_with_issue(self) -> list[dict[str, Any]]:
        """Active incidents with a GitHub issue — reconcile's operator-close pass."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, gh_issue_number FROM incidents "
                f"WHERE state IN {_ACTIVE_STATES} AND gh_issue_number IS NOT NULL"
            )
            return [{"id": int(r[0]), "gh_issue_number": int(r[1])} for r in cur.fetchall()]

    def closed_with_issue(self) -> list[dict[str, Any]]:
        """Closed incidents with a GitHub issue — reconcile's re-close pass.

        No time-bound predicate: ``gh_last_synced_at`` reflects the last
        create/reopen, NOT the close, so filtering on recency lets a
        closed-PG/open-GH orphan whose last sync is >1 day old permanently
        escape re-close. Bounded by ``LIMIT`` instead so the scan stays cheap.
        """
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, gh_issue_number FROM incidents "
                "WHERE state IN ('resolved', 'closed') AND gh_issue_number IS NOT NULL "
                "ORDER BY id DESC LIMIT 500"
            )
            return [{"id": int(r[0]), "gh_issue_number": int(r[1])} for r in cur.fetchall()]

    def most_recent_closed(self, signature_hash: str) -> dict[str, Any] | None:
        """Most recent closed incident for this signature — ensure_issue's D4 lookup."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, gh_issue_number, close_reason FROM incidents "
                "WHERE signature_hash=%s AND state IN ('resolved', 'closed') "
                "ORDER BY id DESC LIMIT 1",
                (signature_hash,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {"id": int(row[0]), "gh_issue_number": row[1], "close_reason": row[2]}

    def mark_operator_resolved(self, incident_id: int) -> bool:
        """CAS: an operator closed the GitHub issue with no matching PG close."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET state='resolved', close_reason='operator_resolved' "
                f"WHERE id=%s AND state IN {_ACTIVE_STATES}",
                (incident_id,),
            )
            changed: bool = cur.rowcount > 0
        if changed:
            self._emit(incident_id=incident_id, state="resolved", close_reason="operator_resolved")
        return changed
