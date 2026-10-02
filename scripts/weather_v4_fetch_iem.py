#!/usr/bin/env python3
"""Fetch the v4 falsifier's METARs from IEM: one request per (date, cutoff instant).

The plan is ``sibyl.research.weather_v4.fetch_plan.iem_requests`` over TRAIN′ and TEST: 372
requests, each ending at its stations' 10:00-local cutoff, so no TEST date's high is fetched.
Requests are at least ``MIN_INTERVAL_S`` apart, a floor the command line cannot lower (IEM
documents a 1 s per-IP throttle, and gmk shares this host's public IP and uses IEM itself).

Each response is written verbatim to ``<root>/<YYYYMMDD>_<HHMM>Z.csv`` (atomically); a file
that exists is skipped, so a rerun resumes. ``<root>/manifest.jsonl`` gets one line per
request. STOPS, without retrying: any non-200, a body that does not start with IEM's
``station,valid,metar`` header, any network error, or ``<root>/STOPPED`` existing (the gmk
watcher writes it). Exit 0 complete, 3 stopped, 4 network error.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sibyl.research.weather_v4.fetch_plan import TEST, TRAIN_PRIME, IemRequest, days, iem_requests

MIN_INTERVAL_S = 5.0
HEADER = b"station,valid,metar"
USER_AGENT = "sibyl-research weather-v4 falsifier build (github.com/sibyl-o)"


def fetch_url(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:200]


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(
    root: Path,
    requests: list[IemRequest],
    fetch: Callable[[str], tuple[int, bytes]] = fetch_url,
    min_interval: float = MIN_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> int:
    if min_interval < MIN_INTERVAL_S:
        raise ValueError(f"min_interval below the {MIN_INTERVAL_S} s floor")
    root.mkdir(parents=True, exist_ok=True)
    todo = [r for r in requests if not (root / f"{r.name}.csv").exists()]
    out(f"IEM: {len(todo)} of {len(requests)} requests to make")
    last = None
    for r in todo:
        if (root / "STOPPED").exists():
            out("stopped: STOPPED exists")
            return 3
        if last is not None:
            wait = min_interval - (time.monotonic() - last)
            if wait > 0:
                sleep(wait)
        last = time.monotonic()
        url = r.url()
        rec: dict[str, object] = {"name": r.name, "at": _now(), "url": url}
        try:
            status, body = fetch(url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            rec.update(status=None, error=type(exc).__name__)
            _log(root, rec)
            out(f"stopped: {type(exc).__name__} on {r.name} (resumable)")
            return 4
        rec.update(status=status, bytes=len(body))
        if status != 200 or not body.startswith(HEADER):
            rec["body_head"] = body[:200].decode("utf-8", "replace")
            _log(root, rec)
            why = f"HTTP {status}" if status != 200 else "an unexpected body"
            out(f"stopped: {why} on {r.name}")
            return 3
        rec["rows"] = body.count(b"\n") - 1
        tmp = root / f"{r.name}.csv.tmp"
        tmp.write_bytes(body)
        tmp.replace(root / f"{r.name}.csv")
        _log(root, rec)
    out("IEM: complete")
    return 0


def _log(root: Path, rec: dict) -> None:
    with open(root / "manifest.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--min-interval", type=float, default=MIN_INTERVAL_S)
    args = ap.parse_args(argv)
    if args.min_interval < MIN_INTERVAL_S:
        print(f"refusing: --min-interval below the {MIN_INTERVAL_S} s floor", file=sys.stderr)
        return 1
    reqs = iem_requests(days(TRAIN_PRIME) + days(TEST))
    return run(args.root, reqs, min_interval=args.min_interval)


if __name__ == "__main__":
    sys.exit(main())
