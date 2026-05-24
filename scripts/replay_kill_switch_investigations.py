#!/usr/bin/env python3
"""Replay historical kill-switch trips through the investigator subscriber.

The daemon ``sibyl-killswitch-investigator.service`` only fires on
*future* NOTIFYs. This script lets the operator backfill — useful right
after the feature lands, or any time investigations need to be re-run
for trips that pre-dated the daemon's deployment.

Usage::

    uv run python scripts/replay_kill_switch_investigations.py --since "-72h"
    uv run python scripts/replay_kill_switch_investigations.py --trip-id 12345
    uv run python scripts/replay_kill_switch_investigations.py --since "-72h" --force

By default the 24h dedup window is respected. Pass ``--force`` to skip
it and re-investigate trips that already have an artifact on disk.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger("replay_kill_switch_investigations")


def _parse_since(s: str) -> datetime:
    """Accept ``-72h`` / ``-3d`` shorthand or an ISO8601 timestamp."""
    s = s.strip()
    if s.startswith("-") and (s.endswith("h") or s.endswith("d") or s.endswith("m")):
        unit = s[-1]
        try:
            n = int(s[1:-1])
        except ValueError as exc:
            raise SystemExit(f"unparseable --since: {s}") from exc
        delta = {"h": timedelta(hours=n), "d": timedelta(days=n), "m": timedelta(minutes=n)}[unit]
        return datetime.now(UTC) - delta
    parsed = s
    if parsed.endswith("Z"):
        parsed = parsed[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(parsed)
    except ValueError as exc:
        raise SystemExit(f"unparseable --since: {s}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _fetch_trips(
    *, since: datetime | None, trip_id: int | None
) -> list[tuple[int, dict[str, Any], str | None, datetime]]:
    from sibyl.db import SibylDatabase

    db = SibylDatabase.from_env()
    if trip_id is not None:
        rows = db.fetch_all(
            """
            SELECT id, payload, domain, created_at
            FROM sibyl_events
            WHERE channel = 'kill_switch'
              AND event_type = 'trip'
              AND id = %s
            """,
            (trip_id,),
        )
    else:
        rows = db.fetch_all(
            """
            SELECT id, payload, domain, created_at
            FROM sibyl_events
            WHERE channel = 'kill_switch'
              AND event_type = 'trip'
              AND created_at >= %s
            ORDER BY created_at ASC
            """,
            (since,),
        )
    out: list[tuple[int, dict[str, Any], str | None, datetime]] = []
    import json

    for row in rows:
        rid, payload, domain, created_at = row
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            continue
        out.append((rid, payload, domain, created_at))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--since",
        default="-72h",
        help="Replay trips with created_at >= this point (ISO8601 or shorthand -72h/-3d).",
    )
    parser.add_argument(
        "--trip-id",
        type=int,
        default=None,
        help="Replay a single sibyl_events row by id (overrides --since).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Skip the 24h dedup window (re-investigate even if artifact exists).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the matching trips and exit without invoking the subscriber.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        help="Logging level (DEBUG/INFO/WARNING).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    from sibyl.learning.kill_switch_investigator import KillSwitchInvestigatorSubscriber

    since = _parse_since(args.since) if args.trip_id is None else None
    trips = _fetch_trips(since=since, trip_id=args.trip_id)
    if not trips:
        logger.info("no matching trips")
        return 0
    logger.info(
        "found %d trip(s); since=%s trip_id=%s force=%s",
        len(trips),
        since,
        args.trip_id,
        args.force,
    )

    if args.dry_run:
        for trip_id, payload, domain, created_at in trips:
            logger.info(
                "  trip_id=%s domain=%s reason=%s created_at=%s",
                trip_id,
                domain,
                payload.get("reason"),
                created_at,
            )
        return 0

    subscriber = KillSwitchInvestigatorSubscriber()
    exit_code = 0
    for trip_id, payload, domain, created_at in trips:
        try:
            result = subscriber.handle(
                trip_id=trip_id,
                payload=payload,
                domain=domain,
                created_at=created_at,
                force=args.force,
            )
            logger.info("trip_id=%s -> %s", trip_id, result.to_dict())
        except Exception:
            logger.exception("trip_id=%s raised", trip_id)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
