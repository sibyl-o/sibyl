#!/usr/bin/env python3
"""v4-next Kalshi order-book recorder on gmk (GMK_CAPTURE_PLAN §3; tau's rulings §7; #2445;
round-1 and round-2 folds 2026-10-06). The runtime half; the rules live in
``sibyl.research.weather_v4.book_recorder``.

ONE ENGINE, TWO PROFILES (``--profile``, from ``configs/book_recorder_series.toml`` via
``sibyl.research.weather_v4.book_registry``):
- ``weather`` (the default; sibyl-v4-kalshi-book-recorder): everything below. A golden test
  pins its recorded output; it moved once, for #2719 (each discovery page stored raw, and only
  the rungs ``bk.tradeable`` at the discovery instant kept: ``discover_legacy``).
- ``crypto`` (sibyl-crypto-kalshi-book-recorder, always on): KXBTC + KXETH hourly ladders.
  It differs only where its profile says: verified discovery (paged on cursor, partial ladders
  never subscribed, raw pages stored, only rungs the venue calls tradeable at the discovery
  instant, a per-EVENT partition check that excludes a failing event (the series records its
  passing events) until it passes again, an early re-listing of a series whose event closed
  with no successor listed yet) at each ET :00:30 and :30:30; touch-rung QA; a daily byte cap
  that stops it until the ET day rolls (exit 4); a partition stop when every series has
  failed 4 counted discoveries in a row (exit 6); a row-count flush. Probe mode
  (``--max-runtime``, ``--max-bytes``) prints a PROBE SUMMARY at exit.
- Both read each other's journal (``peer_check``), ASYMMETRICALLY (tau 2026-10-24; the
  profile's ``peer_policy``). Weather (``auth_only``) stops only on crypto's own venue
  401/403/429 (or WS 9/27). Crypto (``yield``) stops on ANY weather ``STOPPED FOR GOOD`` line
  (exit 5, its own code), and holds its REST while weather's REST is suspended. An unreadable
  or absent peer journal never trips either.
- Both read the crypto determination capture's 429 trip file (the profile's
  ``peer_trip_files``; #2706) at startup, BEFORE any venue request, and on every peer check: a
  readable file with an ``HTTP 429`` line stops either for good as a PEER stop (exit 5) with
  ``PEER TRIP FILE <path> (capture HTTP 429 at <ts>): remove it after review to resume``.
  Absent, unreadable, empty or marker-less never trips (logged once per change). STICKY until
  a human removes it.

WHAT RUNS, on one event loop that nothing blocks (the journal reads and the parquet writes run
in worker threads):
- ONE authenticated WebSocket, subscribed to ``orderbook_delta`` and ``trade`` for the open
  legs of the 20 KXHIGH series (one subscription per series and channel). ONE owner sends
  every command, the WebSocket task's pump. Discovery marks a changed series dirty. The frame
  reader marks a terminal-code series dirty and queues a gap's snapshot request. Each
  (series, channel) carries a subscription generation, and a late ack for a superseded
  generation is unsubscribed. No command ever carries an empty ``market_tickers``.
- Hourly discovery: one ``GET /markets?series_ticker=…&status=open&limit=200`` per series
  (20 an hour).
- QA: ONE continuous rotation through the open legs, one ``GET /markets/{ticker}/orderbook``
  every 120 s (30 an hour).
- Every 60 s, the book-side tripwire reads the frozen weather books' journals (read-only, by
  journald cursor), with #2472's 30-minute positive control.
- Every 5 minutes, an append-only parquet write under ``--root``. Writes are serialized, and
  the in-flight one is owned until settled. Publication (``os.link``) is the commit point.
- One ``v4-forward SUMMARY recorder`` line per America/New_York day, plus a ``final`` one at
  exit.

It never places, amends or cancels an order. Nothing from ``sibyl.exchanges`` is imported (see
the module docstring), and a test pins that in a fresh interpreter. No api.weather.gov, no IEM.

Exit codes:
- 0: stopped by SIGTERM/SIGINT. THE STOP IS BOUNDED (round 3):
  - It reconciles the in-flight write, then makes one final write, all within
    ``SHUTDOWN_WRITE_DEADLINE_S`` = 35 s counted from the STOP (cancelling the tasks counts
    against it), logging a WARNING every ``SHUTDOWN_WARN_EVERY_S`` = 10 s while it waits.
  - A journal read already under way finishes in its own thread, bounded at 20 s, concurrently.
  - So the stop ends inside the unit's TimeoutStopSec = 60, with 5 s to spare (35 + 20 ≤ 55).
  - Past the deadline, it logs an ERROR naming the rows that may be lost (the in-flight batch
    and the unwritten buffer), prints the final SUMMARY, flushes stdout and stderr, and leaves
    with ``os._exit``: 1, or the stop's own code (3-7) when one had already stopped it. The
    exit is in a
    ``finally``, so a diagnostic that raises (a broken pipe) cannot skip it. A worker thread
    cannot be cancelled, and a normal exit would block joining it.
  - A PUBLISHED file is never partial: a write goes to a temp file and is linked into place
    whole. At most a stray ``.<name>.tmp`` is left behind.
- 1: a crash, a final write that failed (its rows are logged as lost), or the shutdown deadline.
  The unit restarts it after 120 s, with at most three starts an hour;
- 2: a config error (the key: fail closed);
- 3: its OWN venue 401/403/429 (REST or the WS handshake) or WS error code 9/27
  (``br.OwnVenueStop``). It wins over anything else that ended in the same wakeup. The unit's
  ``RestartPreventExitStatus`` keeps it down until tau reads the journal. The determination
  capture refuses while a recorder sits at 3, and ONLY at 3 (tau 2026-10-27).
- 4: the profile's daily byte cap (``BYTE CAP`` line; the final SUMMARY carries
  ``byte_cap=1``). Kept down like 3; the crypto unit's day-roll timer starts it again at the
  next ET day. The capture does not block on it.
- 5: a PEER stop (``br.PeerYield``): its peer recorder logged a stop (crypto's ``yield``: any
  weather stop for good; weather's ``auth_only``: crypto's own venue stop), or the capture's
  429 trip file. Kept down like 3; the capture does not block on it (the peer's own 3 already
  does; the capture refuses on its own trip file).
- 6: a partition stop (crypto): every series failed its partition check on
  ``PARTITION_STOP_AFTER`` consecutive COUNTED discoveries (its current-hour event failed, or
  no event of it passed; never a PAUSED event, never inside the Thursday 03:00-05:00 ET
  maintenance window) (``STOPPED (partition)`` line; the final
  SUMMARY carries ``partition_stop=1``). Kept down like 3; the capture does not block on it.
- 7: any other stop for good (``br.StopForGood``): more than 3 REST suspensions in an ET day,
  the re-request or reconnect limit, unreadable book journals, the roll (a change of the
  current-hour event, slot 1) or relist budget.
  Kept down like 3; the capture does not block on it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from sibyl.civil import Basis, civil_day
from sibyl.research.weather_v4 import book_recorder as br
from sibyl.research.weather_v4 import book_registry as bk
from sibyl.research.weather_v4.stations import STATIONS  # noqa: F401 (the registry pins its order)

DEFAULT_ROOT = Path("/home/sibyl/sibyl/data/v4_forward/kalshi_book")
USER_AGENT = "sibyl-research v4 KXHIGH order-book recorder (github.com/sibyl-o)"
CHANNELS = ("orderbook_delta", "trade")
CHANNEL_TYPES = frozenset({"orderbook_snapshot", "orderbook_delta", "trade"})
REST_GAP_S = 1.0
TRIP_EVERY_S = 60
FLUSH_EVERY_S = 300
DISCOVERY_EVERY_S = 3600
DISCOVERY_LIMIT = 200
QA_GAP_S = 3600 / br.QA_PER_HOUR
MAINTENANCE_WAIT_S = 300
#: A series whose verified discovery found its recorded event closing with no successor listed
#: yet (the venue's roll race, 2026-10-26) is listed again this many seconds later, at most
#: ``max_rolls_per_series_hour`` times in any sliding hour (GET only; [UNVERIFIED] how long the
#: venue's listing lags: twice in the recorder's own pages, each time at :00:30).
EARLY_REDISCOVERY_S = 60
#: The crypto recorder stops (exit 6) only when EVERY enabled series has failed its partition
#: check on this many consecutive COUNTED discoveries (at the :00:30/:30:30 cadence, at least
#: 1.5 h and two hourly events per series: a persistent geometry change, never one bad
#: listing). Second review fold (tau 2026-10-27): a discovery counts only when the series'
#: SLOT-1 (current-hour) event fails, or no event of it passes; a PAUSED event (every rung a
#: non-tradeable status) is no failure, and a discovery inside the Thursday maintenance
#: window (``br.in_maintenance``, G11) never counts. A failing event is only excluded (not
#: subscribed) and re-checked at each later discovery; the series records its passing events.
PARTITION_STOP_AFTER = 4
#: Counted from the STOP, so cancelling the tasks counts against it. With the 20 s journal bound
#: it leaves 5 s under the unit's TimeoutStopSec=60 (a test pins 35 + 20 <= 60 - 5).
SHUTDOWN_WRITE_DEADLINE_S = 35
SHUTDOWN_WARN_EVERY_S = 10
#: The connection's keepalive and frame bound: the library pings every 20 s and also answers
#: the venue's own 10 s pings.
WS_OPTIONS: dict[str, Any] = {"ping_interval": 20, "ping_timeout": 10, "max_size": 2**23}
_CONTROL_US = int(br.CONTROL_LOOKBACK.total_seconds() * 1_000_000)

JournalRead = tuple[list[tuple[int, str]], str | None]


def read_journal(unit: str, cursor: str | None, since_s: int) -> JournalRead | None:
    """A weather book's user-journal entries after ``cursor`` (on the first read, since
    ``since_s``), and the cursor to resume from; None when unreadable. It blocks for up to
    ``JOURNAL_TIMEOUT_S``, so the recorder runs it in a worker thread."""
    where = ["--after-cursor", cursor] if cursor else ["--since", f"@{since_s}"]
    cmd = ["journalctl", "--user", "-u", unit, *where, "-o", "json", "--no-pager", "-q"]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=br.JOURNAL_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    try:
        entries, last = br.journal_entries(res.stdout.splitlines())
    except (ValueError, KeyError, TypeError):
        return None
    return entries, (last if last is not None else cursor)


def read_trip_file(path: Path) -> tuple[str, str | None]:
    """A peer trip file: ``("absent", None)``, ``("unreadable (<why>)", None)`` (no permission,
    a directory at the path, undecodable bytes) or ``("read", text)``. Never raises: an
    unreadable file never trips a recorder. The recorder runs it in a worker thread."""
    try:
        return "read", path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "absent", None
    except (OSError, UnicodeDecodeError) as exc:
        return f"unreadable ({type(exc).__name__})", None


def _first_error(tasks: Iterable[asyncio.Task]) -> BaseException | None:
    """The exception to act on among finished tasks: a StopForGood always wins, and the
    recorder's OWN venue stop (3, the one the capture blocks on) wins over any other stop."""
    excs = [t.exception() for t in tasks if not t.cancelled() and t.exception() is not None]
    stops = [e for e in excs if isinstance(e, br.StopForGood)]
    own = [e for e in stops if isinstance(e, br.OwnVenueStop)]
    return (own or stops or excs or [None])[0]


class Recorder:
    def __init__(
        self,
        signer: br.Signer,
        root: Path,
        http: httpx.AsyncClient,
        *,
        connect: Callable[..., Any] = ws_connect,
        journal: Callable[[str, str | None, int], JournalRead | None] = read_journal,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Any] = asyncio.sleep,
        out: Callable[[str], None] = print,
        monotonic: Callable[[], float] = time.monotonic,
        hard_exit: Callable[[int], Any] = os._exit,
        profile: bk.RecorderProfile | None = None,
        peer_journal: Callable[[str, str | None, int], JournalRead | None] = read_journal,
        max_runtime_s: float | None = None,
        max_bytes: int | None = None,
        peer_trip_files: Iterable[Path] | None = None,
    ) -> None:
        self.signer, self.http, self.connect, self.journal = signer, http, connect, journal
        self.now, self.sleep, self.out, self.monotonic = now, sleep, out, monotonic
        self.hard_exit = hard_exit
        self.profile = profile if profile is not None else bk.load_profile("weather")
        self.label = self.profile.label
        self.peer_journal = peer_journal
        self.sink = br.ParquetSink(root)
        self.susp = br.Suspender()
        self.resubs = br.RateWindow(self.profile.max_resubscribes_per_hour)
        self.reconnects = br.RateWindow(br.MAX_RECONNECTS_PER_HOUR)
        self.tickers: dict[str, list[str]] = {}
        self.dirty: set[str] = set()  # series to (re)subscribe
        self.snap_q: dict[int, str] = {}  # sid -> series: queued gap snapshot requests
        self.orphans: set[int] = set()  # sids acked for a superseded generation
        self.gen: dict[tuple[str, str], int] = {}  # (series, channel) -> subscription generation
        self.wake: asyncio.Event | None = None  # made per connection, inside the running loop
        self.sids: dict[tuple[str, str], int] = {}
        self.pending: dict[int, tuple[str, str, int]] = {}  # cmd id -> (series, channel, gen)
        self.last_seq: dict[int, int] = {}
        self.ws: Any = None
        self.cmd_id = 0
        self.qa_pos = 0
        self.start_us = int(now().timestamp() * 1_000_000)
        self.cursor: dict[str, str | None] = dict.fromkeys(br.BOOK_UNITS)
        self.last_line_us: dict[str, int | None] = dict.fromkeys(br.BOOK_UNITS)
        self.blind: set[str] = set()
        self.unreadable = 0
        self.stats: Counter[str] = Counter()
        self.stats_day: date = civil_day(now(), Basis.KALSHI_ET)
        self.root = root
        # G8: the bytes ALREADY on disk for this root and ET day (a restart, or the other
        # process of the day), so the daily cap is per day, not per process. Capped profiles
        # only: the weather profile (no cap) never scans.
        self.day_bytes_seed = self._seed_day_bytes()
        self._last_rest: float | None = None
        self.inflight: tuple[asyncio.Future[Any], list[dict]] | None = None  # the owned write
        self._locks: dict[str, tuple[Any, asyncio.Lock]] = {}
        # ── the verified (crypto) profile; unused by the weather profile ──
        self.ladders: dict[str, dict[str, tuple[tuple[str, ...], dict[str, dict]]]] = {}
        self.events_of: dict[str, set[str]] = {}
        #: series whose last COUNTED discovery failed (``partition_failed``); ``partition_fails``
        #: counts each one's consecutive counted failures (a failing event is excluded and
        #: re-checked at each later discovery; the series keeps its passing events)
        self.stopped_series: set[str] = set()
        self.partition_fails: dict[str, int] = {}
        #: per series, (slot 1, slot 2+) at its last discovery (``count_slots``): a ROLL is a
        #: change of slot 1 only (second review fold, finding A)
        self.slots: dict[str, tuple[str | None, tuple[str, ...]]] = {}
        #: per series, its chosen PAUSED events and (rungs, statuses): logged once per change
        self.paused_of: dict[str, dict[str, tuple[int, tuple[str, ...]]]] = {}
        #: series whose recorded event closed with no successor listed yet (early re-discovery)
        self.awaiting_roll: set[str] = set()
        self.early_at: dict[str, deque[datetime]] = {}
        # per series, two windows (review 3): a roll (slot 1, the current-hour event, changed)
        # and a relist (rungs changed inside a kept event) have separate budgets, so a normal
        # :00:30 roll plus a :30:30 relist never counts as a third change; a slot-2 change has
        # none (``count_slots``)
        self.rolls: dict[str, br.RateWindow] = {}
        self.relists: dict[str, br.RateWindow] = {}
        self.qa_queue: deque[str] = deque()
        self.qa_planned: set[tuple[str, str]] = set()
        self.flush_now = asyncio.Event()
        # ── the cross-tripwire (G7) ──
        self.peer_cursor: dict[str, str | None] = dict.fromkeys(self.profile.peer_units)
        self.peer_blind: set[str] = set()
        self.peer_unreadable = 0  # run total; logged on transitions, not in the SUMMARY
        self.peer_yield = self.profile.peer_policy == "yield"
        #: ``yield`` only: REST is held until this instant (the peer's last suspend/extend line
        #: plus the peer's own 30-min quiet), or until the peer logs its resume.
        self.peer_hold_until: datetime | None = None
        #: the hold state last LOGGED (a hold also ends by time alone, between two checks)
        self.peer_held_logged = False
        # ── the peer trip files (#2706; default: the profile's) ──
        self.peer_trip_files: tuple[Path, ...] = (
            self.profile.peer_trip_files if peer_trip_files is None else tuple(peer_trip_files)
        )
        #: each file's state last LOGGED ("absent" is the quiet start)
        self.trip_state: dict[Path, str] = dict.fromkeys(self.peer_trip_files, "absent")
        # ── probe mode and run totals (never reset at the ET day; not recorded) ──
        self.max_runtime_s, self.max_bytes = max_runtime_s, max_bytes
        self.probe = max_runtime_s is not None or max_bytes is not None
        self.probe_end: str | None = None
        self.per_ticker: Counter[str] = Counter()
        self.total_frames = self.total_bytes = self.total_rest = self.total_relists = 0
        self.t_start = monotonic()
        self._stop: asyncio.Event | None = None

    # ── bookkeeping ──────────────────────────────────────────────────────────────────

    def event(self, what: str) -> None:
        what = br.encodable(what)  # venue text may carry a lone surrogate
        self.out(f"{self.label} recorder: {what}")
        self.sink.add(recv_ns=time.time_ns(), kind="event", type="event", raw=what.encode())

    def _lock(self, name: str) -> asyncio.Lock:
        """A lock bound to the running loop (an asyncio.Lock binds to its first loop)."""
        loop = asyncio.get_running_loop()
        held = self._locks.get(name)
        if held is None or held[0] is not loop:
            held = (loop, asyncio.Lock())
            self._locks[name] = held
        return held[1]

    def transition(self, change: str | None, why: str) -> None:
        if change is None:
            return
        self.stats[f"rest_{change}"] += 1
        self.event(f"REST {change} ({why}); suspensions today {self.susp.today}")
        if change == "stop":
            raise br.StopForGood(f"more than {br.MAX_SUSPENSIONS_PER_DAY} REST suspensions today")

    def roll_day(self) -> None:
        today = civil_day(self.now(), Basis.KALSHI_ET)
        if today != self.stats_day:
            self.out(self.summary())
            self.stats, self.stats_day = Counter(), today
            self.day_bytes_seed = self._seed_day_bytes()

    def _seed_day_bytes(self) -> int:
        if self.profile.daily_byte_cap <= 0:
            return 0
        return br.day_bytes_on_disk(self.root, self.stats_day)

    def summary(self, final: bool = False) -> str:
        s: dict[str, object] = {
            k: 0 for k in ("files", "bytes", "trip_blind", "subscribe_rejected")
        }
        s.update(self.stats)  # files and bytes are this ET day's
        s.update(
            tickers=sum(len(v) for v in self.tickers.values()),
            rest_state="suspended"
            if self.susp.suspended
            else ("peer_held" if self.peer_held else "active"),
        )
        return br.summary_line(self.stats_day, s, final=final, label=self.label)

    def count_rerequest(self, why: str) -> None:
        """One re-request (a gap snapshot, a terminal-code resubscribe, a rejected subscribe's
        retry) into the hourly window: more than ``MAX_RESUBSCRIBES_PER_HOUR`` stops for good."""
        self.stats["rerequests"] += 1
        if self.resubs.add(self.now()):
            raise br.StopForGood(
                f"more than {self.profile.max_resubscribes_per_hour} resubscribes or snapshot "
                f"requests in an hour ({why})"
            )

    # ── REST (GET only, allowlisted, paced, suspendable) ─────────────────────────────

    @property
    def peer_held(self) -> bool:
        """``yield`` only: the peer's REST is suspended, so this recorder's REST waits too."""
        return self.peer_hold_until is not None and self.now() < self.peer_hold_until

    @property
    def rest_allowed(self) -> bool:
        return self.susp.rest_allowed and not self.peer_held

    async def rest_get(
        self, path: str, params: dict[str, Any] | None = None
    ) -> tuple[bytes, Any] | None:
        """(the body's bytes as received, its JSON), or None: suspended, or any failure that is
        not a stop (logged)."""
        br.check_request("GET", path)
        async with self._lock("rest"):  # ONE admission: discovery and QA never interleave
            if not self.rest_allowed:
                self.stats["rest_skipped"] += 1
                return None
            if self._last_rest is not None:
                gap = REST_GAP_S - (self.monotonic() - self._last_rest)
                if gap > 0:
                    await self.sleep(gap)
                if not self.rest_allowed:  # a suspension may have begun during the wait
                    self.stats["rest_skipped"] += 1
                    return None
            self._last_rest = self.monotonic()
            self.stats["rest_calls"] += 1
            self.total_rest += 1
            try:
                r = await self.http.get(
                    br.REST_BASE + path,
                    params=params,
                    headers=self.signer.headers("GET", path),
                    timeout=30,
                )
            except httpx.HTTPError as exc:
                self.stats["rest_network_errors"] += 1
                self.event(f"REST network error {type(exc).__name__} on {path}")
                return None
        kind = br.classify_status(r.status_code)
        if kind == "stop":
            raise br.OwnVenueStop(f"own REST {r.status_code} on {path}")
        if kind == "venue":
            self.stats["rest_5xx"] += 1
            self.transition(self.susp.observe(self.now(), 1), f"own REST {r.status_code}")
            return None
        if kind == "other":
            self.stats["rest_other"] += 1
            self.event(f"REST {r.status_code} on {path}")
            return None
        try:
            return r.content, r.json()
        except ValueError:
            self.stats["rest_bad_body"] += 1
            self.event(f"REST 200 with a non-JSON body on {path}: skipped")
            return None

    async def discover(self) -> None:
        if self.profile.discovery == "verified":
            await self.discover_verified()
        else:
            await self.discover_legacy()

    async def discover_legacy(self) -> None:
        """The weather recorder's discovery: one page of ``DISCOVERY_LIMIT`` per series. Its
        series are the registry's, in ``STATIONS`` order.

        #2719 (the crypto roll race, #2722): just after a close the venue's ``status=open``
        listing still returns the just-closed event's rungs (``closed``, close_time past). So:
        - each page is stored raw (``markets_page``, as ``fetch_listing`` stores it), before it
          is read, so what the venue listed is diagnosable afterwards;
        - only rungs ``bk.tradeable`` at the discovery instant are kept (status ``active`` and
          close_time strictly after the instant; a malformed field fails that rung closed). The
          dropped rungs are one event line per series and discovery (count and reasons);
        - the ``markets`` tickers row holds the FILTERED list, which is also what is subscribed.
          A series whose every listed rung is dropped records nothing until a later discovery
          lists a tradeable rung (as the crypto path records nothing of a closed or paused
          series; an empty listing already did this). A malformed BODY leaves the cached
          tickers."""
        for st in self.profile.enabled_series:
            params = {"series_ticker": st.series, "status": "open", "limit": DISCOVERY_LIMIT}
            got = await self.rest_get(br.MARKETS_PATH, params)
            if got is None:
                continue
            content, data = got
            self.sink.add(
                recv_ns=time.time_ns(), kind="discovery", type="markets_page", ticker=st.series,
                raw=content,
            )  # fmt: skip
            markets = data.get("markets") if isinstance(data, dict) else None
            if not isinstance(markets, list) or not all(
                isinstance(m, dict) and isinstance(m.get("ticker"), str) for m in markets
            ):
                self.stats["rest_bad_body"] += 1
                self.event(f"discovery for {st.series}: a malformed list or a market without a "
                           "ticker; the cached tickers stand")  # fmt: skip
                continue
            if data.get("cursor") and len(markets) >= DISCOVERY_LIMIT:
                self.event(f"discovery truncated for {st.series}")
            at = self.now()
            kept = [m for m in markets if bk.tradeable(m, at)]
            if len(kept) < len(markets):
                self.log_untradeable(st.series, markets, kept, at)
            ticks = sorted(m["ticker"] for m in kept)
            self.sink.add(
                recv_ns=time.time_ns(), kind="discovery", type="markets", ticker=st.series,
                raw=json.dumps(ticks).encode(),
            )  # fmt: skip
            self.stats["discoveries"] += 1
            if ticks != self.tickers.get(st.series):
                self.tickers[st.series] = ticks
                self.stats["discovery_changes"] += 1  # bounded by discovery itself: not windowed
                self.mark_dirty(st.series)

    def log_untradeable(
        self, series: str, markets: list[dict], kept: list[dict], at: datetime
    ) -> None:
        """ONE line per series and discovery for the rungs ``bk.tradeable`` dropped (never one
        per rung), with the count and why: a non-tradeable status, a close_time at or before
        the instant, or a close_time that is missing or unparsable (counted malformed)."""
        why: Counter[str] = Counter()
        malformed = 0
        kept_ids = {id(m) for m in kept}
        for m in markets:
            if id(m) in kept_ids:
                continue
            status = m.get("status")
            close = bk.close_instant(m.get("close_time"))
            if not isinstance(status, str):
                malformed += 1
                why[f"status {type(status).__name__}"] += 1
            elif status not in bk.TRADEABLE_STATUSES:
                why[f"status {status!r}"] += 1
            elif close is None:
                malformed += 1
                why["close_time missing or unparsable"] += 1
            else:
                why["close_time at or before the discovery instant"] += 1
        n = len(markets) - len(kept)
        self.stats["rungs_not_open"] += n
        if malformed:
            self.stats["rungs_malformed"] += malformed
        reasons = ", ".join(f"{k} x{v}" for k, v in sorted(why.items()))
        tail = (
            "; the series records nothing until a later discovery lists a tradeable rung"
            if not kept
            else ""
        )
        self.event(
            f"discovery for {series}: dropped {n} of {len(markets)} rungs not tradeable at "
            f"{at.isoformat()} ({reasons}); not subscribed{tail}"
        )

    # ── verified discovery (the crypto profile; scope G2, G3) ────────────────────────────

    def _partial(self, series: str, why: str) -> None:
        self.stats["discovery_partial"] += 1
        self.event(
            f"discovery PARTIAL for {series}: {why}; the ladder is NOT subscribed (fail closed), "
            "the last whole ladder stands"
        )

    async def fetch_listing(self, series: str) -> list[dict] | None:
        """Every open market of ``series``, paged on ``cursor`` up to ``max_pages``. Each page is
        stored raw (``markets_page``). None when the listing is PARTIAL: a page failed or was
        malformed, or the venue still had a cursor at the page bound."""
        markets: list[dict] = []
        cursor: str | None = None
        for page in range(1, self.profile.max_pages + 1):
            params: dict[str, Any] = {
                "series_ticker": series, "status": "open", "limit": self.profile.page_limit,
            }  # fmt: skip
            if cursor:
                params["cursor"] = cursor
            got = await self.rest_get(br.MARKETS_PATH, params)
            if got is None:
                self._partial(series, f"page {page} failed")
                return None
            content, data = got
            self.sink.add(
                recv_ns=time.time_ns(), kind="discovery", type="markets_page", ticker=series,
                raw=content,
            )  # fmt: skip
            rows = data.get("markets") if isinstance(data, dict) else None
            nxt = data.get("cursor") if isinstance(data, dict) else None
            if (
                not isinstance(rows, list)
                or not all(isinstance(m, dict) for m in rows)
                or not (nxt is None or isinstance(nxt, str))
            ):
                self.stats["rest_bad_body"] += 1
                self._partial(series, f"page {page} malformed")
                return None
            markets.extend(rows)
            if not nxt:
                return markets
            cursor = nxt
        self._partial(
            series, f"the venue still had a cursor after {self.profile.max_pages} pages "
            f"({len(markets)} markets)",
        )  # fmt: skip
        return None

    def partition_failed(
        self, series: str, failed: list[bk.PartitionResult], counted: bool, why: str
    ) -> None:
        """Second review fold (tau 2026-10-27, finding B): a failed partition check is PER EVENT.
        Each failed event is EXCLUDED (never subscribed, never a fix-up; the series keeps
        recording its passing events), logged loudly every time, and checked again at the next
        discovery. The series' consecutive count advances only when ``counted`` (its slot-1
        event failed, or no event of it passed; never inside the maintenance window). When EVERY
        enabled series has a count of ``PARTITION_STOP_AFTER``, the recorder stops
        (``PartitionStop``, exit 6)."""
        if counted:
            self.stopped_series.add(series)
            n = self.partition_fails[series] = self.partition_fails.get(series, 0) + 1
            self.stats["series_stopped"] += 1
            why = (
                f"counted toward the partition stop ({n} in a row; the recorder stops when every "
                f"series has failed {PARTITION_STOP_AFTER} in a row)"
            )
        for res in failed:
            self.stats["events_failed"] += 1
            self.event(
                f"PARTITION FAILED {res.event_ticker}: {res.reason}. Not subscribed, re-checked "
                f"at the next discovery; {series}: {why}"
            )
        if counted and all(
            self.partition_fails.get(s.series, 0) >= PARTITION_STOP_AFTER
            for s in self.profile.enabled_series
        ):
            self.stats["partition_stop"] = 1  # the final SUMMARY names the cause
            raise br.PartitionStop(
                f"every series failed its partition check {PARTITION_STOP_AFTER} discoveries "
                "in a row"
            )

    def log_paused(
        self, series: str, paused: dict[str, tuple[str, ...]], events: dict[str, list[dict]]
    ) -> None:
        """Ruling (1): a chosen event whose EVERY rung has a non-tradeable status, with no
        closing evidence (``bk.paused_statuses``), is skipped and is no partition failure.
        Logged once per state change (``PAUSED``, then ``PAUSE ENDED``), not every discovery."""
        was = self.paused_of.get(series, {})
        now = {e: (len(events[e]), st) for e, st in paused.items()}
        for e, (n, st) in sorted(now.items()):
            if was.get(e) != (n, st):
                self.stats["events_paused"] += 1
                self.event(
                    f"PAUSED {e}: all {n} rungs {list(st)}; not checked, not subscribed, not a "
                    "partition failure"
                )
        for e in sorted(set(was) - set(now)):
            self.event(f"PAUSE ENDED {e}: no longer a uniform pause")
        self.paused_of[series] = now

    def count_slots(self, series: str, slot1: str | None, slot2: tuple[str, ...]) -> None:
        """Second review fold (tau 2026-10-27, finding A): a ladder ROLL is a change of SLOT 1
        (the current-hour event) only, windowed against ``max_rolls_per_series_hour``. Slot 1
        emptying (the hourly closed, its successor not listed yet) is an expiry, not a roll:
        the successor's arrival is the one roll of that close. A slot-2 change (the next 17:00
        ET daily listed a day ahead, the weekly) is logged ``SLOT2 CHANGE`` and has NO budget:
        it happens only at a discovery, and a series has at most 2 aligned discoveries plus
        ``max_rolls_per_series_hour`` early ones in any hour, so it is bounded by the discovery
        cadence (a budget of 4 could never trip; a lower one would re-create finding A's false
        stop). The first listing after a start is neither."""
        prev = self.slots.get(series)
        self.slots[series] = (slot1, slot2)
        if prev is None:
            return
        p1, p2 = prev
        if slot1 != p1:
            if slot1 is None:
                self.stats["ladder_expiries"] += 1
                self.event(f"LADDER EXPIRY: {series}: {p1} closed; no successor listed yet")
            else:
                self.stats["ladder_rolls"] += 1
                self.windowed(self.rolls, series, self.profile.max_rolls_per_series_hour,
                              "ladder rolls")  # fmt: skip
        if slot2 != p2:
            self.stats["slot2_changes"] += 1
            self.event(
                f"SLOT2 CHANGE {series}: {', '.join(p2) or 'none'} -> {', '.join(slot2) or 'none'}"
            )

    def plan_qa(self, ladders: dict[str, tuple[tuple[str, ...], dict[str, dict]]]) -> None:
        """Queue the touch sample (G6) of each event once per ET hour."""
        hour = self.now().astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%dT%H")
        self.qa_planned = {k for k in self.qa_planned if k[1] == hour}
        for ev, (order, by_ticker) in ladders.items():
            if (ev, hour) in self.qa_planned:
                continue
            self.qa_planned.add((ev, hour))
            self.qa_queue.extend(bk.touch_sample(order, by_ticker))

    async def discover_verified(self, only: Iterable[str] | None = None) -> None:
        """Verified discovery of every enabled series (or of ``only``: an early re-discovery).

        THE ROLL RACE (2026-10-26, the recorder's own pages): just after an hourly close the
        venue's ``status=open`` listing can still return part of the just-closed event (each
        rung ``status: "closed"``, ``close_time`` past) while the next hour's event is not
        listed yet. So, from the venue's own fields at the discovery instant:
        - a rung is recorded only when ``bk.tradeable`` (status ``active`` and close_time
          strictly after the instant); an event with a non-tradeable rung AND evidence it is
          closing (a closing status or a passed close_time: wholly closed, or MIXED) is logged
          once per discovery, never partition-checked, never subscribed; a non-tradeable rung
          with no such evidence FAILS the check (``bk.check_event``, review fold F2);
        - the ladder is cadence SLOTS (``bk.chosen_events``, review fold F1): the current
          hour's event, then the next earliest. An hourly the venue has not listed yet leaves
          its slot EMPTY (the far weekly never stands in for it, with or without closed rungs
          in the listing, with or without a prior ladder), and the series is re-listed early
          (``awaiting_roll``);
        - a ROLL is a change of slot 1 only (second fold, finding A; ``count_slots``): slot 1
          emptying is an expiry, the successor's arrival is the one roll of that close, and a
          slot-2 change is logged, never a roll;
        - a chosen event whose every rung has a non-tradeable status (a uniform PAUSE, no
          closing evidence) is skipped, logged once per change, never a failure (second fold,
          ruling 1; ``log_paused``).
        A genuine gap among tradeable rungs, or a PARTIAL non-tradeable ladder, still fails the
        check: per EVENT (``partition_failed``; second fold, finding B): the failing event is
        excluded, the series records its passing events, and the series' count toward the
        partition stop advances only when its slot-1 event failed (or none passed), never
        inside the Thursday maintenance window (``br.in_maintenance``, G11; ruling 2)."""
        want = None if only is None else set(only)
        for spec in self.profile.enabled_series:
            if want is not None and spec.series not in want:
                continue
            markets = await self.fetch_listing(spec.series)
            if markets is None:
                continue
            at = self.now()
            self.stats["discoveries"] += 1
            events, not_open = bk.open_events(markets, at)
            for ev, no in sorted(not_open.items()):
                self.stats["rungs_not_open"] += no.dropped
                if no.mixed:
                    self.stats["events_mixed"] += 1
                    self.event(
                        f"discovery: {no.dropped} of {no.listed} rungs of {ev} are closed or past "
                        f"close_time (statuses {list(no.statuses)}): the event is closing (MIXED); "
                        "not checked, not subscribed"
                    )
                else:
                    self.event(
                        f"discovery: {no.dropped} rungs of {ev} are closed or past close_time "
                        f"(statuses {list(no.statuses)}); not checked, not subscribed"
                    )
            prev = self.ladders.get(spec.series, {})
            chosen, awaiting = bk.chosen_events(events, at, spec)
            if awaiting:
                self.awaiting_roll.add(spec.series)
            else:
                self.awaiting_roll.discard(spec.series)
            slot1 = chosen[0] if chosen and not awaiting else None
            slot2 = tuple(chosen[1:] if slot1 is not None else chosen)
            paused = {e: st for e in chosen if (st := bk.paused_statuses(events[e])) is not None}
            self.log_paused(spec.series, paused, events)
            results = [
                bk.check_event(e, events[e], spec.strike_tick, at)
                for e in chosen
                if e not in paused
            ]
            for res in results:
                self.sink.add(
                    recv_ns=time.time_ns(), kind="discovery", type="partition_check",
                    ticker=res.event_ticker,
                    raw=json.dumps({"series": spec.series, "event_ticker": res.event_ticker,
                                    "ok": res.ok, "reason": res.reason,
                                    "tickers": list(res.tickers)}).encode(),
                )  # fmt: skip
            self.count_slots(spec.series, slot1, slot2)
            good = [res for res in results if res.ok]
            bad = [res for res in results if not res.ok]
            slot1_bad = any(res.event_ticker == slot1 for res in bad)
            if bad:
                maint = br.in_maintenance(at)
                counted = not maint and (slot1_bad or not good)
                why = (
                    "not counted toward the partition stop (inside the Thursday 03:00-05:00 ET "
                    "maintenance window)"
                    if maint
                    else "not counted toward the partition stop (not the current-hour event; "
                    f"records {sorted(res.event_ticker for res in good)})"
                )
                self.partition_failed(spec.series, bad, counted, why)
            if good and not slot1_bad:
                if spec.series in self.stopped_series or self.partition_fails.get(spec.series):
                    self.event(
                        f"PARTITION OK: {spec.series} passes again after "
                        f"{self.partition_fails.get(spec.series, 0)} failed discoveries; "
                        "recorded again"
                    )
                self.stopped_series.discard(spec.series)
                self.partition_fails[spec.series] = 0
            if not good and (bad or paused):  # nothing of it passes: record nothing
                self.ladders.pop(spec.series, None)
                self.events_of.pop(spec.series, None)
                if self.tickers.pop(spec.series, None) is not None:
                    self.mark_dirty(spec.series)  # the pump unsubscribes it, subscribes nothing
                continue
            ladders = {
                res.event_ticker: (res.tickers, {m["ticker"]: m for m in events[res.event_ticker]})
                for res in good
            }
            self.ladders[spec.series] = ladders
            self.plan_qa(ladders)
            ticks = sorted(t for res in good for t in res.tickers)
            old = self.tickers.get(spec.series)
            if ticks == old:
                continue
            self.stats["discovery_changes"] += 1
            # rungs changed inside the SAME subscribed events: relists (rolls are slot 1's,
            # ``count_slots``; an event entering or leaving on a check or a pause is neither).
            # The first listing after a start is not a ladder CHANGE: never counted
            if old is not None and set(ladders) == self.events_of.get(spec.series, set()):
                self.count_relists(spec.series, prev, ladders)
            self.events_of[spec.series] = set(ladders)
            self.tickers[spec.series] = ticks
            self.mark_dirty(spec.series)

    def early_rediscovery(self, now: datetime) -> set[str]:
        """The ``awaiting_roll`` series that still have early re-discovery budget in the sliding
        hour (``max_rolls_per_series_hour``; 0 = none), each one's attempt counted now."""
        out: set[str] = set()
        limit = self.profile.max_rolls_per_series_hour
        for series in sorted(self.awaiting_roll):
            q = self.early_at.setdefault(series, deque())
            while q and now - q[0] > timedelta(hours=1):
                q.popleft()
            if len(q) < limit:
                q.append(now)
                out.add(series)
        return out

    def windowed(
        self, windows: dict[str, br.RateWindow], series: str, limit: int, what: str
    ) -> None:
        """One more ``what`` of ``series`` in its sliding hour; over ``limit`` stops for good.
        A limit of 0 is not windowed."""
        if limit and windows.setdefault(series, br.RateWindow(limit)).add(self.now()):
            raise br.StopForGood(f"more than {limit} {what} of {series} in an hour")

    def count_relists(self, series: str, prev: dict, ladders: dict) -> None:
        """Same events, other rungs: each kept event whose rungs changed is ONE relist, logged
        (series, event, the rung diff) so the probe measures the venue's real rate
        ([UNVERIFIED] venue behaviour), and windowed against its own budget."""
        for ev in sorted(ladders):
            was, new = set(prev.get(ev, ((), {}))[0]), set(ladders[ev][0])
            if was == new:
                continue
            added, removed = len(new - was), len(was - new)
            self.stats["rung_relists"] += 1
            self.total_relists += 1
            self.event(
                f"RUNG RELIST: {series} {ev}: rung diff {added + removed} (+{added} -{removed})"
            )
            self.windowed(self.relists, series, self.profile.max_relists_per_series_hour,
                          "rung relists")  # fmt: skip

    async def discovery_loop(self) -> None:
        """hourly_et cadence (G4): discover now, then at each :00:30 and :30:30. A series left
        ``awaiting_roll`` (its event closed, the successor not listed yet) is listed again
        alone ``EARLY_REDISCOVERY_S`` later, within its budget (``early_rediscovery``), when
        that comes before the next aligned instant."""
        only: set[str] = set()
        while True:
            if only:
                await self.discover_verified(only)
            else:
                await self.discover()
            now = self.now()
            due = bk.next_aligned(now)
            early = now + timedelta(seconds=EARLY_REDISCOVERY_S)
            only = self.early_rediscovery(now) if early < due and self.awaiting_roll else set()
            await self.sleep(((early if only else due) - now).total_seconds())

    async def qa_loop(self) -> None:
        """ONE continuous rotation: a GET every ``QA_GAP_S`` (120 s), i.e. 30 an hour. The touch
        profile samples instead (``qa_touch_loop``), at the same pace."""
        if self.profile.qa == "touch":
            await self.qa_touch_loop()
            return
        while True:
            everything = sorted(t for v in self.tickers.values() for t in v)
            ticker, self.qa_pos = br.qa_next(everything, self.qa_pos)
            if ticker is not None:
                await self.qa_one(ticker)
            await self.sleep(QA_GAP_S)

    async def qa_touch_loop(self) -> None:
        """The touch sample (G6), one GET every ``QA_GAP_S`` (30 an hour at most)."""
        while True:
            if self.qa_queue:
                await self.qa_one(self.qa_queue.popleft())
            await self.sleep(QA_GAP_S)

    async def qa_one(self, ticker: str) -> None:
        try:
            path = br.orderbook_path(ticker)
        except br.RefusedRequest as exc:
            self.event(f"QA skipped {ticker!r}: {exc}")
            return
        got = await self.rest_get(path)
        if got is None:
            return
        content, data = got
        parsed: dict[str, Any] = {}
        error = None
        try:
            parsed = br.parse_rest_orderbook(data)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            self.stats["qa_parse_errors"] += 1
        self.sink.add(
            recv_ns=time.time_ns(), kind="qa", type="orderbook", ticker=ticker, raw=content,
            price_convention=br.CONV_QA, parse_error=error, **parsed,
        )  # fmt: skip
        self.stats["qa_snapshots"] += 1

    # ── WebSocket (subscribe / unsubscribe / update_subscription get_snapshot only) ──────

    def wake_pump(self) -> None:
        if self.wake is not None:
            self.wake.set()

    def mark_dirty(self, series: str) -> None:
        """Ask the pump to (re)subscribe ``series``."""
        self.dirty.add(series)
        self.wake_pump()

    async def drain(self) -> None:
        """Send every queued command, orphans first. ONLY the WebSocket task runs this; the
        frame reader and discovery mark and enqueue."""
        while self.ws is not None and (self.orphans or self.snap_q or self.dirty):
            if self.orphans:
                sid = min(self.orphans)
                self.orphans.discard(sid)
                await self.send("unsubscribe", sids=[sid])
            elif self.snap_q:
                sid = min(self.snap_q)
                series = self.snap_q.pop(sid)
                ticks = self.tickers.get(series) or []
                if ticks and self.sids.get((series, "orderbook_delta")) == sid:
                    await self.send(
                        "update_subscription", sids=[sid], market_tickers=ticks,
                        action="get_snapshot",
                    )  # fmt: skip
            else:
                series = min(self.dirty)
                self.dirty.discard(series)
                await self.resubscribe(series)

    async def send(
        self, cmd: str, *, pending: tuple[str, str, int] | None = None, **params: Any
    ) -> None:
        if self.ws is None:
            return
        self.cmd_id += 1
        text = br.ws_command(self.cmd_id, cmd, **params)
        if pending is not None:  # written BEFORE the send, so an ack can never miss it
            self.pending[self.cmd_id] = pending
        self.stats["ws_commands"] += 1
        await self.ws.send(text)

    async def subscribe(self, series: str) -> None:
        ticks = self.tickers.get(series) or []
        if self.ws is None or not ticks:  # never market_tickers: []
            return
        for ch in CHANNELS:
            mine = (series, ch, self.gen.get((series, ch), 0))
            if ch == "orderbook_delta":  # pinned on EVERY orderbook subscribe (br.USE_YES_PRICE)
                await self.send(
                    "subscribe", pending=mine, channels=[ch], market_tickers=ticks,
                    use_yes_price=br.USE_YES_PRICE,
                )  # fmt: skip
            else:
                await self.send("subscribe", pending=mine, channels=[ch], market_tickers=ticks)

    async def unsubscribe(self, series: str) -> None:
        for ch in CHANNELS:  # an ack still in flight for this series is now superseded
            self.gen[(series, ch)] = self.gen.get((series, ch), 0) + 1
        sids = [self.sids.pop((series, ch)) for ch in CHANNELS if (series, ch) in self.sids]
        for sid in sids:
            self.last_seq.pop(sid, None)
            self.snap_q.pop(sid, None)
        if sids:
            await self.send("unsubscribe", sids=sids)

    async def resubscribe(self, series: str) -> None:
        await self.unsubscribe(series)
        await self.subscribe(series)

    def series_of(self, sid: int | None) -> tuple[str, str] | None:
        return next((key for key, x in self.sids.items() if x == sid), None)

    def current(self, mine: tuple[str, str, int]) -> bool:
        series, ch, g = mine
        return g == self.gen.get((series, ch), 0)

    def check_seq(self, typ: object, sid: int | None, seq: int | None) -> None:
        """The venue's per-sid sequence, on EVERY frame that carries a tracked sid and an int
        seq (subscribed, ok, error, snapshot, delta, trade). A gap moves the baseline to the new
        seq and queues one snapshot request for the pump."""
        key = self.series_of(sid) if sid is not None and seq is not None else None
        if key is None or sid is None or seq is None:
            return
        last = self.last_seq.get(sid)
        if last is None or seq == last + 1:
            self.last_seq[sid] = seq
            return
        if seq <= last:
            self.stats["seq_stale"] += 1
            self.event(f"stale seq on sid {sid} ({key}): {seq} after {last}")
            return
        self.last_seq[sid] = seq
        if key[1] != "orderbook_delta":  # a trade gap cannot be re-snapshotted: counted only
            self.stats["trade_seq_gaps"] += 1
            self.event(f"trade sequence gap on sid {sid} ({key}): {last} -> {seq}")
            return
        self.stats["seq_gaps"] += 1
        self.event(f"sequence gap on sid {sid} ({key}): {last} -> {seq} ({typ})")
        self.count_rerequest(f"gap on sid {sid}")
        self.snap_q[sid] = key[0]
        self.wake_pump()

    async def handle(self, raw: str | bytes) -> None:
        """Record one frame and act on it. It sends nothing: it marks and enqueues for the
        pump. A buffer at the profile's ``flush_rows`` wakes the flush (G8)."""
        try:
            await self._handle(raw)
        finally:
            self.total_frames += 1
            if self.profile.flush_rows and len(self.sink.rows) >= self.profile.flush_rows:
                self.flush_now.set()

    async def _handle(self, raw: str | bytes) -> None:
        frame = raw.encode() if isinstance(raw, str) else raw  # stored exactly as received
        recv_ns = time.time_ns()
        try:
            data = json.loads(frame)
        except (ValueError, RecursionError) as exc:  # nested too deep is malformed, too
            self.stats["ws_unparseable"] += 1
            self.sink.add(recv_ns=recv_ns, kind="ws", raw=frame, parse_error=type(exc).__name__)
            return
        if not isinstance(data, dict):  # a JSON null or list: recorded, never fatal
            self.stats["ws_unparseable"] += 1
            self.sink.add(
                recv_ns=recv_ns, kind="ws", raw=frame,
                parse_error=f"the frame is a JSON {type(data).__name__}",
            )  # fmt: skip
            return
        typ = data.get("type")
        sid, seq, cid = (br.as_int64(data.get(k)) for k in ("sid", "seq", "id"))
        errors = [
            f"{k} is not an int64: {br.encodable(str(data.get(k)))[:40]!r}"
            for k, v in (("sid", sid), ("seq", seq), ("id", cid))
            if v is None and data.get(k) is not None
        ]
        got_msg = data.get("msg")
        msg: dict[str, Any] = got_msg if isinstance(got_msg, dict) else {}
        parsed: dict[str, Any] = {}
        if "msg" in data and not isinstance(got_msg, dict):  # on ANY frame; null included
            errors.append(
                "msg is null" if got_msg is None else f"msg is a {type(got_msg).__name__}"
            )
            self.stats["ws_parse_errors"] += 1
        else:
            try:
                parsed = br.parse_frame(data)
            except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                self.stats["ws_parse_errors"] += 1
        orderbook = typ in ("orderbook_snapshot", "orderbook_delta")
        convention = br.CONV_WS_BOOK if orderbook else br.CONV_TRADE if typ == "trade" else None
        self.sink.add(
            recv_ns=recv_ns, kind="ws", type=typ, sid=sid, seq=seq, raw=frame,
            use_yes_price=br.USE_YES_PRICE if orderbook else None,
            price_convention=convention, parse_error="; ".join(errors) or None, **parsed,
        )  # fmt: skip
        known = isinstance(typ, str) and typ in br.KNOWN_TYPES  # never a venue-made stats key
        if self.probe and isinstance(parsed.get("ticker"), str) and typ in CHANNEL_TYPES:
            self.per_ticker[parsed["ticker"]] += 1
        self.stats[f"ws_{typ}" if known else "ws_other"] += 1
        code = br.as_int64(msg.get("code")) if typ == "error" else None
        if code in br.WS_STOP_CODES:  # BEFORE any sequence repair: our own limit or auth
            self.event(f"WS error frame code={code} msg={str(msg.get('msg'))[:200]!r} sid={sid}")
            raise br.OwnVenueStop(f"own WS error code {code}: {br.encodable(str(msg.get('msg')))}")
        if typ == "subscribed":
            mine = self.pending.pop(cid, None) if cid is not None else None
            new_sid = br.as_int64(msg.get("sid"))
            new_sid = sid if new_sid is None else new_sid
            if mine is not None and new_sid is not None:
                if self.current(mine):
                    self.sids[(mine[0], mine[1])] = new_sid
                else:  # acked after its subscription was superseded: unsubscribe it
                    self.stats["obsolete_acks"] += 1
                    self.event(f"obsolete ack for {mine[:2]} (sid {new_sid}): unsubscribing it")
                    self.orphans.add(new_sid)
                    self.wake_pump()
            self.check_seq(typ, sid, seq)  # after the ack is registered
            return
        self.check_seq(typ, sid, seq)
        if typ != "error":
            return
        self.event(
            f"WS error frame code={code} msg={str(msg.get('msg'))[:200]!r} sid={sid} id={cid}"
        )
        rejected = self.pending.pop(cid, None) if cid is not None else None
        if rejected is not None:
            if not self.current(rejected):  # superseded already: nothing to retry
                self.stats["obsolete_rejections"] += 1
                return
            self.stats["subscribe_rejected"] += 1
            self.event(f"subscribe {rejected[:2]} rejected (code {code}): retrying")
            self.count_rerequest(f"subscribe {rejected[:2]} rejected")
            self.mark_dirty(rejected[0])
            return
        key = self.series_of(sid)
        if code in br.WS_TERMINAL_CODES and key is not None:
            self.stats["terminal_resubscribes"] += 1
            self.count_rerequest(f"terminal code {code} on sid {sid}")
            self.mark_dirty(key[0])

    async def read_frames(self, ws: Any) -> None:
        while True:
            await self.handle(await ws.recv(decode=False))

    async def pump(self) -> None:
        while True:
            assert self.wake is not None
            await self.wake.wait()
            self.wake.clear()
            await self.drain()

    async def session(self, ws: Any) -> None:
        """One connection: subscribe everything, then read frames while the pump sends what
        the reader and discovery queue. Whichever of the two ends first ends the session."""
        self.ws = ws
        self.sids.clear()
        self.pending.clear()
        self.last_seq.clear()
        self.snap_q.clear()
        self.orphans.clear()
        self.wake = asyncio.Event()
        self.dirty = set(self.tickers)
        self.event("WS connected")
        await self.drain()
        reader = asyncio.create_task(self.read_frames(ws), name="ws-reader")
        pump = asyncio.create_task(self.pump(), name="ws-pump")
        try:
            done, _ = await asyncio.wait({reader, pump}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (reader, pump):
                t.cancel()
            await asyncio.gather(reader, pump, return_exceptions=True)
        err = _first_error(done)
        if err is not None:
            raise err

    async def ws_loop(self) -> None:
        while True:
            try:
                async with self.connect(
                    br.WS_URL,
                    additional_headers=self.signer.ws_headers(),
                    user_agent_header=self.profile.user_agent,  # weather's IS USER_AGENT
                    **WS_OPTIONS,
                ) as ws:
                    await self.session(ws)
            except InvalidStatus as exc:
                status = exc.response.status_code
                if br.classify_status(status) == "stop":
                    raise br.OwnVenueStop(f"own WS handshake {status}") from None
                self.event(f"WS handshake {status}: reconnecting (REST is not suspended)")
            except (ConnectionClosed, InvalidHandshake, OSError, TimeoutError) as exc:
                self.event(f"WS dropped: {type(exc).__name__}")
            finally:
                self.ws = None
                self.wake = None
            self.stats["ws_reconnects"] += 1
            if br.in_maintenance(self.now()):
                self.event("WS reconnect during the Thursday 03:00-05:00 ET maintenance window")
                await self.sleep(MAINTENANCE_WAIT_S)  # not counted toward the hourly limit
                continue
            if self.reconnects.add(self.now()):
                raise br.StopForGood(
                    f"more than {br.MAX_RECONNECTS_PER_HOUR} reconnects in an hour"
                )
            await self.sleep(br.backoff_s(len(self.reconnects.events)))

    # ── periodic work ────────────────────────────────────────────────────────────────

    async def trip_check(self) -> None:
        """The book-side tripwire: new error lines since each book's journald cursor, and the
        positive control (a line in the last 30 min). Blind or unreadable suspends REST."""
        now = self.now()
        now_us = int(now.timestamp() * 1_000_000)
        since_s = (self.start_us - _CONTROL_US) // 1_000_000  # the first read: the control too
        total, unreadable, blind = 0, [], []
        for unit in br.BOOK_UNITS:
            got = await asyncio.to_thread(self.journal, unit, self.cursor[unit], since_s)
            if got is None:
                unreadable.append(unit)
                continue
            entries, self.cursor[unit] = got
            if entries:
                newest = max(ts for ts, _ in entries)
                self.last_line_us[unit] = max(self.last_line_us[unit] or newest, newest)
            # errors only from lines after the recorder started (§3)
            total += br.count_book_errors(m for ts, m in entries if ts > self.start_us)
            last = self.last_line_us[unit]
            if last is None or last < now_us - _CONTROL_US:
                blind.append(unit)
        if unreadable:
            self.unreadable += 1
            self.stats["trip_unreadable"] += 1
            self.event(f"journal unreadable: {unreadable} ({self.unreadable} in a row)")
            if self.unreadable >= 3:
                raise br.StopForGood("weather-book journals unreadable 3 checks in a row")
        else:
            self.unreadable = 0
        if set(blind) != self.blind:
            gone, back = sorted(set(blind) - self.blind), sorted(self.blind - set(blind))
            if gone:
                self.event(f"tripwire BLIND: no journal line in the last 30 min from {gone}")
            if back:
                self.event(f"tripwire sees {back} again")
            self.blind = set(blind)
        if blind:
            self.stats["trip_blind"] += 1
        why = f"{total} new book error line(s)"
        if unreadable or blind:
            total = max(total, 1)  # fail closed: a tripwire that cannot see suspends REST
            why += f"; blind {blind}, unreadable {unreadable}"
        self.transition(self.susp.observe(now, total), why)

    async def peer_check(self) -> None:
        """The cross-tripwire (G7): the OTHER recorder's journal, by journald cursor. Under
        ``auth_only`` (weather) only a peer's own stop on a venue 401/403/429 (or WS code 9/27)
        stops this recorder. Under ``yield`` (crypto) ANY peer stop for good does, and a peer
        REST suspend/extend line holds this recorder's REST for the peer's own quiet window
        (``SUSPEND_QUIET`` after that line) or until the peer's resume line. A stop line from
        before this recorder started never stops it; a suspension line is read from up to one
        quiet window before the start (it holds only while its window is open). An unreadable
        journal, or a unit that does not exist yet (no entries), NEVER trips or holds: it is
        logged on each transition and counted (``peer_unreadable``, never a SUMMARY key: the
        weather health line is unchanged), nothing more. The peer trip files are read first
        (``trip_file_check``)."""
        await self.trip_file_check()
        since_s = self.start_us // 1_000_000
        if self.peer_yield:
            since_s -= int(br.SUSPEND_QUIET.total_seconds())
        stop_rule = bk.peer_any_stop if self.peer_yield else bk.peer_stop
        for unit in self.profile.peer_units:
            got = await asyncio.to_thread(
                self.peer_journal, unit, self.peer_cursor.get(unit), since_s
            )
            if got is None:
                self.peer_unreadable += 1  # never a SUMMARY key: weather's line is unchanged
                if unit not in self.peer_blind:
                    self.peer_blind.add(unit)
                    self.out(
                        f"{self.label} recorder: peer journal {unit} unreadable; the "
                        "cross-tripwire cannot see it (that never stops this recorder)"
                    )
                continue
            if unit in self.peer_blind:
                self.peer_blind.discard(unit)
                self.out(f"{self.label} recorder: peer journal {unit} readable again")
            entries, self.peer_cursor[unit] = got
            for ts, msg in entries:
                why = stop_rule(msg) if ts > self.start_us else None
                if why is not None:
                    raise br.PeerYield(  # 5 under either policy: never this one's own venue
                        f"peer recorder {unit} logged its own {why} (one account, one IP)"
                    )
                if self.peer_yield:
                    self._peer_rest_line(ts, msg)
        if self.peer_yield and self.peer_held_logged != self.peer_held:
            self.peer_held_logged = self.peer_held
            peers = list(self.profile.peer_units)
            if self.peer_held_logged:
                self.stats["rest_peer_held"] += 1
                self.event(
                    f"REST held: peer {peers} REST suspended "
                    f"(until {self.peer_hold_until:%H:%M:%S}Z or its resume)"
                )
            else:
                self.event(f"REST released: peer {peers} REST no longer suspended")

    async def trip_file_check(self) -> None:
        """#2706: each peer trip file (the capture's 429 file). A readable file with an
        ``HTTP 429`` line (``bk.trip_file_429``) STOPS FOR GOOD as a PEER stop
        (``br.PeerYield``, exit 5: the capture's 429, never this recorder's own; tau
        2026-10-27), under either policy, with a reason naming the file, the 429 instant and
        how to clear it. Absent, unreadable, empty
        or marker-less never trips; a change of that state is logged once (not per poll)."""
        for path in self.peer_trip_files:
            state, text = await asyncio.to_thread(read_trip_file, path)
            if text is not None:
                ts = bk.trip_file_429(text)
                if ts is not None:
                    raise br.PeerYield(bk.peer_trip_message(path, ts))  # 5: a PEER's 429
                state = "present with no HTTP 429 line"
            if state != self.trip_state.get(path, "absent"):
                self.trip_state[path] = state
                self.out(
                    f"{self.label} recorder: peer trip file {path} {state}; "
                    "that never stops this recorder"
                )

    def _peer_rest_line(self, ts_us: int, msg: str) -> None:
        change = bk.peer_rest_change(msg)
        if change in ("suspend", "extend"):
            until = datetime.fromtimestamp(ts_us / 1_000_000, UTC) + br.SUSPEND_QUIET
            self.peer_hold_until = max(self.peer_hold_until or until, until)
        elif change == "resume":
            self.peer_hold_until = None

    async def every(self, seconds: float, fn: Callable[[], Any], first: bool = True) -> None:
        if not first:
            await self.sleep(seconds)
        while True:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
            await self.sleep(seconds)

    async def flush(self) -> None:
        """One serialized write of the swapped-out batch, the byte caps, then the ET-day roll."""
        async with self._lock("write"):
            await self._write(self.sink.take())
        self.check_caps()
        self.roll_day()

    def check_caps(self) -> None:
        """G8: the profile's daily byte cap (this ET day's bytes on this root: those on disk when
        the process or the day began, plus this process's writes) STOPS FOR GOOD at the
        cap; the probe's ``--max-bytes`` (all bytes written this run) ends the probe."""
        cap = self.profile.daily_byte_cap
        day = self.day_bytes_seed + self.stats["bytes"]
        if bk.over_cap(day, cap):
            self.stats["byte_cap"] = 1  # the final SUMMARY names the cause
            raise br.ByteCapReached(
                f"daily byte cap {cap} reached ({day} bytes written this ET day, "
                f"{self.day_bytes_seed} of them on disk before this process or day began)"
            )
        if self.max_bytes is not None and bk.over_cap(self.total_bytes, self.max_bytes):
            self.probe_end = "max-bytes"
            if self._stop is not None:
                self._stop.set()

    async def flush_loop(self) -> None:
        """Every ``FLUSH_EVERY_S``, or sooner when the buffer reaches ``flush_rows``."""
        while True:
            try:
                await asyncio.wait_for(self.flush_now.wait(), FLUSH_EVERY_S)
            except TimeoutError:
                pass
            self.flush_now.clear()
            await self.flush()

    async def probe_timer(self) -> None:
        assert self.max_runtime_s is not None
        await self.sleep(self.max_runtime_s)
        self.probe_end = "max-runtime"
        if self._stop is not None:
            self._stop.set()

    def probe_lines(self, code: int) -> list[str]:
        """The probe's exit summary: message rate (overall and per ticker), bytes/hour, REST
        GETs/hour, tickers subscribed, rung relists."""
        elapsed = max(self.monotonic() - self.t_start, 1e-9)
        hours = elapsed / 3600
        stops = {
            3: "own-venue-stop",
            4: "byte-cap",
            5: "peer-yield",
            6: "partition-stop",
            7: "stopped-for-good",
        }
        end = self.probe_end or stops.get(code, "signal")
        head = (
            f"{self.label} recorder: PROBE SUMMARY end={end} elapsed_s={elapsed:.0f} "
            f"msgs={self.total_frames} msgs_per_s={self.total_frames / elapsed:.3f} "
            f"bytes={self.total_bytes} bytes_per_hour={self.total_bytes / hours:.0f} "
            f"rest_gets={self.total_rest} rest_gets_per_hour={self.total_rest / hours:.1f} "
            f"tickers_subscribed={sum(len(v) for v in self.tickers.values())} "
            f"rung_relists={self.total_relists} series_stopped={sorted(self.stopped_series)}"
        )
        top = self.per_ticker.most_common(50)
        per = " ".join(f"{t}={n / elapsed:.3f}" for t, n in top)
        return [
            head,
            f"{self.label} recorder: PROBE per_ticker msgs_per_s (top {len(top)} of "
            f"{len(self.per_ticker)}): {per}",
        ]

    async def _write(self, rows: list[dict]) -> bool:
        """Write ``rows`` in a worker thread. The write is OWNED in ``self.inflight`` until it is
        settled, so a cancel while it runs (a stop) leaves it to ``run()`` to reconcile. False
        when it failed (its batch is back in the buffer)."""
        if not rows:
            return True
        task = asyncio.ensure_future(asyncio.to_thread(self.sink.write, rows))
        self.inflight = (task, rows)
        await asyncio.wait({task})  # never cancels the write itself
        return self._settle()

    def _settle(self) -> bool:
        """Account for the finished in-flight write exactly once."""
        if self.inflight is None or not self.inflight[0].done():
            return True
        task, rows = self.inflight
        self.inflight = None
        exc = task.exception()
        if exc is not None:  # never published: the batch goes back, ahead of newer rows
            self.sink.restore(rows)
            self.stats["flush_errors"] += 1
            self.event(f"parquet write failed ({type(exc).__name__}); {len(rows)} rows kept")
            return False
        done = task.result()
        if done is not None:  # published: DONE, whatever happened after the link
            path, size, note = done
            self.stats["files"] += 1
            self.stats["bytes"] += size
            self.total_bytes += size
            if note:
                self.event(f"{path.name}: {note}")
        return True

    def _tasks(self, stop: asyncio.Event) -> list[asyncio.Task]:
        """The recorder's concurrent loops (started only after the startup trip-file check)."""
        hourly = self.profile.cadence == "hourly_et"
        discovery = (
            self.discovery_loop() if hourly else self.every(DISCOVERY_EVERY_S, self.discover)
        )
        flusher = (
            self.flush_loop()
            if self.profile.flush_rows
            else self.every(FLUSH_EVERY_S, self.flush, first=False)
        )
        tasks = [
            asyncio.create_task(self.every(TRIP_EVERY_S, self.trip_check), name="tripwire"),
            asyncio.create_task(discovery, name="discovery"),
            asyncio.create_task(self.ws_loop(), name="ws"),
            asyncio.create_task(self.qa_loop(), name="qa"),
            asyncio.create_task(flusher, name="flush"),
            asyncio.create_task(stop.wait(), name="stop"),
        ]
        if self.profile.peer_units or self.peer_trip_files:
            tasks.append(
                asyncio.create_task(self.every(TRIP_EVERY_S, self.peer_check), name="peer")
            )
        if self.max_runtime_s is not None:
            tasks.append(asyncio.create_task(self.probe_timer(), name="probe"))
        return tasks

    async def run(self, stop: asyncio.Event) -> int:
        self.event("starting")
        self._stop = stop
        self.t_start = self.monotonic()
        code = 0
        tasks: list[asyncio.Task] = []
        try:
            try:  # #2706: never start against a tripped account (before ANY venue request)
                await self.trip_file_check()
            except br.StopForGood as exc:
                done: set[asyncio.Task] = set()
                err: BaseException | None = exc
            else:
                tasks = self._tasks(stop)
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                err = _first_error(done)
            if isinstance(err, br.StopForGood):
                code = err.exit_code
                self.event(f"{err.headline}: {err}")
                for t in done:
                    other = None if t.cancelled() else t.exception()
                    if other is not None and other is not err:
                        self.event(f"also ended: {t.get_name()} {type(other).__name__}: {other}")
            elif err is not None:
                raise err
        finally:
            deadline = (
                asyncio.get_running_loop().time() + SHUTDOWN_WRITE_DEADLINE_S
            )  # from the stop
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            written = await self._bounded_final_writes(code, deadline)
            if not written:
                self.out(
                    f"{self.label} recorder: the final write failed; {len(self.sink.rows)} rows "
                    "were not written"
                )
                if code == 0:
                    code = 1  # a stop for good keeps its own code
            self.out(self.summary(final=True))
            if self.probe:
                for line in self.probe_lines(code):
                    self.out(line)
        return code

    async def _final_writes(self) -> bool:
        """Reconcile the write the stop interrupted, then write what is left."""
        if self.inflight is not None:
            await asyncio.wait({self.inflight[0]})
            self._settle()
        return await self._write(self.sink.take())

    async def _bounded_final_writes(self, code: int, deadline: float) -> bool:
        """``_final_writes`` until ``deadline`` (loop time; set at the stop), with a WARNING every
        ``SHUTDOWN_WARN_EVERY_S``. Past the deadline the process leaves with ``os._exit``, which
        nothing can skip: it runs in a ``finally`` after the diagnostics."""
        loop = asyncio.get_running_loop()
        work = asyncio.ensure_future(self._final_writes())
        while not work.done():
            left = deadline - loop.time()
            if left <= 0:
                break
            await asyncio.wait({work}, timeout=min(SHUTDOWN_WARN_EVERY_S, left))
            if not work.done() and deadline - loop.time() > 0:
                self.out(
                    f"{self.label} recorder: WARNING: still writing at shutdown "
                    f"({self.at_risk()} rows not yet written)"
                )
        if work.done():
            if work.cancelled():  # never work.result(): it would raise CancelledError
                self.out(f"{self.label} recorder: the final write was cancelled")
                return False
            exc = work.exception()
            if exc is not None:
                self.out(f"{self.label} recorder: the final write raised {type(exc).__name__}")
                return False
            return bool(work.result())
        try:  # diagnostics may raise (a broken pipe): the hard exit runs regardless
            self.out(
                f"{self.label} recorder: ERROR: the shutdown write deadline "
                f"({SHUTDOWN_WRITE_DEADLINE_S} s) passed; up to {self.at_risk()} rows may be lost "
                "(the in-flight batch and the unwritten buffer)"
            )
            self.out(self.summary(final=True))
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            self.hard_exit(code if code in br.STOP_EXIT_CODES else 1)
        return False  # reached only when hard_exit is a test double

    def at_risk(self) -> int:
        """Rows not yet published: the in-flight batch and the buffer."""
        return (len(self.inflight[1]) if self.inflight is not None else 0) + len(self.sink.rows)


async def _amain(
    signer: br.Signer,
    root: Path,
    profile: bk.RecorderProfile,
    *,
    max_runtime_s: float | None = None,
    max_bytes: int | None = None,
) -> int:
    async with httpx.AsyncClient(headers={"User-Agent": profile.user_agent}) as http:
        rec = Recorder(
            signer, root, http, out=lambda s: print(s, flush=True), profile=profile,
            max_runtime_s=max_runtime_s, max_bytes=max_bytes,
        )  # fmt: skip
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        return await rec.run(stop)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--profile", default="weather", help="a [recorders.<name>] of the registry")
    p.add_argument("--registry", type=Path, default=bk.REGISTRY_PATH)
    p.add_argument("--root", type=Path, default=None, help="default: the profile's root")
    p.add_argument(
        "--enable-series", action="append", default=[], metavar="SERIES",
        help="turn on a series the registry lists as disabled (KXSOL)",
    )  # fmt: skip
    p.add_argument("--max-runtime", type=int, default=None, metavar="SECONDS",
                   help="probe mode: stop after this long and print the probe summary")  # fmt: skip
    p.add_argument("--max-bytes", type=int, default=None, metavar="N",
                   help="probe mode: stop once N parquet bytes are written")  # fmt: skip
    args = p.parse_args(argv)
    try:
        signer = br.load_signer()
    except br.ConfigError as exc:
        print(f"v4-forward recorder CONFIG ERROR (fail closed): {exc}", flush=True)
        return 2
    warnings: list[str] = []
    try:
        profile = bk.load_profile(
            args.profile, args.registry, args.enable_series, warn=warnings.append
        )
    except br.ConfigError as exc:
        print(f"recorder CONFIG ERROR (fail closed): {exc}", flush=True)
        return 2
    for w in warnings:  # another profile's error: logged, never this recorder's exit
        print(f"{profile.label} recorder: CONFIG WARNING: {w}", flush=True)
    root = args.root if args.root is not None else profile.root
    root.mkdir(parents=True, exist_ok=True)
    return asyncio.run(
        _amain(signer, root, profile, max_runtime_s=args.max_runtime, max_bytes=args.max_bytes)
    )


if __name__ == "__main__":
    sys.exit(main())
