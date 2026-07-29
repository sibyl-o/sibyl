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
    run_close_sweep,
    run_reconcile,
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
            stability_s = int(os.environ.get("SIBYL_INCIDENTS_STABILITY_S", _DEFAULT_STABILITY_S))
            ttl_s = int(os.environ.get("SIBYL_INCIDENTS_TTL_S", _DEFAULT_TTL_S))
            closed = run_close_sweep(store, client, stability_seconds=stability_s)
            ttl_closed = run_ttl_close_sweep(store, client, ttl_seconds=ttl_s)
            stats = run_reconcile(store, client)
            logger.info(
                "incident sweep done: closed=%d ttl_closed=%d reconcile=%s",
                closed,
                ttl_closed,
                stats,
            )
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
