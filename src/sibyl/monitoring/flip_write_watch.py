"""Repeated infrastructure failures at a flip into shadow (#2427).

RSI S3a-1 records a failed write at the weather flip (an outage, migration 072 not yet
applied, a missing grant, a bug) as ``REGISTRY_WRITE_FAILED`` or
``PREREGISTRATION_FAILED``: INSUFFICIENT, nothing moved, retried next round. One such
round is expected now and then (a lone 42P01 right after a deploy). A PERMANENT cause
repeats silently, week after week, as "INSUFFICIENT", and every would-be θ's look-1 clock
is lost meanwhile. This module counts the repeats; ``scripts/flip_write_watch.py`` pages.

What is counted, per domain: the flip ATTEMPTS, in ``decided_at`` order.
- A FAILED attempt is an ``auto_promote`` verdict whose ``reason_detail.write_failure``
  names one of :data:`FAILED_KINDS`. It is selected on that evidence, never on
  ``reason_code``: that column holds the reason's display TEXT (gmk, 2026-09-30 08:27Z),
  and the tournament keys each such failure once per ROUND (``|run:<run_as_of>``).
- A SUCCESSFUL attempt is an ``auto_promote`` verdict with ``outcome = 'PASS'`` (a
  promotion).
- Nothing else is an attempt's outcome: ``TRANSITION_REFUSED`` (the tier is held, a
  correct answer), a passer not selected, a FAIL. They neither count nor reset, and a
  round with no attempt says nothing about the write path (quiet is not recovery).
The streak is the run of failed attempts since the last success; :data:`PAGE_AT` of them
page.

It only READS the verdict archive. That is allowed here, outside ``research/**``: the
archive's containment (spec §6.1) forbids a promotion gate or the DSR deflator from
reading it, and nothing here feeds either.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

#: The two infrastructure failures at the flip (``ReasonCode`` values in
#: ``research.tournament``). A new kind is added here on purpose, never by accident.
FAILED_KINDS: tuple[str, ...] = ("registry_write_failed", "preregistration_failed")

#: Consecutive failed attempts in one domain that page. One is expected now and then.
PAGE_AT = 2

#: How far back the archive is read. A streak older than this is not a current fault.
LOOKBACK_DAYS = 180

#: The incident pair (``webhooks.ALL_EVENT_TYPES``; ``incident_policy.RECOVERY_PAIRS``).
EVENT_FAILED = "flip_write_failed"
EVENT_RECOVERED = "flip_write_recovered"

ATTEMPTS_SQL = f"""
    SELECT domain, subject_id, outcome, decided_at,
           reason_detail->'write_failure' AS write_failure
    FROM research_verdicts
    WHERE stage = 'auto_promote'
      AND decided_at >= now() - make_interval(days => %s)
      AND (reason_detail->'write_failure'->>'kind' IN ({", ".join(f"'{k}'" for k in FAILED_KINDS)})
           OR outcome = 'PASS')
    ORDER BY domain, decided_at, verdict_id
"""  # noqa: S608 — the IN list is this module's own constants, not input


@dataclass(frozen=True)
class Attempt:
    domain: str
    subject_id: str
    decided_at: str
    failed: bool
    evidence: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Streak:
    """One domain's failed attempts since its last successful flip."""

    domain: str
    failures: tuple[Attempt, ...] = ()
    last_success_at: str | None = None
    #: Failed attempts seen in the window at all, before or after the last success.
    failures_seen: int = 0

    @property
    def count(self) -> int:
        return len(self.failures)

    @property
    def pages(self) -> bool:
        return self.count >= PAGE_AT


def classify(row: Mapping[str, Any]) -> Attempt | None:
    """A verdict row as a flip attempt, or None when it is not one."""
    evidence = row.get("write_failure")
    kind = evidence.get("kind") if isinstance(evidence, Mapping) else None
    domain, subject = str(row.get("domain")), str(row.get("subject_id"))
    decided_at = str(row.get("decided_at"))
    if isinstance(evidence, Mapping) and kind in FAILED_KINDS:
        return Attempt(domain, subject, decided_at, failed=True, evidence=dict(evidence))
    if row.get("outcome") == "PASS" and evidence is None:
        return Attempt(domain, subject, decided_at, failed=False)
    return None


@dataclass
class _Acc:
    failures: list[Attempt] = field(default_factory=list)
    last_success_at: str | None = None
    failures_seen: int = 0


def flip_streaks(rows: Iterable[Mapping[str, Any]]) -> dict[str, Streak]:
    """Each domain's streak of failed attempts since its last success, the rows ordered
    by ``decided_at`` whatever their input order."""
    attempts = sorted(
        (a for a in (classify(r) for r in rows) if a is not None),
        key=lambda a: a.decided_at,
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
    return {
        domain: Streak(domain, tuple(d.failures), d.last_success_at, d.failures_seen)
        for domain, d in acc.items()
    }


def read_attempts(db: Any, lookback_days: int = LOOKBACK_DAYS) -> list[dict[str, Any]]:
    """The window's flip attempts (read-only). Raises when the archive cannot be read:
    an unreadable archive cannot rule a streak out."""
    return list(db.fetch_all_dicts(ATTEMPTS_SQL, (int(lookback_days),)) or [])
