#!/usr/bin/env python3
"""Pure retention selector for the DB-backup releases (panel-designed 2026-07-10).

Reads a JSON array of GitHub releases ``[{"tagName": ..., "createdAt": ...}]``
on stdin plus the current date argv, prints the tags to DELETE (one per line).

Retention rule (time-based, robust to missed weeks — panel: never a fragile
"first Sunday" calendar match):
  * KEEP every release created within the last ``KEEP_DAYS`` (28) days.
  * Older than that: KEEP the newest release of each calendar month, for up
    to ``KEEP_MONTHS`` (6) distinct months back.
  * DELETE everything else.

Only ``backup-`` tags are considered; anything else is left untouched.
Deleting a GitHub release genuinely reclaims the asset storage (unlike LFS,
where every pushed version accrues forever — the reason this design uses
release assets at all).
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime

KEEP_DAYS = 28
KEEP_MONTHS = 6


def select_deletions(releases: list[dict], today: date) -> list[str]:
    """Tags to delete under the 28-day + 6-monthly-keeper rule."""
    dated: list[tuple[date, str]] = []
    for r in releases:
        tag = str(r.get("tagName", ""))
        if not tag.startswith("backup-"):
            continue
        raw = str(r.get("createdAt", ""))
        try:
            created = datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
        except ValueError:
            continue  # unparseable = never auto-delete
        dated.append((created, tag))

    keep: set[str] = set()
    monthly_keepers: dict[tuple[int, int], tuple[date, str]] = {}
    for created, tag in dated:
        if (today - created).days <= KEEP_DAYS:
            keep.add(tag)
            continue
        month = (created.year, created.month)
        best = monthly_keepers.get(month)
        if best is None or created > best[0]:
            monthly_keepers[month] = (created, tag)

    # Newest KEEP_MONTHS distinct months survive.
    for month in sorted(monthly_keepers, reverse=True)[:KEEP_MONTHS]:
        keep.add(monthly_keepers[month][1])

    return sorted(tag for _, tag in dated if tag not in keep)


def main() -> int:
    today = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date.today()
    releases = json.load(sys.stdin)
    for tag in select_deletions(releases, today):
        print(tag)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
