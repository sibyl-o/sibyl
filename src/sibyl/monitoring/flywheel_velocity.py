"""Flywheel velocity — the meter that measures the research loop itself.

RSI item 2 (operator-approved 2026-08-06). The ADR-005 / ADR-021 loop is
``settlement → anomaly → research_queue → tournament → leaderboard →
auto-promote-to-shadow`` plus the ADR-021 measurement ring and the dispatch
autodev loop that ships the code. Today the *bottleneck ring* of that loop is
guessed; this module makes it measurable.

``compute_flywheel_velocity(db, now)`` reports six rings of one funnel:

  * generation  — ``research_queue``: tickets created / completed, open backlog age.
  * evaluation  — ``strategy_trials`` (the PG tournament heartbeat): trial accrual + recency.
  * promotion   — ``model_registry``: prod/shadow rows recently updated (PG backend only).
  * measurement — ``model_performance_series``: per-domain scoreboard freshness (ADR-021).
  * meta_loop   — ``playbooks``: procedural-memory size + resolved applications.
  * dispatch    — ``dispatch_tasks``: autodev throughput + completion time.

DISCIPLINE (the ``doctor.probe.Finding.measured`` rule, encoded here as data):
every rate carries its numerator AND denominator, every "recent" count carries
the total it is a fraction of, and every age carries the timestamp it is
derived from — never a bare rate. A reader can always re-derive the headline.

CONTRACT: **observe-only, read-only, fail-soft, NEVER on any trading path.**
Only ``SELECT`` is issued (no writes, no new tables, no migrations). Each ring
is independently guarded — an unreadable source yields an explicit
``{"error": ...}`` for THAT ring, never a silent omission and never a
fabricated zero (a zero is a real measurement; an error is the instrument
failing, and the two must not collapse). The whole function never raises.

Bounded scans only: recency-windowed sources are filtered to the last 30 days
in SQL, and the small append-only tables (``strategy_trials``, ``playbooks``,
promotion-tier ``model_registry`` rows) are pulled whole. ``model_performance_series``
— the one table that can grow large — is aggregated in SQL, never pulled raw.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

# The six rings, in funnel order. Exposed so a top-level loader can build an
# all-error snapshot without re-deriving the key set.
RING_KEYS: tuple[str, ...] = (
    "generation",
    "evaluation",
    "promotion",
    "measurement",
    "meta_loop",
    "dispatch",
)

# Round-off slack so a row exactly on a window boundary (e.g. 168.0h == 7d) is
# counted as in-window rather than lost to float noise.
_EPS = 1e-9
_H_7D = 7 * 24
_H_30D = 30 * 24

# research_queue / dispatch_tasks share the same open-status vocabulary.
_OPEN_STATUSES = ("queued", "claimed", "in_progress")

# model_registry promotion ladder (migration 055). The two the RSI brief names
# as "promotions" drive the headline; paper_active is the WS1 actuation tier,
# reported for completeness.
_PROMOTION_STATUSES = ("production", "shadow_production", "paper_active")
_PROMOTION_HEADLINE_STATUSES = ("production", "shadow_production")

# Mirrors sibyl.research.strategy_trials.QUARANTINE_PREFIX — quarantined rows
# STAY in the append-only table but never represented a real trial, so the
# honest ever-tried count (current_n_trials semantics) excludes them.
_QUARANTINE_PREFIX = "quarantine:"


# --------------------------------------------------------------------------
# Small pure helpers (no I/O). Every timestamp read from PG is a tz-aware
# datetime; the JSONB `applications[].at` is an ISO string — both are handled.
# --------------------------------------------------------------------------


def _coerce_dt(value: Any) -> datetime | None:
    """A datetime from a PG timestamptz OR an ISO string; None if neither."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _align(a: datetime, b: datetime) -> tuple[datetime, datetime]:
    """Make two datetimes comparable: if exactly one is naive, borrow the
    other's tzinfo (PG returns aware; a naive value can only sneak in from a
    hand-written string). Never silently crash a subtraction."""
    if a.tzinfo is None and b.tzinfo is not None:
        a = a.replace(tzinfo=b.tzinfo)
    elif b.tzinfo is None and a.tzinfo is not None:
        b = b.replace(tzinfo=a.tzinfo)
    return a, b


def _age_hours(value: Any, now: datetime) -> float | None:
    """Hours between ``value`` and ``now`` (positive = in the past); None if
    ``value`` is not a parseable timestamp."""
    dt = _coerce_dt(value)
    if dt is None:
        return None
    now2, dt2 = _align(now, dt)
    return round((now2 - dt2).total_seconds() / 3600.0, 1)


def _duration_hours(start: Any, end: Any) -> float | None:
    """Hours from ``start`` to ``end``; None if either is unparseable."""
    s, e = _coerce_dt(start), _coerce_dt(end)
    if s is None or e is None:
        return None
    e2, s2 = _align(e, s)
    return round((e2 - s2).total_seconds() / 3600.0, 1)


def _within(age_h: float | None, hours: float) -> bool:
    """True iff a computed age falls within the last ``hours`` (future-stamped
    rows, age < 0, count as in-window — they were just written)."""
    return age_h is not None and age_h <= hours + _EPS


def _median(xs: list[float]) -> float | None:
    """Median of a list, rounded to 0.1; None on empty (no fabricated 0.0)."""
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return round(float(s[mid]), 1)
    return round((s[mid - 1] + s[mid]) / 2.0, 1)


def _bump(d: dict[str, int], key: str) -> None:
    d[key] = d.get(key, 0) + 1


def _iso(value: Any) -> str | None:
    dt = _coerce_dt(value)
    return dt.isoformat() if dt is not None else None


# --------------------------------------------------------------------------
# Ring readers — one read-only query each, keyed on a single table.
# --------------------------------------------------------------------------


def _generation_ring(db: Any, now: datetime) -> dict[str, Any]:
    """research_queue: created / completed by kind (7d + 30d) + open backlog age.

    One bounded scan: rows created OR completed in the last 30d, PLUS every
    currently-open ticket (which may be older than 30d — a stale open ticket is
    exactly what the backlog-age metric exists to surface)."""
    cutoff = now - timedelta(days=30)
    rows = db.fetch_all_dicts(
        "SELECT kind, status, created_at, completed_at FROM research_queue "
        "WHERE created_at >= %s OR completed_at >= %s OR status = ANY(%s)",
        (cutoff, cutoff, list(_OPEN_STATUSES)),
    )
    created_7d = created_30d = completed_7d = completed_30d = open_count = 0
    created_by_kind_7d: dict[str, int] = {}
    created_by_kind_30d: dict[str, int] = {}
    completed_by_kind_7d: dict[str, int] = {}
    completed_by_kind_30d: dict[str, int] = {}
    open_ages: list[float] = []
    for r in rows:
        kind = str(r.get("kind") or "?")
        status = r.get("status")
        c_age = _age_hours(r.get("created_at"), now)
        if _within(c_age, _H_30D):
            created_30d += 1
            _bump(created_by_kind_30d, kind)
            if _within(c_age, _H_7D):
                created_7d += 1
                _bump(created_by_kind_7d, kind)
        if status == "completed":
            d_age = _age_hours(r.get("completed_at"), now)
            if _within(d_age, _H_30D):
                completed_30d += 1
                _bump(completed_by_kind_30d, kind)
                if _within(d_age, _H_7D):
                    completed_7d += 1
                    _bump(completed_by_kind_7d, kind)
        if status in _OPEN_STATUSES:
            open_count += 1
            if c_age is not None:
                open_ages.append(c_age)
    return {
        "created_7d": created_7d,
        "created_30d": created_30d,
        "completed_7d": completed_7d,
        "completed_30d": completed_30d,
        "created_by_kind_7d": created_by_kind_7d,
        "created_by_kind_30d": created_by_kind_30d,
        "completed_by_kind_7d": completed_by_kind_7d,
        "completed_by_kind_30d": completed_by_kind_30d,
        "open_count": open_count,
        "open_age_median_h": _median(open_ages),
        "open_age_oldest_h": round(max(open_ages), 1) if open_ages else None,
    }


def _evaluation_ring(db: Any, now: datetime) -> dict[str, Any]:
    """strategy_trials: the PG tournament heartbeat. Append-only + small, so it
    is pulled whole. Quarantined rows (reason ``quarantine:*``) stay in the
    table but are excluded from the ever-tried count (current_n_trials semantics)."""
    rows = db.fetch_all_dicts("SELECT strategy, domain, reason, registered_at FROM strategy_trials")
    n_total = quarantined = reg_7d = reg_30d = 0
    strategies: set[str] = set()
    domains: set[str] = set()
    newest: datetime | None = None
    for r in rows:
        if str(r.get("reason") or "").startswith(_QUARANTINE_PREFIX):
            quarantined += 1
            continue
        n_total += 1
        strategies.add(str(r.get("strategy") or "?"))
        domains.add(str(r.get("domain") or "?"))
        reg_at = _coerce_dt(r.get("registered_at"))
        if reg_at is not None and (newest is None or reg_at > newest):
            newest = reg_at
        age = _age_hours(r.get("registered_at"), now)
        if _within(age, _H_30D):
            reg_30d += 1
            if _within(age, _H_7D):
                reg_7d += 1
    return {
        "n_trials_total": n_total,
        "quarantined": quarantined,
        "registered_7d": reg_7d,
        "registered_30d": reg_30d,
        "distinct_strategies": len(strategies),
        "distinct_domains": len(domains),
        "last_registered_at": newest.isoformat() if newest else None,
        "last_registered_age_h": _age_hours(newest, now) if newest else None,
    }


def _promotion_ring(db: Any, now: datetime) -> dict[str, Any]:
    """model_registry: prod/shadow rows recently touched (PG backend only).

    There is NO transition-history table, so ``updated_at`` (trigger-maintained
    on any UPDATE) is the only PG signal — it OVER-counts vs true status flips
    (a metrics refresh bumps it too). The headline is therefore explicitly a
    proxy, and ``basis`` says so. On a JSON registry backend the PG table is not
    the SoT, so the ring is an explicit UNKNOWN rather than a misleading zero."""
    backend = os.getenv("SIBYL_REGISTRY_BACKEND", "json").strip().lower()
    if backend != "pg":
        return {
            "error": f"registry backend={backend or 'json'} (not pg) — "
            "promotions are not PG-tracked on this host"
        }
    rows = db.fetch_all_dicts(
        "SELECT status, updated_at FROM model_registry WHERE status = ANY(%s)",
        (list(_PROMOTION_STATUSES),),
    )
    total_by_status: dict[str, int] = {}
    recent_by_status: dict[str, int] = {}
    for r in rows:
        status = str(r.get("status") or "?")
        _bump(total_by_status, status)
        if _within(_age_hours(r.get("updated_at"), now), _H_30D):
            _bump(recent_by_status, status)
    headline = sum(recent_by_status.get(s, 0) for s in _PROMOTION_HEADLINE_STATUSES)
    return {
        "prod_shadow_updated_30d": headline,
        "recent_by_status_30d": recent_by_status,
        "total_by_status": total_by_status,
        "basis": "updated_at proxy (no transition log)",
    }


def _measurement_ring(db: Any, now: datetime) -> dict[str, Any]:
    """model_performance_series: the ADR-021 measurement ring's heartbeat.

    The one potentially-large table — aggregated in SQL (never pulled raw):
    newest ``computed_at`` per domain (all-time, so a domain gone silent still
    surfaces its staleness) + point count in the last 7d."""
    cutoff = now - timedelta(days=7)
    rows = db.fetch_all_dicts(
        "SELECT domain, max(computed_at) AS newest_computed_at, "
        "count(*) FILTER (WHERE computed_at >= %s) AS points_7d "
        "FROM model_performance_series GROUP BY domain",
        (cutoff,),
    )
    domains: list[dict[str, Any]] = []
    total_points_7d = domains_with_recent = 0
    stalest_domain: str | None = None
    stalest_age: float | None = None
    for r in rows:
        domain = str(r.get("domain") or "?")
        points = int(r.get("points_7d") or 0)
        age = _age_hours(r.get("newest_computed_at"), now)
        total_points_7d += points
        if points > 0:
            domains_with_recent += 1
        domains.append(
            {
                "domain": domain,
                "newest_computed_at": _iso(r.get("newest_computed_at")),
                "newest_age_h": age,
                "points_7d": points,
            }
        )
        if age is not None and (stalest_age is None or age > stalest_age):
            stalest_domain, stalest_age = domain, age
    return {
        "domains": domains,
        "n_domains": len(domains),
        "domains_with_recent": domains_with_recent,
        "total_points_7d": total_points_7d,
        "stalest_domain": stalest_domain,
        "stalest_age_h": stalest_age,
    }


def _meta_loop_ring(db: Any, now: datetime) -> dict[str, Any]:
    """playbooks: procedural-memory size + resolved applications (last 30d).

    Small table, pulled whole. ``applications`` is a JSONB list of
    ``{ref, status, at}`` (status ∈ pending|succeeded|failed) — the resolved
    outcomes in the last 30d are the "did the loop's advice work" signal."""
    rows = db.fetch_all_dicts(
        "SELECT status, times_applied, times_succeeded, applications FROM playbooks"
    )
    active = deprecated = applied_ever = succeeded_30d = failed_30d = 0
    for r in rows:
        status = r.get("status")
        if status == "active":
            active += 1
        elif status == "deprecated":
            deprecated += 1
        try:
            if int(r.get("times_applied") or 0) > 0:
                applied_ever += 1
        except (TypeError, ValueError):
            pass
        apps = r.get("applications")
        if not isinstance(apps, list):
            continue
        for a in apps:
            if not isinstance(a, dict):
                continue
            if not _within(_age_hours(a.get("at"), now), _H_30D):
                continue
            if a.get("status") == "succeeded":
                succeeded_30d += 1
            elif a.get("status") == "failed":
                failed_30d += 1
    return {
        "active": active,
        "deprecated": deprecated,
        "applied_ever": applied_ever,
        "applications_succeeded_30d": succeeded_30d,
        "applications_failed_30d": failed_30d,
    }


def _dispatch_ring(db: Any, now: datetime) -> dict[str, Any]:
    """dispatch_tasks: the autodev loop's throughput + completion time.

    ``complete``/``fail``/``cancel`` all set ``completed_at`` (queue.py), so the
    terminal timestamp is authoritative for the 7d window. One bounded scan:
    rows created OR terminated in the last 7d, PLUS every currently-open task."""
    cutoff = now - timedelta(days=7)
    rows = db.fetch_all_dicts(
        "SELECT status, created_at, completed_at FROM dispatch_tasks "
        "WHERE created_at >= %s OR completed_at >= %s OR status = ANY(%s)",
        (cutoff, cutoff, list(_OPEN_STATUSES)),
    )
    queued = claimed = completed_7d = failed_7d = cancelled_7d = 0
    completion_hours: list[float] = []
    for r in rows:
        status = r.get("status")
        if status == "queued":
            queued += 1
        elif status in ("claimed", "in_progress"):
            claimed += 1
        if not _within(_age_hours(r.get("completed_at"), now), _H_7D):
            continue
        if status == "completed":
            completed_7d += 1
            dur = _duration_hours(r.get("created_at"), r.get("completed_at"))
            if dur is not None:
                completion_hours.append(dur)
        elif status == "failed":
            failed_7d += 1
        elif status == "cancelled":
            # ``cancel`` also stamps ``completed_at`` (queue.py), so a cancelled
            # task passes the window gate above — count it explicitly rather
            # than letting it fall through both terminal branches uncounted
            # (the silent-omission mode this module's contract forbids).
            cancelled_7d += 1
    return {
        "queued": queued,
        "claimed": claimed,
        "completed_7d": completed_7d,
        "failed_7d": failed_7d,
        "cancelled_7d": cancelled_7d,
        "completion_median_h": _median(completion_hours),
    }


def _safe_ring(
    fn: Callable[[Any, datetime], dict[str, Any]], db: Any, now: datetime
) -> dict[str, Any]:
    """Run one ring reader; degrade any failure to an explicit ``{"error": ...}``
    so one unreadable source never denies the other five their answers, and a
    broken instrument is never reported as a healthy zero."""
    try:
        return fn(db, now)
    except Exception as exc:  # noqa: BLE001 — fail-soft by contract
        return {"error": f"ring read failed: {exc!r:.200}"}


def compute_flywheel_velocity(db: Any, now: datetime) -> dict[str, Any]:
    """The flywheel-velocity rollup: ``{ring_key: metrics | {"error": ...}}``.

    ``db`` needs only a read-only ``fetch_all_dicts(query, params)`` method.
    ``now`` should be a tz-aware UTC datetime (the digest passes
    ``datetime.now(UTC)``). Never raises; never writes."""
    return {
        "generation": _safe_ring(_generation_ring, db, now),
        "evaluation": _safe_ring(_evaluation_ring, db, now),
        "promotion": _safe_ring(_promotion_ring, db, now),
        "measurement": _safe_ring(_measurement_ring, db, now),
        "meta_loop": _safe_ring(_meta_loop_ring, db, now),
        "dispatch": _safe_ring(_dispatch_ring, db, now),
    }
