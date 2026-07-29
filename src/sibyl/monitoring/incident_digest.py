"""Morning incident digest (P1c.1) — one Slack message replacing per-window
recurrence spam.

Pure builder + read-only loader. NEVER writes incident state; digest failures
must never route back through IncidentIngress (no alerting-about-alerting).
Schema coupling (read-only): incidents(severity, state, signature_debug,
occurrence_count, first_seen_at, last_seen_at, muted_until, last_escalated_at).

Honest-metrics-only: no closed-count (this system's honesty layer never
reports "resolved" as a quality signal — see incident_reconcile.py and
ADR-021's measurement-first framing). Every query below is bound to the same
``as_of`` so the digest describes one consistent instant, not a smear across
whenever each query happened to run.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sibyl.db import get_db
from sibyl.monitoring.incident_redact import redact

# Same-package private reuse: `_escape_mrkdwn` is incident_slack's own mrkdwn
# escaper (used internally there too, e.g. for signature/domain text). This
# module must format the identical `signature_debug` text the same way, so it
# reuses that helper rather than forking a second copy that could drift.
from sibyl.monitoring.incident_slack import _escape_mrkdwn

_ACTIVE_STATES = "('open', 'investigating', 'draft_pending_review')"
_TOP_N = 5
_SIG_CAP = 120


@dataclass(frozen=True)
class DigestSnapshot:
    as_of: datetime
    open_by_severity: dict[str, int]
    top_open: list[dict[str, Any]]
    opened_24h: int
    escalated_24h: int
    mutes_expiring: list[dict[str, Any]]


def load_snapshot(as_of: datetime) -> DigestSnapshot:
    """Single-transaction, read-only PG snapshot; every query bound to ``as_of``.

    Uses ``get_connection()`` (not ``transaction()``) so the connection is
    ALWAYS rolled back on exit regardless of outcome — this loader must never
    commit, matching the module's read-only contract.
    """
    db = get_db()
    with db.get_connection() as conn, conn.cursor() as cur:
        # SET LOCAL (not plain SET) scopes the timeout to this transaction —
        # the connection is pool-shared, so a bare SET would leak the 10s
        # timeout onto whatever the next borrower does with it.
        cur.execute("SET LOCAL statement_timeout = '10s'")

        cur.execute(
            f"SELECT severity, count(*) FROM incidents WHERE state IN {_ACTIVE_STATES} "
            "GROUP BY severity"
        )
        open_by_severity = {str(r[0]): int(r[1]) for r in cur.fetchall()}

        cur.execute(
            "SELECT signature_debug, severity, occurrence_count, first_seen_at, "
            "last_seen_at, muted_until FROM incidents "
            f"WHERE state IN {_ACTIVE_STATES} "
            "ORDER BY occurrence_count DESC LIMIT %s",
            (_TOP_N,),
        )
        top_open = [
            {
                "signature_debug": r[0],
                "severity": r[1],
                "occurrence_count": int(r[2]),
                "first_seen_at": r[3],
                "last_seen_at": r[4],
                "muted_until": r[5],
            }
            for r in cur.fetchall()
        ]

        # Deliberately no state filter here or in escalated_24h below — these are
        # activity counts, not current-state counts, so a since-resolved incident
        # still counts as opened/escalated in the window.
        cur.execute(
            "SELECT count(*) FROM incidents WHERE first_seen_at >= %s",
            (as_of - timedelta(hours=24),),
        )
        opened_24h = int(cur.fetchone()[0])

        cur.execute(
            "SELECT count(*) FROM incidents WHERE last_escalated_at >= %s",
            (as_of - timedelta(hours=24),),
        )
        escalated_24h = int(cur.fetchone()[0])

        cur.execute(
            "SELECT signature_debug, muted_until FROM incidents "
            f"WHERE state IN {_ACTIVE_STATES} AND muted_until >= %s AND muted_until < %s "
            "ORDER BY muted_until",
            (as_of, as_of + timedelta(hours=24)),
        )
        mutes_expiring = [{"signature_debug": r[0], "muted_until": r[1]} for r in cur.fetchall()]

    return DigestSnapshot(
        as_of=as_of,
        open_by_severity=open_by_severity,
        top_open=top_open,
        opened_24h=opened_24h,
        escalated_24h=escalated_24h,
        mutes_expiring=mutes_expiring,
    )


def _sig(s: str) -> str:
    """Redact -> truncate(120) -> escape — must match SlackProjector's pipeline
    order (``incident_slack.py``'s title formatting), so the same signature
    text never renders differently across the two surfaces."""
    return _escape_mrkdwn(redact(s)[:_SIG_CAP])


def _fmt_ts(dt: datetime | None) -> str:
    """``07-26 01:00Z`` style compact timestamp; ``?`` guards a missing value
    (the loader's columns are NOT NULL today, but this builder must not trust
    that contract to avoid crashing on a future schema/backfill edge case)."""
    return dt.strftime("%m-%d %H:%MZ") if dt is not None else "?"


def build_digest(snap: DigestSnapshot) -> tuple[str, list[dict[str, Any]]] | None:
    """Build the Slack ``(text, blocks)`` payload, or ``None`` to suppress an
    empty day (nothing open, nothing new, nothing escalated, nothing muted
    expiring — genuinely nothing to report)."""
    total_open = sum(snap.open_by_severity.values())
    if (
        total_open == 0
        and snap.opened_24h == 0
        and snap.escalated_24h == 0
        and not snap.mutes_expiring
    ):
        return None  # empty-day suppression

    sev_bits = (
        ", ".join(
            f"{snap.open_by_severity[s]} {s}"
            for s in ("critical", "warning", "info")
            if snap.open_by_severity.get(s)
        )
        or "none"
    )
    text = (
        f"Incident digest — {total_open} open ({sev_bits}); "
        f"{snap.opened_24h} opened, {snap.escalated_24h} escalation(s) in 24h"
    )

    lines: list[str] = []
    for row in snap.top_open:
        mark = " _(muted)_" if row["muted_until"] else ""
        age = f" (first {_fmt_ts(row['first_seen_at'])} → last {_fmt_ts(row['last_seen_at'])})"
        lines.append(
            f"• `{_sig(row['signature_debug'])}` — {row['severity']}, "
            f"occ {row['occurrence_count']}{mark}{age}"
        )
    if snap.mutes_expiring:
        lines.append(
            "*Mutes expiring today:* "
            + ", ".join(f"`{_sig(m['signature_debug'])}`" for m in snap.mutes_expiring)
        )

    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*{text}*"}},
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines) or "_no open incidents_"},
        },
    ]
    return text, blocks
