#!/usr/bin/env python3
"""v4-next Kalshi order-book recorder on gmk (GMK_CAPTURE_PLAN §3; tau's rulings §7; #2445;
round-1 and round-2 folds 2026-10-06). The runtime half; the rules live in
``sibyl.research.weather_v4.book_recorder``.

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
    with ``os._exit``: 1, or 3 when a tripwire had already stopped it. The exit is in a
    ``finally``, so a diagnostic that raises (a broken pipe) cannot skip it. A worker thread
    cannot be cancelled, and a normal exit would block joining it.
  - A PUBLISHED file is never partial: a write goes to a temp file and is linked into place
    whole. At most a stray ``.<name>.tmp`` is left behind.
- 1: a crash, a final write that failed (its rows are logged as lost), or the shutdown deadline.
  The unit restarts it after 120 s, with at most three starts an hour;
- 2: a config error (the key: fail closed);
- 3: a tripwire stopped it for good. It wins over anything else that ended in the same wakeup.
  The unit's ``RestartPreventExitStatus`` keeps it down until tau reads the journal.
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
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from sibyl.civil import Basis, civil_day
from sibyl.research.weather_v4 import book_recorder as br
from sibyl.research.weather_v4.stations import STATIONS

DEFAULT_ROOT = Path("/home/sibyl/sibyl/data/v4_forward/kalshi_book")
USER_AGENT = "sibyl-research v4 KXHIGH order-book recorder (github.com/sibyl-o)"
CHANNELS = ("orderbook_delta", "trade")
REST_GAP_S = 1.0
TRIP_EVERY_S = 60
FLUSH_EVERY_S = 300
DISCOVERY_EVERY_S = 3600
DISCOVERY_LIMIT = 200
QA_GAP_S = 3600 / br.QA_PER_HOUR
MAINTENANCE_WAIT_S = 300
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


def _first_error(tasks: Iterable[asyncio.Task]) -> BaseException | None:
    """The exception to act on among finished tasks: a StopForGood always wins."""
    excs = [t.exception() for t in tasks if not t.cancelled() and t.exception() is not None]
    stops = [e for e in excs if isinstance(e, br.StopForGood)]
    return (stops or excs or [None])[0]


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
    ) -> None:
        self.signer, self.http, self.connect, self.journal = signer, http, connect, journal
        self.now, self.sleep, self.out, self.monotonic = now, sleep, out, monotonic
        self.hard_exit = hard_exit
        self.sink = br.ParquetSink(root)
        self.susp = br.Suspender()
        self.resubs = br.RateWindow(br.MAX_RESUBSCRIBES_PER_HOUR)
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
        self._last_rest: float | None = None
        self.inflight: tuple[asyncio.Future[Any], list[dict]] | None = None  # the owned write
        self._locks: dict[str, tuple[Any, asyncio.Lock]] = {}

    # ── bookkeeping ──────────────────────────────────────────────────────────────────

    def event(self, what: str) -> None:
        what = br.encodable(what)  # venue text may carry a lone surrogate
        self.out(f"v4-forward recorder: {what}")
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

    def summary(self, final: bool = False) -> str:
        s: dict[str, object] = {
            k: 0 for k in ("files", "bytes", "trip_blind", "subscribe_rejected")
        }
        s.update(self.stats)  # files and bytes are this ET day's
        s.update(
            tickers=sum(len(v) for v in self.tickers.values()),
            rest_state="suspended" if self.susp.suspended else "active",
        )
        return br.summary_line(self.stats_day, s, final=final)

    def count_rerequest(self, why: str) -> None:
        """One re-request (a gap snapshot, a terminal-code resubscribe, a rejected subscribe's
        retry) into the hourly window: more than ``MAX_RESUBSCRIBES_PER_HOUR`` stops for good."""
        self.stats["rerequests"] += 1
        if self.resubs.add(self.now()):
            raise br.StopForGood(
                f"more than {br.MAX_RESUBSCRIBES_PER_HOUR} resubscribes or snapshot requests "
                f"in an hour ({why})"
            )

    # ── REST (GET only, allowlisted, paced, suspendable) ─────────────────────────────

    async def rest_get(
        self, path: str, params: dict[str, Any] | None = None
    ) -> tuple[bytes, Any] | None:
        """(the body's bytes as received, its JSON), or None: suspended, or any failure that is
        not a stop (logged)."""
        br.check_request("GET", path)
        async with self._lock("rest"):  # ONE admission: discovery and QA never interleave
            if not self.susp.rest_allowed:
                self.stats["rest_skipped"] += 1
                return None
            if self._last_rest is not None:
                gap = REST_GAP_S - (self.monotonic() - self._last_rest)
                if gap > 0:
                    await self.sleep(gap)
                if not self.susp.rest_allowed:  # a suspension may have begun during the wait
                    self.stats["rest_skipped"] += 1
                    return None
            self._last_rest = self.monotonic()
            self.stats["rest_calls"] += 1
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
            raise br.StopForGood(f"own REST {r.status_code} on {path}")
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
        for st in STATIONS:
            params = {"series_ticker": st.series, "status": "open", "limit": DISCOVERY_LIMIT}
            got = await self.rest_get(br.MARKETS_PATH, params)
            if got is None:
                continue
            data = got[1]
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
            ticks = sorted(m["ticker"] for m in markets)
            self.sink.add(
                recv_ns=time.time_ns(), kind="discovery", type="markets", ticker=st.series,
                raw=json.dumps(ticks).encode(),
            )  # fmt: skip
            self.stats["discoveries"] += 1
            if ticks != self.tickers.get(st.series):
                self.tickers[st.series] = ticks
                self.stats["discovery_changes"] += 1  # bounded by discovery itself: not windowed
                self.mark_dirty(st.series)

    async def qa_loop(self) -> None:
        """ONE continuous rotation: a GET every ``QA_GAP_S`` (120 s), i.e. 30 an hour."""
        while True:
            everything = sorted(t for v in self.tickers.values() for t in v)
            ticker, self.qa_pos = br.qa_next(everything, self.qa_pos)
            if ticker is not None:
                await self.qa_one(ticker)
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
        pump."""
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
        self.stats[f"ws_{typ}" if known else "ws_other"] += 1
        code = br.as_int64(msg.get("code")) if typ == "error" else None
        if code in br.WS_STOP_CODES:  # BEFORE any sequence repair: our own limit or auth
            self.event(f"WS error frame code={code} msg={str(msg.get('msg'))[:200]!r} sid={sid}")
            raise br.StopForGood(f"own WS error code {code}: {br.encodable(str(msg.get('msg')))}")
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
                    user_agent_header=USER_AGENT,
                    **WS_OPTIONS,
                ) as ws:
                    await self.session(ws)
            except InvalidStatus as exc:
                status = exc.response.status_code
                if br.classify_status(status) == "stop":
                    raise br.StopForGood(f"own WS handshake {status}") from None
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

    async def every(self, seconds: float, fn: Callable[[], Any], first: bool = True) -> None:
        if not first:
            await self.sleep(seconds)
        while True:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
            await self.sleep(seconds)

    async def flush(self) -> None:
        """One serialized write of the swapped-out batch, then the ET-day roll."""
        async with self._lock("write"):
            await self._write(self.sink.take())
        self.roll_day()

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
            if note:
                self.event(f"{path.name}: {note}")
        return True

    async def run(self, stop: asyncio.Event) -> int:
        self.event("starting")
        tasks = [
            asyncio.create_task(self.every(TRIP_EVERY_S, self.trip_check), name="tripwire"),
            asyncio.create_task(self.every(DISCOVERY_EVERY_S, self.discover), name="discovery"),
            asyncio.create_task(self.ws_loop(), name="ws"),
            asyncio.create_task(self.qa_loop(), name="qa"),
            asyncio.create_task(self.every(FLUSH_EVERY_S, self.flush, first=False), name="flush"),
            asyncio.create_task(stop.wait(), name="stop"),
        ]
        code = 0
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            err = _first_error(done)
            if isinstance(err, br.StopForGood):
                code = 3
                self.event(f"STOPPED FOR GOOD: {err}")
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
                    f"v4-forward recorder: the final write failed; {len(self.sink.rows)} rows "
                    "were not written"
                )
                if code == 0:
                    code = 1  # a stop for good keeps its 3
            self.out(self.summary(final=True))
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
                    f"v4-forward recorder: WARNING: still writing at shutdown "
                    f"({self.at_risk()} rows not yet written)"
                )
        if work.done():
            if work.cancelled():  # never work.result(): it would raise CancelledError
                self.out("v4-forward recorder: the final write was cancelled")
                return False
            exc = work.exception()
            if exc is not None:
                self.out(f"v4-forward recorder: the final write raised {type(exc).__name__}")
                return False
            return bool(work.result())
        try:  # diagnostics may raise (a broken pipe): the hard exit runs regardless
            self.out(
                f"v4-forward recorder: ERROR: the shutdown write deadline "
                f"({SHUTDOWN_WRITE_DEADLINE_S} s) passed; up to {self.at_risk()} rows may be lost "
                "(the in-flight batch and the unwritten buffer)"
            )
            self.out(self.summary(final=True))
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            self.hard_exit(3 if code == 3 else 1)
        return False  # reached only when hard_exit is a test double

    def at_risk(self) -> int:
        """Rows not yet published: the in-flight batch and the buffer."""
        return (len(self.inflight[1]) if self.inflight is not None else 0) + len(self.sink.rows)


async def _amain(signer: br.Signer, root: Path) -> int:
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as http:
        rec = Recorder(signer, root, http, out=lambda s: print(s, flush=True))
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        return await rec.run(stop)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    args = p.parse_args(argv)
    try:
        signer = br.load_signer()
    except br.ConfigError as exc:
        print(f"v4-forward recorder CONFIG ERROR (fail closed): {exc}", flush=True)
        return 2
    args.root.mkdir(parents=True, exist_ok=True)
    return asyncio.run(_amain(signer, args.root))


if __name__ == "__main__":
    sys.exit(main())
