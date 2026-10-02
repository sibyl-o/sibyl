#!/usr/bin/env python3
"""v4-next Kalshi-free forward capture on gmk (V4_NEXT_PLAN §3a; GMK_CAPTURE_PLAN §2). A
RESEARCH unit: it touches nothing of weather_v2, the v3 loop or any production table.

NETWORK: IEM only (``json/cli.py``, ``asos.py``, ``api/1/nws/afos/list.json``). No Kalshi
request and no api.weather.gov.
- Requests are at least ``MIN_INTERVAL_S`` = 10 s apart. The command line cannot lower that
  floor: gmk's frozen weather books fall back to IEM from this same IP.
- The run STOPS, without retrying, on any non-200, a body that fails validation, any network
  error, or ``<root>/STOPPED``.
- THE TRIPWIRE is a self-check of gmk's own weather books, read from their user journals
  (local, read-only). It looks for any "IEM fallback failed", or "NWS fetch failed" naming
  403/429/5xx/timeout:
  - before the first request, over the last 6 h;
  - every ``TRIP_EVERY`` requests and after the last, since the run started.

  An unreadable journal stops the run (fail closed). Baseline, 7 days to 2026-10-02: 0 of
  each on both books (GMK_CAPTURE_PLAN §1).

THE VENUE's ``venue_determination`` rows are read LOCALLY with ``docker exec sibyl-db-1 psql``
under ``default_transaction_read_only=on``.

MODES
- ``daily`` (the timer's): the target days are those from ``FIRST_DAY`` to yesterday
  (America/New_York) that lack a complete join, at most ``MAX_CATCHUP``. It makes:
  - one CLI year request per station;
  - ONE multi-station METAR request over those days' climate days;
  - ONE AFOS CLI list per target day (the re-issue detector);
  - one read-only venue query per day.

  That is 22 requests on a normal day. One ``v4-forward SUMMARY`` line per day goes to the
  journal.
- ``span --start --end``: a backfill. One CLI year request per station, plus one METAR request
  per station over the span.

LAYOUT under ``--root``, append-only: an existing raw file is never rewritten, and a request
whose file exists is skipped.
- ``cli/<fetch_date>/<ICAO>_<year>.json.gz``: the station-year as IEM served it that day.
- ``metar/<first>_<last>.csv`` and ``metar_span/<ICAO>_<first>_<last>.csv``.
- ``afos/<issued_date>.json.gz``: every CLI product IEM lists for that UTC day.
- ``venue/<day>.<fetch_date>.tsv``: the latest row per KXHIGH ticker of that day.
- ``manifest.jsonl``: one line per request.
- ``daily/<day>.json``: the DERIVED join (``forward.join_day``), rewritten from the raw files.

Exit codes: 0 done; 3 stopped (non-200, bad body, STOPPED, tripwire); 4 network error;
5 a journal unreadable (fail closed).
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sibyl.civil import Basis, civil_day, today
from sibyl.research.weather_v4 import forward as fw
from sibyl.research.weather_v4.fetch_plan import IemRequest
from sibyl.research.weather_v4.stations import STATIONS

MIN_INTERVAL_S = 10.0
TRIP_EVERY = 6
FIRST_DAY = date(2026, 10, 2)
MAX_CATCHUP = 10
PRECHECK = timedelta(hours=6)
USER_AGENT = "sibyl-research weather-v4-next capture (github.com/sibyl-o)"
METAR_HEADER = b"station,valid,metar"
UNITS = ("sibyl-paper-weather", "sibyl-paper-weather-ensemble")
DEFAULT_ROOT = Path("/home/sibyl/sibyl/data/v4_forward/capture")
#: A word-bounded status or a timeout. A bare "5[0-9][0-9]" would match trace-id digits.
_NWS_BAD = re.compile(r"\b(?:403|429|5\d\d)\b|\btime(?:d)? ?out\b", re.IGNORECASE)


class Stop(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code


def fetch_url(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:200]


def journal_lines(unit: str, since: datetime) -> list[str] | None:
    """The unit's user-journal messages since ``since``, or None if the journal is unreadable."""
    cmd = [
        "journalctl", "--user", "-u", unit, "--since", f"{since:%Y-%m-%d %H:%M:%S} UTC",
        "-o", "cat", "--no-pager", "-q",
    ]  # fmt: skip
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout.splitlines() if res.returncode == 0 else None


def book_errors(lines: list[str]) -> tuple[int, int]:
    """(IEM fallback failures, NWS fetch failures naming 403/429/5xx/timeout)."""
    iem = sum("IEM fallback failed" in ln for ln in lines)
    nws = sum("NWS fetch failed" in ln and bool(_NWS_BAD.search(ln)) for ln in lines)
    return iem, nws


def gmk_tripwire(since: datetime) -> str | None:
    """``"<unit> <iem> <nws>" | …`` for gmk's weather books since ``since``, or None."""
    parts = []
    for u in UNITS:
        lines = journal_lines(u, since)
        if lines is None:
            return None
        iem, nws = book_errors(lines)
        parts.append(f"{u} {iem} {nws}")
    return " | ".join(parts)


def gmk_venue(day: date) -> str | None:
    """Read-only, local: the latest ``venue_determination`` row per KXHIGH ticker of ``day``."""
    sql = (
        "select distinct on (venue_ticker) venue_ticker, venue_status, venue_result, "
        "coalesce(venue_expiration_value,'') from venue_determination "
        f"where venue_ticker like 'KXHIGH%-{fw.event_suffix(day)}-%' "
        "order by venue_ticker, fetched_at desc"
    )
    cmd = [
        "docker", "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
        "sibyl-db-1", "psql", "-U", "sibyl", "-d", "sibyl", "-At", "-F|",
        "-v", "ON_ERROR_STOP=1", "-c", sql,
    ]  # fmt: skip
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def trip_count(row: str) -> int:
    return sum(int(x) for part in row.split(" | ") for x in part.split()[1:])


def _now() -> datetime:
    return datetime.now(UTC)


def _put_exclusive(path: Path, data: bytes) -> bool:
    """Write ``data`` to ``path`` atomically, only if ``path`` does not exist."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    try:
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)


class Runner:
    def __init__(
        self,
        root: Path,
        fetch: Callable[[str], tuple[int, bytes]] = fetch_url,
        trip: Callable[[datetime], str | None] = gmk_tripwire,
        sleep: Callable[[float], None] = time.sleep,
        out: Callable[[str], None] = print,
        min_interval: float = MIN_INTERVAL_S,
        now: Callable[[], datetime] = _now,
    ) -> None:
        if min_interval < MIN_INTERVAL_S:
            raise ValueError(f"min_interval below the {MIN_INTERVAL_S} s floor")
        self.root, self.fetch, self.trip, self.sleep, self.out = root, fetch, trip, sleep, out
        self.min_interval, self.now = min_interval, now
        self.started = now()
        self.made = 0
        self.last: float | None = None
        self.trip_state = "unchecked"

    def check_trip(self, since: datetime) -> None:
        row = self.trip(since)
        self.out(f"tripwire since {since:%Y-%m-%dT%H:%MZ}: {row}")
        if row is None:
            self.trip_state = "unreadable"
            raise Stop(5, "a weather-book journal is unreadable (fail closed)")
        if trip_count(row):
            self.trip_state = f"FIRED {row}"
            (self.root / "STOPPED").write_text(f"{self.now():%Y-%m-%dT%H:%M:%SZ} tripwire {row}\n")
            raise Stop(3, f"gmk tripwire fired: {row}")
        self.trip_state = "clean"

    def get(self, url: str, path: Path, valid: Callable[[bytes], bool], gz: bool = False) -> None:
        if path.exists():
            return
        if (self.root / "STOPPED").exists():
            raise Stop(3, "STOPPED exists")
        if self.made and self.made % TRIP_EVERY == 0:
            self.check_trip(self.started)
        if self.last is not None:
            wait = self.min_interval - (time.monotonic() - self.last)
            if wait > 0:
                self.sleep(wait)
        self.last = time.monotonic()
        self.made += 1
        rec: dict[str, object] = {
            "path": str(path.relative_to(self.root)),
            "at": f"{self.now():%Y-%m-%dT%H:%M:%SZ}",
            "url": url,
        }
        try:
            status, body = self.fetch(url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self._log({**rec, "status": None, "error": type(exc).__name__})
            raise Stop(4, f"{type(exc).__name__} on {url}") from None
        rec.update(status=status, bytes=len(body), sha256=hashlib.sha256(body).hexdigest())
        self._log(rec)
        if status != 200:
            raise Stop(3, f"HTTP {status} on {url}")
        if not valid(body):
            raise Stop(3, f"invalid body on {url}")
        _put_exclusive(path, gzip.compress(body, mtime=0) if gz else body)

    def _log(self, rec: dict) -> None:
        with open(self.root / "manifest.jsonl", "a") as fh:
            fh.write(json.dumps(rec) + "\n")


def _json_list(body: bytes, key: str) -> bool:
    try:
        return isinstance(json.loads(body).get(key), list)
    except (ValueError, AttributeError):
        return False


def valid_cli(body: bytes) -> bool:
    return _json_list(body, "results")


def valid_afos(body: bytes) -> bool:
    return _json_list(body, "data")


def valid_metar(body: bytes) -> bool:
    return body.startswith(METAR_HEADER)


def _days(a: date, b: date) -> list[date]:
    return [a + timedelta(days=i) for i in range((b - a).days + 1)]


def _covered(root: Path) -> set[date]:
    out: set[date] = set()
    for f in (root / "metar").glob("*.csv"):
        a, b = (date.fromisoformat(x) for x in f.stem.split("_"))
        out.update(_days(a, b))
    return out


def load_metar(root: Path) -> dict[str, list[fw.Row]]:
    rows: list[fw.Row] = []
    for f in sorted((root / "metar").glob("*.csv")) + sorted((root / "metar_span").glob("*.csv")):
        for row in csv.DictReader(io.StringIO(f.read_text())):
            obs = datetime.strptime(row["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
            rows.append((row["station"], obs, row["metar"]))
    return fw.index_rows(rows)


def load_cli(root: Path) -> tuple[dict[str, dict[str, dict]], dict[str, dict[str, list]]]:
    """(latest CLI rows per ICAO, per ICAO and day the distinct (high, product) across snapshots
    in fetch order, keyed with the first fetch date each was seen)."""
    latest: dict[str, dict[str, dict]] = {}
    history: dict[str, dict[str, list]] = {}
    for snap in sorted((root / "cli").glob("*")):
        for f in sorted(snap.glob("*.json.gz")):
            icao = f.name.split("_")[0]
            rows = fw.cli_rows(json.loads(gzip.decompress(f.read_bytes())))
            latest.setdefault(icao, {}).update(rows)
            for day, r in rows.items():
                h = history.setdefault(icao, {}).setdefault(day, [])
                key = [r["high"], r["product"]]
                if not h or h[-1][1:] != key:
                    h.append([snap.name, *key])
    return latest, history


def load_afos(root: Path, day: date) -> dict[str, list[str]] | None:
    p = root / "afos" / f"{day + timedelta(days=1)}.json.gz"
    if not p.exists():
        return None
    return fw.afos_morning(json.loads(gzip.decompress(p.read_bytes())), day)


def complete(root: Path, day: date) -> bool:
    p = root / "daily" / f"{day}.json"
    if not p.exists():
        return False
    j = json.loads(p.read_text())
    return all(s["cli_high"] is not None and s["metar_n"] > 0 for s in j["stations"])


def write_joins(root: Path, days: list[date], venue: dict[date, dict | None]) -> list[dict]:
    cli, history = load_cli(root)
    rows = load_metar(root)
    out = []
    for d in days:
        j = fw.join_day(d, cli, rows, venue.get(d), load_afos(root, d))
        for s in j["stations"]:
            s["cli_history"] = history.get(s["icao"], {}).get(d.isoformat(), [])
        p = root / "daily" / f"{d}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(j, indent=1) + "\n")
        out.append(j)
    return out


def summary_line(j: dict, made: int, trip_state: str) -> str:
    """The one journal line a day tau reads health from (GMK_CAPTURE_PLAN §0)."""
    st = j["stations"]
    venue = [s for s in st if s["venue_values"]]
    disagree = [
        s["series"]
        for s in venue
        if s["cli_high"] is not None
        and any(round(float(v)) != s["cli_high"] for v in s["venue_values"])
    ]
    reissued = [s["series"] for s in st if s.get("cli_reissued")]
    return (
        f"v4-forward SUMMARY day={j['day']} "
        f"cli={sum(s['cli_high'] is not None for s in st)}/{len(st)} "
        f"metar={sum(s['metar_n'] > 0 for s in st)}/{len(st)} "
        f"venue_series={len(venue)} venue_ne_cli={disagree} cli_reissued={reissued} "
        f"requests={made} tripwire={trip_state}"
    )


def run_daily(
    r: Runner, today_et: date, venue_fn: Callable[[date], str | None] = gmk_venue
) -> list[date]:
    root = r.root
    first = max(FIRST_DAY, today_et - timedelta(days=MAX_CATCHUP))
    last = today_et - timedelta(days=1)
    todo = [d for d in _days(first, last) if not complete(root, d)] if first <= last else []
    r.out(f"daily: target days {[str(d) for d in todo]}")
    if not todo:
        return []
    r.check_trip(r.now() - PRECHECK)
    fetched = civil_day(r.now(), Basis.INTERNAL_UTC).isoformat()  # the fetch's folder: bookkeeping
    for year in sorted({d.year for d in todo}):
        for st in STATIONS:
            name = f"{st.icao}_{year}.json.gz"
            r.get(fw.cli_url(st.icao, year), root / "cli" / fetched / name, valid_cli, gz=True)
    need = [d for d in todo if d not in _covered(root)]
    if need:
        start, end = fw.span_window(need)
        req = IemRequest(need[0], start, end, tuple(s.iem_id for s in STATIONS))
        r.get(req.url(), root / "metar" / f"{need[0]}_{need[-1]}.csv", valid_metar)
    for d in todo:
        issued = d + timedelta(days=1)
        r.get(fw.afos_url(issued), root / "afos" / f"{issued}.json.gz", valid_afos, gz=True)
    r.check_trip(r.started)
    venue: dict[date, dict | None] = {}
    for d in todo:
        tsv = venue_fn(d)
        if tsv is not None:
            _put_exclusive(root / "venue" / f"{d}.{fetched}.tsv", tsv.encode())
        venue[d] = None if tsv is None else fw.venue_values(tsv, d)
    for j in write_joins(root, todo, venue):
        r.out(summary_line(j, r.made, r.trip_state))
    return todo


def run_span(r: Runner, a: date, b: date) -> list[date]:
    root = r.root
    days = _days(a, b)
    r.check_trip(r.now() - PRECHECK)
    fetched = civil_day(r.now(), Basis.INTERNAL_UTC).isoformat()  # the fetch's folder: bookkeeping
    for year in sorted({d.year for d in days}):
        for st in STATIONS:
            name = f"{st.icao}_{year}.json.gz"
            r.get(fw.cli_url(st.icao, year), root / "cli" / fetched / name, valid_cli, gz=True)
    for st in STATIONS:
        start, end = fw.span_window(days, [st])
        req = IemRequest(a, start, end, (st.iem_id,))
        r.get(req.url(), root / "metar_span" / f"{st.icao}_{a}_{b}.csv", valid_metar)
    r.check_trip(r.started)
    write_joins(root, days, {})
    return days


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = p.add_subparsers(dest="mode", required=True)
    sub.add_parser("daily")
    sp = sub.add_parser("span")
    sp.add_argument("--start", type=date.fromisoformat, required=True)
    sp.add_argument("--end", type=date.fromisoformat, required=True)
    args = p.parse_args(argv)
    args.root.mkdir(parents=True, exist_ok=True)
    r = Runner(args.root, out=lambda s: print(s, flush=True))
    try:
        if args.mode == "daily":
            done = run_daily(r, today(Basis.KALSHI_ET))  # target days are Kalshi contract days
        else:
            done = run_span(r, args.start, args.end)
    except Stop as s:
        print(f"v4-forward STOPPED ({s.code}): {s}", flush=True)
        return s.code
    print(f"done: {len(done)} day(s), {r.made} request(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
