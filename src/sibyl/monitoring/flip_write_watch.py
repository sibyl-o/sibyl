"""Repeated infrastructure failures at a flip into shadow (#2427).

RSI S3a-1 records a failed write at the weather flip (an outage, migration 072 not yet
applied, a missing grant, a bug) as ``REGISTRY_WRITE_FAILED`` or
``PREREGISTRATION_FAILED``: INSUFFICIENT, nothing moved, retried next round. One such
round is expected now and then (a lone 42P01 right after a deploy). A PERMANENT cause
repeats silently, week after week, as "INSUFFICIENT", and every would-be θ's look-1 clock
is lost meanwhile. This module counts the repeats; ``scripts/flip_write_watch.py`` pages.

What is counted, per domain: the flip ATTEMPTS, in ``(decided_at, verdict_id)`` order.
- A FAILED attempt is an ``auto_promote`` verdict whose ``reason_detail.write_failure``
  names one of :data:`FAILED_KINDS`. It is selected on that evidence, never on
  ``reason_code``: that column holds the reason's display TEXT (gmk, 2026-09-30 08:27Z).
- A SUCCESSFUL attempt is an ``auto_promote`` verdict with ``outcome = 'PASS'`` (a
  promotion).
- Nothing else is an attempt's outcome: ``TRANSITION_REFUSED`` (the tier is held, a
  correct answer), a passer not selected, a FAIL. They neither count nor reset, and a
  round with no attempt says nothing about the write path (quiet is not recovery).

The streak counts ROUNDS, not rows: the tournament keys each failure once per round
(``…|run:<run_as_of>``), and one round can archive both kinds (a θ whose flip failed, then
another whose pre-registration did), which is ONE failed round. Failures are grouped by
that run marker (a row without one, from before it existed, is its own round). The streak
is the failed rounds since the last success; :data:`PAGE_AT` of them page. Every failure
row is kept as evidence.

It only READS the verdict archive. That is allowed here, outside ``research/**``: the
archive's containment (spec §6.1) forbids a promotion gate or the DSR deflator from
reading it, and nothing here feeds either.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

#: The two infrastructure failures at the flip (``ReasonCode`` values in
#: ``research.tournament``). A new kind is added here on purpose, never by accident.
FAILED_KINDS: tuple[str, ...] = ("registry_write_failed", "preregistration_failed")

#: Consecutive failed ROUNDS in one domain that page. One is expected now and then.
PAGE_AT = 2

#: How far back the archive is read. An ACTIVE incident extends ITS domain's scan back to
#: the failure it was paged for, however old (the reach-back is unbounded in time): a
#: window expiry never closes anything.
LOOKBACK_DAYS = 180

#: No open incident to reach back to (the largest bigint: selects nothing extra).
_NO_REACH = 9_223_372_036_854_775_807

#: The incident pair (``webhooks.ALL_EVENT_TYPES``; ``incident_policy.RECOVERY_PAIRS``).
EVENT_FAILED = "flip_write_failed"
EVENT_RECOVERED = "flip_write_recovered"

_KINDS_SQL = ", ".join(f"'{k}'" for k in FAILED_KINDS)

ATTEMPTS_SQL = f"""
    SELECT verdict_id, domain, subject_id, outcome, decided_at, idempotency_key,
           reason_detail->'write_failure' AS write_failure,
           decided_at >= now() - make_interval(days => %s) AS in_window
    FROM research_verdicts
    WHERE stage = 'auto_promote'
      AND (decided_at >= now() - make_interval(days => %s) OR verdict_id >= %s)
      AND (reason_detail->'write_failure'->>'kind' IN ({_KINDS_SQL})
           OR outcome = 'PASS')
    ORDER BY domain, decided_at, verdict_id
"""  # noqa: S608 — the IN list is this module's own constants, not input

#: ``auto_promote`` rows whose ``write_failure`` evidence the watch cannot read: not a
#: JSON object, or a missing, unknown or wrong-case ``kind``. ATTEMPTS_SQL cannot see
#: them, so a writer change that broke the evidence would blind the watch quietly; they
#: are counted and warned about instead (0 on gmk, 2026-09-30).
MALFORMED_SQL = f"""
    SELECT domain, count(*) AS n
    FROM research_verdicts
    WHERE stage = 'auto_promote'
      AND decided_at >= now() - make_interval(days => %s)
      AND reason_detail ? 'write_failure'
      AND (jsonb_typeof(reason_detail->'write_failure') IS DISTINCT FROM 'object'
           OR NOT COALESCE(reason_detail->'write_failure'->>'kind' IN ({_KINDS_SQL}), false))
    GROUP BY domain
    ORDER BY domain
"""  # noqa: S608 — the IN list is this module's own constants, not input

_RUN_MARKER = "|run:"


def instant(value: Any) -> datetime:
    """A ``decided_at`` as an aware instant: a datetime, or its ISO / PG text form."""
    at = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if at.tzinfo is None:
        raise ValueError(f"decided_at {value!r} has no time zone")
    return at


@dataclass(frozen=True)
class Attempt:
    domain: str
    subject_id: str
    decided_at: str
    failed: bool
    evidence: Mapping[str, Any] | None = None
    verdict_id: int | None = None
    #: The round this attempt belongs to: the key's run marker, else its own instant.
    round_id: str = ""

    @property
    def at(self) -> datetime:
        return instant(self.decided_at)


def _round_id(row: Mapping[str, Any]) -> str:
    key = str(row.get("idempotency_key") or "")
    if _RUN_MARKER in key:
        return "run:" + key.rsplit(_RUN_MARKER, 1)[1]
    return f"at:{row.get('decided_at')}"


def classify(row: Mapping[str, Any]) -> Attempt | None:
    """A verdict row as a flip attempt, or None when it is not one."""
    evidence = row.get("write_failure")
    kind = evidence.get("kind") if isinstance(evidence, Mapping) else None
    domain, subject = str(row.get("domain")), str(row.get("subject_id"))
    decided_at = str(row.get("decided_at"))
    vid = row.get("verdict_id")
    verdict_id = None if vid is None else int(vid)
    round_id = _round_id(row)
    if isinstance(evidence, Mapping) and kind in FAILED_KINDS:
        return Attempt(domain, subject, decided_at, True, dict(evidence), verdict_id, round_id)
    if row.get("outcome") == "PASS" and evidence is None:
        return Attempt(domain, subject, decided_at, False, None, verdict_id, round_id)
    return None


@dataclass(frozen=True)
class Streak:
    """One domain's failed attempts since its last successful flip."""

    domain: str
    failures: tuple[Attempt, ...] = ()
    last_success_at: str | None = None
    #: Failed attempts seen in the window at all, before or after the last success.
    failures_seen: int = 0
    #: The last successful flip's ``verdict_id``: a full clear needs it NEWER than the
    #: failure the incident was paged for.
    last_success_id: int | None = None

    @property
    def rounds(self) -> tuple[str, ...]:
        """The distinct failed ROUNDS, oldest first."""
        return tuple(dict.fromkeys(f.round_id for f in self.failures))

    @property
    def count(self) -> int:
        return len(self.rounds)

    @property
    def pages(self) -> bool:
        return self.count >= PAGE_AT

    @property
    def newest_failure_id(self) -> int | None:
        """The newest failure's ``verdict_id``: what a page is for (the incident records
        it). Two failures at one instant are still two ids."""
        ids = [f.verdict_id for f in self.failures if f.verdict_id is not None]
        return max(ids) if ids else None


@dataclass
class _Acc:
    failures: list[Attempt] = field(default_factory=list)
    last_success_at: str | None = None
    last_success_id: int | None = None
    failures_seen: int = 0


def flip_streaks(rows: Iterable[Mapping[str, Any]]) -> dict[str, Streak]:
    """Each domain's streak of failed attempts since its last success, the rows ordered
    by ``(decided_at, verdict_id)`` whatever their input order."""
    attempts = sorted(
        (a for a in (classify(r) for r in rows) if a is not None),
        key=lambda a: (a.at, a.verdict_id if a.verdict_id is not None else -1),
    )
    acc: dict[str, _Acc] = {}
    for a in attempts:
        d = acc.setdefault(a.domain, _Acc())
        if a.failed:
            d.failures.append(a)
            d.failures_seen += 1
        else:
            d.failures.clear()
            d.last_success_at = a.decided_at
            d.last_success_id = a.verdict_id
    return {
        domain: Streak(
            domain, tuple(d.failures), d.last_success_at, d.failures_seen, d.last_success_id
        )
        for domain, d in acc.items()
    }


def read_attempts(
    db: Any, lookback_days: int = LOOKBACK_DAYS, reach_back: Mapping[str, int] | None = None
) -> list[dict[str, Any]]:
    """The window's flip attempts, plus, PER DOMAIN, every attempt from that domain's
    ``reach_back`` (its active incident's paged failure ``verdict_id``) on, however old
    (read-only). One query fetches from the lowest bound; a row outside the window is kept
    only when ITS OWN domain reaches back that far, so one domain's aged incident never
    pulls another domain's aged rows into its streak. Raises when the archive cannot be
    read: an unreadable archive cannot rule a streak out."""
    reach = {str(d): int(v) for d, v in (reach_back or {}).items()}
    floor = min(reach.values()) if reach else _NO_REACH
    days = int(lookback_days)
    out: list[dict[str, Any]] = []
    for row in db.fetch_all_dicts(ATTEMPTS_SQL, (days, days, floor)) or []:
        row = dict(row)
        in_window = bool(row.pop("in_window", True))
        bound = reach.get(str(row.get("domain")))
        vid = row.get("verdict_id")
        if in_window or (bound is not None and vid is not None and int(vid) >= bound):
            out.append(row)
    return out


def read_malformed(db: Any, lookback_days: int = LOOKBACK_DAYS) -> dict[str, int]:
    """Per domain, the window's ``auto_promote`` rows whose ``write_failure`` the watch
    cannot read (see :data:`MALFORMED_SQL`). Raises when the archive cannot be read."""
    rows = db.fetch_all_dicts(MALFORMED_SQL, (int(lookback_days),)) or []
    return {str(r["domain"]): int(r["n"]) for r in rows}
