#!/usr/bin/env python3
"""Event-driven dispatch driver — ``LISTEN dispatch_tasks_changed`` → drain.

Replaces the 2-min polling ``sibyl-dispatch-worker.timer``. Reuses
:class:`sibyl.dispatch.notify_listener.DispatchTasksListener` to block on
a PG ``LISTEN`` connection (near-zero idle), wake the instant a task is
enqueued, and drain the queue serially via :func:`run_once`. A slow
fallback poll (``SIBYL_DISPATCH_FALLBACK_S``, default 300s) covers missed
notifications (connection blips) — event-driven primary, slow poll as a
safety net.

Run ONE driver: enable this OR the timer, not both (two drainers → two
concurrent claude turns, which loses the serialization that keeps PRs
from colliding). Opt-in via ``SIBYL_DISPATCH_WORKER=1`` (same gate as the
oneshot worker) so a stray start can't drain.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("dispatch_listener")

FALLBACK_S = float(os.environ.get("SIBYL_DISPATCH_FALLBACK_S", "300"))
# Safety cap on a single drain pass — a runaway requeue can't spin forever.
MAX_DRAIN = int(os.environ.get("SIBYL_DISPATCH_MAX_DRAIN", "100"))
# The claim path's DB dependency is missing (or unverifiable). Distinct from
# 1 (LISTEN failed) so the journal says which, and NOT in the unit's
# SuccessExitStatus — this is a real failure that must stay visible.
EXIT_SCHEMA = 4


def _should_wake(event: dict[str, Any]) -> bool:
    """Wake only when a task is (newly) queued.

    The feeder's INSERT and a retry's UPDATE both land ``status='queued'``;
    the worker's own claim / in_progress / complete updates carry other
    statuses and must NOT wake us (else every task self-triggers an extra
    empty drain)."""
    return event.get("status") == "queued"


def _drain(run_once_fn: Callable[[], Any]) -> int:
    """Process tasks one at a time until the queue is empty. Returns count.

    Stops early on a ``retried`` result (a rate-limited requeue) so we don't
    hot-loop re-claiming the same task — the fallback poll / next enqueue
    retries it later. Bounded by ``MAX_DRAIN`` as a runaway backstop."""
    n = 0
    while n < MAX_DRAIN:
        try:
            result = run_once_fn()
        except Exception:  # noqa: BLE001 — one bad task must not kill the daemon
            logger.exception("dispatch run_once crashed; pausing drain (fallback poll will retry)")
            break
        if result is None:
            break
        n += 1
        logger.info("drained dispatch %s → %s", result.dispatch_id, result.status)
        if result.status == "retried":
            logger.info(
                "dispatch %s requeued — pausing drain so we don't hot-loop", result.dispatch_id
            )
            break
    return n


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr
    )
    if os.environ.get("SIBYL_DISPATCH_WORKER") != "1":
        print("dispatch-listener disabled (set SIBYL_DISPATCH_WORKER=1 to enable)")
        return 3

    # Fail CLOSED on a pre-migration schema (panel round 2, O6). This unit is
    # `Restart=always` and `WantedBy=default.target`, so a reboot or a crash
    # between `git pull` and `sibyl db migrate` re-execs the NEW code against
    # the OLD schema and every claim raises 42883. Probe before the first
    # claim and refuse with one actionable line rather than flapping
    # tracebacks — in the shipped paused state nothing else would page.
    from sibyl.dispatch.queue import claim_schema_error

    schema_error = claim_schema_error()
    if schema_error:
        logger.error("dispatch-listener: %s", schema_error)
        return EXIT_SCHEMA

    from sibyl.db import SibylDatabaseConfig
    from sibyl.dispatch.notify_listener import DispatchTasksListener
    from sibyl.dispatch.worker import run_once

    wake = threading.Event()

    def on_event(ev: dict[str, Any]) -> None:
        if _should_wake(ev):
            wake.set()

    # The LISTEN connection needs the DB password explicitly — the default
    # DSN omits it (same as the dashboard's listener wiring). Without this
    # the connection silently fails and the daemon exits 1.
    password = SibylDatabaseConfig.from_env().password or None
    listener = DispatchTasksListener(on_event, password=password)
    if not listener.start():
        logger.error("could not open LISTEN connection; exiting (systemd restarts)")
        return 1
    logger.info(
        "dispatch-listener up: LISTEN dispatch_tasks_changed, fallback poll=%.0fs", FALLBACK_S
    )
    try:
        _drain(run_once)  # startup: clear any backlog
        while True:
            wake.wait(timeout=FALLBACK_S)  # blocks (near-zero idle) until notify or fallback
            wake.clear()
            _drain(run_once)
    finally:
        listener.stop()


if __name__ == "__main__":
    sys.exit(main() or 0)
