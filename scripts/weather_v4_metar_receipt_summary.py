#!/usr/bin/env python3
"""Per-station METAR receipt lag from the logger's files (the dead-bracket precondition).

For each station: n, then the median and p90 (nearest rank) of
- ``receipt_lag_s``: our first-seen receipt minus the report's valid time (the number that
  decides the lens: it needs about 90-120 s);
- ``feed_lag_s``: the feed's own ``receiptTime`` minus the valid time;
- ``our_minus_feed_s``: our receipt minus the feed's (polling, CDN cache, network).
``backfill`` rows (the first poll after a start: an upper bound only) are left out and
counted. Defaults to yesterday (UTC); ``--since``/``--until`` take an inclusive range.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.civil import Basis, civil_day
from sibyl.research.weather_v4 import metar_receipt as mr

DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "data" / "v4_forward" / "metar_receipt"
METRICS = ("receipt_lag_s", "feed_lag_s", "our_minus_feed_s")


def _ts(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def p90(values: list[float]) -> float:
    """Nearest-rank 90th percentile."""
    ordered = sorted(values)
    return ordered[math.ceil(0.9 * len(ordered)) - 1]


def lags(row: dict[str, Any]) -> dict[str, float]:
    valid, ours, feed = (_ts(row.get(k)) for k in ("valid_utc", "receipt_utc", "feed_receipt_utc"))
    out = {}
    if valid and ours:
        out["receipt_lag_s"] = (ours - valid).total_seconds()
    if valid and feed:
        out["feed_lag_s"] = (feed - valid).total_seconds()
    if ours and feed:
        out["our_minus_feed_s"] = (ours - feed).total_seconds()
    return out


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    per: dict[str, dict[str, list[float]]] = {}
    backfill = 0
    for row in rows:
        if row.get("backfill"):
            backfill += 1
            continue
        bucket = per.setdefault(str(row.get("station")), {m: [] for m in METRICS})
        for metric, value in lags(row).items():
            bucket[metric].append(value)
    stations = {}
    for station, bucket in sorted(per.items()):
        entry: dict[str, Any] = {"n": len(bucket["receipt_lag_s"])}
        for metric, values in bucket.items():
            entry[metric] = (
                {"median": statistics.median(values), "p90": p90(values), "n": len(values)}
                if values
                else None
            )
        stations[station] = entry
    return {"rows": len(rows), "backfill_excluded": backfill, "stations": stations}


def days(since: date, until: date) -> list[str]:
    return [(since + timedelta(days=i)).isoformat() for i in range((until - since).days + 1)]


def _fmt(cell: dict[str, Any] | None) -> str:
    return "-" if cell is None else f"{cell['median']:.0f}/{cell['p90']:.0f}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    yesterday = civil_day(datetime.now(UTC), Basis.INTERNAL_UTC) - timedelta(days=1)
    ap.add_argument("--since", type=date.fromisoformat, default=yesterday)
    ap.add_argument("--until", type=date.fromisoformat, default=None)
    ap.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = ap.parse_args(argv)
    until = args.until or args.since
    if until < args.since:
        ap.error("--until is before --since")
    rows = [r for d in days(args.since, until) for r in mr.read_rows(mr.day_file(args.root, d))]
    out = {"since": args.since.isoformat(), "until": until.isoformat(), **summarize(rows)}
    if args.json:
        print(json.dumps(out, indent=1, sort_keys=True))
        return 0
    print(
        f"METAR receipt lag {out['since']}..{out['until']}: {out['rows']} rows, "
        f"{out['backfill_excluded']} backfill excluded (median/p90 seconds)"
    )
    print(f"{'station':8} {'n':>5} {'ours-valid':>12} {'feed-valid':>12} {'ours-feed':>12}")
    for station, e in out["stations"].items():
        cells = [_fmt(e[m]) for m in METRICS]
        print(f"{station:8} {e['n']:>5} {cells[0]:>12} {cells[1]:>12} {cells[2]:>12}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
