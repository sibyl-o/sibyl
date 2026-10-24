#!/usr/bin/env python3
"""The METAR receipt logger: OUR first-seen time for each new report at the 20 KXHIGH stations.

The runtime half; the rules live in ``sibyl.research.weather_v4.metar_receipt`` (why it exists,
the feed, what a record holds).

WHAT RUNS. Every ``POLL_S`` = 30 s, ONE ``GET`` to aviationweather.gov's METAR endpoint naming
all 20 stations (``weather_v4.stations.STATIONS``), over the last ``LOOKBACK_H`` hours. Each
report not seen before is appended to ``<root>/<receipt UTC date>/receipts.jsonl`` with our
receipt time. At start the keys already in today's and yesterday's files are loaded, so a
restart records nothing twice; the first poll after a start is marked ``backfill``.

POLITE. One request per cycle, a User-Agent that names the logger, and on a 429, a 5xx, any
other non-200 or a network error it backs off: 60 s doubling to 900 s, or the response's
``Retry-After`` when that is longer (capped at an hour). No Kalshi, no sibyl.exchanges, no DB.

One ``metar-receipt SUMMARY`` line an hour, and a final one at exit. Exit 0 on SIGTERM/SIGINT
(the stop lands within one wait: the loop sleeps on an Event); any crash exits 1 and the unit
restarts it (Restart=on-failure).
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from sibyl.research.weather_v4 import metar_receipt as mr
from sibyl.research.weather_v4.stations import STATIONS

DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "data" / "v4_forward" / "metar_receipt"
BACKOFF_MIN_S = 60.0
BACKOFF_MAX_S = 900.0
RETRY_AFTER_CAP_S = 3600.0
SUMMARY_EVERY_S = 3600.0
TIMEOUT_S = 20.0


class FeedError(RuntimeError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class Backoff:
    failures: int = 0

    def ok(self) -> None:
        self.failures = 0

    def fail(self, retry_after: float | None = None) -> float:
        """The wait after one more consecutive failure."""
        self.failures += 1
        wait = min(BACKOFF_MAX_S, BACKOFF_MIN_S * 2.0 ** (self.failures - 1))
        if retry_after is not None:
            wait = max(wait, min(retry_after, RETRY_AFTER_CAP_S))
        return wait


@dataclass
class Stats:
    polls: int = 0
    new: int = 0
    errors: int = 0
    bad: int = 0
    last_ok: str | None = None
    by_station: dict[str, int] = field(default_factory=dict)

    def line(self, tag: str = "") -> str:
        return (
            f"metar-receipt SUMMARY{tag} polls={self.polls} new={self.new} errors={self.errors} "
            f"bad={self.bad} stations={len(self.by_station)} last_ok={self.last_ok}"
        )


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return float(resp.headers["retry-after"])
    except (KeyError, ValueError):
        return None


def fetch(client: httpx.Client, ids: list[str]) -> tuple[list[Any], dict[str, Any]]:
    """The feed's rows and the response's cache headers; FeedError on anything but 200/204."""
    try:
        resp = client.get(
            mr.AWC_URL,
            params={"ids": ",".join(ids), "format": "json", "hours": mr.LOOKBACK_H},
            headers={"User-Agent": mr.USER_AGENT},
            timeout=TIMEOUT_S,
        )
    except httpx.HTTPError as exc:
        raise FeedError(f"network: {type(exc).__name__}: {exc}") from exc
    poll = {"http_date": resp.headers.get("date"), "age": resp.headers.get("age")}
    if resp.status_code == 204:
        return [], poll
    if resp.status_code != 200:
        raise FeedError(f"HTTP {resp.status_code}", _retry_after(resp))
    try:
        rows = resp.json()
    except ValueError as exc:
        raise FeedError(f"not JSON: {exc}") from exc
    if not isinstance(rows, list):
        raise FeedError(f"not a list: {type(rows).__name__}")
    return rows, poll


def poll_once(
    client: httpx.Client,
    tracker: mr.Tracker,
    clock: mr.ReceiptClock,
    root: Path,
    stats: Stats,
) -> int:
    """One request; append every new report; the count appended. Raises FeedError."""
    ids = sorted(s.icao for s in STATIONS)
    rows, poll = fetch(client, ids)
    now = clock.now()  # first seen: the instant the response is in hand
    bad: list[str] = []
    reports = mr.parse_awc(rows, now.receipt, set(ids), bad)
    new = tracker.observe(reports, now.receipt)
    if new:
        mr.append(root, [mr.record(r, now, backfill=b, poll=poll) for r, b in new])
    for r, _ in new:
        stats.by_station[r.station] = stats.by_station.get(r.station, 0) + 1
    for b in bad:
        print(f"metar-receipt bad row: {b}", file=sys.stderr)
    stats.polls += 1
    stats.new += len(new)
    stats.bad += len(bad)
    stats.last_ok = now.receipt.isoformat()
    return len(new)


def run(
    root: Path,
    client: httpx.Client,
    stop: threading.Event,
    clock: mr.ReceiptClock | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> Stats:
    clock = clock or mr.ReceiptClock(time.time, time.monotonic_ns)
    tracker = mr.Tracker(seen=mr.load_seen(root, clock.now().receipt))
    stats, backoff = Stats(), Backoff()
    next_summary = monotonic() + SUMMARY_EVERY_S
    print(f"metar-receipt start root={root} stations={len(STATIONS)} seeded={len(tracker.seen)}")
    sys.stdout.flush()
    while not stop.is_set():
        try:
            poll_once(client, tracker, clock, root, stats)
            backoff.ok()
            wait = float(mr.POLL_S)
        except FeedError as exc:
            stats.errors += 1
            wait = backoff.fail(exc.retry_after)
            print(f"metar-receipt feed error: {exc}; backing off {wait:.0f}s", file=sys.stderr)
        if monotonic() >= next_summary:
            print(stats.line())
            sys.stdout.flush()
            next_summary = monotonic() + SUMMARY_EVERY_S
        stop.wait(wait)
    print(stats.line(" final"))
    sys.stdout.flush()
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="output directory")
    args = ap.parse_args(argv)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with httpx.Client() as client:
        run(args.root, client, stop)
    print(f"metar-receipt stopped {datetime.now(UTC).isoformat()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
