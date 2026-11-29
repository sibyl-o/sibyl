#!/usr/bin/env python
"""Systemd-timer glue for the incident close-sweep + PG<->GitHub reconcile.

Runs :func:`sibyl.monitoring.incident_reconcile.run_close_sweep` (executes
hysteresis-scheduled auto-resolutions) then
:func:`sibyl.monitoring.incident_reconcile.run_reconcile` (heals PG<->GitHub
drift both directions — gmk has no inbound webhook, so this periodic sweep is
the only mechanism that ever observes an operator's manual GitHub close).

Flag-gated: a no-op (exit 3, "disabled, fine") unless both
``SIBYL_INCIDENTS_ENABLED`` and ``SIBYL_INCIDENTS_GITHUB`` are truthy and a
GitHub token is configured. Single-flight via an ``fcntl.flock`` held for the
whole run — NOT ``store.try_sweep_lock()`` (removed in Task 2: a
``pg_advisory_lock`` taken inside a pooled-connection ``with`` block releases
the instant the connection returns to the pool, so it gave zero mutual
exclusion). A oneshot process holding an flock for its lifetime is genuinely
single-flight.

Usage (systemd oneshot timer, Task 8):
    uv run python scripts/incident_sweep.py
"""

from __future__ import annotations

import fcntl
import logging
import os
import sys

from sibyl.monitoring.incident_github import GitHubClient
from sibyl.monitoring.incident_reconcile import (
    ProjectionTally,
    run_close_sweep,
    run_reconcile,
    run_supersede_sweep,
    run_ttl_close_sweep,
)
from sibyl.monitoring.incident_store import IncidentStore

logger = logging.getLogger(__name__)

_DEFAULT_LOCK_PATH = "/tmp/sibyl-incident-sweep.lock"
_DEFAULT_STABILITY_S = "900"
# TTL/manual-close fallback window (spec §7.6): close incidents unseen this long.
# 3 days so a one-shot signal stays visible across a weekend before auto-retiring;
# a still-firing condition keeps bumping last_seen_at and is unaffected.
_DEFAULT_TTL_S = "259200"


def _truthy(name: str) -> bool:
    return os.environ.get(name, "0").strip().lower() in ("1", "true", "yes", "on")


def _window_env(name: str, default: str) -> int:
    """Parse a positive-seconds window from env; fall back on anything invalid.

    A bare ``int(os.environ[...])`` is a two-way hazard here (panel review,
    #1544): a typo raises, and because the parse happens before the sweeps, the
    exception would silently skip ``run_reconcile`` on EVERY timer tick; and a
    stray ``0``/negative would be honoured, making ``last_seen_at < now() - 0s``
    match every active incident — mass-closing the whole live set in one pass.
    Both fall back to the vetted default, loudly.
    """
    raw = os.environ.get(name, default)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("incident sweep: %s=%r is not an integer; using %s", name, raw, default)
        return int(default)
    if value <= 0:
        logger.warning("incident sweep: %s=%r must be > 0; using %s", name, raw, default)
        return int(default)
    return value


def _log_unknown_event_types(store: IncidentStore) -> None:
    """Report active incidents whose event_type is not on the policy allowlist.

    Fail-soft: this is observability, so a query blip must never fail the sweep
    (the closes/reconcile it follows have already committed).
    """
    try:
        unknown = store.unknown_event_type_counts()
    except Exception:  # noqa: BLE001 — never fail a completed sweep on a metric
        logger.warning("incident sweep: unknown-event-type metric failed", exc_info=True)
        return
    if not unknown:
        return
    # INFO, not WARNING: the sweep runs every 10 minutes, so an un-triaged type
    # would emit ~144 warnings/day indefinitely — the exact chronic-noise pattern
    # this whole arc exists to remove. The line stays greppable per-sweep, and the
    # daily digest is the right place to surface it for attention.
    logger.info(
        "incident sweep: %d active incident(s) across %d UNRECOGNIZED event_type(s) "
        "(fail-open admitted; triage into incident_policy.INCIDENT_EVENT_TYPES): %s",
        sum(c for _, c in unknown),
        len(unknown),
        ", ".join(f"{et}={c}" for et, c in unknown),
    )


def _report_projection_health(tally: ProjectionTally) -> None:
    """Record whether this sweep's GitHub closes worked, as an incident.

    Every close lands in PG first, so a broken GitHub projection (a rejected
    ``SIBYL_INCIDENTS_GH_TOKEN``) no longer leaves incidents stuck open, and
    would otherwise be visible only as a journal warning while the unit stays
    green. Any failed close records a WARNING ``incident_projection_failed``
    straight into the ingress (one incident: the message has no member names);
    a sweep that attempted closes and saw none fail sends its recovery, which
    schedules the close. A sweep that attempted none says nothing. Never fails
    the oneshot (a failed unit would page through the liveness sweeper) and
    never raises.
    """
    try:
        from sibyl.monitoring.incident_delivery import record_incident
        from sibyl.monitoring.webhooks import (
            EVENT_INCIDENT_PROJECTION_FAILED,
            EVENT_INCIDENT_PROJECTION_RECOVERED,
        )

        attempted = tally.ok + tally.failed
        details = {"failed": tally.failed, "attempted": attempted}
        if tally.failed:
            record_incident(
                EVENT_INCIDENT_PROJECTION_FAILED,
                f"incident sweep: {tally.failed} of {attempted} GitHub issue close(s) failed "
                "this sweep; the incidents are closed in PG and reconcile re-closes their "
                "issues once GitHub answers (check SIBYL_INCIDENTS_GH_TOKEN)",
                details,
                "warning",
            )
        elif attempted:
            record_incident(
                EVENT_INCIDENT_PROJECTION_RECOVERED,
                f"incident sweep: {attempted} GitHub issue close(s) succeeded this sweep",
                details,
                "info",
            )
    except Exception:  # noqa: BLE001 — observability must never fail a completed sweep
        logger.warning("incident sweep: projection-health report failed", exc_info=True)


def main() -> int:
    try:
        if not (_truthy("SIBYL_INCIDENTS_ENABLED") and _truthy("SIBYL_INCIDENTS_GITHUB")):
            logger.info("incident sweep disabled (SIBYL_INCIDENTS_ENABLED/_GITHUB not both set)")
            return 3

        client = GitHubClient.from_env()
        if client is None:
            logger.warning(
                "incident sweep: SIBYL_INCIDENTS_GITHUB is on but no GH token "
                "(SIBYL_INCIDENTS_GH_TOKEN unset); nothing to do"
            )
            return 3

        lock_path = os.environ.get("SIBYL_INCIDENTS_SWEEP_LOCK", _DEFAULT_LOCK_PATH)
        fh = open(lock_path, "w")  # noqa: SIM115 — held for the whole run, closed in finally
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.info("incident sweep: another sweep holds the lock; skipping")
                return 0

            store = IncidentStore()
            stability_s = _window_env("SIBYL_INCIDENTS_STABILITY_S", _DEFAULT_STABILITY_S)
            ttl_s = _window_env("SIBYL_INCIDENTS_TTL_S", _DEFAULT_TTL_S)
            tally = ProjectionTally()
            closed = run_close_sweep(store, client, stability_seconds=stability_s, tally=tally)
            ttl_closed = run_ttl_close_sweep(store, client, ttl_seconds=ttl_s, tally=tally)
            # Retire liveness incidents subsumed by a broader failed-unit set
            # BEFORE reconcile, so a superseded row is not handed an issue in the
            # same pass that closes it.
            superseded = run_supersede_sweep(store, client, tally=tally)
            try:
                stats = run_reconcile(store, client, tally=tally)
            finally:
                _report_projection_health(tally)
            logger.info(
                "incident sweep done: closed=%d ttl_closed=%d superseded=%d reconcile=%s",
                closed,
                ttl_closed,
                superseded,
                stats,
            )
            # Fail-open guardrail (read side): the ingress admits unrecognized
            # event types on purpose so a new incident source is never dropped —
            # surface them here so that gap is visible per-sweep instead of only
            # in per-event logs.
            _log_unknown_event_types(store)
            return 0
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()
    except Exception:  # noqa: BLE001 — the timer must never see a traceback
        logger.warning("incident sweep failed", exc_info=True)
        return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
