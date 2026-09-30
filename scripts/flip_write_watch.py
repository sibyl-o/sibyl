#!/usr/bin/env python3
"""Page on a repeated infrastructure failure at a flip into shadow (#2427).

Runs daily (``sibyl-flip-write-watch.timer``, after Monday's weather round). For each
domain, :func:`sibyl.monitoring.flip_write_watch.flip_streaks` counts the failed flip
attempts since the last successful one (``REGISTRY_WRITE_FAILED`` /
``PREREGISTRATION_FAILED``, read from the verdict archive's ``write_failure`` evidence).

1. A streak of ``PAGE_AT`` (2) or more fires ``flip_write_failed`` (critical) through
   ``WebhookNotifier.from_env()``: the Slack ops route AND ``IncidentIngress`` →
   ``IncidentStore`` → a deduped GitHub issue. The signature is per domain, so another
   run (or another θ) joining the streak bumps the same incident. It re-fires on every
   run while the streak stands; the store coalesces.
2. A streak of 1 is logged and recorded, not paged: one 42P01 right after a deploy is
   expected once.
3. When a domain that paged has a successful flip again, ``flip_write_recovered`` (info)
   fires ONCE, and the ingress closes the incident. The paired fault is excluded from the
   TTL close (quiet is not recovery), so a failed recovery send stays PENDING and is
   retried next run. With no previous state (the artifact lost), a healthy domain with
   past failures in the window recovers anyway: a recovery with no open incident is a
   no-op at the ingress, and an orphaned incident is not.
4. The verdict goes to ``data/flip_write_watch.json`` (atomic tmp+rename) whether or not
   a notification was delivered: alerting is best-effort, the finding is not.

Exit codes (``monitoring/exit_contract.py``): 0 no page, ``DETECTED_EXIT_CODE`` (42) a
streak pages (even when the notification failed), 1 the watch itself broke (the archive
unreadable). The unit declares ``SuccessExitStatus=42``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE
from sibyl.monitoring.flip_write_watch import (
    EVENT_FAILED,
    EVENT_RECOVERED,
    LOOKBACK_DAYS,
    PAGE_AT,
    Streak,
    flip_streaks,
    read_attempts,
)

logger = logging.getLogger("flip_write_watch")

DEFAULT_ARTIFACT = "data/flip_write_watch.json"

Notify = Callable[[str, str, dict[str, Any], str], bool]


def _webhook_notify(event_type: str, message: str, details: dict[str, Any], severity: str) -> bool:
    from sibyl.monitoring.webhooks import WebhookNotifier

    return bool(
        WebhookNotifier.from_env().notify_sync(event_type, message, details, severity=severity)
    )


def _send(notify: Notify, event_type: str, message: str, details: dict[str, Any],
          severity: str) -> bool:  # fmt: skip
    """True only when delivery succeeded. Never raises: a dead Slack or PG must not make
    a failing write path look healthy."""
    try:
        return bool(notify(event_type, message, details, severity))
    except Exception:  # noqa: BLE001 — alerting is best-effort, the finding is not
        logger.warning("flip-write watch: %s dispatch failed", event_type, exc_info=True)
        return False


def _load_state(path: Path) -> dict[str, Any] | None:
    """The previous run's per-domain state, or None when it cannot be read."""
    try:
        data = json.loads(path.read_text())
        return dict(data["domains"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_artifact(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str) + "\n")
    tmp.rename(path)


def _evaluate(streak: Streak, previous: dict[str, Any] | None,
              notify: Notify) -> tuple[dict[str, Any], bool]:  # fmt: skip
    """This domain's new state, and whether it pages."""
    prev = (previous or {}).get(streak.domain) or {}
    state: dict[str, Any] = {
        "streak": streak.count,
        "last_success_at": streak.last_success_at,
        "failures": [
            {"decided_at": f.decided_at, "subject_id": f.subject_id, **dict(f.evidence or {})}
            for f in streak.failures
        ],  # fmt: skip
        "paged": False,
        "page_delivered": None,
        "recovery_pending": False,
    }
    if streak.pages:
        details = {"domain": streak.domain, "streak": streak.count, "failures": state["failures"]}
        codes = sorted({str(f.get("pgcode") or f.get("exc_type")) for f in state["failures"]})
        state["paged"] = True
        state["page_delivered"] = _send(
            notify, EVENT_FAILED,
            f"{streak.domain}: {streak.count} consecutive flip attempts failed to WRITE "
            f"({', '.join(codes)}); nothing moved, and each was recorded INSUFFICIENT. A "
            "permanent cause (a bug, a grant, a constraint) repeats every round until fixed.",
            details, "critical",
        )  # fmt: skip
        return state, True
    if streak.count == 1:
        logger.warning("flip-write watch: %s has 1 failed flip attempt (pages at %d)",
                       streak.domain, PAGE_AT)  # fmt: skip
    was_paged = bool(prev.get("paged") or prev.get("recovery_pending"))
    unknown_past = previous is None and streak.failures_seen > 0
    if streak.last_success_at is not None and (was_paged or unknown_past):
        delivered = _send(
            notify, EVENT_RECOVERED,
            f"{streak.domain}: a flip succeeded again ({streak.last_success_at}); the flip "
            "write path is healthy.",
            {"domain": streak.domain, "last_success_at": streak.last_success_at}, "info",
        )  # fmt: skip
        state["recovery_pending"] = not delivered
    return state, False


def main(argv: list[str] | None = None, *, _db: Any = None, _notify: Notify | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--artifact", default=DEFAULT_ARTIFACT)
    ap.add_argument("--lookback-days", type=int, default=LOOKBACK_DAYS)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    try:
        db = _db
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        rows = read_attempts(db, args.lookback_days)
    except Exception:  # noqa: BLE001 — an unreadable archive cannot rule a streak out
        logger.error("flip-write watch: the verdict archive could not be read", exc_info=True)
        return 1

    artifact = Path(args.artifact)
    previous = _load_state(artifact)
    notify = _notify or _webhook_notify
    domains: dict[str, Any] = {}
    pages = False
    for domain, streak in sorted(flip_streaks(rows).items()):
        domains[domain], paged = _evaluate(streak, previous, notify)
        pages = pages or paged
    payload = {
        "as_of": datetime.now(UTC).isoformat(),
        "lookback_days": args.lookback_days,
        "page_at": PAGE_AT,
        "domains": domains,
    }
    try:
        _write_artifact(artifact, payload)
    except OSError:
        logger.error("flip-write watch: the artifact could not be written", exc_info=True)
    print(json.dumps(payload, indent=2, default=str))
    return DETECTED_EXIT_CODE if pages else 0


if __name__ == "__main__":
    sys.exit(main())
