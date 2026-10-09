"""``GET /api/portal/incidents/open``: the open incidents, from the system of record (INC).

The ``incidents`` table is where the pagers, probes and doctor checks record what is wrong, and
until this route no portal page read it: Live called its kill-switch halts "incidents", and
Tomorrow said "tomorrow is unblocked" while critical incidents were open (live-09, tomorrow-04).

``IncidentStore`` has no read-many method, so the route reads its table with the store's own
active-state fragment (``incident_store._ACTIVE_STATES``) in ONE read-only transaction
(``portal_routes_rsi._read_only``), and serves each row through the RSI page's incident
allowlist and redactor (``_incident_view``): one redaction for every incident surface. The
counts are the table's, not the page's, so a page can say "showing L of N". An unreadable
table is an ``error``, never zero incidents. Kill-switch halts are not incidents and are not
read here. A muted incident (``muted_until`` in the future: its Slack notices are suppressed)
is still open and still counted, and is labelled ``muted``. Each read is shared by every
caller for ``TTL_S`` (single-flight). A handled failure counts against the Live section of
the handler-error widget (``_safe_error(path=ROUTE)``).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from sibyl.monitoring.cache_helpers import SingleFlightTTL
from sibyl.monitoring.portal_routes import _safe_error
from sibyl.monitoring.portal_routes_rsi import _INCIDENT_COLUMNS, _incident_view, _read_only

ROUTE = "/api/portal/incidents/open"
TTL_S = 15.0
#: The page size; the counts cover every open incident.
LIMIT = 100
_SEVERITIES = ("critical", "warning", "info")
_CACHE = SingleFlightTTL(ttl_seconds=TTL_S)


def _reset_incidents_cache(*, ttl_s: float | None = None) -> None:
    """Test helper — drop the cached read (optionally with another TTL)."""
    global _CACHE
    _CACHE = SingleFlightTTL(ttl_seconds=TTL_S if ttl_s is None else ttl_s)


def _db() -> Any:
    """The PG handle, or None when PG is unreachable."""
    from sibyl.monitoring import portal_routes

    return portal_routes._try_pg()


def _sql() -> tuple[str, str]:
    from sibyl.monitoring.incident_store import _ACTIVE_STATES  # the store's own SQL fragment

    rows = (
        "SELECT id, event_type, domain, entity, severity, state, first_seen_at, last_seen_at,"
        " occurrence_count, recovery_pending_since IS NOT NULL AS closing,"
        " left(payload->>'message', 600) AS message, payload->'details'->>'probe' AS probe,"
        " NULL AS matched_by, coalesce(muted_until > now(), false) AS muted"
        f" FROM incidents WHERE state IN {_ACTIVE_STATES}"
        " ORDER BY (severity = 'critical') DESC, last_seen_at DESC, id DESC LIMIT %s"
    )
    counts = (
        f"SELECT severity, count(*) FROM incidents WHERE state IN {_ACTIVE_STATES}"
        " GROUP BY severity"
    )
    return rows, counts


def read_open_incidents(db: Any) -> dict[str, Any]:
    """Every open incident (critical first, at most ``LIMIT``), redacted, with the table's
    counts by severity. A severity outside critical/warning/info is counted as ``other``;
    a muted incident is counted, and labelled."""
    rows_sql, counts_sql = _sql()
    with _read_only(db) as cur:
        cur.execute(rows_sql, (LIMIT,))
        rows = list(cur.fetchall())
        cur.execute(counts_sql)
        counts = list(cur.fetchall())
    by_severity = dict.fromkeys((*_SEVERITIES, "other"), 0)
    for severity, n in counts:
        by_severity[severity if severity in _SEVERITIES else "other"] += int(n)
    return {
        "incidents": [_view(r) for r in rows],
        "n_open": sum(by_severity.values()),
        "by_severity": by_severity,
        "limit": LIMIT,
    }


def _view(row: tuple[Any, ...]) -> dict[str, Any]:
    """The RSI page's allowlisted, redacted incident, plus whether it is muted."""
    *columns, muted = row
    return {
        **_incident_view(dict(zip(_INCIDENT_COLUMNS, columns, strict=True))),
        "muted": muted is True,
    }


def read_open_incidents_section() -> dict[str, Any]:
    """The read, or ``{"error": …}`` when PG is unreachable (it raises on a failed read)."""
    db = _db()
    if db is None:
        return {"error": "PG unreachable: incidents are not shown"}
    return read_open_incidents(db)


async def build_open_incidents() -> dict[str, Any]:
    async def load() -> dict[str, Any]:
        try:
            out = await asyncio.to_thread(read_open_incidents_section)
        except Exception as exc:  # noqa: BLE001 — never error-page the dashboard
            out = {"error": _safe_error(exc, path=ROUTE)}
        return {**out, "generated_at": datetime.now(UTC).isoformat()}

    return await _CACHE.get_or_load("open", load)


def register_incident_routes(router: Any, *, Role: Any, require_role: Any) -> None:
    """Attach ``GET /api/portal/incidents/open`` (ANALYST, read-only) to the portal router."""

    @router.get(ROUTE)
    async def api_portal_incidents_open(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """The open incidents from the incidents table, critical first, redacted, with
        the table's counts by severity; ``{"error": …}`` when it cannot be read."""
        return await build_open_incidents()
