#!/usr/bin/env python3
"""v4-next Kalshi-free forward capture on gmk (#2445; #2472). A RESEARCH unit: it touches
nothing of weather_v2, the v3 loop or any production table.

NETWORK: IEM only (``json/cli.py``, ``asos.py``, ``api/1/nws/afos/list.json``). No Kalshi
request and no api.weather.gov. Every URL is checked to be https on ``IEM_HOST`` BEFORE dispatch
and again on the response's final URL. The opener has no proxy and follows no redirect: a 3xx
is a non-200, so the run stops.

- Requests are at least ``MIN_INTERVAL_S`` = 10 s apart. The command line cannot lower that
  floor: gmk's frozen weather books fall back to IEM from this same IP.
- Any non-200 (a 3xx and a 2xx included) or an invalid body STOPS the run, without retry, and
  writes ``<root>/STOPPED``. Every later run refuses until a human removes it. A network error
  stops it too (exit 4).
- One run at a time: an ``flock`` on ``<root>/.lock``.

THE TRIPWIRE is a self-check of gmk's two weather books (``UNITS``), read from their user
journals (local, read-only).
- It COUNTS any "IEM fallback failed", and any "NWS fetch failed" except a 404.
  - Measured 2026-10-02 over the journal's retention (2026-09-27 14:34 EDT on, about 5 days):
    0 of each on both books.
  - It does not match on a status word: a book's httpx ReadTimeout prints an EMPTY message.
- It counts over the true window:
  - before the first request, since the last successful run's end (``state.json``), capped
    at 26 h; a first run uses 6 h;
  - every ``TRIP_EVERY`` requests, since the run started;
  - and once more after the last request, even when the run is stopping.
- A POSITIVE CONTROL requires each book to have logged ≥ 1 line over max(the counting window,
  30 min). Measured: the books go silent for more than 5 min about 150 times a day, but for
  more than 10 min once in 7 days (a 3.7 h outage on 09-27).
  - So 30 min of silence means the tripwire is BLIND. Exit 5 is then correct fail-closed, not
    a false fire.
- An unreadable journal also exits 5. Neither 5 writes STOPPED: the next day's run, and the
  10-day catch-up, recover.

READINESS AND ACQUISITION. Day D may be fetched only once ``now >= (D+1) 17:00Z``
(``fw.MORNING_END_UTC``): the CLI is final, the METAR day is complete in every zone, and the
AFOS list holds every morning issuance.
- An earlier day is DEFERRED: no fetch, one logged line.
- Day D is ACQUIRED when its raw set exists, all of it fetched after its readiness instant:
  - the 20 CLI station-year snapshots;
  - a METAR file covering D;
  - AFOS(D+1);
  - a venue file, written only when the read-only query succeeded.
- A missing part is fetched on a later run.
- LABEL gaps (an "M" high, a station with no METAR) are REPORTED in the SUMMARY, never
  re-fetched.

DERIVATION. Every run re-derives the join for every day in the 10-day window from raw, with no
HTTP and windowed loads, so a later CLI correction reaches ``cli_history``. The join is written
atomically.

REQUESTS: a normal day makes 22 (20 CLI + 1 METAR + 1 AFOS). A 10-day catch-up makes ≤ 31
(20 + 1 + 10), and 51 across New Year (two CLI years).

LAYOUT under ``--root``. Each raw file carries its fetch instant (``<stamp>`` = YYYYmmddTHHMMSSZ)
and is created exclusively, never rewritten:
- ``cli/<stamp>/<ICAO>_<year>.json.gz``
- ``metar/<first>_<last>.<stamp>.csv``
- ``afos/<D+1>.<stamp>.json.gz``
- ``venue/<D>.<stamp>.tsv``
- ``manifest.jsonl``
- ``state.json`` (the watermark)
- ``daily/<D>.json``: the DERIVED join, rebuilt each run.

Exit codes:
- 0: done;
- 3: stopped (non-200, an invalid body, STOPPED, a tripwire hit, a non-IEM URL);
- 4: a network error;
- 5: the tripwire is blind (a journal unreadable, or a book silent for 30 min);
- 6: another run holds the lock.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from sibyl.civil import Basis, civil_day
from sibyl.research.weather_v4 import forward as fw
from sibyl.research.weather_v4.fetch_plan import IemRequest
from sibyl.research.weather_v4.stations import STATIONS

IEM_SCHEME = "https"
IEM_HOST = "mesonet.agron.iastate.edu"
MIN_INTERVAL_S = 10.0
TRIP_EVERY = 6
FIRST_DAY = date(2026, 10, 2)
MAX_CATCHUP = 10
PRECHECK_FIRST = timedelta(hours=6)
PRECHECK_CAP = timedelta(hours=26)
CONTROL_LOOKBACK = timedelta(minutes=30)
URLOPEN_S, JOURNAL_S, DOCKER_S = 60, 30, 60
USER_AGENT = "sibyl-research weather-v4-next capture (github.com/sibyl-o)"
METAR_HEADER = "station,valid,metar"
UNITS = ("sibyl-paper-weather", "sibyl-paper-weather-ensemble")
DEFAULT_ROOT = Path("/home/sibyl/sibyl/data/v4_forward/capture")
_404 = re.compile(r"\b404\b")
PARTS = ("cli", "metar", "afos", "venue")


class Stop(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code


# ── the IEM-only opener ─────────────────────────────────────────────────────────────────


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow nothing: returning None makes urllib raise HTTPError with the 3xx status."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def make_opener() -> urllib.request.OpenerDirector:
    """No proxy (an explicit empty ``ProxyHandler`` keeps ``build_opener`` from installing the
    env-reading default) and no redirect (``_NoRedirect`` replaces the default handler)."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


_OPENER = make_opener()


def check_iem(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != IEM_SCHEME or parts.netloc != IEM_HOST:
        raise Stop(3, f"refusing a non-IEM URL: {url}")


def fetch_url(url: str) -> tuple[int, bytes]:
    check_iem(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with _OPENER.open(req, timeout=URLOPEN_S) as resp:
            check_iem(resp.geturl())
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:200]


# ── the tripwire: gmk's own weather books ───────────────────────────────────────────────


def journal_json(unit: str, since: datetime) -> list[tuple[int, str]] | None:
    """(µs timestamp, message) of the unit's user-journal entries since ``since``, or None."""
    cmd = [
        "journalctl", "--user", "-u", unit, "--since", f"{since:%Y-%m-%d %H:%M:%S} UTC",
        "-o", "json", "--no-pager", "-q",
    ]  # fmt: skip
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=JOURNAL_S
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    out = []
    try:
        for line in res.stdout.splitlines():
            if line.strip():
                rec = json.loads(line)
                msg = rec.get("MESSAGE", "")
                if isinstance(msg, list):  # journald's byte-array form
                    msg = bytes(msg).decode("utf-8", "replace")
                out.append((int(rec["__REALTIME_TIMESTAMP"]), str(msg)))
    except (ValueError, KeyError, TypeError):
        return None
    return out


def book_errors(messages: list[str]) -> tuple[int, int]:
    """(IEM fallback failures, NWS fetch failures other than a 404)."""
    iem = sum("IEM fallback failed" in m for m in messages)
    nws = sum("NWS fetch failed" in m and not _404.search(m) for m in messages)
    return iem, nws


def gmk_tripwire(count_since: datetime, control_since: datetime) -> dict | None:
    """Per book: (lines since ``control_since``, IEM and NWS failures since ``count_since``),
    or None if any journal is unreadable."""
    since = min(count_since, control_since)
    c_us, k_us = _us(count_since), _us(control_since)
    out = {}
    for u in UNITS:
        entries = journal_json(u, since)
        if entries is None:
            return None
        iem, nws = book_errors([m for ts, m in entries if ts >= c_us])
        out[u] = (sum(1 for ts, _ in entries if ts >= k_us), iem, nws)
    return out


def _us(t: datetime) -> int:
    return int(t.timestamp() * 1_000_000)


# ── the venue, read-only and local ──────────────────────────────────────────────────────


def gmk_venue(day: date) -> tuple[int | None, str, str]:
    """(psql rc, stdout, first stderr line): the latest ``venue_determination`` row per KXHIGH
    ticker of ``day``, read under ``default_transaction_read_only=on``."""
    sql = (
        "select distinct on (venue_ticker) venue_ticker, venue_status, venue_result, "
        "coalesce(venue_expiration_value,'') from venue_determination "
        f"where venue_ticker like 'KXHIGH%-{fw.event_suffix(day)}-%' "
        "order by venue_ticker, fetched_at desc"
    )
    cmd = [
        "docker", "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
        "sibyl-db-1", "psql", "-X", "-U", "sibyl", "-d", "sibyl", "-At", "-F|",
        "-v", "ON_ERROR_STOP=1", "-c", sql,
    ]  # fmt: skip
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=DOCKER_S
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "", type(exc).__name__
    return res.returncode, res.stdout, (res.stderr.strip().splitlines() or [""])[0]


# ── files ───────────────────────────────────────────────────────────────────────────────


def stamp(t: datetime) -> str:
    return f"{t.astimezone(UTC):%Y%m%dT%H%M%SZ}"


def parse_stamp(s: str) -> datetime:
    return datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def put_exclusive(path: Path, data: bytes) -> bool:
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


def put_atomic(path: Path, text: str) -> None:
    """A DERIVED file: replaced whole, never half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


@contextmanager
def single_instance(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop(6, "another capture run holds the lock") from None
        yield


# ── body validation (parse before store) ────────────────────────────────────────────────


def check_cli(body: bytes) -> str | None:
    try:
        rows = json.loads(body)["results"]
        if not isinstance(rows, list) or not rows:
            return "no CLI rows"
        for r in rows:
            date.fromisoformat(r["valid"])
            r["high"]  # noqa: B018 - the key must exist ("M" when missing)
    except (ValueError, KeyError, TypeError) as exc:
        return f"CLI body unparseable ({type(exc).__name__})"
    return None


def check_metar(body: bytes) -> str | None:
    try:
        rows = list(csv.DictReader(io.StringIO(body.decode())))
        if body.decode().splitlines()[0].strip() != METAR_HEADER:
            return "METAR header differs"
        if not rows:
            return "METAR body has no data row"
        for r in rows:
            datetime.strptime(r["valid"], "%Y-%m-%d %H:%M")
            if not r["station"] or r["metar"] is None:
                return "METAR row incomplete"
    except (ValueError, KeyError, IndexError, UnicodeDecodeError) as exc:
        return f"METAR body unparseable ({type(exc).__name__})"
    return None


def check_afos(body: bytes) -> str | None:
    try:
        rows = json.loads(body)["data"]
        if not isinstance(rows, list) or not rows:
            return "no AFOS rows"
        for r in rows:
            datetime.fromisoformat(r["entered"].replace("Z", "+00:00"))
            if not r["pil"] or not r["product_id"]:
                return "AFOS row incomplete"
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"AFOS body unparseable ({type(exc).__name__})"
    return None


# ── the runner: pacing, stops, the tripwire ─────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now(UTC)


class Runner:
    def __init__(
        self,
        root: Path,
        fetch: Callable[[str], tuple[int, bytes]] = fetch_url,
        trip: Callable[[datetime, datetime], dict | None] = gmk_tripwire,
        sleep: Callable[[float], None] = time.sleep,
        out: Callable[[str], None] = print,
        min_interval: float = MIN_INTERVAL_S,
        now: Callable[[], datetime] = _now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if min_interval < MIN_INTERVAL_S:
            raise ValueError(f"min_interval below the {MIN_INTERVAL_S} s floor")
        self.root, self.fetch, self.trip, self.sleep, self.out = root, fetch, trip, sleep, out
        self.min_interval, self.now, self.monotonic = min_interval, now, monotonic
        self.started = now()
        self.made = 0
        self.last: float | None = None
        self.trip_state = "unchecked"

    def stopped(self, reason: str) -> None:
        with open(self.root / "STOPPED", "a") as fh:
            fh.write(f"{stamp(self.now())} {reason}\n")

    def check_trip(self, count_since: datetime) -> None:
        control_since = min(count_since, self.now() - CONTROL_LOOKBACK)
        row = self.trip(count_since, control_since)
        shown = (
            None
            if row is None
            else " | ".join(f"{u} lines={v[0]} iem={v[1]} nws={v[2]}" for u, v in row.items())
        )
        window = f"count_since={stamp(count_since)} control_since={stamp(control_since)}"
        self.out(f"tripwire {window}: {shown}")
        if row is None:
            self.trip_state = "unreadable"
            raise Stop(5, "a weather-book journal is unreadable: the tripwire is blind")
        silent = [u for u, v in row.items() if v[0] < 1]
        if silent or set(row) != set(UNITS):
            self.trip_state = f"blind {silent}"
            raise Stop(5, f"no journal line since {stamp(control_since)} from {silent}: blind")
        if any(v[1] or v[2] for v in row.values()):
            self.trip_state = f"FIRED {shown}"
            self.stopped(f"tripwire {shown}")
            raise Stop(3, f"gmk tripwire fired: {shown}")
        self.trip_state = "clean"

    def get(self, url: str, path: Path, check: Callable[[bytes], str | None], gz: bool) -> None:
        if path.exists():
            return
        if (self.root / "STOPPED").exists():
            raise Stop(3, "STOPPED exists")
        if self.made and self.made % TRIP_EVERY == 0:
            self.check_trip(self.started)
        if self.last is not None:
            wait = self.min_interval - (self.monotonic() - self.last)
            if wait > 0:
                self.sleep(wait)
        self.last = self.monotonic()
        self.made += 1
        rec: dict[str, object] = {
            "path": str(path.relative_to(self.root)),
            "at": stamp(self.now()),
            "url": url,
        }
        try:
            status, body = self.fetch(url)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            self._log({**rec, "status": None, "error": type(exc).__name__})
            raise Stop(4, f"{type(exc).__name__} on {url}") from None
        rec.update(status=status, bytes=len(body), sha256=hashlib.sha256(body).hexdigest())
        self._log(rec)
        if status != 200:
            self.stopped(f"HTTP {status} {url}")
            raise Stop(3, f"HTTP {status} on {url}")
        reason = check(body)
        if reason is not None:
            self.stopped(f"invalid body ({reason}) {url}")
            raise Stop(3, f"invalid body on {url}: {reason}")
        put_exclusive(path, gzip.compress(body, mtime=0) if gz else body)

    def _log(self, rec: dict) -> None:
        with open(self.root / "manifest.jsonl", "a") as fh:
            fh.write(json.dumps(rec) + "\n")


# ── readiness, acquisition, derivation ──────────────────────────────────────────────────


def ready_at(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), fw.MORNING_END_UTC, tzinfo=UTC)


def latest_ready(now: datetime) -> date:
    latest = civil_day(now, Basis.VENUE_UTC) - timedelta(days=1)  # IEM's AFOS list is by UTC day
    return latest if now >= ready_at(latest) else latest - timedelta(days=1)


def window(now: datetime) -> list[date]:
    last = latest_ready(now)
    first = max(FIRST_DAY, last - timedelta(days=MAX_CATCHUP - 1))
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


class Raw:
    """The raw files under the root, indexed by fetch instant."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def cli_snapshots(self) -> list[tuple[datetime, Path]]:
        d = self.root / "cli"
        snaps = [(parse_stamp(p.name), p) for p in d.iterdir() if p.is_dir()] if d.exists() else []
        return sorted(snaps)

    def metar_files(self) -> list[tuple[date, date, datetime, Path]]:
        out = []
        for p in sorted((self.root / "metar").glob("*.csv")):
            span, ts = p.stem.rsplit(".", 1)
            a, b = span.split("_")
            out.append((date.fromisoformat(a), date.fromisoformat(b), parse_stamp(ts), p))
        return out

    def _dated(self, sub: str, key: date, suffix: str) -> list[tuple[datetime, Path]]:
        found = (self.root / sub).glob(f"{key.isoformat()}.*{suffix}")
        return sorted((parse_stamp(p.name[11 : -len(suffix)]), p) for p in found)

    def afos(self, day: date) -> list[tuple[datetime, Path]]:
        return self._dated("afos", day + timedelta(days=1), ".json.gz")

    def venue(self, day: date) -> list[tuple[datetime, Path]]:
        return self._dated("venue", day, ".tsv")

    def parts(self, day: date) -> dict[str, bool]:
        t = ready_at(day)
        names = {f"{s.icao}_{day.year}.json.gz" for s in STATIONS}
        cli = any(
            ts >= t and names <= {p.name for p in d.iterdir()} for ts, d in self.cli_snapshots()
        )
        metar = any(a <= day <= b and ts >= t for a, b, ts, _ in self.metar_files())
        return {
            "cli": cli,
            "metar": metar,
            "afos": any(ts >= t for ts, _ in self.afos(day)),
            "venue": any(ts >= t for ts, _ in self.venue(day)),
        }


def precheck_since(root: Path, now: datetime) -> datetime:
    """The last successful run's end, capped at 26 h back; 6 h back on a first run."""
    try:
        last = datetime.fromisoformat(json.loads((root / "state.json").read_text())["last_end"])
    except (OSError, ValueError, KeyError, TypeError):
        return now - PRECHECK_FIRST
    return max(last, now - PRECHECK_CAP)


def derive(root: Path, days: list[date]) -> dict[date, dict]:
    """Rebuild each day's join from raw (no HTTP), with loads windowed to ``days``."""
    if not days:
        return {}
    raw = Raw(root)
    oldest = ready_at(days[0])
    latest: dict[str, dict[str, dict]] = {}
    history: dict[str, dict[str, list]] = {}
    for ts, snap in raw.cli_snapshots():
        if ts < oldest:
            continue
        for f in sorted(snap.glob("*.json.gz")):
            icao = f.name.split("_")[0]
            crows = fw.cli_rows(json.loads(gzip.decompress(f.read_bytes())))
            latest.setdefault(icao, {}).update(crows)
            for d in days:
                r = crows.get(d.isoformat())
                if r is None:
                    continue
                h = history.setdefault(icao, {}).setdefault(d.isoformat(), [])
                if not h or h[-1][1:] != [r["high"], r["product"]]:
                    h.append([stamp(ts), r["high"], r["product"]])
    lo, hi = fw.span_window(days)
    rows: list[fw.Row] = []
    for a, b, _, p in raw.metar_files():
        if b < days[0] or a > days[-1]:
            continue
        for r in csv.DictReader(io.StringIO(p.read_text())):
            obs = datetime.strptime(r["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
            if lo - fw.T24_WINDOW <= obs <= hi + fw.T24_WINDOW:
                rows.append((r["station"], obs, r["metar"]))
    idx = fw.index_rows(rows)
    out = {}
    for d in days:
        t = ready_at(d)
        af = [p for ts, p in raw.afos(d) if ts >= t]
        afos = (
            fw.cli_morning_issuances(json.loads(gzip.decompress(af[-1].read_bytes())), d)
            if af
            else None
        )
        vf = [p for ts, p in raw.venue(d) if ts >= t]
        venue = fw.venue_values(vf[-1].read_text(), d) if vf else None
        j = fw.join_day(d, latest, idx, venue, afos)
        for s in j["stations"]:
            s["cli_history"] = history.get(s["icao"], {}).get(d.isoformat(), [])
        put_atomic(root / "daily" / f"{d.isoformat()}.json", json.dumps(j, indent=1) + "\n")
        out[d] = j
    return out


def summary_line(j: dict, parts: dict[str, bool], venue_state: str, made: int, trip: str) -> str:
    """The one journal line per worked day that tau reads health from."""
    st = j["stations"]
    gaps = [s["series"] for s in st if s["cli_high"] is None or s["metar_n"] == 0]
    disagree = [
        s["series"]
        for s in st
        if s["venue_values"]
        and s["cli_high"] is not None
        and any(fw.round_half_up(float(v)) != s["cli_high"] for v in s["venue_values"])
    ]
    multi = [
        s["series"]
        for s in st
        if s["cli_morning_issuances"] and s["cli_morning_issuances"]["count"] > 1
    ]
    missing = [k for k in PARTS if not parts[k]]
    return (
        f"v4-forward SUMMARY day={j['day']} acquired={'yes' if not missing else 'no'} "
        f"missing={missing} cli={sum(s['cli_high'] is not None for s in st)}/{len(st)} "
        f"metar={sum(s['metar_n'] > 0 for s in st)}/{len(st)} label_gaps={gaps} "
        f"venue={venue_state} venue_ne_cli={disagree} cli_morning_issuances_gt1={multi} "
        f"requests={made} tripwire={trip}"
    )


def run_daily(
    r: Runner, venue_fn: Callable[[date], tuple[int | None, str, str]] = gmk_venue
) -> list[date]:
    root = r.root
    if (root / "STOPPED").exists():
        raise Stop(3, f"STOPPED exists ({root / 'STOPPED'}): remove it by hand after reading it")
    with single_instance(root):
        now = r.now()
        win = window(now)
        nxt = latest_ready(now) + timedelta(days=1)
        r.out(f"deferred {nxt.isoformat()}: ready at {stamp(ready_at(nxt))}")
        raw = Raw(root)
        aged = (win[0] if win else nxt) - timedelta(days=1)
        if aged >= FIRST_DAY and not all(raw.parts(aged).values()):
            r.out(
                f"v4-forward SUMMARY gap day={aged.isoformat()} aged out of the window unacquired"
            )
        parts = {d: raw.parts(d) for d in win}
        todo = [d for d in win if not all(parts[d].values())]
        shown = ([d.isoformat() for d in win], [d.isoformat() for d in todo])
        r.out(f"daily: window {shown[0]} to acquire {shown[1]}")
        pending: BaseException | None = None
        try:
            if todo:
                _acquire_iem(r, raw, todo, parts, precheck_since(root, now))
        except BaseException as exc:  # noqa: BLE001 - re-raised below, after the final check
            pending = exc
        if r.made:
            try:
                r.check_trip(r.started)
            except Stop as s:
                pending = pending or s
        if pending is not None:
            raise pending
        venue_state: dict[date, str] = {}
        for d in todo:
            if parts[d]["venue"]:
                continue
            rc, text, err = venue_fn(d)
            if rc == 0:
                put_exclusive(
                    root / "venue" / f"{d.isoformat()}.{stamp(r.now())}.tsv", text.encode()
                )
            else:
                venue_state[d] = f"ERR(rc={rc}: {err})"
                r.out(f"venue query failed for {d.isoformat()}: rc={rc} {err}")
        joins = derive(root, win)
        for d in todo:
            p = raw.parts(d)
            vs = venue_state.get(d) or (
                f"OK({sum(1 for s in joins[d]['stations'] if s['venue_values'] is not None)})"
                if p["venue"]
                else "NONE"
            )
            r.out(summary_line(joins[d], p, vs, r.made, r.trip_state))
        if r.made:
            put_atomic(root / "state.json", json.dumps({"last_end": r.now().isoformat()}) + "\n")
        return todo


def _acquire_iem(
    r: Runner, raw: Raw, todo: list[date], parts: dict[date, dict[str, bool]], since: datetime
) -> None:
    root = r.root
    r.check_trip(since)
    run = stamp(r.started)
    for year in sorted({d.year for d in todo if not parts[d]["cli"]}):
        for st in STATIONS:
            path = root / "cli" / run / f"{st.icao}_{year}.json.gz"
            r.get(fw.cli_url(st.icao, year), path, check_cli, gz=True)
    need = [d for d in todo if not parts[d]["metar"]]
    if need:
        start, end = fw.span_window(need)
        req = IemRequest(need[0], start, end, tuple(s.iem_id for s in STATIONS))
        path = root / "metar" / f"{need[0].isoformat()}_{need[-1].isoformat()}.{run}.csv"
        r.get(req.url(), path, check_metar, gz=False)
    for d in todo:
        if not parts[d]["afos"]:
            issued = d + timedelta(days=1)
            path = root / "afos" / f"{issued.isoformat()}.{run}.json.gz"
            r.get(fw.afos_url(issued), path, check_afos, gz=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    p.add_argument("mode", choices=["daily"])
    args = p.parse_args(argv)
    args.root.mkdir(parents=True, exist_ok=True)
    r = Runner(args.root, out=lambda s: print(s, flush=True))
    try:
        done = run_daily(r)
    except Stop as s:
        print(f"v4-forward STOPPED ({s.code}): {s}", flush=True)
        return s.code
    print(f"done: {len(done)} day(s) worked, {r.made} request(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
