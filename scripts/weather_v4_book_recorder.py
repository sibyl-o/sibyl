#!/usr/bin/env python3
"""v4-next Kalshi order-book recorder on gmk (GMK_CAPTURE_PLAN §3; tau's rulings §7; #2445).
The runtime half; the rules live in ``sibyl.research.weather_v4.book_recorder``.

WHAT RUNS:
- ONE authenticated WebSocket, subscribed to ``orderbook_delta`` and ``trade`` for the open
  legs of the 20 KXHIGH series (one subscription per series and channel).
- Hourly discovery: one ``GET /markets?series_ticker=…&status=open`` per series (20 an hour).
- Hourly QA: at most 30 ``GET /markets/{ticker}/orderbook``, one every 2 minutes, rotating
  through the open legs.
- Every 60 s, the book-side tripwire reads the frozen weather books' journals (read-only).
- Every 5 minutes, an append-only parquet flush under ``--root``.
- One ``v4-forward SUMMARY recorder`` line per America/New_York day.

It never places, amends or cancels an order. Nothing from ``sibyl.exchanges`` is imported (see
the module docstring), and a test pins that in a fresh interpreter. No api.weather.gov, no IEM.

Exit codes:
- 0: stopped by SIGTERM/SIGINT;
- 2: a config error (the key: fail closed);
- 3: a tripwire stopped it for good. The unit's ``RestartPreventExitStatus`` keeps it down
  until tau reads the journal.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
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
QA_GAP_S = 3600 / br.QA_PER_HOUR


def read_journal(unit: str, after_us: int) -> tuple[list[str], int] | None:
    """New messages of a weather book's user journal after ``after_us``, or None (unreadable)."""
    since = max(0, after_us // 1_000_000 - 5)
    cmd = ["journalctl", "--user", "-u", unit, "--since", f"@{since}", "-o", "json"]
    try:
        res = subprocess.run(
            [*cmd, "--no-pager", "-q"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    try:
        return br.journal_messages(res.stdout.splitlines(), after_us)
    except (ValueError, TypeError):
        return None


class Recorder:
    def __init__(
        self,
        signer: br.Signer,
        root: Path,
        http: httpx.AsyncClient,
        *,
        connect: Callable[..., Any] = ws_connect,
        journal: Callable[[str, int], tuple[list[str], int] | None] = read_journal,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Any] = asyncio.sleep,
        out: Callable[[str], None] = print,
    ) -> None:
        self.signer, self.http, self.connect, self.journal = signer, http, connect, journal
        self.now, self.sleep, self.out = now, sleep, out
        self.sink = br.ParquetSink(root)
        self.susp = br.Suspender()
        self.resubs = br.RateWindow(br.MAX_RESUBSCRIBES_PER_HOUR)
        self.reconnects = br.RateWindow(br.MAX_RECONNECTS_PER_HOUR)
        self.tickers: dict[str, list[str]] = {}
        self.sids: dict[tuple[str, str], int] = {}
        self.pending: dict[int, tuple[str, str]] = {}
        self.last_seq: dict[int, int] = {}
        self.ws: Any = None
        self.cmd_id = 0
        self.qa_start = 0
        start_us = int(now().timestamp() * 1_000_000)
        self.journal_after = dict.fromkeys(br.BOOK_UNITS, start_us)
        self.unreadable = 0
        self.stats: Counter[str] = Counter()
        self.stats_day: date = civil_day(now(), Basis.KALSHI_ET)
        self._last_rest = 0.0

    # ── bookkeeping ──────────────────────────────────────────────────────────────────

    def event(self, what: str) -> None:
        self.out(f"v4-forward recorder: {what}")
        self.sink.add(recv_ns=time.time_ns(), kind="event", type="event", raw=what.encode())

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

    def summary(self) -> str:
        s: dict[str, object] = dict(self.stats)
        s.update(
            tickers=sum(len(v) for v in self.tickers.values()),
            files=self.sink.files,
            bytes=self.sink.bytes_written,
            rest_state="suspended" if self.susp.suspended else "active",
        )
        return br.summary_line(self.stats_day, s)

    # ── REST (GET only, allowlisted, paced, suspendable) ─────────────────────────────

    async def rest_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        br.check_request("GET", path)
        if not self.susp.rest_allowed:
            self.stats["rest_skipped"] += 1
            return None
        gap = REST_GAP_S - (time.monotonic() - self._last_rest)
        if gap > 0:
            await self.sleep(gap)
        self._last_rest = time.monotonic()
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
        return r.json()

    async def discover(self) -> None:
        for st in STATIONS:
            params = {"series_ticker": st.series, "status": "open", "limit": 200}
            data = await self.rest_get(br.MARKETS_PATH, params)
            if data is None:
                continue
            markets = data.get("markets") or []
            if data.get("cursor") and len(markets) >= 200:
                self.event(f"discovery truncated for {st.series}")
            ticks = sorted(m["ticker"] for m in markets)
            self.sink.add(
                recv_ns=time.time_ns(), kind="discovery", type="markets", ticker=st.series,
                raw=json.dumps(ticks).encode(),
            )  # fmt: skip
            self.stats["discoveries"] += 1
            if ticks != self.tickers.get(st.series):
                self.tickers[st.series] = ticks
                await self.resubscribe(st.series)

    async def qa_round(self) -> None:
        everything = sorted(t for v in self.tickers.values() for t in v)
        batch, self.qa_start = br.qa_batch(everything, self.qa_start)
        for t in batch:
            data = await self.rest_get(br.orderbook_path(t))
            if data is not None:
                self.sink.add(
                    recv_ns=time.time_ns(), kind="qa", type="orderbook", ticker=t,
                    raw=json.dumps(data).encode(),
                )  # fmt: skip
                self.stats["qa_snapshots"] += 1
            await self.sleep(QA_GAP_S)

    # ── WebSocket (subscribe / unsubscribe / update_subscription get_snapshot only) ──────

    async def send(self, cmd: str, **params: Any) -> None:
        if self.ws is None:
            return
        self.cmd_id += 1
        await self.ws.send(br.ws_command(self.cmd_id, cmd, **params))
        self.stats["ws_commands"] += 1

    async def subscribe(self, series: str) -> None:
        ticks = self.tickers.get(series) or []
        if self.ws is None or not ticks:
            return
        for ch in CHANNELS:
            if ch == "orderbook_delta":  # pinned on EVERY orderbook subscribe (br.USE_YES_PRICE)
                await self.send(
                    "subscribe", channels=[ch], market_tickers=ticks, use_yes_price=br.USE_YES_PRICE
                )
            else:
                await self.send("subscribe", channels=[ch], market_tickers=ticks)
            self.pending[self.cmd_id] = (series, ch)

    async def unsubscribe(self, series: str) -> None:
        sids = [self.sids.pop((series, ch)) for ch in CHANNELS if (series, ch) in self.sids]
        for sid in sids:
            self.last_seq.pop(sid, None)
        if sids:
            await self.send("unsubscribe", sids=sids)

    async def resubscribe(self, series: str) -> None:
        await self.unsubscribe(series)
        await self.subscribe(series)

    def series_of(self, sid: int | None) -> tuple[str, str] | None:
        return next((key for key, x in self.sids.items() if x == sid), None)

    async def handle(self, raw: str | bytes) -> None:
        frame = raw.encode() if isinstance(raw, str) else raw  # stored exactly as received
        recv_ns = time.time_ns()
        try:
            data = json.loads(frame)
        except ValueError as exc:
            self.stats["ws_unparseable"] += 1
            self.sink.add(recv_ns=recv_ns, kind="ws", raw=frame, parse_error=type(exc).__name__)
            return
        typ, sid, seq = data.get("type"), data.get("sid"), data.get("seq")
        msg = data.get("msg") if isinstance(data.get("msg"), dict) else {}
        key = self.series_of(sid)
        parsed: dict[str, Any] = {}
        error = None
        try:
            parsed = br.parse_frame(data)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            self.stats["ws_parse_errors"] += 1
        orderbook = typ in ("orderbook_snapshot", "orderbook_delta")
        self.sink.add(
            recv_ns=recv_ns, kind="ws", type=typ, sid=sid, seq=seq, raw=frame,
            use_yes_price=br.USE_YES_PRICE if orderbook else None, parse_error=error, **parsed,
        )  # fmt: skip
        self.stats[f"ws_{typ}"] += 1
        if typ == "subscribed":
            pend = self.pending.pop(data.get("id"), None)
            if pend is not None:
                self.sids[pend] = msg.get("sid", sid)
            return
        if typ == "error":
            code = msg.get("code")
            self.event(f"WS error frame code={code} msg={msg.get('msg')!r} sid={sid}")
            if code in br.WS_STOP_CODES:
                raise br.StopForGood(f"own WS error code {code}: {msg.get('msg')}")
            if code in br.WS_TERMINAL_CODES and key is not None:
                await self.resubscribe(key[0])
            return
        if not orderbook or sid is None or seq is None:
            return
        last = self.last_seq.get(sid)
        if typ == "orderbook_snapshot" or last is None or seq == last + 1:
            self.last_seq[sid] = seq
            return
        self.stats["seq_gaps"] += 1
        self.event(f"sequence gap on sid {sid} ({key}): {last} -> {seq}")
        if self.resubs.add(self.now()):
            raise br.StopForGood(
                f"more than {br.MAX_RESUBSCRIBES_PER_HOUR} resubscribes in an hour"
            )
        self.last_seq.pop(sid, None)  # the snapshot that answers resets the sequence
        if key is not None:
            await self.send(
                "update_subscription", sids=[sid], market_tickers=self.tickers.get(key[0], []),
                action="get_snapshot",
            )  # fmt: skip

    async def ws_loop(self) -> None:
        while True:
            try:
                async with self.connect(
                    br.WS_URL,
                    additional_headers=self.signer.ws_headers(),
                    user_agent_header=USER_AGENT,
                    ping_interval=20,  # the library also answers the venue's 10 s Pings
                    ping_timeout=10,
                    max_size=2**23,
                ) as ws:
                    self.ws = ws
                    self.sids.clear()
                    self.pending.clear()
                    self.last_seq.clear()
                    self.event("WS connected")
                    for series in sorted(self.tickers):
                        await self.subscribe(series)
                    while True:
                        await self.handle(await ws.recv(decode=False))
            except InvalidStatus as exc:
                status = exc.response.status_code
                if br.classify_status(status) == "stop":
                    raise br.StopForGood(f"own WS handshake {status}") from None
                self.event(f"WS handshake {status}")
            except (ConnectionClosed, InvalidHandshake, OSError, TimeoutError) as exc:
                self.event(f"WS dropped: {type(exc).__name__}")
            self.ws = None
            self.stats["ws_reconnects"] += 1
            if br.in_maintenance(self.now()):
                self.event("WS reconnect during the Thursday 03:00-05:00 ET maintenance window")
                await self.sleep(300)  # not counted toward the hourly reconnect limit
                continue
            if self.reconnects.add(self.now()):
                raise br.StopForGood(
                    f"more than {br.MAX_RECONNECTS_PER_HOUR} reconnects in an hour"
                )
            await self.sleep(min(600, 30 * 2 ** min(4, len(self.reconnects.events) - 1)))

    # ── periodic work ────────────────────────────────────────────────────────────────

    def trip_check(self) -> None:
        total, unreadable = 0, False
        for unit in br.BOOK_UNITS:
            got = self.journal(unit, self.journal_after[unit])
            if got is None:
                unreadable = True
                continue
            messages, self.journal_after[unit] = got
            total += br.count_book_errors(messages)
        if unreadable:
            self.unreadable += 1
            self.event(f"a weather-book journal is unreadable ({self.unreadable} in a row)")
            if self.unreadable >= 3:
                raise br.StopForGood("weather-book journals unreadable 3 checks in a row")
            total = max(total, 1)  # an unreadable journal suspends REST (fail closed)
        else:
            self.unreadable = 0
        self.transition(self.susp.observe(self.now(), total), f"{total} new book error line(s)")

    async def every(self, seconds: float, fn: Callable[[], Any], first: bool = True) -> None:
        if not first:
            await self.sleep(seconds)
        while True:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
            await self.sleep(seconds)

    def flush(self) -> None:
        self.sink.flush()
        self.roll_day()

    async def run(self, stop: asyncio.Event) -> int:
        self.event("starting")
        tasks = [
            asyncio.create_task(self.every(TRIP_EVERY_S, self.trip_check), name="tripwire"),
            asyncio.create_task(self.every(DISCOVERY_EVERY_S, self.discover), name="discovery"),
            asyncio.create_task(self.ws_loop(), name="ws"),
            asyncio.create_task(
                self.every(DISCOVERY_EVERY_S, self.qa_round, first=False), name="qa"
            ),
            asyncio.create_task(self.every(FLUSH_EVERY_S, self.flush, first=False), name="flush"),
            asyncio.create_task(stop.wait(), name="stop"),
        ]
        code = 0
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                exc = t.exception() if not t.cancelled() else None
                if isinstance(exc, br.StopForGood):
                    self.event(f"STOPPED FOR GOOD: {exc}")
                    code = 3
                elif exc is not None:
                    raise exc
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.sink.flush()
            self.out(self.summary())
        return code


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
