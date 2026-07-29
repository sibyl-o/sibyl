#!/usr/bin/env python
"""Post the morning incident digest to Slack (P1c.1). Oneshot, timer-driven.

Read-only against PG; NEVER routes its own failure through IncidentIngress.
Exit codes: 0 = posted or legitimately nothing to post (flag off / empty day),
1 = digest failed (journald + systemctl --failed are the observability)."""

from __future__ import annotations

import logging
import os
import sys
import time as time_mod
from datetime import UTC, datetime

logging.basicConfig(level=logging.INFO, format="[incident-digest] %(message)s")
logger = logging.getLogger(__name__)

_RETRIES = 3
_BACKOFF_S = 5.0


def _truthy(value: str) -> bool:
    """Case-insensitive truthy check, mirrors ``scripts/incident_sweep.py``'s
    ``_truthy`` (that one reads straight from ``os.environ`` by name; this
    module takes an injected ``env`` dict for testability, so the value is
    passed in rather than looked up here)."""
    return value.strip().lower() in ("1", "true", "yes", "on")


def _run(*, post, load, build, env, sleep=time_mod.sleep) -> int:
    if not _truthy(env.get("SIBYL_INCIDENTS_SLACK", "")):
        logger.info("SIBYL_INCIDENTS_SLACK not enabled — nothing to do")
        return 0
    snap = load(datetime.now(UTC))
    built = build(snap)
    if built is None:
        logger.info("empty day — digest suppressed")
        return 0
    text, blocks = built
    for attempt in range(1, _RETRIES + 1):
        try:
            post(text, blocks)
            logger.info("digest posted (attempt %d)", attempt)
            return 0
        except Exception:  # noqa: BLE001 — SlackError or transport
            logger.warning("digest post attempt %d/%d failed", attempt, _RETRIES, exc_info=True)
            if attempt < _RETRIES:
                sleep(_BACKOFF_S)
    logger.error("incident_digest_failed — all %d attempts exhausted", _RETRIES)
    return 1


def main() -> int:
    from sibyl.monitoring.incident_digest import build_digest, load_snapshot
    from sibyl.monitoring.incident_slack import SlackClient

    client = SlackClient.from_env()
    if client is None:
        logger.info("SlackClient unconfigured — nothing to do")
        return 0
    return _run(post=client.post, load=load_snapshot, build=build_digest, env=dict(os.environ))


if __name__ == "__main__":
    sys.exit(main())
