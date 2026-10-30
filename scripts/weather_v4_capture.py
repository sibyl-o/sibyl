#!/usr/bin/env python3
"""v4-next Kalshi-free forward capture on gmk (#2445; #2472). A RESEARCH unit: it touches
nothing of weather_v2, the v3 loop or any production table.

NETWORK: IEM only (``json/cli.py``, ``asos.py``, ``api/1/nws/afos/list.json``). No Kalshi
request and no api.weather.gov. Every URL is checked to be https on ``IEM_HOST`` BEFORE dispatch
and again on the response's final URL. The opener has no proxy and follows no redirect: a 3xx
is a non-200, so the run stops.

- PACING: requests are at least ``MIN_INTERVAL_S`` = 10 s apart within a run. The command line
  cannot lower that floor: gmk's frozen weather books fall back to IEM from this same IP.
  - Across runs, the pacing is the flock (one run at a time) plus a unit with no ``Restart=``
    (a test pins it absent).
- A run DEADLINE: immediately before each fetch, a run older than ``TIMEOUT_START_S`` − 300 s
  stops cleanly (exit 4), so the final check and the state write still happen inside the
  unit's ``TimeoutStartSec``. A between-request check cannot interrupt one slow streaming read;
  ``TimeoutStartSec`` is the hard bound for that.
- STOPS: any non-200 (a 3xx and a 2xx included) or an invalid body STOPS the run, without
  retry, and writes ``<root>/STOPPED``.
  - STOPPED keeps the status, the URL and a bounded excerpt of the body. A non-200 body
    (error or 2xx alike) is read bounded and best-effort, so a body that cannot be read never
    hides the status.
  - STOPPED is checked at the top of a run, again after the lock, and before every request.
    Every later run refuses until a human removes it.
  - A network error stops the run too (exit 4).

THE TRIPWIRE is a self-check of gmk's two weather books (``UNITS``), read from their user
journals (local, read-only).
- It reads two families of lines, "IEM fallback failed" and "NWS fetch failed", and sorts each
  into a class (``book_class``; operator-approved 2026-10-06):
  - STICKY, i.e. STOPPED and exit 3: any IEM fallback failure; an NWS 403, a 429 or any other
    4xx; a redirect; a ConnectError with a text (DNS, refused, "[Errno 110] Connection timed
    out"); the settler's line, which carries no inline cause; a same-shaped line from any
    other logger; any unknown shape.
  - SKIP, i.e. exit 7 with NO STOPPED. It applies only to an nws_fetcher line
    (``logger == NWS_LOGGER``) whose cause is EXACTLY one of:
    - an EMPTY text (the async httpx backend's timeout);
    - "timed out" or "The read operation timed out" (the sync-backend texts);
    - httpx's 5xx phrase.
  - Ignored: an NWS 404 (httpx's phrase).
- WHY the split:
  - This capture talks to ONE host, ``IEM_HOST``. A timeout or a 5xx from api.weather.gov
    describes that server or the path to it. The capture never sends it a byte, so its
    traffic cannot have produced it.
  - A 403/429 is an access verdict that a server may key on the client IP. gmk's books, this
    capture, the order-book recorder and the Mac all leave from ONE NAT IP, so the IP's
    aggregate load, ours included, cannot be ruled out. A human reads those.
  - An IEM fallback failure is a book calling OUR host.
  - LIMIT: a block that DROPS packets, or that RESETS or CLOSES the TLS handshake, renders an
    EMPTY cause, identical to a read timeout (httpcore's anyio backend wraps a bare
    BrokenResourceError), so it SKIPS. The skip is visible daily: exit 7, the unit failed,
    and the SKIPPED line. Telling them apart needs nws_fetcher to log the exception's class,
    filed for after look-1 as #2491.
- The class comes from the structlog ``event`` text and httpx's own status phrase
  (``Client error '429 …'``), never from a digit anywhere on the line. Timestamps, pids and
  URLs carry digits, and a bare "429" once matched 94 lines of trace ids.
  - A line that is not a structlog JSON object, has a non-str ``event`` or cannot be parsed
    (a deeply nested line included) is read as raw text. It has no logger, so it can never
    SKIP: with a family marker it is STICKY, otherwise it is not counted.
  - A 404 is ignored only through that phrase.
- Measured 2026-10-06 over the journals' retention (from 2026-10-01 16:00 EDT, both books):
  4 of 4 counted lines are nws_fetcher's empty-text timeouts (DEN/LAX, 12:01–13:00Z 10-06).
  They stopped the run that day; they would now skip it.
- It counts over the true window:
  - before the first request, since the last successful check (``state.json``), capped at
    26 h; 6 h on a brand-new root (NO capture artifact at all), and 26 h, with a log line,
    when an existing root has no usable state;
  - every ``TRIP_EVERY`` requests, since the run started;
  - and once more after the last request, even when the run is stopping.
- That window is for STICKY lines. SKIP lines count only from ``SKIP_LOOKBACK`` (2 h) before a
  check's start (2026-10-11). Over the whole window, the settler's routine morning NWS timeouts
  skipped the 17:18Z run on 4 of 5 days, and day 10-07 nearly aged out unacquired.
- A POSITIVE CONTROL requires each book to have logged ≥ 1 line in the LAST 30 minutes,
  whatever the counting window.
  - Measured 2026-10-02 over the journals' retention then (from 2026-09-27 14:34 EDT, about
    5 days): silences over 5 min about 150 a day, over 10 min once (a 3.7 h outage on 09-27).
  - So 30 min of silence means the tripwire is BLIND, and exit 5 is correct fail-closed, not
    a false fire.
  - An unreadable journal is also exit 5. Neither 5 writes STOPPED.

- Within one check: blind (5) outranks STICKY (3), and STICKY outranks SKIP (7).

A SKIP stops the run's requests and latches nothing. The next run decides afresh.
- It ADVANCES the watermark (``state.json`` ``last_end``) to the start of the latest skipping
  check. Without that, the next precheck would re-count the same lines while they are within
  26 h, and skip again on stale evidence.
- A persistent condition writes NEW lines, so it keeps skipping.
- Sticky lines are never consumed by the advance. Each check reads its window up to its own
  start: the precheck from the watermark, the later checks from the run's start. A check that
  sees a sticky line fires. So every line before a skipping check's start was read by a check
  that did not fire.

EXIT-CODE PRECEDENCE: the FIRST stop decides the exit code. A tripwire hit in the final check
still writes STOPPED, so a run can exit 4, 5 or 7 and leave STOPPED behind (a test pins it).
The exit line then says STOPPED, never SKIPPED.

READINESS AND ACQUISITION. Day D may be fetched only once ``now >= (D+1) 17:00Z``
(``fw.MORNING_END_UTC``). An earlier day is DEFERRED: no fetch, one logged line.
- Day D is ACQUIRED when its IEM raw set exists, all of it fetched after its readiness
  instant:
  - the 20 CLI station-year snapshots;
  - a METAR file covering D (its window is padded ±60 min, so the 24 h group reported at an
    LST midnight is in the same file);
  - AFOS(D+1).
- A missing part is fetched on a later run.
- THE VENUE is NOT an acquisition part (#2472 round 3): venue_determination fills through a
  LIMITed queue, so one read can hold a subset of the series. It is re-read, locally, for
  EVERY window day on EVERY run, and a file is kept when its content changed.
  - The join's venue values are the UNION of decided values over every eligible file: a value
    once seen is never erased.
  - The SUMMARY status token (OK / PENDING / NONE / ERR) reads the newest eligible file.
- LABEL gaps (an "M" high, an empty CLI year, a station with no METAR) are REPORTED, never
  re-fetched.
- LIMIT: December's CLI is not re-fetched once every December day is acquired, so a
  correction made after New Year is not seen.

DERIVATION. Every run re-derives the join for every day in the 10-day window from raw, with no
HTTP. Each day reads ONLY files fetched after its own readiness instant. For METAR, the latest
such file wins per (station, valid). The join is written atomically.

REQUESTS: a normal day makes 22 (20 CLI + 1 METAR + 1 AFOS). A 10-day catch-up makes ≤ 31,
and 51 across New Year (two CLI years).

LAYOUT under ``--root``. Each raw file carries its fetch instant (``<stamp>`` = YYYYmmddTHHMMSSZ)
and is created exclusively, never rewritten; a name off the pattern is skipped and logged:
- ``cli/<stamp>/<ICAO>_<year>.json.gz``
- ``metar/<first>_<last>.<stamp>.csv``
- ``afos/<D+1>.<stamp>.json.gz``
- ``venue/<D>.<stamp>.tsv``
- ``manifest.jsonl``
- ``state.json`` (the watermark and the window start)
- ``daily/<D>.json``: the DERIVED join, rebuilt each run.

Exit codes:
- 0: done;
- 3: stopped (non-200, an invalid body, STOPPED, a tripwire hit, a non-IEM URL);
- 4: a network error or the run deadline;
- 5: the tripwire is blind;
- 6: another run holds the lock;
- 7: skipped (the books saw only NWS timeouts or 5xx). The skip writes no STOPPED, but a
  later check in the same run that latches leaves STOPPED behind, and the exit line then says
  STOPPED (7).
- 8: refused, after every window day's SUMMARY line: a venue bracket LABEL ("70° to 71°")
  that the 'between' YES rungs the venue's own rules name for that day CONTRADICT (several,
  or other bounds: ``venue_label_mismatch``). No STOPPED: the next run re-reads and
  re-checks.

VENUE VALUES IN THE SUMMARY (``fw.venue_vs_cli``). A decided value is a number, or (once, on
KXHIGHLAX-26OCT22) the YES rung's bracket label, read as the closed interval [a, b] and
cross-checked against the YES rung's rules text (the venue read carries ``rules_primary``).
``venue_ne_cli`` names a series whose number does not round half-up to the CLI high, or whose
interval does not contain it. Any other value is ``venue_value_unparsed`` (series, raw); a
label with NO YES 'between' rung read (a failed or pre-rules venue read) is
``venue_label_bounds_unknown`` (series, raw). Neither is compared; the run goes on (exit 0)
and the day's ``clean=no``. ``clean=yes`` needs every part acquired and no unparsed,
bounds-unknown or mismatched venue value, and no venue-vs-CLI disagreement or unreadable rules
(below).

VENUE VS CLI, THE STANDING REALITY CONTACT (``fw.venue_cli_check``; ADR-031, 2026-10-30). For
each series of the day's NEWEST eligible venue read whose legs are ALL decided yes/no and whose
CLI high is a number, the venue's YES tickers are compared with the YES tickers the LATEST CLI
issuance implies through each leg's OWN rules text (the R4 probe parser ``rules_identity``).
Five fields are appended to the SUMMARY, after ``tripwire=``, as compact JSON:
- ``venue_cli_checked=<N>``: events checked; 0 is a visible empty check, never ``clean=no``.
- ``venue_cli_disagree=[{series,date,venue_yes,cli_yes,cli_high_latest,cli_high_first}]``:
  ``clean=no``.
- ``venue_cli_e4_exempt=[...]`` (same keys): unequal, but the day's ``cli_history`` shows
  first != latest AND the FIRST high implies the venue's set exactly (E4, #2445: the venue
  settles on the first report, as for MIA 2026-08-29, 90 then 85). The day stays clean.
- ``venue_cli_unreadable=[{series,date,tickers}]``: a leg's rules unreadable, not the max or
  not °F (a blank rules column included); never compared; ``clean=no``. A crash inside the
  check is recorded here as ``{"error": <class>}``.
- ``venue_cli_incomplete=[{series,date,tickers}]``: a checked event whose legs read hold
  neither the venue's YES rung nor the CLI-implied one (a partial ladder); nothing to compare,
  so it is listed, never counted as agree, and, like ``venue_cli_checked=0``, it does not by
  itself make ``clean=no``.
The check NEVER changes the exit code. LIMIT: the capture snapshots the CLI once a day after
the morning issuances, so two issuances on one morning show as one, and that E4 shape reads
as a disagreement (fail-loud, clean=no).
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
#: SKIP-class lines count only from 2 h before a check's start (one logged while the check reads
#: the journals counts too: it is the freshest evidence) (operator, 2026-10-11). An NWS
#: timeout or 5xx is routine (skip lines in 4 of the 5 daily windows 10-06..10-10, during the
#: settler's 05:40-15:01Z fetches), and one hours before a 17:18Z run says nothing about
#: api.weather.gov now, a host this capture never calls. Counted over the whole window, they
#: skipped the run almost every day, so days aged out unacquired. STICKY lines (a possible
#: block) still count over the whole window.
SKIP_LOOKBACK = timedelta(hours=2)
URLOPEN_S, JOURNAL_S, DOCKER_S = 60, 30, 60
TIMEOUT_START_S = 4800  # equal to the unit's TimeoutStartSec (a test pins it)
DEADLINE_MARGIN_S = 300
ERROR_BODY_MAX = 2048
USER_AGENT = "sibyl-research weather-v4-next capture (github.com/sibyl-o)"
METAR_HEADER = "station,valid,metar"
UNITS = ("sibyl-paper-weather", "sibyl-paper-weather-ensemble")
DEFAULT_ROOT = Path("/home/sibyl/sibyl/data/v4_forward/capture")
SKIP_EXIT = 7
REFUSE_EXIT = 8
#: nws_fetcher's line; its cause (``str(exc)``) is inline. ``[^/]+`` is the city code.
_NWS_FETCH = re.compile(r"NWS fetch failed for [^/]+/\d{4}-\d{2}-\d{2}: (?P<cause>.*)", re.DOTALL)
#: httpx's ``raise_for_status`` message for a 4xx/5xx (any other status is an unknown cause).
_HTTPX_STATUS = re.compile(r"(?:Client|Server) error '(?P<code>\d{3}) ")
#: The only producer whose lines may SKIP.
NWS_LOGGER = "sibyl.domains.weather.data.nws_fetcher"
#: A timeout's cause, matched EXACTLY: the async httpx backend renders an EMPTY text, the sync
#: backends "timed out" (socket) or "The read operation timed out" (ssl). Anything else that
#: contains "timed out" ("[Errno 110] Connection timed out") is a ConnectError: STICKY.
_TIMEOUT_TEXTS = frozenset({"", "timed out", "The read operation timed out"})
PARTS = ("cli", "metar", "afos")  # the IEM parts; the venue is re-read each run (S2)
_STAMP = r"(\d{8}T\d{6}Z)"
_DAY = r"(\d{4}-\d{2}-\d{2})"
_SNAP_DIR = re.compile(rf"^{_STAMP}$")
_SNAP_FILE = re.compile(r"^(K[A-Z]{3})_(\d{4})\.json\.gz$")
_METAR_FILE = re.compile(rf"^{_DAY}_{_DAY}\.{_STAMP}\.csv$")
_AFOS_FILE = re.compile(rf"^{_DAY}\.{_STAMP}\.json\.gz$")
_VENUE_FILE = re.compile(rf"^{_DAY}\.{_STAMP}\.tsv$")
_CLI_KEYS = ("valid", "high", "high_time", "product")
#: Any of these makes a root EXISTING (S5): its watermark must not silently shrink to 6 h.
_ARTIFACTS = ("manifest.jsonl", "state.json", "STOPPED", "cli", "metar", "afos", "venue", "daily")


class Stop(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code


class Skip(Stop):
    """Exit 7: the books saw only NWS timeouts or 5xx. No STOPPED is written."""

    def __init__(self, reason: str) -> None:
        super().__init__(SKIP_EXIT, reason)


class Refused(Stop):
    """Exit 8: a venue label disagrees with the venue's own YES rung. No STOPPED is written."""

    def __init__(self, reason: str) -> None:
        super().__init__(REFUSE_EXIT, reason)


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


def _bounded(read: Callable[[int], bytes]) -> bytes:
    """A bounded, best-effort read of a non-200 body: one that cannot be read never hides the
    status."""
    try:
        return read(ERROR_BODY_MAX) or b""
    except Exception:  # noqa: BLE001 - IncompleteRead, a reset, anything: the status still stands
        return b""


def fetch_url(url: str) -> tuple[int, bytes]:
    check_iem(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with _OPENER.open(req, timeout=URLOPEN_S) as resp:
            check_iem(resp.geturl())
            if resp.status != 200:  # a 2xx that is not 200: the same bounded read as an error
                return resp.status, _bounded(resp.read)
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, _bounded(exc.read)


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


def book_record(message: object) -> tuple[str, str | None]:
    """(the structlog ``event`` text, its ``logger``) of a book's journal MESSAGE. Anything
    else (a non-str message, a JSON scalar or list, a non-str ``event``, a line nested too deep
    to parse) is returned as raw text with NO logger, so it can never SKIP."""
    raw = message if isinstance(message, str) else str(message)
    try:
        rec = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return raw, None
    if not isinstance(rec, dict) or not isinstance(rec.get("event"), str):
        return raw, None
    logger = rec.get("logger")
    return rec["event"], (logger if isinstance(logger, str) else None)


def book_class(message: object) -> str | None:
    """'sticky', 'skip', or None for a line that is not counted (an NWS 404 included)."""
    text, logger = book_record(message)
    if "IEM fallback failed" in text:
        return "sticky"
    if "NWS fetch failed" not in text:
        return None
    m = _NWS_FETCH.fullmatch(text)
    if m is None:  # the settler's cause-less line, or an unknown shape
        return "sticky"
    cause = m["cause"]
    status = _HTTPX_STATUS.match(cause)
    if status is not None and int(status["code"]) == 404:
        return None
    if logger != NWS_LOGGER:  # a same-shaped line from any other producer never skips
        return "sticky"
    if cause in _TIMEOUT_TEXTS:
        return "skip"
    if status is not None and 500 <= int(status["code"]) <= 599:
        return "skip"
    return "sticky"  # a ConnectError (DNS, refused: possibly a block) or an unknown cause


def book_errors(messages: list[str]) -> tuple[int, int]:
    """(STICKY lines, SKIP lines), by ``book_class``."""
    classes = [book_class(m) for m in messages]
    return classes.count("sticky"), classes.count("skip")


def gmk_tripwire(count_since: datetime, control_since: datetime) -> dict | None:
    """Per book: (lines since ``control_since``, STICKY lines since ``count_since``, SKIP lines
    since the later of ``count_since`` and the check's start less ``SKIP_LOOKBACK``), or None if
    any journal is unreadable. The check passes ``control_since`` = its start less
    ``CONTROL_LOOKBACK``, so the skip window is anchored on that, with no extra argument."""
    since = min(count_since, control_since)
    c_us, k_us = _us(count_since), _us(control_since)
    s_us = max(c_us, _us(control_since + CONTROL_LOOKBACK - SKIP_LOOKBACK))
    out = {}
    for u in UNITS:
        entries = journal_json(u, since)
        if entries is None:
            return None
        sticky, _ = book_errors([m for ts, m in entries if ts >= c_us])
        _, skip = book_errors([m for ts, m in entries if ts >= s_us])
        out[u] = (sum(1 for ts, _ in entries if ts >= k_us), sticky, skip)
    return out


def _us(t: datetime) -> int:
    return int(t.timestamp() * 1_000_000)


# ── the venue, read-only and local ──────────────────────────────────────────────────────


def gmk_venue(day: date) -> tuple[int | None, str, str]:
    """(psql rc, stdout, first stderr line): the latest ``venue_determination`` row per KXHIGH
    ticker of ``day``, read under ``default_transaction_read_only=on``: ticker, status,
    result, expiration_value and rules_primary (its ``|`` and line breaks made spaces, so a
    row stays one 5-field line)."""
    sql = (
        "select distinct on (venue_ticker) venue_ticker, venue_status, venue_result, "
        "coalesce(venue_expiration_value,''), "
        "translate(coalesce(venue_rules_primary,''), E'|\\n\\r', '   ') from venue_determination "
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
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # the old content stays intact; no stray temp file
        raise


@contextmanager
def single_instance(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop(6, "another capture run holds the lock") from None
        yield


# ── body validation (parse before store; every key derive reads) ────────────────────────


def check_cli(body: bytes) -> str | None:
    """An EMPTY station-year (``results: []``, e.g. on Jan 1) is valid: a label gap, reported."""
    try:
        rows = json.loads(body)["results"]
        if not isinstance(rows, list):
            return "CLI results is not a list"
        for r in rows:
            missing = [k for k in _CLI_KEYS if k not in r]
            if missing:
                return f"CLI row lacks {missing}"
            date.fromisoformat(r["valid"])
    except (ValueError, KeyError, TypeError) as exc:
        return f"CLI body unparseable ({type(exc).__name__})"
    return None


def check_metar(body: bytes) -> str | None:
    try:
        text = body.decode()
        lines = text.splitlines()
        if not lines or lines[0].strip() != METAR_HEADER:
            return "METAR header differs"
        rows = list(csv.reader(io.StringIO(text)))[1:]
        if not rows:
            return "METAR body has no data row"
        for r in rows:
            if len(r) != 3:
                return f"METAR row has {len(r)} fields, not 3"
            station, valid, metar_text = r
            if not station or not metar_text:
                return "METAR row lacks a station or a report"
            datetime.strptime(valid, "%Y-%m-%d %H:%M")
    except (ValueError, UnicodeDecodeError, csv.Error) as exc:
        return f"METAR body unparseable ({type(exc).__name__})"
    return None


def check_afos(body: bytes) -> str | None:
    try:
        rows = json.loads(body)["data"]
        if not isinstance(rows, list) or not rows:
            return "no AFOS rows"
        for r in rows:
            entered = datetime.fromisoformat(r["entered"].replace("Z", "+00:00"))
            if entered.tzinfo is None:
                return "AFOS entered is not tz-aware"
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
        self.t0 = monotonic()
        self.made = 0
        self.last: float | None = None
        self.trip_state = "unchecked"
        self.fired = False
        #: the start of the latest SKIPPING check before any hit: where a skip moves the watermark
        self.skip_through: datetime | None = None

    def stopped(self, reason: str) -> None:
        with open(self.root / "STOPPED", "a") as fh:
            fh.write(f"{stamp(self.now())} {reason}\n")

    def check_trip(self, count_since: datetime) -> datetime:
        """Raise on a blind tripwire (5), a STICKY hit (3, STOPPED) or a SKIP (7, no STOPPED);
        return the instant the check STARTED, i.e. the time through which the journals were
        read (the watermark)."""
        began = self.now()
        control_since = began - CONTROL_LOOKBACK  # the LAST 30 min, whatever the window
        row = self.trip(count_since, control_since)
        shown = (
            None
            if row is None
            else " | ".join(f"{u} lines={v[0]} sticky={v[1]} skip={v[2]}" for u, v in row.items())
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
        if any(v[1] for v in row.values()):
            self.trip_state = f"FIRED {shown}"
            self.fired = True
            self.stopped(f"tripwire {shown}")
            raise Stop(3, f"gmk tripwire fired: {shown}")
        if any(v[2] for v in row.values()):
            self.trip_state = f"SKIPPED {shown}"
            if not self.fired:
                self.skip_through = began
            raise Skip(
                f"the books saw only NWS timeouts or 5xx (api.weather.gov, a host this capture "
                f"never calls): {shown}; no STOPPED, the next run decides afresh",
            )
        self.trip_state = "clean"
        return began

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
        # The deadline, checked right before the fetch (after the tripwire and the pacing wait).
        if self.monotonic() - self.t0 > TIMEOUT_START_S - DEADLINE_MARGIN_S:
            raise Stop(4, f"run deadline: over {TIMEOUT_START_S - DEADLINE_MARGIN_S} s")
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
            self.stopped(f"HTTP {status} {url} body={body[:200]!r}")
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
    """The raw files under the root, indexed by fetch instant. A name off the strict pattern
    is skipped and logged (once per run), never a crash."""

    def __init__(self, root: Path, out: Callable[[str], None] = print) -> None:
        self.root, self.out = root, out
        self.logged: set[str] = set()

    def _stray(self, p: Path) -> None:
        if str(p) not in self.logged:
            self.logged.add(str(p))
            self.out(f"skipping a stray name under the capture root: {p}")

    def _scan(self, sub: str, pattern: re.Pattern[str]) -> list[tuple[re.Match[str], Path]]:
        d = self.root / sub
        out = []
        for p in sorted(d.iterdir()) if d.exists() else []:
            m = pattern.match(p.name)
            if m is None or not p.is_file():
                self._stray(p)
                continue
            out.append((m, p))
        return out

    def cli_snapshots(self) -> list[tuple[datetime, Path]]:
        d = self.root / "cli"
        snaps = []
        for p in sorted(d.iterdir()) if d.exists() else []:
            if not (_SNAP_DIR.match(p.name) and p.is_dir()):
                self._stray(p)
                continue
            try:
                snaps.append((parse_stamp(p.name), p))
            except ValueError:  # stamp-shaped but not a time, e.g. 20261399T000000Z
                self._stray(p)
        return sorted(snaps)

    def snapshot_files(self, snap: Path) -> list[tuple[str, int, Path]]:
        out = []
        for p in sorted(snap.iterdir()):
            m = _SNAP_FILE.match(p.name)
            if m is None or not p.is_file():
                self._stray(p)
                continue
            out.append((m[1], int(m[2]), p))
        return out

    def metar_files(self) -> list[tuple[date, date, datetime, Path]]:
        out = []
        for m, p in self._scan("metar", _METAR_FILE):
            try:
                out.append(
                    (date.fromisoformat(m[1]), date.fromisoformat(m[2]), parse_stamp(m[3]), p)
                )
            except ValueError:
                self._stray(p)
        return out

    def _dated(self, sub: str, pattern: re.Pattern[str], key: date) -> list[tuple[datetime, Path]]:
        out = []
        for m, p in self._scan(sub, pattern):
            try:
                if date.fromisoformat(m[1]) == key:
                    out.append((parse_stamp(m[2]), p))
            except ValueError:
                self._stray(p)
        return sorted(out)

    def afos(self, day: date) -> list[tuple[datetime, Path]]:
        return self._dated("afos", _AFOS_FILE, day + timedelta(days=1))

    def venue(self, day: date) -> list[tuple[datetime, Path]]:
        return self._dated("venue", _VENUE_FILE, day)

    def parts(self, day: date) -> dict[str, bool]:
        t = ready_at(day)
        names = {(s.icao, day.year) for s in STATIONS}
        cli = any(
            ts >= t and names <= {(icao, y) for icao, y, _ in self.snapshot_files(d)}
            for ts, d in self.cli_snapshots()
        )
        metar = any(a <= day <= b and ts >= t for a, b, ts, _ in self.metar_files())
        return {"cli": cli, "metar": metar, "afos": any(ts >= t for ts, _ in self.afos(day))}

    def newest_venue(self, day: date) -> Path | None:
        eligible = [p for ts, p in self.venue(day) if ts >= ready_at(day)]
        return eligible[-1] if eligible else None


def load_state(root: Path) -> dict:
    try:
        state = json.loads((root / "state.json").read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def precheck_since(root: Path, now: datetime, out: Callable[[str], None] = print) -> datetime:
    """Since the last successful check, capped at 26 h. A BRAND-NEW root (no capture artifact
    of any kind, ``_ARTIFACTS``) uses 6 h; an existing root without a usable watermark uses the
    full 26 h, with a log line."""
    raw = load_state(root).get("last_end")
    try:
        last = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        last = None
    if last is not None and last.tzinfo is not None and last <= now:
        return max(last, now - PRECHECK_CAP)
    if not any((root / n).exists() for n in _ARTIFACTS):  # a brand-new root
        return now - PRECHECK_FIRST
    out(f"state.json has no usable watermark ({raw!r}): checking the last 26 h")
    return now - PRECHECK_CAP


def _read_metar(p: Path) -> dict[tuple[str, datetime], list[fw.Row]]:
    groups: dict[tuple[str, datetime], list[fw.Row]] = {}
    for row in csv.reader(io.StringIO(p.read_text())):
        if row == METAR_HEADER.split(","):
            continue
        station, valid, text = row
        obs = datetime.strptime(valid, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
        groups.setdefault((station, obs), []).append((station, obs, text))
    return groups


def derive(root: Path, days: list[date], out: Callable[[str], None] = print) -> dict[date, dict]:
    """Rebuild each day's join from raw, with no HTTP. Each day reads ONLY files fetched after
    its own readiness instant; for METAR, the latest such file wins per (station, valid)."""
    if not days:
        return {}
    raw = Raw(root, out)
    first_t = ready_at(days[0])
    snaps = [(ts, snap) for ts, snap in raw.cli_snapshots() if ts >= first_t]
    cli_cache: dict[Path, dict[str, dict]] = {}

    def cli_of(p: Path) -> dict[str, dict]:
        if p not in cli_cache:
            cli_cache[p] = fw.cli_rows(json.loads(gzip.decompress(p.read_bytes())))
        return cli_cache[p]

    metar = [
        f for f in raw.metar_files() if f[2] >= first_t and f[1] >= days[0] and f[0] <= days[-1]
    ]
    metar_cache: dict[Path, dict[tuple[str, datetime], list[fw.Row]]] = {}
    result = {}
    for d in days:
        t, key = ready_at(d), d.isoformat()
        latest: dict[str, dict[str, dict]] = {}
        history: dict[str, list] = {}
        for ts, snap in snaps:
            if ts < t:
                continue  # a snapshot from before readiness may hold a preliminary row
            for icao, year, p in raw.snapshot_files(snap):
                r = cli_of(p).get(key) if year == d.year else None
                if r is None:
                    continue
                latest[icao] = {key: r}
                h = history.setdefault(icao, [])
                if not h or h[-1][1:] != [r["high"], r["product"]]:
                    h.append([stamp(ts), r["high"], r["product"]])
        chosen: dict[tuple[str, datetime], list[fw.Row]] = {}
        for a, b, ts, p in sorted(metar, key=lambda f: f[2]):
            if ts < t or not a <= d <= b:
                continue
            if p not in metar_cache:
                metar_cache[p] = _read_metar(p)
            chosen.update(metar_cache[p])  # a later file replaces an earlier one per key
        idx = fw.index_rows(row for rows in chosen.values() for row in rows)
        af = [p for ts, p in raw.afos(d) if ts >= t]
        afos = (
            fw.cli_morning_issuances(json.loads(gzip.decompress(af[-1].read_bytes())), d)
            if af
            else None
        )
        venue = venue_union(raw, d)
        j = fw.join_day(d, latest, idx, venue, afos, yes_bounds_union(raw, d))
        for s in j["stations"]:
            s["cli_history"] = history.get(s["icao"], [])
        put_atomic(root / "daily" / f"{key}.json", json.dumps(j, indent=1) + "\n")
        result[d] = j
    return result


def venue_union(raw: Raw, day: date) -> dict[str, list[str]] | None:
    """The day's venue values: the UNION of decided, non-empty values over EVERY eligible file
    (a finalized verdict set can only GROW, as in production's consumer). A later read whose
    newest row is empty never erases a value already seen. None when no eligible file exists.
    The SUMMARY status token stays newest-wins (``venue_state``)."""
    files = [p for ts, p in raw.venue(day) if ts >= ready_at(day)]
    if not files:
        return None
    union: dict[str, set[str]] = {}
    for p in files:
        for series, values in fw.venue_values(p.read_text(), day).items():
            union.setdefault(series, set()).update(values)
    return {series: sorted(v) for series, v in sorted(union.items())}


def yes_bounds_union(raw: Raw, day: date) -> dict[str, list[tuple[int, int]]]:
    """The day's decided 'between' YES rungs' ``(floor, cap)`` from their rules text, the union
    over every eligible file (a file read before the rules column adds none)."""
    union: dict[str, set[tuple[int, int]]] = {}
    for ts, p in raw.venue(day):
        if ts >= ready_at(day):
            for series, bounds in fw.venue_yes_bounds(p.read_text(), day).items():
                union.setdefault(series, set()).update(bounds)
    return {series: sorted(b) for series, b in sorted(union.items())}


def venue_findings(j: dict) -> dict[str, list]:
    """Per day: ``ne_cli`` (series), ``unparsed`` and ``bounds_unknown`` ((series, raw)) and
    ``mismatch`` ((series, raw, the YES rungs' bounds)), from ``fw.venue_vs_cli`` on each
    station's venue values."""
    out: dict[str, list] = {"ne_cli": [], "unparsed": [], "bounds_unknown": [], "mismatch": []}
    for s in j["stations"]:
        if not s["venue_values"]:
            continue
        bounds = s.get("venue_yes_bounds") or []
        got = fw.venue_vs_cli(s["venue_values"], bounds, s["cli_high"])
        if got["ne_cli"]:
            out["ne_cli"].append(s["series"])
        out["unparsed"] += [(s["series"], v) for v in got["unparsed"]]
        out["bounds_unknown"] += [(s["series"], v) for v in got["label_bounds_unknown"]]
        out["mismatch"] += [(s["series"], v, bounds) for v in got["label_mismatch"]]
    return out


def venue_cli(j: dict, venue_tsv: str | None) -> dict:
    """``fw.venue_cli_check`` on the day's newest venue read and join, ISOLATED: an exception
    in the check is recorded as ``unreadable`` ({"error": its class}) and never propagates, so
    this check can never change the run's exit code (only the day's ``clean``)."""
    try:
        return fw.venue_cli_check(venue_tsv, date.fromisoformat(j["day"]), j["stations"])
    except Exception as exc:  # noqa: BLE001 - recorded in the SUMMARY; the run's exit stands
        return {"checked": 0, "agree": [], "disagree": [], "e4_exempt": [],
                "unreadable": [{"error": type(exc).__name__}], "incomplete": []}  # fmt: skip


def _compact(rows: list) -> str:
    return json.dumps(rows, separators=(",", ":"), sort_keys=True)


def summary_line(
    j: dict,
    parts: dict[str, bool],
    venue_state: str,
    made: int,
    trip: str,
    venue_tsv: str | None = None,
) -> str:
    """The one journal line per worked day that tau reads health from."""
    st = j["stations"]
    gaps = [s["series"] for s in st if s["cli_high"] is None or s["metar_n"] == 0]
    found = venue_findings(j)
    disagree = found["ne_cli"]
    multi = [
        s["series"]
        for s in st
        if s["cli_morning_issuances"] and s["cli_morning_issuances"]["count"] > 1
    ]
    missing = [k for k in PARTS if not parts[k]]
    vc = venue_cli(j, venue_tsv)
    clean = (
        not missing
        and not any(found[k] for k in ("unparsed", "bounds_unknown", "mismatch"))
        and not vc["disagree"]
        and not vc["unreadable"]
    )
    return (
        f"v4-forward SUMMARY day={j['day']} acquired={'yes' if not missing else 'no'} "
        f"clean={'yes' if clean else 'no'} "
        f"missing={missing} cli={sum(s['cli_high'] is not None for s in st)}/{len(st)} "
        f"metar={sum(s['metar_n'] > 0 for s in st)}/{len(st)} label_gaps={gaps} "
        f"venue={venue_state} venue_ne_cli={disagree} "
        f"venue_value_unparsed={found['unparsed']} "
        f"venue_label_bounds_unknown={found['bounds_unknown']} "
        f"venue_label_mismatch={found['mismatch']} "
        f"cli_morning_issuances_gt1={multi} requests={made} tripwire={trip} "
        f"venue_cli_checked={vc['checked']} venue_cli_disagree={_compact(vc['disagree'])} "
        f"venue_cli_e4_exempt={_compact(vc['e4_exempt'])} "
        f"venue_cli_unreadable={_compact(vc['unreadable'])} "
        f"venue_cli_incomplete={_compact(vc['incomplete'])}"
    )


def venue_state(tsv: str | None, day: date, err: str | None) -> str:
    """The SUMMARY venue token (S2): ERR(rc=…: …) when this run's read failed; NONE when no
    eligible file has a row for the day; OK(n: …) when every series present is decided;
    PENDING(n: …) otherwise. n and the list are the series with a decided value."""
    if err is not None:
        return err
    values = fw.venue_values(tsv, day) if tsv else {}
    if not values:
        return "NONE"
    named = [s.removeprefix("KXHIGH") for s, v in values.items() if v]
    word = "OK" if fw.venue_decided(tsv or "", day) else "PENDING"
    return f"{word}({len(named)}: {','.join(named)})" if named else f"{word}(0)"


def run_daily(
    r: Runner, venue_fn: Callable[[date], tuple[int | None, str, str]] = gmk_venue
) -> list[date]:
    root = r.root
    if (root / "STOPPED").exists():
        raise Stop(3, f"STOPPED exists ({root / 'STOPPED'}): remove it by hand after reading it")
    with single_instance(root):
        if (root / "STOPPED").exists():  # written by a run that held the lock a moment ago
            raise Stop(
                3, f"STOPPED exists ({root / 'STOPPED'}): remove it by hand after reading it"
            )
        now = r.now()
        run_stamp = stamp(now)  # the post-lock instant: every raw file of this run carries it
        win = window(now)
        nxt = latest_ready(now) + timedelta(days=1)
        r.out(f"deferred {nxt.isoformat()}: ready at {stamp(ready_at(nxt))}")
        raw = Raw(root, r.out)
        state = load_state(root)
        try:
            prev = date.fromisoformat(state["win0"]) if "win0" in state else FIRST_DAY
        except (TypeError, ValueError):
            prev = FIRST_DAY
        upto = win[0] if win else nxt
        d = max(prev, FIRST_DAY)
        while d < upto:
            missing = [k for k, ok in raw.parts(d).items() if not ok]
            if missing:
                r.out(
                    f"v4-forward SUMMARY gap day={d.isoformat()} aged out of the window "
                    f"unacquired missing={missing}"
                )
            d += timedelta(days=1)
        parts = {d: raw.parts(d) for d in win}
        todo = [d for d in win if not all(parts[d].values())]
        shown = ([d.isoformat() for d in win], [d.isoformat() for d in todo])
        r.out(f"daily: window {shown[0]} to acquire {shown[1]}")
        pending: BaseException | None = None
        try:
            if todo:
                _acquire_iem(r, todo, parts, precheck_since(root, now, r.out), run_stamp)
        except BaseException as exc:  # noqa: BLE001 - re-raised below, after the final check
            pending = exc
        checked: datetime | None = None
        if r.made:
            try:
                checked = r.check_trip(r.started)
            except Stop as s:
                pending = pending or s  # the FIRST stop decides the exit code
        through = checked if checked is not None else r.skip_through  # a SKIP advances it too
        if through is not None:
            state["last_end"] = through.isoformat()
        if pending is None and win:
            state["win0"] = win[0].isoformat()
        if through is not None or (pending is None and win):
            put_atomic(root / "state.json", json.dumps(state) + "\n")
        if pending is not None:
            raise pending
        errs: dict[date, str] = {}
        for d in win:  # the venue: re-read for EVERY window day, locally (S2)
            rc, text, err = venue_fn(d)
            if rc != 0:
                errs[d] = f"ERR(rc={rc}: {err})"
                r.out(f"venue query failed for {d.isoformat()}: rc={rc} {err}")
                continue
            newest = raw.newest_venue(d)
            if newest is None or newest.read_text() != text:  # keep a file only on a change
                put_exclusive(
                    root / "venue" / f"{d.isoformat()}.{stamp(r.now())}.tsv", text.encode()
                )
        joins = derive(root, win, r.out)
        refused: list[str] = []
        for d in win:
            newest = raw.newest_venue(d)
            tsv = newest.read_text() if newest else None
            vs = venue_state(tsv, d, errs.get(d))
            r.out(summary_line(joins[d], raw.parts(d), vs, r.made, r.trip_state, tsv))
            refused += [f"{d.isoformat()} {m}" for m in venue_findings(joins[d])["mismatch"]]
        if refused:  # after EVERY day's line: one bad label never hides the other days
            raise Refused(f"venue_label_mismatch {refused}")
        return todo


def _acquire_iem(
    r: Runner, todo: list[date], parts: dict[date, dict[str, bool]], since: datetime, run: str
) -> None:
    root = r.root
    r.check_trip(since)
    for year in sorted({d.year for d in todo if not parts[d]["cli"]}):
        for st in STATIONS:
            path = root / "cli" / run / f"{st.icao}_{year}.json.gz"
            r.get(fw.cli_url(st.icao, year), path, check_cli, gz=True)
    need = [d for d in todo if not parts[d]["metar"]]
    if need:
        start, end = fw.span_window(need)
        # Padded so the 24 h group, reported up to 60 min after an LST midnight, is in the file.
        # The URL keeps minutes only, so the end gets one more minute: end + 60 min is covered
        # whether IEM treats ``ets`` as inclusive or exclusive.
        start, end = start - fw.T24_WINDOW, end + fw.T24_WINDOW + timedelta(minutes=1)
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
        latched = (args.root / "STOPPED").exists()  # a later hit may have latched after a skip
        word = "SKIPPED" if s.code == SKIP_EXIT and not latched else "STOPPED"
        if s.code == REFUSE_EXIT and not latched:
            word = "REFUSED"
        print(f"v4-forward {word} ({s.code}): {s}", flush=True)
        return s.code
    print(f"done: {len(done)} day(s) worked, {r.made} request(s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
