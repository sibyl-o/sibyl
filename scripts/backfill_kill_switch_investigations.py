"""Replay historical kill-switch trips through the investigator daemon.

Usage:

    uv run python scripts/backfill_kill_switch_investigations.py [--since "7 days ago"] [--dry-run]

Queries ``sibyl_events`` for ``channel='kill_switch' AND event_type='trip'``
rows in the lookback window and re-invokes ``KillSwitchInvestigatorSubscriber.
handle(..., force=True)`` for each. ``force=True`` bypasses the 24h dedup so
historical trips that were missed (e.g. daemon downtime, NOTIFY-publisher
gap) get investigated retroactively.

Designed for the 2026-05-25 closeout where 5 trips since 2026-05-23 produced
0 research_queue tickets despite the daemon being alive.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)


def _parse_since(s: str) -> datetime:
    """Accept either an ISO timestamp or a relative "N days ago" / "N hours ago"."""
    s = s.strip().lower()
    now = datetime.now(UTC)
    if s.endswith(" days ago"):
        return now - timedelta(days=int(s.split()[0]))
    if s.endswith(" hours ago") or s.endswith(" hour ago"):
        return now - timedelta(hours=int(s.split()[0]))
    return datetime.fromisoformat(s)


def fetch_trips(since: datetime) -> list[tuple[int, dict[str, Any], str | None, datetime]]:
    from sibyl.db import get_db

    db = get_db()
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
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
            rows = cur.fetchall()
    out: list[tuple[int, dict[str, Any], str | None, datetime]] = []
    for trip_id, raw_payload, domain, created_at in rows:
        if isinstance(raw_payload, str):
            try:
                raw_payload = json.loads(raw_payload)
            except json.JSONDecodeError:
                logger.warning("backfill: trip_id=%s has unparseable payload, skipping", trip_id)
                continue
        if not isinstance(raw_payload, dict):
            logger.warning(
                "backfill: trip_id=%s payload not a dict (%s), skipping",
                trip_id,
                type(raw_payload).__name__,
            )
            continue
        out.append((trip_id, raw_payload, domain, created_at))
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--since",
        default="7 days ago",
        help="Lookback window (ISO timestamp or 'N days ago'). Default: 7 days ago.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List candidate trips without dispatching investigations.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level="INFO",
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )

    since = _parse_since(args.since)
    logger.info("backfill: scanning kill-switch trips since %s", since.isoformat())

    trips = fetch_trips(since)
    if not trips:
        logger.info("backfill: 0 trips in window — nothing to do")
        return 0

    logger.info("backfill: found %d trip(s)", len(trips))
    for trip_id, payload, domain, created_at in trips:
        logger.info(
            "  trip_id=%s created_at=%s domain=%s reason=%r",
            trip_id,
            created_at.isoformat(),
            domain,
            payload.get("reason"),
        )

    if args.dry_run:
        logger.info("backfill: --dry-run, exiting without dispatching")
        return 0

    from sibyl.learning.kill_switch_investigator import KillSwitchInvestigatorSubscriber

    subscriber = KillSwitchInvestigatorSubscriber()
    n_ok = n_err = 0
    for trip_id, payload, domain, created_at in trips:
        try:
            result = subscriber.handle(
                trip_id=trip_id,
                payload=payload,
                domain=domain or payload.get("domain"),
                created_at=created_at,
                force=True,
            )
            logger.info("backfill: trip_id=%s -> %s", trip_id, result.to_dict())
            n_ok += 1
        except Exception:
            logger.exception("backfill: trip_id=%s raised", trip_id)
            n_err += 1

    logger.info("backfill: done — %d succeeded, %d raised", n_ok, n_err)
    return 0 if n_err == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
