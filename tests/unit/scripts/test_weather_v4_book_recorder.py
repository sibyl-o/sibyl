"""The recorder's runtime half, against fakes only (no Kalshi, no gmk, no real key): no
sibyl.exchanges module in its process, a fail-closed key, signed GETs on the allowlist, the
split tripwire with its positive control, the per-sid sequence rule, and subscribe,
unsubscribe and update_subscription get_snapshot as the only WS commands."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.http11 import Response

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "weather_v4_book_recorder.py"
_spec = importlib.util.spec_from_file_location("weather_v4_book_recorder", _PATH)
rec_mod = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_book_recorder"] = rec_mod
_spec.loader.exec_module(rec_mod)
br = rec_mod.br

T0 = datetime(2026, 10, 3, 16, 0, tzinfo=UTC)
T0_US = int(T0.timestamp() * 1_000_000)
#: The REST order book as the venue served it on 2026-10-02 (gmk, #2473), verbatim; its
#: sha256 is pinned in test_book_recorder.py.
VENUE_OB = (
    Path(__file__).resolve().parents[1]
    / "research" / "weather_v4" / "fixtures" / "kalshi_orderbook_fp_20261002T211721Z.json"
).read_bytes()  # fmt: skip
#: asyncapi.yaml's tradeNotification example's msg, verbatim (2026-10-02 re-read).
ASYNCAPI_TRADE_MSG = {
    "trade_id": "d91bc706-ee49-470d-82d8-11418bda6fed",
    "market_ticker": "HIGHNY-22DEC23-B53.5",
    "yes_price_dollars": "0.3600",
    "no_price_dollars": "0.6400",
    "count_fp": "136.00",
    "taker_side": "no",
    "taker_outcome_side": "no",
    "taker_book_side": "ask",
    "is_block_trade": False,
    "ts": 1669149841,
    "ts_ms": 1669149841000,
}
KEY = ed25519.Ed25519PrivateKey.generate()
SIGNER = br.Signer("recorder-key-id", KEY)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


class FakeWS:
    def __init__(self, incoming=()):
        self.sent: list[dict] = []
        self.incoming = list(incoming)

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self, decode=None):
        if not self.incoming:
            raise ConnectionClosed(None, None)
        return self.incoming.pop(0)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.incoming:
            raise StopAsyncIteration
        return self.incoming.pop(0)


class Http:
    """An httpx.MockTransport that answers per path and records every request."""

    def __init__(self, status=200, markets=None, qa_body=None, body=None, market_rows=None):
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []  # the recorder's monotonic clock at each request
        self.mono = None
        self.status = status
        self.markets = markets or {}
        self.qa_body = qa_body
        self.body = body
        self.market_rows = market_rows

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.mono is not None:
            self.times.append(self.mono())
        if self.status != 200:
            return httpx.Response(self.status, json={})
        if self.body is not None:
            return httpx.Response(200, content=self.body)
        if request.url.path.endswith("/orderbook"):  # the venue's real bytes, never invented
            return httpx.Response(200, content=VENUE_OB if self.qa_body is None else self.qa_body)
        if self.market_rows is not None:
            return httpx.Response(200, json={"markets": self.market_rows, "cursor": ""})
        series = request.url.params.get("series_ticker")
        ticks = self.markets.get(series, [])
        return httpx.Response(200, json={"markets": [_rung(t) for t in ticks], "cursor": ""})


#: A weather rung's close, as the venue's real KXHIGHNY page carries it
#: (tests/fixtures/kalshi/venue_20261002T211721Z/markets_open_kxhighny.json: every rung
#: ``"status": "active"``, ``"close_time": "2026-10-04T05:00:00Z"``), after T0.
OPEN_CLOSE = "2026-10-04T05:00:00Z"


def _rung(ticker, status="active", close_time=OPEN_CLOSE):
    """A listed market with the venue fields the discovery filter reads (#2719): a fixture
    that carried only ``ticker`` could not model a just-closed rung."""
    return {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "status": status,
            "close_time": close_time}  # fmt: skip


def _recorder(
    tmp_path, http=None, journal=None, connect=None, clock=None, lines=None, advance=False
):
    """A recorder on fakes. ``advance``: the fake sleep moves the wall clock and the monotonic
    clock forward; otherwise both stand still."""
    http = http or Http()
    clock = clock or Clock()
    mono = [1000.0]
    sleeps: list[float] = []

    async def sleep(s):
        sleeps.append(s)
        if advance:
            clock.t += timedelta(seconds=s)
            mono[0] += s
        await asyncio.sleep(0)

    def fresh(unit, cursor, since):  # each book logged one ordinary line just now
        return [(int(clock().timestamp() * 1_000_000), "ok")], "cursor"

    http.mono = lambda: mono[0]
    client = httpx.AsyncClient(transport=httpx.MockTransport(http))
    r = rec_mod.Recorder(
        SIGNER,
        tmp_path,
        client,
        connect=connect or (lambda *a, **k: None),
        journal=journal or fresh,
        peer_journal=lambda unit, cursor, since: ([], cursor),  # the crypto unit: absent
        now=clock,
        sleep=sleep,
        out=(lines.append if lines is not None else (lambda s: None)),
        monotonic=lambda: mono[0],
        peer_trip_files=(tmp_path / "no-capture-trip-file",),  # hermetic: never the host's
    )
    return r, http, sleeps


# ── never an order: structurally ────────────────────────────────────────────────────────


def test_a_fresh_interpreter_loads_no_sibyl_exchanges_module():
    code = (
        "import importlib.util, json, sys\n"
        f"spec = importlib.util.spec_from_file_location('r', {str(_PATH)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print(json.dumps(sorted(k for k in sys.modules if k.startswith('sibyl'))))\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    mods = json.loads(res.stdout.strip().splitlines()[-1])
    assert "sibyl.research.weather_v4.book_recorder" in mods  # the import really happened
    assert [m for m in mods if m.startswith("sibyl.exchanges")] == []


def test_the_source_names_no_order_endpoint():
    for path in (_PATH, Path(br.__file__)):
        text = path.read_text()
        for word in (
            "portfolio/orders",
            "create_order",
            "batch_create",
            "cancel_order",
            "amend_order",
            "decrease_order",
            "/amend",
            "/decrease",
        ):
            assert word not in text, (path.name, word)


# ── the key ─────────────────────────────────────────────────────────────────────────────


def test_main_fails_closed_with_exit_2_even_with_the_prod_key_set(monkeypatch, capsys):
    monkeypatch.delenv(br.KEY_PATH_ENV, raising=False)
    monkeypatch.delenv(br.KEY_ID_PATH_ENV, raising=False)
    monkeypatch.setenv("KALSHI_KEY_ID", "prod-key-id")
    monkeypatch.setenv(
        "KALSHI_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
    )
    assert rec_mod.main(["--root", "/nonexistent/should-not-be-created"]) == 2
    out = capsys.readouterr().out
    assert "CONFIG ERROR" in out and "BEGIN" not in out and "prod-key-id" not in out
    assert not Path("/nonexistent/should-not-be-created").exists()


# ── REST ────────────────────────────────────────────────────────────────────────────────


def test_rest_get_is_signed_to_the_venue_spec(tmp_path):
    r, http, _ = _recorder(tmp_path, Http(markets={"KXHIGHNY": ["A"]}))
    asyncio.run(r.rest_get(br.MARKETS_PATH, {"series_ticker": "KXHIGHNY", "status": "open"}))
    req = http.requests[0]
    assert req.method == "GET" and req.url.host == "external-api.kalshi.com"
    h = req.headers
    assert h["KALSHI-ACCESS-KEY"] == "recorder-key-id"
    msg = f"{h['KALSHI-ACCESS-TIMESTAMP']}GET/trade-api/v2/markets".encode()
    KEY.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg)


@pytest.mark.parametrize("status", [401, 403, 429])
def test_own_rest_limit_stops_for_good(tmp_path, status):
    r, http, _ = _recorder(tmp_path, Http(status=status))
    with pytest.raises(br.StopForGood, match=str(status)):
        asyncio.run(r.rest_get(br.MARKETS_PATH))
    assert len(http.requests) == 1


def test_own_rest_5xx_suspends_rest_and_the_next_get_is_not_sent(tmp_path):
    r, http, _ = _recorder(tmp_path, Http(status=503))
    assert asyncio.run(r.rest_get(br.MARKETS_PATH)) is None
    assert r.susp.suspended and r.stats["rest_suspend"] == 1
    assert asyncio.run(r.rest_get(br.orderbook_path("KXHIGHNY-26OCT03-B70.5"))) is None
    assert len(http.requests) == 1 and r.stats["rest_skipped"] == 1


def test_a_refused_path_never_reaches_the_network(tmp_path):
    r, http, _ = _recorder(tmp_path)
    with pytest.raises(br.RefusedRequest):
        asyncio.run(r.rest_get("/trade-api/v2/portfolio/orders"))
    assert http.requests == []


# ── discovery, subscriptions, sequence gaps ─────────────────────────────────────────────


def _two_legs():
    return {
        s.series: [f"{s.series}-26OCT03-B1", f"{s.series}-26OCT03-B2"] for s in rec_mod.STATIONS
    }


def test_discovery_subscribes_each_series_on_both_channels_and_only_on_change(tmp_path):
    http = Http(markets=_two_legs())
    r, _, sleeps = _recorder(tmp_path, http)
    r.ws = FakeWS()
    asyncio.run(r.discover())
    assert len(http.requests) == 20 and all(q.method == "GET" for q in http.requests)
    assert {q.url.params["limit"] for q in http.requests} == {"200"}
    assert {q.url.params["status"] for q in http.requests} == {"open"}
    assert all(s >= 0 for s in sleeps)
    assert r.ws.sent == [] and len(r.dirty) == 20  # discovery only marks; the WS task sends
    asyncio.run(r.drain())
    cmds = r.ws.sent
    assert len(cmds) == 40 and {c["cmd"] for c in cmds} == {"subscribe"}
    assert {tuple(c["params"]["channels"]) for c in cmds} == {("orderbook_delta",), ("trade",)}
    asyncio.run(r.discover())  # unchanged: nothing marked, no new commands
    asyncio.run(r.drain())
    assert len(r.ws.sent) == 40 and r.stats["discovery_changes"] == 20
    assert len(r.resubs.events) == 0  # bounded by discovery itself: never in the 20/h window


def _subscribed(r, series="KXHIGHNY", ticks=("N1", "N2"), ob_sid=7, tr_sid=8):
    r.ws = FakeWS()
    r.tickers = {series: list(ticks)}
    asyncio.run(r.subscribe(series))
    ob_id, tr_id = r.ws.sent[-2]["id"], r.ws.sent[-1]["id"]

    async def ack():
        await r.handle(
            json.dumps(
                {
                    "id": ob_id,
                    "type": "subscribed",
                    "msg": {"channel": "orderbook_delta", "sid": ob_sid},
                }
            )
        )
        await r.handle(
            json.dumps(
                {"id": tr_id, "type": "subscribed", "msg": {"channel": "trade", "sid": tr_sid}}
            )
        )

    asyncio.run(ack())


def _delta(sid, seq, ticker="N1", price="0.9600", delta="-54.00", side="yes"):
    msg = {
        "market_ticker": ticker,
        "market_id": "m",
        "price_dollars": price,
        "delta_fp": delta,
        "side": side,
    }
    return json.dumps({"type": "orderbook_delta", "sid": sid, "seq": seq, "msg": msg})


def _snapshot(sid, seq, ticker="N1"):
    msg = {"market_ticker": ticker, "market_id": "m", "yes_dollars_fp": [["0.0800", "300.00"]]}
    return json.dumps({"type": "orderbook_snapshot", "sid": sid, "seq": seq, "msg": msg})


def test_every_orderbook_subscribe_pins_use_yes_price_and_trade_does_not(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    ob, tr = r.ws.sent[0], r.ws.sent[1]
    assert ob["params"] == {
        "channels": ["orderbook_delta"],
        "market_tickers": ["N1", "N2"],
        "use_yes_price": True,
    }
    assert tr["params"] == {"channels": ["trade"], "market_tickers": ["N1", "N2"]}
    assert br.USE_YES_PRICE is True


def test_a_sequence_gap_requests_a_snapshot_on_that_sid_and_too_many_stop(tmp_path):
    r, _, _ = _recorder(tmp_path, clock=Clock())
    _subscribed(r)
    n = len(r.ws.sent)

    async def feed():
        await r.handle(_snapshot(7, 1))
        await r.handle(_delta(7, 2))
        await r.handle(_delta(7, 5))  # a gap: 2 -> 5
        assert len(r.ws.sent) == n  # the reader only queues; the pump sends
        await r.drain()

    asyncio.run(feed())
    cmd = r.ws.sent[n]
    assert cmd == {"id": cmd["id"], "cmd": "update_subscription",
                   "params": {"sids": [7], "market_tickers": ["N1", "N2"], "action": "get_snapshot"}}  # fmt: skip
    assert len(r.ws.sent) == n + 1 and r.stats["seq_gaps"] == 1  # no new subscription

    async def gaps(k, first):
        for i in range(k):
            await r.handle(_delta(7, first + 2 * i))  # every frame skips one seq: a gap each

    asyncio.run(gaps(19, 7))  # 20 gaps in the hour: still running
    assert r.stats["seq_gaps"] == 20
    with pytest.raises(br.StopForGood, match="in an hour"):
        asyncio.run(gaps(1, 7 + 2 * 19))
    assert {c["cmd"] for c in r.ws.sent} <= br.WS_COMMANDS
    assert {c["params"].get("action") for c in r.ws.sent if c["cmd"] == "update_subscription"} == {
        "get_snapshot"
    }


def test_frames_are_stored_raw_and_parsed_with_their_convention(tmp_path):
    import pyarrow.parquet as pq

    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    raw_delta = _delta(7, 2, price="0.2900", delta="-54.00", side="no").encode()
    bad = json.dumps(
        {"type": "orderbook_delta", "sid": 7, "seq": 3, "msg": {"market_ticker": "N1"}}
    ).encode()

    async def feed():
        await r.handle(_snapshot(7, 1).encode())
        await r.handle(raw_delta)
        await r.handle(bad)  # missing keys: recorded with its error, never dropped
        await r.handle(b"not json")

    asyncio.run(feed())
    rows = pq.read_table(r.sink.flush()).to_pylist()
    d = next(x for x in rows if x["raw"] == raw_delta)
    assert (d["side"], d["price"], d["qty"], d["use_yes_price"]) == ("no", "0.2900", "-54.00", True)
    snap = next(x for x in rows if x["type"] == "orderbook_snapshot")
    assert json.loads(snap["levels"]) == {"yes": [["0.0800", "300.00"]], "no": []}  # absent = empty
    assert next(x for x in rows if x["raw"] == bad)["parse_error"].startswith("KeyError")
    assert next(x for x in rows if x["raw"] == b"not json")["parse_error"]
    assert r.stats["ws_parse_errors"] == 1 and r.stats["ws_unparseable"] == 1


@pytest.mark.parametrize("code", [27, 9])
def test_an_own_limit_or_auth_error_frame_stops_for_good(tmp_path, code):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    with pytest.raises(br.StopForGood, match=f"code {code}"):
        asyncio.run(
            r.handle(
                json.dumps({"id": 99, "type": "error", "sid": 7, "msg": {"code": code, "msg": "x"}})
            )
        )


@pytest.mark.parametrize("code", [10, 25])
def test_a_terminal_error_resubscribes_that_series(tmp_path, code):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    n = len(r.ws.sent)
    asyncio.run(
        r.handle(json.dumps({"type": "error", "sid": 7, "msg": {"code": code, "msg": "x"}}))
    )
    assert len(r.ws.sent) == n and r.dirty == {"KXHIGHNY"}  # marked, not sent
    asyncio.run(r.drain())
    assert [c["cmd"] for c in r.ws.sent[n:]] == ["unsubscribe", "subscribe", "subscribe"]
    assert r.ws.sent[n]["params"] == {"sids": [7, 8]}


def test_an_other_error_frame_is_only_logged(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    n = len(r.ws.sent)
    asyncio.run(
        r.handle(
            json.dumps({"type": "error", "msg": {"code": 7, "msg": "Unknown subscription ID"}})
        )
    )
    assert len(r.ws.sent) == n


def test_maintenance_reconnects_do_not_count_toward_the_hourly_limit(tmp_path):
    thursday_4am_et = datetime(2026, 10, 8, 8, 0, tzinfo=UTC)  # 04:00 EDT, a Thursday
    clock = Clock()
    clock.t = thursday_4am_et
    r, _, sleeps = _recorder(tmp_path, connect=_rejecting(*([502] * 15), 403), clock=clock)
    with pytest.raises(br.StopForGood, match="handshake 403"):
        asyncio.run(r.ws_loop())
    assert r.stats["ws_reconnects"] == 15 and sleeps == [300] * 15


# ── the book-side tripwire ──────────────────────────────────────────────────────────────


def test_a_book_burst_suspends_rest_keeps_ws_and_resumes_after_30_quiet_minutes(tmp_path):
    clock = Clock()
    burst = {"on": True}

    def journal(unit, cursor, since):
        now_us = int(clock().timestamp() * 1_000_000)
        lines = [(now_us, "ok")]  # the positive control: each book is alive
        if burst["on"] and unit == "sibyl-paper-weather":
            lines.append((now_us, "Rate limited (attempt 1), backing off 500ms"))
        return lines, "cursor"

    lines: list[str] = []
    r, http, _ = _recorder(
        tmp_path, Http(markets=_two_legs()), journal=journal, clock=clock, lines=lines
    )
    clock.t += timedelta(minutes=1)  # the burst comes after the recorder started
    asyncio.run(r.trip_check())
    assert r.susp.suspended
    asyncio.run(r.discover())
    assert http.requests == []  # discovery suspended
    burst["on"] = False
    clock.t += timedelta(minutes=29)
    asyncio.run(r.trip_check())
    assert r.susp.suspended
    clock.t += timedelta(minutes=1)
    asyncio.run(r.trip_check())
    assert not r.susp.suspended
    assert any("REST suspend" in ln for ln in lines) and any("REST resume" in ln for ln in lines)


def test_while_rest_is_suspended_the_ws_keeps_recording_repairing_and_reconnecting(tmp_path):
    """A suspension stops REST only. The open WebSocket still records every frame on both
    channels, still repairs a gap (get_snapshot) and a terminal error (resubscribe), and a
    reconnect resubscribes from the CACHED tickers; not one REST request is sent."""
    import pyarrow.parquet as pq

    def journal(unit, cursor, since):
        lines = [(T0_US + 1, "ok")]
        if unit == "sibyl-paper-weather":
            lines.append((T0_US + 1, "Rate limited (attempt 1), backing off 500ms"))
        return lines, "cursor"

    r, http, _ = _recorder(tmp_path, Http(markets=_two_legs()), journal=journal)
    _subscribed(r)
    asyncio.run(r.trip_check())
    assert r.susp.suspended
    n = len(r.ws.sent)
    trade = ASYNCAPI_TRADE_MSG

    async def feed():
        await r.handle(_snapshot(7, 1))
        await r.handle(_delta(7, 2))
        await r.handle(json.dumps({"type": "trade", "sid": 8, "seq": 1, "msg": trade}))
        await r.handle(_delta(7, 5))  # a gap: 2 -> 5
        await r.handle(json.dumps({"type": "error", "sid": 7, "msg": {"code": 10, "msg": "x"}}))
        await r.drain()
        await r.discover()
        await r.qa_one("N1")

    asyncio.run(feed())
    assert r.susp.suspended and http.requests == [] and r.stats["rest_skipped"] >= 21
    assert [c["cmd"] for c in r.ws.sent[n:]] == [
        "update_subscription", "unsubscribe", "subscribe", "subscribe",
    ]  # fmt: skip
    assert r.ws.sent[n]["params"]["action"] == "get_snapshot"
    rows = pq.read_table(r.sink.flush()).to_pylist()
    ws = [(x["type"], x["seq"]) for x in rows if x["kind"] == "ws"]
    assert {("orderbook_snapshot", 1), ("orderbook_delta", 2), ("trade", 1),
            ("orderbook_delta", 5)} <= set(ws)  # fmt: skip

    class Done(Exception):
        pass

    socks: list[FakeWS] = []

    def connect(*a, **k):
        if socks:
            raise Done
        socks.append(FakeWS())  # empty: its first recv closes the connection

        class CM:
            async def __aenter__(self):
                return socks[-1]

            async def __aexit__(self, *exc):
                return False

        return CM()

    r.connect = connect
    with pytest.raises(Done):
        asyncio.run(r.ws_loop())
    assert [(c["cmd"], c["params"]["market_tickers"]) for c in socks[0].sent] == [
        ("subscribe", ["N1", "N2"]), ("subscribe", ["N1", "N2"]),
    ]  # fmt: skip
    assert r.susp.suspended and http.requests == [] and r.stats["ws_reconnects"] == 1


def test_unreadable_journals_suspend_then_stop_on_the_third(tmp_path):
    r, _, _ = _recorder(tmp_path, journal=lambda unit, cursor, since: None)
    asyncio.run(r.trip_check())
    assert r.susp.suspended
    asyncio.run(r.trip_check())
    with pytest.raises(br.StopForGood, match="unreadable"):
        asyncio.run(r.trip_check())


# ── the WebSocket handshake ─────────────────────────────────────────────────────────────


def _rejecting(*statuses):
    seq = list(statuses)

    def connect(*a, **k):
        raise InvalidStatus(Response(seq.pop(0), "x", Headers()))

    return connect


@pytest.mark.parametrize("status", [401, 403, 429])
def test_own_ws_handshake_limit_stops_for_good(tmp_path, status):
    r, _, _ = _recorder(tmp_path, connect=_rejecting(status))
    with pytest.raises(br.StopForGood, match=f"handshake {status}"):
        asyncio.run(r.ws_loop())


def test_a_5xx_handshake_reconnects_with_backoff_before_a_403_stops(tmp_path):
    r, _, sleeps = _recorder(tmp_path, connect=_rejecting(502, 503, 403))
    with pytest.raises(br.StopForGood, match="handshake 403"):
        asyncio.run(r.ws_loop())
    assert r.stats["ws_reconnects"] == 2 and sleeps == [30, 60]


def test_the_handshake_carries_the_signed_ws_headers(tmp_path):
    seen = {}

    def connect(url, **kw):
        seen.update(url=url, **kw)
        raise InvalidStatus(Response(403, "x", Headers()))

    r, _, _ = _recorder(tmp_path, connect=connect)
    with pytest.raises(br.StopForGood):
        asyncio.run(r.ws_loop())
    h = seen["additional_headers"]
    assert seen["url"] == "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
    msg = f"{h['KALSHI-ACCESS-TIMESTAMP']}GET/trade-api/ws/v2".encode()
    KEY.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg)


# ── run(): exit codes ───────────────────────────────────────────────────────────────────


def test_run_returns_3_when_a_tripwire_stops_it_and_0_on_sigterm(tmp_path):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path / "a", connect=_rejecting(429), lines=lines)

    async def go(rec, stop_now):
        stop = asyncio.Event()
        if stop_now:
            stop.set()
        return await rec.run(stop)

    assert asyncio.run(go(r, False)) == 3
    assert any("STOPPED FOR GOOD" in ln for ln in lines)
    assert any(ln.startswith("v4-forward SUMMARY recorder") for ln in lines)

    def hanging(*a, **k):
        class CM:
            async def __aenter__(self):
                await asyncio.sleep(3600)

            async def __aexit__(self, *exc):
                return False

        return CM()

    r2, _, _ = _recorder(tmp_path / "b", connect=hanging)
    assert asyncio.run(go(r2, True)) == 0


# ═══ round-1 fold (tau, 2026-10-06): B1-B13 ═════════════════════════════════════════════


class Done(Exception):
    pass


async def _feed(r, *frames):
    for f in frames:
        await r.handle(f)


def _parquet_rows(root):
    import pyarrow.parquet as pq

    return [row for p in sorted(root.rglob("*.parquet")) for row in pq.read_table(p).to_pylist()]


# B1 ── nothing blocks the event loop ─────────────────────────────────────────────────────


def test_the_journal_read_runs_off_the_loop_while_frames_are_handled(tmp_path):
    marks: dict[str, float] = {}

    def slow_journal(unit, cursor, since):
        marks.setdefault("start", time.monotonic())
        time.sleep(0.3)  # a REAL block, in the worker thread
        marks["end"] = time.monotonic()
        return [(T0_US, "ok")], "cursor"

    r, _, _ = _recorder(tmp_path, journal=slow_journal)
    _subscribed(r)
    handled: list[float] = []

    async def feeder():
        for i in range(30):
            await r.handle(_delta(7, i + 1))
            handled.append(time.monotonic())
            await asyncio.sleep(0.02)

    async def go():
        await asyncio.gather(r.trip_check(), feeder())

    asyncio.run(go())
    assert any(marks["start"] < t < marks["end"] for t in handled)


def test_the_parquet_write_runs_off_the_loop_and_keeps_what_arrives_meanwhile(
    tmp_path, monkeypatch
):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    real = r.sink.write
    marks: dict[str, float] = {}

    def slow_write(rows):
        marks.setdefault("start", time.monotonic())  # the FIRST write only
        time.sleep(0.3)
        out = real(rows)
        marks.setdefault("end", time.monotonic())
        return out

    monkeypatch.setattr(r.sink, "write", slow_write)
    handled: list[float] = []

    async def feeder():
        for i in range(20):
            await r.handle(_delta(7, i + 1))
            handled.append(time.monotonic())
            await asyncio.sleep(0.02)

    async def go():
        await asyncio.gather(r.flush(), feeder())
        await r.flush()  # the rows that arrived during the first write

    asyncio.run(go())
    assert any(marks["start"] < t < marks["end"] for t in handled)
    deltas = [x for x in _parquet_rows(tmp_path) if x["type"] == "orderbook_delta"]
    assert sorted(x["seq"] for x in deltas) == list(range(1, 21))


def test_a_failed_periodic_write_keeps_the_batch_for_the_next_flush(tmp_path, monkeypatch):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, lines=lines)
    r.event("one")
    real = r.sink.write
    monkeypatch.setattr(r.sink, "write", lambda rows: (_ for _ in ()).throw(OSError("disk")))
    asyncio.run(r.flush())
    assert r.stats["flush_errors"] == 1 and any("parquet write failed" in ln for ln in lines)
    monkeypatch.setattr(r.sink, "write", real)
    asyncio.run(r.flush())
    raws = [x["raw"] for x in _parquet_rows(tmp_path)]
    assert raws[0] == b"one" and any(b"parquet write failed" in x for x in raws)


# B2 ── the journal tripwire's positive control and cursors ──────────────────────────────


def test_a_blind_tripwire_suspends_rest_and_logs_each_transition(tmp_path):
    clock = Clock()
    lines: list[str] = []
    feed = {u: [] for u in br.BOOK_UNITS}

    def journal(unit, cursor, since):
        return feed[unit], cursor or "c"

    r, http, _ = _recorder(
        tmp_path, Http(markets=_two_legs()), journal=journal, clock=clock, lines=lines
    )
    old = int((clock.t - timedelta(minutes=30)).timestamp() * 1_000_000)
    feed.update({u: [(old, "ok")] for u in br.BOOK_UNITS})  # exactly 30 min old: still seen
    asyncio.run(r.trip_check())
    assert not r.susp.suspended and r.stats["trip_blind"] == 0
    feed.update({u: [] for u in br.BOOK_UNITS})
    clock.t += timedelta(microseconds=1)  # now that line is too old: blind
    asyncio.run(r.trip_check())
    assert r.susp.suspended and r.stats["trip_blind"] == 1 and r.stats["rest_suspend"] == 1
    assert any("tripwire BLIND" in ln for ln in lines)
    asyncio.run(r.discover())
    assert http.requests == []  # fail closed: REST waits
    clock.t += timedelta(minutes=1)
    now_us = int(clock.t.timestamp() * 1_000_000)
    feed.update({u: [(now_us, "ok")] for u in br.BOOK_UNITS})
    asyncio.run(r.trip_check())
    assert any("tripwire sees" in ln for ln in lines) and r.susp.suspended  # 30 quiet min first
    clock.t += timedelta(minutes=30)
    feed.update({u: [(int(clock.t.timestamp() * 1_000_000), "ok")] for u in br.BOOK_UNITS})
    asyncio.run(r.trip_check())
    assert not r.susp.suspended and "trip_blind=1" in r.summary()


def test_one_silent_book_is_enough_to_be_blind(tmp_path):
    def journal(unit, cursor, since):
        return ([(T0_US, "ok")] if unit == br.BOOK_UNITS[0] else []), "c"

    r, _, _ = _recorder(tmp_path, journal=journal)
    asyncio.run(r.trip_check())
    assert r.susp.suspended and r.blind == {br.BOOK_UNITS[1]}


def test_progress_is_the_cursor_and_the_first_read_covers_the_control(tmp_path):
    calls: list[tuple] = []

    def journal(unit, cursor, since):
        calls.append((unit, cursor, since))
        return [(T0_US, "ok")], f"{unit}@{len(calls)}"

    r, _, _ = _recorder(tmp_path, journal=journal)
    asyncio.run(r.trip_check())
    asyncio.run(r.trip_check())
    since = T0_US // 1_000_000 - 1800  # the recorder's start minus the 30-min control
    u0, u1 = br.BOOK_UNITS
    assert calls == [
        (u0, None, since), (u1, None, since), (u0, f"{u0}@1", since), (u1, f"{u1}@2", since),
    ]  # fmt: skip


def test_book_errors_count_only_after_the_recorder_started(tmp_path):
    feed: dict[str, list] = {"lines": [(T0_US, "Rate limited (attempt 1), backing off")]}

    def journal(unit, cursor, since):
        return [(T0_US, "ok"), *feed["lines"]], "c"

    r, _, _ = _recorder(tmp_path, journal=journal)
    asyncio.run(r.trip_check())  # a line AT the start, read for the control: not counted
    assert not r.susp.suspended
    feed["lines"] = [(T0_US + 1, "Rate limited (attempt 1), backing off")]
    asyncio.run(r.trip_check())
    assert r.susp.suspended


def test_a_readable_check_resets_the_unreadable_run(tmp_path):
    mode = {"ok": False}

    def journal(unit, cursor, since):
        return ([(T0_US, "ok")], "c") if mode["ok"] else None

    r, _, _ = _recorder(tmp_path, journal=journal)
    for ok in (False, False, True, False, False):  # never 3 unreadable in a row
        mode["ok"] = ok
        asyncio.run(r.trip_check())
    assert r.unreadable == 2 and r.stats["trip_unreadable"] == 4
    mode["ok"] = False
    with pytest.raises(br.StopForGood, match="3 checks in a row"):
        asyncio.run(r.trip_check())


def _fake_journalctl(tmp_path, monkeypatch, out=b"", rc=0, delay=0.0):
    """A ``journalctl`` on PATH that records its argv and whether its stdin is /dev/null."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    seen = tmp_path / "seen.json"
    script = bindir / "journalctl"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, stat, sys, time\n"
        "st, null = os.fstat(0), os.stat('/dev/null')\n"
        "devnull = stat.S_ISCHR(st.st_mode) and st.st_rdev == null.st_rdev\n"
        f"open({str(seen)!r}, 'w').write(json.dumps([sys.argv[1:], devnull]))\n"
        f"time.sleep({delay})\n"
        f"sys.stdout.buffer.write({out!r})\n"
        f"sys.exit({rc})\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return seen


def _jline(ts, msg, cursor):
    return (
        json.dumps({"__REALTIME_TIMESTAMP": str(ts), "MESSAGE": msg, "__CURSOR": cursor}) + "\n"
    ).encode()


def test_the_real_read_journal_first_read_and_its_exact_command(tmp_path, monkeypatch):
    out = _jline(5, "Hi", "c1") + _jline(6, "caf\xe9", "c2") + b'{"bad utf8": "\xff"}\n'[:0]
    seen = _fake_journalctl(tmp_path, monkeypatch, out=out)
    rd, wr = os.pipe()  # our own fd 0 is a pipe, so only stdin=DEVNULL gives the child /dev/null
    saved = os.dup(0)
    os.dup2(rd, 0)
    try:
        got = rec_mod.read_journal("sibyl-paper-weather", None, 1234)
    finally:
        os.dup2(saved, 0)
        for fd in (saved, rd, wr):
            os.close(fd)
    assert got == ([(5, "Hi"), (6, "caf\xe9")], "c2")
    argv, devnull = json.loads(seen.read_text())
    assert argv == ["--user", "-u", "sibyl-paper-weather", "--since", "@1234",
                    "-o", "json", "--no-pager", "-q"]  # fmt: skip
    assert devnull is True


def test_the_real_read_journal_resumes_after_its_cursor_and_keeps_it(tmp_path, monkeypatch):
    seen = _fake_journalctl(tmp_path, monkeypatch, out=b"")
    assert rec_mod.read_journal("u", "s=abc;i=9", 1234) == ([], "s=abc;i=9")  # nothing new
    argv, _ = json.loads(seen.read_text())
    assert argv == ["--user", "-u", "u", "--after-cursor", "s=abc;i=9",
                    "-o", "json", "--no-pager", "-q"]  # fmt: skip


def test_the_real_read_journal_survives_invalid_utf8(tmp_path, monkeypatch):
    raw = b'{"__REALTIME_TIMESTAMP": "7", "MESSAGE": "a\xffb", "__CURSOR": "c"}\n'
    _fake_journalctl(tmp_path, monkeypatch, out=raw)
    assert rec_mod.read_journal("u", None, 0) == ([(7, "a�b")], "c")


@pytest.mark.parametrize(
    ("out", "rc", "delay"),
    [(b"", 1, 0.0), (b"{not json\n", 0, 0.0), (b'{"MESSAGE": "x"}\n', 0, 0.0),
     (_jline(1, "x", "c"), 0, 2.0)],
)  # fmt: skip
def test_the_real_read_journal_fails_closed(tmp_path, monkeypatch, out, rc, delay):
    monkeypatch.setattr(br, "JOURNAL_TIMEOUT_S", 0.5)
    _fake_journalctl(tmp_path, monkeypatch, out=out, rc=rc, delay=delay)
    assert rec_mod.read_journal("u", None, 0) is None


def test_the_real_read_journal_without_journalctl_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # an empty directory
    assert rec_mod.read_journal("u", None, 0) is None


# B3/B4 ── the trade direction, and every priced row's convention ─────────────────────────


def test_every_row_declares_its_price_convention(tmp_path):
    r, _, _ = _recorder(tmp_path, Http(markets=_two_legs()))
    _subscribed(r)
    without_legacy = {k: v for k, v in ASYNCAPI_TRADE_MSG.items() if k != "taker_side"}
    asyncio.run(_feed(r, _snapshot(7, 1), _delta(7, 2),
                      json.dumps({"type": "trade", "sid": 8, "seq": 1, "msg": without_legacy})))  # fmt: skip
    asyncio.run(r.discover())
    asyncio.run(r.qa_one("KXHIGHNY-26OCT03-B70.5"))
    r.event("hello")
    r.sink.flush()
    by = {(x["kind"], x["type"]): x for x in _parquet_rows(tmp_path)}
    assert by[("ws", "orderbook_snapshot")]["price_convention"] == "yes_leg"
    assert by[("ws", "orderbook_delta")]["price_convention"] == "yes_leg"
    trade = by[("ws", "trade")]
    assert trade["use_yes_price"] is None and by[("event", "event")]["use_yes_price"] is None
    assert (trade["price_convention"], trade["side"], trade["price"], trade["parse_error"]) == (
        "yes_price", "no", "0.3600", None,
    )  # fmt: skip
    qa = by[("qa", "orderbook")]
    assert (qa["price_convention"], qa["use_yes_price"]) == ("rest_bids_no_leg", None)
    assert by[("discovery", "markets")]["price_convention"] is None
    assert by[("event", "event")]["price_convention"] is None
    assert by[("ws", "subscribed")]["price_convention"] is None


def test_a_qa_row_keeps_the_venues_bytes_and_parses_them(tmp_path):
    r, _, _ = _recorder(tmp_path)
    asyncio.run(r.qa_one("KXHIGHNY-26OCT03-B70.5"))
    r.sink.flush()
    rows = [x for x in _parquet_rows(tmp_path) if x["kind"] == "qa"]
    assert len(rows) == 1
    row = rows[0]
    assert row["raw"] == VENUE_OB  # the bytes as received, not re-serialized
    levels = json.loads(row["levels"])
    assert levels["yes"] == [["0.0100", "371.38"]] and levels["no"][-1] == ["0.9800", "28.00"]
    assert row["parse_error"] is None and r.stats["qa_snapshots"] == 1


def test_the_removed_integer_shape_is_a_qa_parse_error(tmp_path):
    removed = json.dumps({"orderbook": {"yes": [[1, 5]], "no": [[97, 9]]}}).encode()
    r, _, _ = _recorder(tmp_path, Http(qa_body=removed))
    asyncio.run(r.qa_one("KXHIGHNY-26OCT03-B70.5"))
    r.sink.flush()
    row = next(x for x in _parquet_rows(tmp_path) if x["kind"] == "qa")
    assert row["parse_error"].startswith("KeyError") and row["levels"] is None
    assert row["raw"] == removed and r.stats["qa_parse_errors"] == 1


def test_a_qa_ticker_off_the_allowlist_is_skipped_not_fatal(tmp_path):
    lines: list[str] = []
    r, http, _ = _recorder(tmp_path, lines=lines)
    asyncio.run(r.qa_one("lowercase-ticker"))
    assert http.requests == [] and any("QA skipped" in ln for ln in lines)


# B5 ── the venue's per-sid sequence, on every sequenced frame ─────────────────────────────


def test_a_snapshot_after_a_lost_delta_on_a_shared_sid_is_a_gap(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    n = len(r.ws.sent)
    # market A's snapshot seq 1; the delta seq 2 is lost; market B's snapshot seq 3
    asyncio.run(_feed(r, _snapshot(7, 1, "N1"), _snapshot(7, 3, "N2")))
    asyncio.run(r.drain())
    assert r.stats["seq_gaps"] == 1 and r.ws.sent[n]["params"]["action"] == "get_snapshot"


def test_an_ok_or_error_frame_carrying_the_next_seq_is_not_a_gap(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    n = len(r.ws.sent)
    ok = json.dumps({"type": "ok", "id": 50, "sid": 7, "seq": 3, "msg": {}})
    err = json.dumps(
        {"type": "error", "id": 51, "sid": 7, "seq": 5, "msg": {"code": 7, "msg": "x"}}
    )
    asyncio.run(_feed(r, _snapshot(7, 1), _delta(7, 2), ok, _delta(7, 4), err, _delta(7, 6)))
    assert r.stats["seq_gaps"] == 0 and len(r.ws.sent) == n and r.last_seq[7] == 6


def test_after_a_gap_the_new_seq_is_the_baseline(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    asyncio.run(_feed(r, _snapshot(7, 1), _delta(7, 2), _delta(7, 5), _delta(7, 6), _delta(7, 8)))
    assert r.stats["seq_gaps"] == 2 and r.last_seq[7] == 8  # 2->5 and 6->8; 5->6 is fine


def test_a_stale_seq_is_counted_with_no_snapshot_request(tmp_path):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, lines=lines)
    _subscribed(r)
    n = len(r.ws.sent)
    asyncio.run(_feed(r, _snapshot(7, 1), _delta(7, 2), _delta(7, 2), _delta(7, 1)))
    assert r.stats["seq_stale"] == 2 and r.stats["seq_gaps"] == 0 and len(r.ws.sent) == n
    assert r.last_seq[7] == 2 and any("stale seq" in ln for ln in lines)


def test_a_trade_gap_is_counted_but_never_snapshotted(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    n = len(r.ws.sent)
    t1 = json.dumps({"type": "trade", "sid": 8, "seq": 1, "msg": ASYNCAPI_TRADE_MSG})
    t3 = json.dumps({"type": "trade", "sid": 8, "seq": 3, "msg": ASYNCAPI_TRADE_MSG})
    asyncio.run(_feed(r, t1, t3))
    assert r.stats["trade_seq_gaps"] == 1 and r.stats["seq_gaps"] == 0
    assert len(r.ws.sent) == n and len(r.resubs.events) == 0


def test_an_untracked_sid_is_never_sequence_checked(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    asyncio.run(_feed(r, _delta(99, 1), _delta(99, 5)))
    assert r.stats["seq_gaps"] == 0 and 99 not in r.last_seq


# B6 ── the command-rate stops are reachable and count what they claim ───────────────────


def test_twenty_one_terminal_resubscribes_in_an_hour_stop_for_good(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)

    async def cycles(k):
        for _ in range(k):
            ob_sid = r.sids[("KXHIGHNY", "orderbook_delta")]
            await r.handle(json.dumps({"type": "error", "sid": ob_sid,
                                       "msg": {"code": 10, "msg": "Channel error"}}))  # fmt: skip
            await r.drain()
            ob_id, tr_id = r.ws.sent[-2]["id"], r.ws.sent[-1]["id"]
            for cid, ch in ((ob_id, "orderbook_delta"), (tr_id, "trade")):
                new = 100 + cid
                await r.handle(json.dumps({"id": cid, "type": "subscribed",
                                           "msg": {"channel": ch, "sid": new}}))  # fmt: skip

    asyncio.run(cycles(20))
    assert r.stats["terminal_resubscribes"] == 20
    with pytest.raises(br.StopForGood, match="in an hour"):
        asyncio.run(cycles(1))


def test_more_than_6_reconnects_in_an_hour_stop_after_the_full_backoff(tmp_path):
    r, _, sleeps = _recorder(tmp_path, connect=_rejecting(*([502] * 7)))
    with pytest.raises(br.StopForGood, match="more than 6 reconnects"):
        asyncio.run(r.ws_loop())
    assert sleeps == [30, 60, 120, 240, 480, 480] and r.stats["ws_reconnects"] == 7
    assert r.susp.rest_allowed  # a WS handshake 5xx only reconnects; REST is not suspended


# B7 ── one owner for WS commands ───────────────────────────────────────────────────────────


def test_pending_is_written_before_the_send(tmp_path):
    r, _, _ = _recorder(tmp_path)
    seen: list[bool] = []

    class Probe(FakeWS):
        async def send(self, text):
            seen.append(json.loads(text)["id"] in r.pending)
            await super().send(text)

    r.ws = Probe()
    r.tickers = {"KXHIGHNY": ["N1"]}
    asyncio.run(r.subscribe("KXHIGHNY"))
    assert seen == [True, True]


def test_a_rejected_subscribe_is_counted_logged_and_retried_through_the_window(tmp_path):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, lines=lines)
    r.ws = FakeWS()
    r.tickers = {"KXHIGHNY": ["N1", "N2"]}
    asyncio.run(r.subscribe("KXHIGHNY"))
    ob_id = r.ws.sent[0]["id"]
    rejected = json.dumps({"type": "error", "id": ob_id, "msg": {"code": 18, "msg": "bad"}})
    asyncio.run(r.handle(rejected))
    assert r.stats["subscribe_rejected"] == 1 and ob_id not in r.pending
    assert r.dirty == {"KXHIGHNY"} and len(r.resubs.events) == 1
    assert any("rejected" in ln for ln in lines) and "subscribe_rejected=1" in r.summary()
    n = len(r.ws.sent)
    asyncio.run(r.drain())
    assert [c["cmd"] for c in r.ws.sent[n:]] == ["subscribe", "subscribe"]


def test_only_the_ws_task_sends_what_discovery_marks(tmp_path):
    r, _, _ = _recorder(tmp_path, Http(markets=_two_legs()))
    senders: list[str] = []

    class Blocking(FakeWS):
        async def send(self, text):
            senders.append(asyncio.current_task().get_name())
            await super().send(text)

        async def recv(self, decode=None):
            await asyncio.sleep(3600)

    ws = Blocking()

    async def go():
        session = asyncio.create_task(r.session(ws))
        await asyncio.sleep(0)
        assert ws.sent == []  # nothing to subscribe yet
        await r.discover()
        for _ in range(500):
            if len(ws.sent) == 40:
                break
            await asyncio.sleep(0)
        session.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await session

    asyncio.run(go())
    assert len(ws.sent) == 40 and set(senders) == {"ws-pump"}


def test_a_send_on_a_closed_socket_reconnects_and_ends_no_other_task(tmp_path):
    socks: list[FakeWS] = []

    class Closing(FakeWS):
        async def send(self, text):
            raise ConnectionClosed(None, None)

    def connect(*a, **k):
        if socks:
            raise Done
        socks.append(Closing())

        class CM:
            async def __aenter__(self):
                return socks[-1]

            async def __aexit__(self, *exc):
                return False

        return CM()

    r, _, _ = _recorder(tmp_path, connect=connect)
    r.tickers = {"KXHIGHNY": ["N1"]}
    with pytest.raises(Done):
        asyncio.run(r.ws_loop())
    assert r.stats["ws_reconnects"] == 1 and r.ws is None


# B8 ── a stop for good always wins the exit code ──────────────────────────────────────────


def test_a_stop_for_good_wins_over_a_crash_in_the_same_wakeup(tmp_path):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, lines=lines)

    async def broken():
        raise RuntimeError("discovery broke")

    async def stopped():
        raise br.OwnVenueStop("own WS error code 27")

    r.discover, r.ws_loop = broken, stopped
    assert asyncio.run(r.run(asyncio.Event())) == 3
    assert any("STOPPED FOR GOOD" in ln for ln in lines)
    assert any("also ended" in ln and "RuntimeError" in ln for ln in lines)


def test_a_final_write_failure_after_a_stop_keeps_exit_3(tmp_path, monkeypatch):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, connect=_rejecting(429), lines=lines)
    monkeypatch.setattr(r.sink, "write", lambda rows: (_ for _ in ()).throw(OSError("disk")))
    assert asyncio.run(r.run(asyncio.Event())) == 3
    assert any("the final write failed" in ln for ln in lines)


def test_sigterm_flushes_the_buffer_and_prints_a_final_summary(tmp_path):
    lines: list[str] = []

    async def forever(s):
        await asyncio.sleep(3600)

    def hanging(*a, **k):
        class CM:
            async def __aenter__(self):
                await asyncio.sleep(3600)

            async def __aexit__(self, *exc):
                return False

        return CM()

    r, _, _ = _recorder(tmp_path, connect=hanging, lines=lines)
    r.sleep = forever  # no periodic flush can run: only the final one writes
    stop = asyncio.Event()
    stop.set()
    assert asyncio.run(r.run(stop)) == 0
    assert any(x["raw"] == b"starting" for x in _parquet_rows(tmp_path))
    assert any(ln.startswith("v4-forward SUMMARY recorder final day=2026-10-03") for ln in lines)


def test_the_flush_rolls_the_summary_across_et_midnight_with_per_day_files(tmp_path):
    clock = Clock()
    clock.t = datetime(2026, 10, 4, 3, 59, tzinfo=UTC)  # 23:59 EDT on 10-03
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, clock=clock, lines=lines)
    r.event("x")
    asyncio.run(r.flush())
    assert not any("SUMMARY" in ln for ln in lines) and r.stats["files"] == 1
    clock.t += timedelta(minutes=2)  # 00:01 EDT on 10-04
    asyncio.run(r.flush())
    day1 = [ln for ln in lines if ln.startswith("v4-forward SUMMARY recorder day=2026-10-03")]
    assert len(day1) == 1 and " files=1 " in day1[0] and r.stats_day == date(2026, 10, 4)
    assert r.stats["files"] == 0 and " files=0 " in r.summary()


# B9 ── a bad frame never kills a task or a flush ──────────────────────────────────────────


def test_poisoned_frames_never_kill_the_task_or_the_flush(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    poison = [
        b"null",
        b"[1, 2]",
        json.dumps({"type": "orderbook_snapshot", "sid": 70, "seq": 1, "msg": [1]}),
        json.dumps({"type": 5, "sid": 70, "seq": 3, "msg": {}}),
        json.dumps({"type": "orderbook_delta", "sid": 70, "seq": "3", "msg": {}}),
        json.dumps({"type": "orderbook_delta", "sid": True, "seq": 2**63, "msg": {}}),
        json.dumps({"type": "error", "id": [1], "sid": [7], "msg": {"code": [10], "msg": 5}}),
        json.dumps({"type": "subscribed", "id": {"a": 1}, "msg": {"sid": "x"}}),
        json.dumps({"type": "trade", "sid": 8, "seq": 1, "msg": {"market_ticker": 5}}),
    ]
    asyncio.run(_feed(r, *poison, _snapshot(7, 1), _delta(7, 2)))
    r.sink.flush()
    ws = [x for x in _parquet_rows(tmp_path) if x["kind"] == "ws"]
    assert len(ws) == 2 + len(poison) + 2  # the two acks, every poisoned frame, two good ones
    assert all(x["parse_error"] for x in ws[2 : 2 + len(poison)])
    assert (ws[-1]["type"], ws[-1]["seq"], ws[-1]["parse_error"]) == ("orderbook_delta", 2, None)


# B10 ── REST hygiene ───────────────────────────────────────────────────────────────────────


def test_a_suspension_that_begins_during_the_pacing_wait_stops_the_request(tmp_path):
    r, http, _ = _recorder(tmp_path)
    asyncio.run(r.rest_get(br.MARKETS_PATH))

    async def suspending_sleep(s):
        r.susp.observe(r.now(), 1)  # a book burst lands while the GET waits its turn

    r.sleep = suspending_sleep
    assert asyncio.run(r.rest_get(br.MARKETS_PATH)) is None
    assert len(http.requests) == 1 and r.stats["rest_skipped"] == 1


def test_rest_requests_are_at_least_a_second_apart(tmp_path):
    r, http, _ = _recorder(tmp_path, Http(markets=_two_legs()), advance=True)
    asyncio.run(r.discover())
    gaps = [b - a for a, b in zip(http.times, http.times[1:], strict=False)]
    assert len(http.times) == 20 and min(gaps) >= rec_mod.REST_GAP_S == 1.0


def test_a_non_json_200_is_logged_and_skipped(tmp_path):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, Http(body=b"<html>maintenance</html>"), lines=lines)
    asyncio.run(r.discover())
    asyncio.run(r.qa_one("KXHIGHNY-26OCT03-B70.5"))
    assert r.tickers == {} and r.stats["rest_bad_body"] == 21
    assert any("non-JSON" in ln for ln in lines)


def test_a_market_without_a_ticker_leaves_the_cached_tickers(tmp_path):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, Http(market_rows=[{"ticker": "A"}, {"title": "no ticker"}]),
                        lines=lines)  # fmt: skip
    r.tickers = {"KXHIGHNY": ["OLD"]}
    asyncio.run(r.discover())
    assert r.tickers == {"KXHIGHNY": ["OLD"]} and r.dirty == set()
    assert any("without a ticker" in ln for ln in lines)


# B11 ── QA is one continuous rotation ──────────────────────────────────────────────────────


def test_qa_is_one_continuous_rotation_of_30_gets_an_hour(tmp_path):
    clock = Clock()
    r, http, _ = _recorder(tmp_path, clock=clock, advance=True)
    r.tickers = {"KXHIGHNY": [f"KXHIGHNY-26OCT03-B{i}" for i in range(70)]}
    real = r.sleep

    async def sleep(s):
        await real(s)
        if clock.t >= T0 + timedelta(hours=3):
            raise Done

    r.sleep = sleep
    with pytest.raises(Done):
        asyncio.run(r.qa_loop())
    per_hour = Counter(int((t - 1000.0) // 3600) for t in http.times)
    assert [per_hour[h] for h in range(3)] == [30, 30, 30]
    tickers = [q.url.path.split("/")[-2] for q in http.requests]
    assert tickers[:70] == sorted(r.tickers["KXHIGHNY"]) and tickers[70] == tickers[0]


# B12 ── the key ID ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("key_id", [b"recorder-key-id", b"\xff\xfe-not-utf8"])
def test_main_fails_closed_with_exit_2_on_a_bad_key_id(tmp_path, monkeypatch, capsys, key_id):
    from cryptography.hazmat.primitives import serialization

    pem = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    (tmp_path / "k.pem").write_bytes(pem)
    (tmp_path / "k.id").write_bytes(key_id)
    monkeypatch.setenv(br.KEY_PATH_ENV, str(tmp_path / "k.pem"))
    monkeypatch.setenv(br.KEY_ID_PATH_ENV, str(tmp_path / "k.id"))
    root = tmp_path / "root"
    assert rec_mod.main(["--root", str(root)]) == 2
    out = capsys.readouterr().out
    assert "CONFIG ERROR" in out and "recorder-key-id" not in out and not root.exists()


# panel survivors ──────────────────────────────────────────────────────────────────────────


def test_the_connection_options_are_pinned(tmp_path):
    seen: dict = {}

    def connect(url, **kw):
        seen.update(kw)
        raise InvalidStatus(Response(403, "x", Headers()))

    r, _, _ = _recorder(tmp_path, connect=connect)
    with pytest.raises(br.StopForGood):
        asyncio.run(r.ws_loop())
    assert (seen["ping_interval"], seen["ping_timeout"], seen["max_size"]) == (20, 10, 2**23)
    assert seen["user_agent_header"] == rec_mod.USER_AGENT


# ═══ round-2 fold (tau, 2026-10-06): R2-1..R2-8 ══════════════════════════════════════════


async def _settle(n=60):
    for _ in range(n):
        await asyncio.sleep(0)


class FakeVenue(FakeWS):
    """A venue model for the command owner: it assigns sids, acks each subscribe through recv
    (held back on demand), can reject one channel once, forgets unsubscribed sids, and its
    send genuinely yields."""

    def __init__(self, hold=False, reject=()):
        super().__init__()
        self.q: asyncio.Queue = asyncio.Queue()
        self.next_sid, self.active, self.held = 100, set(), []
        self.hold, self.reject = hold, set(reject)

    async def send(self, text):
        await asyncio.sleep(0)  # a send that yields to the reader
        cmd = json.loads(text)
        self.sent.append(cmd)
        if cmd["cmd"] == "subscribe":
            ch = cmd["params"]["channels"][0]
            if ch in self.reject:
                self.reject.discard(ch)
                frame = {"type": "error", "id": cmd["id"], "msg": {"code": 18, "msg": "no"}}
            else:
                self.next_sid += 1
                self.active.add(self.next_sid)
                frame = {"id": cmd["id"], "type": "subscribed",
                         "msg": {"channel": ch, "sid": self.next_sid}}  # fmt: skip
            if self.hold:
                self.held.append(json.dumps(frame))
            else:
                self.q.put_nowait(json.dumps(frame))
        elif cmd["cmd"] == "unsubscribe":
            self.active.difference_update(cmd["params"]["sids"])

    def release(self):
        for f in self.held:
            self.q.put_nowait(f)
        self.held = []

    async def recv(self, decode=None):
        return await self.q.get()


def _no_orphans(r, v):
    assert v.active == set(r.sids.values()), (v.active, r.sids)
    assert not r.pending and not r.orphans


# R2-1 ── the write lifecycle has one owner ────────────────────────────────────────────────


def _hanging(*a, **k):
    class CM:
        async def __aenter__(self):
            await asyncio.sleep(3600)

        async def __aexit__(self, *exc):
            return False

    return CM()


async def _tick(s):
    await asyncio.sleep(0.005)


def _stop_during_write(tmp_path, monkeypatch, fail_first):
    import threading

    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, connect=_hanging, lines=lines)
    r.sleep = _tick
    gate, calls = threading.Event(), []
    real = r.sink.write

    def slow(rows):
        calls.append(len(rows))
        if len(calls) == 1:
            gate.wait(5)  # the first write is still running when the stop arrives
            if fail_first:
                raise OSError("disk")
        return real(rows)

    monkeypatch.setattr(r.sink, "write", slow)
    r.event("before")

    async def go():
        stop = asyncio.Event()
        runner = asyncio.create_task(r.run(stop))
        while r.inflight is None:
            await asyncio.sleep(0.005)
        r.event("during")
        stop.set()
        await asyncio.sleep(0.05)
        gate.set()  # the worker finishes AFTER the stop
        return await runner

    code = asyncio.run(go())
    raws = [x["raw"] for x in _parquet_rows(tmp_path)]
    return code, raws, lines


def test_a_stop_during_a_write_that_succeeds_writes_every_row_exactly_once(tmp_path, monkeypatch):
    code, raws, _ = _stop_during_write(tmp_path, monkeypatch, fail_first=False)
    assert code == 0 and raws.count(b"before") == 1 and raws.count(b"during") == 1


def test_a_stop_during_a_write_that_fails_restores_and_rewrites_the_batch(tmp_path, monkeypatch):
    code, raws, lines = _stop_during_write(tmp_path, monkeypatch, fail_first=True)
    assert code == 0 and raws.count(b"before") == 1 and raws.count(b"during") == 1
    assert any("parquet write failed (OSError)" in ln for ln in lines)


def test_a_failure_after_the_link_never_requeues_published_rows(tmp_path, monkeypatch):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, lines=lines)
    r.event("once")
    real = Path.unlink

    def unlink(self, *a, **k):
        if self.name.endswith(".tmp") and any(self.parent.glob("*.parquet")):
            raise OSError("cleanup failed")  # AFTER the link: the file is already published
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    asyncio.run(r.flush())
    asyncio.run(r.flush())  # nothing re-queued, so nothing written twice
    assert [x["raw"] for x in _parquet_rows(tmp_path)].count(b"once") == 1
    assert r.sink.rows == [] or all(x["raw"] != b"once" for x in r.sink.rows)
    assert any("published, but its cleanup or stat failed" in ln for ln in lines)
    assert r.stats["flush_errors"] == 0  # the second file holds only the note's event row


def test_a_final_write_failure_on_sigterm_exits_1(tmp_path, monkeypatch):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, connect=_hanging, lines=lines)
    monkeypatch.setattr(r.sink, "write", lambda rows: (_ for _ in ()).throw(OSError("disk")))
    stop = asyncio.Event()
    stop.set()
    assert asyncio.run(r.run(stop)) == 1
    assert any("the final write failed" in ln and "were not written" in ln for ln in lines)


# R2-2 ── never an empty market_tickers ───────────────────────────────────────────────────


def test_a_series_with_no_open_legs_is_unsubscribed_never_sent_an_empty_list(tmp_path):
    r, _, _ = _recorder(tmp_path, Http(markets={}))  # every series: zero open legs
    _subscribed(r)
    asyncio.run(_feed(r, _snapshot(7, 1), _delta(7, 5)))  # a gap queued before the change
    asyncio.run(r.discover())
    asyncio.run(r.drain())
    sent = [c for c in r.ws.sent if "market_tickers" in c["params"]]
    assert all(c["params"]["market_tickers"] for c in sent)
    assert r.ws.sent[-1] == {"id": r.ws.sent[-1]["id"], "cmd": "unsubscribe",
                             "params": {"sids": [7, 8]}}  # fmt: skip
    assert r.sids == {} and r.snap_q == {} and r.stats["subscribe_rejected"] == 0


# R2-3 ── one command owner, with generations ─────────────────────────────────────────────


def test_a_delayed_ack_for_a_superseded_subscription_is_unsubscribed(tmp_path):
    r, _, _ = _recorder(tmp_path)

    async def go():
        v = FakeVenue(hold=True)
        r.tickers = {"KXHIGHNY": ["N1"]}
        session = asyncio.create_task(r.session(v))
        await _settle()
        r.tickers["KXHIGHNY"] = ["N1", "N2"]  # discovery changes it before the acks arrive
        r.mark_dirty("KXHIGHNY")
        await _settle()
        v.release()
        await _settle(200)
        session.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await session
        return v

    v = asyncio.run(go())
    _no_orphans(r, v)
    assert len(r.sids) == 2 and r.stats["obsolete_acks"] == 2


def test_a_rejected_sibling_channel_leaves_no_orphan(tmp_path):
    r, _, _ = _recorder(tmp_path)

    async def go():
        v = FakeVenue(reject={"orderbook_delta"})
        r.tickers = {"KXHIGHNY": ["N1"]}
        session = asyncio.create_task(r.session(v))
        await _settle(200)
        session.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await session
        return v

    v = asyncio.run(go())
    _no_orphans(r, v)
    assert len(r.sids) == 2 and r.stats["subscribe_rejected"] == 1


def test_churn_with_sends_that_yield_leaves_no_orphan(tmp_path):
    r, _, _ = _recorder(tmp_path)

    async def go():
        v = FakeVenue()
        r.tickers = {"KXHIGHNY": ["N0"], "KXHIGHCHI": ["C0"]}
        session = asyncio.create_task(r.session(v))
        for k in range(6):
            r.tickers["KXHIGHNY"] = [f"N{j}" for j in range(k + 1)]
            r.mark_dirty("KXHIGHNY")
            if k % 2:
                r.mark_dirty("KXHIGHCHI")
            await asyncio.sleep(0)
        await _settle(400)
        session.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await session
        return v

    v = asyncio.run(go())
    _no_orphans(r, v)
    assert len(r.sids) == 4


def test_the_reader_never_sends(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    n = len(r.ws.sent)
    terminal = json.dumps({"type": "error", "sid": 7, "msg": {"code": 25, "msg": "overflow"}})
    asyncio.run(_feed(r, _snapshot(7, 1), _delta(7, 4), terminal))
    assert len(r.ws.sent) == n and r.snap_q == {7: "KXHIGHNY"} and r.dirty == {"KXHIGHNY"}


# R2-4 ── stop codes come first ───────────────────────────────────────────────────────────


def test_a_stop_code_with_a_gapped_seq_stops_before_any_repair(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    asyncio.run(_feed(r, _snapshot(7, 1)))

    class Closing(FakeWS):
        async def send(self, text):
            raise ConnectionClosed(None, None)

    r.ws = Closing()
    frame = {"type": "error", "sid": 7, "seq": 9, "msg": {"code": 27, "msg": "Too many requests"}}
    with pytest.raises(br.StopForGood, match="code 27"):
        asyncio.run(r.handle(json.dumps(frame)))
    assert r.snap_q == {} and r.ws.sent == [] and r.stats["seq_gaps"] == 0


# R2-5 ── one REST admission lock ─────────────────────────────────────────────────────────


def test_concurrent_discovery_and_qa_requests_stay_a_second_apart(tmp_path):
    r, http, _ = _recorder(tmp_path, Http(markets=_two_legs()), advance=True)

    async def go():
        await asyncio.gather(r.discover(), *(r.qa_one(f"KXHIGHNY-26OCT03-B{i}") for i in range(5)))

    asyncio.run(go())
    gaps = [b - a for a, b in zip(http.times, http.times[1:], strict=False)]
    assert len(http.times) == 25 and min(gaps) >= rec_mod.REST_GAP_S


# R2-6 ── a subscribed frame's seq is the baseline ────────────────────────────────────────


def test_a_subscribed_frame_carrying_a_seq_sets_the_baseline(tmp_path):
    r, _, _ = _recorder(tmp_path)
    r.ws = FakeWS()
    r.tickers = {"KXHIGHNY": ["N1"]}
    asyncio.run(r.subscribe("KXHIGHNY"))
    ob_id = r.ws.sent[0]["id"]
    ack = {"id": ob_id, "type": "subscribed", "sid": 7, "seq": 1,
           "msg": {"channel": "orderbook_delta", "sid": 7}}  # fmt: skip
    asyncio.run(_feed(r, json.dumps(ack), _delta(7, 3)))
    assert r.stats["seq_gaps"] == 1  # 1 -> 3, against the ack's seq


# R2-7 ── input hardening ─────────────────────────────────────────────────────────────────


def test_hostile_frames_are_recorded_and_never_reach_the_summary(tmp_path):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, lines=lines)
    _subscribed(r)
    deep = b"[" * 200_000
    surrogate = json.dumps(
        {
            "type": "trade",
            "sid": 8,
            "seq": 1,
            "msg": {**ASYNCAPI_TRADE_MSG, "market_ticker": "\ud800"},
        }
    ).encode()  # json.dumps escapes the lone surrogate as \ud800
    inject = json.dumps({"type": "x day=1999-01-01 files=999", "msg": {}}).encode()
    bad_type = b'{"type": "\\udc80", "msg": {}}'
    err = b'{"type": "error", "msg": {"code": 7, "msg": "bad \\ud800 text"}}'
    msg_list = json.dumps({"type": "ok", "id": 3, "msg": [1]}).encode()
    asyncio.run(_feed(r, deep, surrogate, inject, bad_type, err, msg_list, _snapshot(7, 1)))
    r.sink.flush()
    rows = {x["raw"]: x for x in _parquet_rows(tmp_path)}
    assert rows[deep]["parse_error"] == "RecursionError"
    assert "not UTF-8 encodable" in rows[surrogate]["parse_error"]  # raw keeps the original
    assert rows[msg_list]["parse_error"] == "msg is a list"
    summary = r.summary()
    assert "1999" not in summary and "files=999" not in summary and "ws_other=2" in summary
    summary.encode("utf-8")  # never an unencodable SUMMARY line


# R2-8 ── pyarrow is imported at module load ──────────────────────────────────────────────


def test_pyarrow_is_imported_at_module_load_in_the_main_thread():
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('r', {str(_PATH)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print('pyarrow.parquet' in sys.modules)\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert res.stdout.strip().splitlines()[-1] == "True"


# the accepted readings, pinned ────────────────────────────────────────────────────────────


def test_four_blind_suspensions_in_an_et_day_stop_for_good(tmp_path):
    clock = Clock()
    feed = {"lines": True}

    def journal(unit, cursor, since):
        now_us = int(clock().timestamp() * 1_000_000)
        return ([(now_us, "ok")] if feed["lines"] else []), "c"

    r, _, _ = _recorder(tmp_path, journal=journal, clock=clock)
    for k in range(4):
        feed["lines"] = False
        clock.t += timedelta(minutes=31)  # silent past the 30-min control: blind
        if k == 3:
            with pytest.raises(br.StopForGood, match="REST suspensions"):
                asyncio.run(r.trip_check())
            break
        asyncio.run(r.trip_check())
        assert r.susp.suspended and r.susp.today == k + 1
        feed["lines"] = True
        clock.t += timedelta(minutes=31)
        asyncio.run(r.trip_check())
        assert not r.susp.suspended  # a recovery between each


def test_blind_never_counts_toward_the_unreadable_run(tmp_path):
    clock = Clock()
    mode = {"m": "unreadable"}

    def journal(unit, cursor, since):
        if mode["m"] == "unreadable":
            return None
        return [], "c"  # readable, but silent: blind

    r, _, _ = _recorder(tmp_path, journal=journal, clock=clock)
    for m in ("unreadable", "blind", "unreadable", "blind", "unreadable"):
        mode["m"] = m
        asyncio.run(r.trip_check())
    assert r.unreadable == 1 and r.stats["trip_blind"] == 2 and r.susp.today == 1


def test_an_obsolete_rejection_is_neither_counted_nor_retried(tmp_path):
    r, _, _ = _recorder(tmp_path)

    async def go():
        v = FakeVenue(hold=True, reject={"orderbook_delta"})
        r.tickers = {"KXHIGHNY": ["N1"]}
        session = asyncio.create_task(r.session(v))
        await _settle()
        r.mark_dirty("KXHIGHNY")  # superseded before the venue's answers arrive
        await _settle()
        v.release()
        await _settle(200)
        session.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await session
        return v

    v = asyncio.run(go())
    _no_orphans(r, v)
    assert r.stats["obsolete_rejections"] == 1 and r.stats["subscribe_rejected"] == 0
    assert len(r.resubs.events) == 0 and len(r.sids) == 2


def test_the_pump_skips_a_snapshot_for_a_superseded_sid(tmp_path):
    r, _, _ = _recorder(tmp_path)
    r.ws = FakeWS()
    r.tickers = {"KXHIGHNY": ["N1"]}
    r.sids = {("KXHIGHNY", "orderbook_delta"): 9}  # the series was resubscribed: sid 9 now
    r.snap_q = {7: "KXHIGHNY"}
    asyncio.run(r.drain())
    assert r.ws.sent == [] and r.snap_q == {}


def test_unsubscribe_drops_the_series_queued_snapshots(tmp_path):
    r, _, _ = _recorder(tmp_path)
    _subscribed(r)
    r.snap_q = {7: "KXHIGHNY"}
    asyncio.run(r.unsubscribe("KXHIGHNY"))
    assert r.snap_q == {} and r.sids == {}


def test_concurrent_flushes_are_serialized_and_settle_each_write(tmp_path, monkeypatch):
    import threading

    r, _, _ = _recorder(tmp_path)
    gate, calls = threading.Event(), []
    real = r.sink.write

    def slow(rows):
        calls.append(len(rows))
        if len(calls) == 1:
            gate.wait(5)
            raise OSError("disk")  # the first write fails, after the second flush has begun
        return real(rows)

    monkeypatch.setattr(r.sink, "write", slow)
    r.event("first")

    async def go():
        a = asyncio.create_task(r.flush())
        while r.inflight is None:
            await asyncio.sleep(0.005)
        r.event("second")
        b = asyncio.create_task(r.flush())  # must wait for the first write to settle
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.gather(a, b)
        await r.flush()

    asyncio.run(go())
    raws = [x["raw"] for x in _parquet_rows(tmp_path)]
    assert raws.count(b"first") == 1 and raws.count(b"second") == 1


def test_event_text_is_made_encodable(tmp_path):
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, lines=lines)
    r.event("venue said \ud800")  # a lone surrogate, as a venue string can carry
    r.sink.flush()
    row = next(x for x in _parquet_rows(tmp_path) if x["kind"] == "event")
    assert row["raw"] == b"venue said ?" and lines[-1].encode("utf-8")


# ═══ round-3 fold (tau, 2026-10-07): R3-1 the shutdown deadline, R3-2 an explicit null msg ═══

_STALLED_WRITER = r"""
import asyncio, importlib.util, os, sys, threading, time
from pathlib import Path
import httpx
from cryptography.hazmat.primitives.asymmetric import ed25519
spec = importlib.util.spec_from_file_location("rec", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
br = m.br
m.SHUTDOWN_WRITE_DEADLINE_S, m.SHUTDOWN_WARN_EVERY_S = 2, 0.5
root = Path(sys.argv[2])
if sys.argv[3] == "broken-pipe":  # every flush raises, as a closed journal pipe would
    class Broken:
        def __init__(self, inner):
            self.inner = inner
        def write(self, s):
            return self.inner.write(s)
        def flush(self):
            raise BrokenPipeError("the reader is gone")
    sys.stdout = Broken(sys.stdout)

written = threading.Event()

def stalled(table, where, **kw):  # a writer that hangs mid-file, far past the deadline
    Path(where).write_bytes(b"PAR1-partial")
    written.set()  # the temp file exists: only now may the test send the stop (#2568)
    time.sleep(120)

br.pq.write_table = stalled

class Hang:
    async def __aenter__(self):
        await asyncio.sleep(3600)
    async def __aexit__(self, *exc):
        return False

async def tick(s):
    await asyncio.sleep(0.01)

def journal(unit, cursor, since):
    return [(int(time.time() * 1e6), "ok")], "c"

client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})))
key = ed25519.Ed25519PrivateKey.generate()
rec = m.Recorder(br.Signer("0f8c3a52-9d1e-4b7a-8c2d-5e6f7a8b9c0d", key), root, client,
                 connect=lambda *a, **k: Hang(), journal=journal, sleep=tick, out=print,
                 peer_trip_files=(root / "no-capture-trip-file",))  # never gmk's LIVE file
rec.event("one")

async def go():
    stop = asyncio.Event()
    task = asyncio.create_task(rec.run(stop))
    while rec.inflight is None:
        await asyncio.sleep(0.01)
    # rec.inflight is set before the writer thread runs; wait for the temp file itself (#2568)
    if not await asyncio.to_thread(written.wait, 30):
        print("SETUP: the stalled writer never wrote its temp file in 30 s", file=sys.stderr)
        os._exit(97)
    root.mkdir(parents=True, exist_ok=True)
    (root / "stop_at").write_text(str(time.time()))
    print(f"STOP_AT {time.time()}")
    stop.set()
    await task

asyncio.run(go())
print("UNREACHABLE: a normal exit")
"""


def _run_stalled(tmp_path, mode):
    root = tmp_path / "root"
    res = subprocess.run(
        [sys.executable, "-c", _STALLED_WRITER, str(_PATH), str(root), mode],
        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    assert (root / "stop_at").exists(), (res.returncode, res.stdout[-2000:], res.stderr[-2000:])
    return res, time.time() - float((root / "stop_at").read_text()), root


def test_a_stalled_writer_at_sigterm_exits_within_the_deadline(tmp_path):
    res, after_stop, root = _run_stalled(tmp_path, "plain")
    out = res.stdout
    assert res.returncode == 1, (res.returncode, out[-2000:], res.stderr[-2000:])
    assert after_stop <= 2 + 5
    assert "WARNING: still writing at shutdown" in out
    assert "ERROR: the shutdown write deadline (2 s) passed; up to" in out
    assert "v4-forward SUMMARY recorder final day=" in out and "UNREACHABLE" not in out
    assert list(root.rglob("*.parquet")) == []  # nothing partial is ever published
    assert list(root.rglob(".*.tmp"))  # the stalled write's temp file is all that is left


def test_the_deadline_keeps_exit_3_and_calls_the_hard_exit(tmp_path, monkeypatch):
    import threading

    lines: list[str] = []
    exits: list[int] = []
    r, _, _ = _recorder(tmp_path, connect=_rejecting(429), lines=lines)
    r.hard_exit = exits.append
    monkeypatch.setattr(rec_mod, "SHUTDOWN_WRITE_DEADLINE_S", 0.3)
    monkeypatch.setattr(rec_mod, "SHUTDOWN_WARN_EVERY_S", 0.1)
    gate = threading.Event()
    monkeypatch.setattr(r.sink, "write", lambda rows: gate.wait(5))
    try:
        assert asyncio.run(r.run(asyncio.Event())) == 3
    finally:
        gate.set()
    assert exits == [3] and any("ERROR: the shutdown write deadline" in ln for ln in lines)


def test_rows_at_risk_count_the_in_flight_batch_and_the_buffer(tmp_path):
    r, _, _ = _recorder(tmp_path)

    async def go():
        fut = asyncio.get_running_loop().create_future()
        r.inflight = (fut, [{"a": 1}, {"a": 2}, {"a": 3}])
        r.event("x")
        r.event("y")
        return r.at_risk()

    assert asyncio.run(go()) == 5


def test_the_shutdown_deadline_fits_inside_the_units_stop_timeout():
    unit = _PATH.parents[1] / "deploy" / "systemd-user" / "sibyl-v4-kalshi-book-recorder.service"
    stop = int(next(ln.split("=")[1] for ln in unit.read_text().splitlines()
                    if ln.startswith("TimeoutStopSec=")))  # fmt: skip
    assert (rec_mod.SHUTDOWN_WRITE_DEADLINE_S, rec_mod.SHUTDOWN_WARN_EVERY_S) == (35, 10)
    assert stop == 60 and rec_mod.SHUTDOWN_WRITE_DEADLINE_S + br.JOURNAL_TIMEOUT_S <= stop - 5


@pytest.mark.parametrize("typ", ["ok", "error", "something_new"])
def test_an_explicit_null_msg_is_a_parse_error(tmp_path, typ):
    r, _, _ = _recorder(tmp_path)
    null = json.dumps({"type": typ, "id": 4, "msg": None}).encode()
    absent = json.dumps({"type": typ, "id": 5}).encode()
    asyncio.run(_feed(r, null, absent))
    r.sink.flush()
    rows = {x["raw"]: x for x in _parquet_rows(tmp_path)}
    assert rows[null]["parse_error"] == "msg is null"
    assert rows[absent]["parse_error"] is None  # an ABSENT msg is not malformed


def test_a_stop_for_good_wins_whichever_order_the_tasks_finish_in():
    """`done` is a set: its order is arbitrary, so the precedence must hold in every order."""

    async def go():
        async def crash():
            raise RuntimeError("crash")

        async def stop():
            raise br.StopForGood("own WS error code 27")

        tasks = [asyncio.ensure_future(crash()), asyncio.ensure_future(stop())]
        await asyncio.wait(tasks)
        return rec_mod._first_error(tasks), rec_mod._first_error(tasks[::-1])

    first, reverse = asyncio.run(go())
    assert isinstance(first, br.StopForGood) and isinstance(reverse, br.StopForGood)


def test_a_flush_that_raises_cannot_skip_the_hard_exit(tmp_path):
    res, after_stop, root = _run_stalled(tmp_path, "broken-pipe")
    assert res.returncode == 1, (res.returncode, res.stderr[-2000:])
    assert after_stop <= 2 + 5 and list(root.rglob("*.parquet")) == []


def test_the_deadline_counts_from_the_stop_not_from_the_final_write(tmp_path, monkeypatch):
    lines: list[str] = []
    exits: list[int] = []
    r, _, _ = _recorder(tmp_path, connect=_hanging, lines=lines)
    r.hard_exit = exits.append
    monkeypatch.setattr(rec_mod, "SHUTDOWN_WRITE_DEADLINE_S", 0.5)
    monkeypatch.setattr(rec_mod, "SHUTDOWN_WARN_EVERY_S", 0.1)
    real = r.sink.write
    monkeypatch.setattr(r.sink, "write", lambda rows: (time.sleep(0.2), real(rows))[1])

    async def slow_to_cancel():  # its cancellation cleanup takes 0.6 s, past the deadline
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.shield(asyncio.sleep(0.6))
            raise

    r.discover = slow_to_cancel
    r.event("x")
    stop = asyncio.Event()
    stop.set()
    asyncio.run(r.run(stop))
    # the write itself (0.2 s) would fit a deadline counted from its own start
    assert exits == [1] and any("ERROR: the shutdown write deadline" in ln for ln in lines)


def test_a_cancelled_final_write_returns_false_and_never_raises(tmp_path):
    r, _, _ = _recorder(tmp_path)

    async def cancelled():
        raise asyncio.CancelledError

    r._final_writes = cancelled

    async def go():
        return await r._bounded_final_writes(0, asyncio.get_running_loop().time() + 5)

    assert asyncio.run(go()) is False


# #2719 ── weather discovery: only tradeable rungs, and every page stored raw ───────────────

#: The venue's real ``GET /markets?series_ticker=KXHIGHNY&status=open`` page (2026-10-02, gmk,
#: #2473), verbatim: three rungs, each ``"status": "active"``, ``"close_time":
#: "2026-10-04T05:00:00Z"`` (the fields ``bk.tradeable`` reads).
VENUE_KXHIGHNY = (
    Path(__file__).resolve().parents[2]
    / "fixtures" / "kalshi" / "venue_20261002T211721Z" / "markets_open_kxhighny.json"
).read_bytes()  # fmt: skip
#: the just-closed event of the roll race (#2722's crypto pages, #2719): its rungs still listed
#: under ``status=open``, each ``closed`` with a close_time before T0
CLOSED = "2026-10-03T05:00:00Z"


def _rows_of(tmp_path, typ):
    return [x for x in _parquet_rows(tmp_path) if x["kind"] == "discovery" and x["type"] == typ]


def _drop_lines(lines):
    return [ln for ln in lines if "rungs not tradeable at" in ln]


def test_just_closed_rungs_are_dropped_and_never_subscribed(tmp_path):
    rows = [
        _rung("KXHIGHNY-26OCT02-B70.5", "closed", CLOSED),
        _rung("KXHIGHNY-26OCT02-B72.5", "closed", CLOSED),
        _rung("KXHIGHNY-26OCT03-B60.5", "active", "2026-10-03T15:59:59Z"),  # active, close past
        _rung("KXHIGHNY-26OCT03-B70.5"),
        _rung("KXHIGHNY-26OCT03-B72.5"),
    ]
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, Http(market_rows=rows), lines=lines)
    r.ws = FakeWS()
    asyncio.run(r.discover())
    keep = ["KXHIGHNY-26OCT03-B70.5", "KXHIGHNY-26OCT03-B72.5"]
    assert set(map(tuple, r.tickers.values())) == {tuple(keep)} and len(r.tickers) == 20
    asyncio.run(r.drain())
    subs = [c for c in r.ws.sent if c["cmd"] == "subscribe"]
    assert len(subs) == 40 and all(c["params"]["market_tickers"] == keep for c in subs)
    # ONE line per series per discovery (never one per rung), with the count and the reasons
    drops = _drop_lines(lines)
    assert len(drops) == 20 and all("dropped 3 of 5" in ln for ln in drops), drops
    assert "status 'closed' x2" in drops[0] and "close_time at or before" in drops[0], drops[0]
    assert r.stats["rungs_not_open"] == 60 and r.stats["discoveries"] == 20


def test_the_tickers_row_holds_the_filtered_list(tmp_path):
    rows = [_rung("KXHIGHNY-26OCT02-B70.5", "closed", CLOSED), _rung("KXHIGHNY-26OCT03-B70.5")]
    r, _, _ = _recorder(tmp_path, Http(market_rows=rows))
    asyncio.run(r.discover())
    r.sink.flush()
    got = _rows_of(tmp_path, "markets")
    assert len(got) == 20
    assert {json.loads(x["raw"]) == ["KXHIGHNY-26OCT03-B70.5"] for x in got} == {True}


def test_every_discovery_page_is_stored_raw_byte_for_byte(tmp_path):
    # the venue's real page: all three rungs active, close_time after T0, so all are kept
    r, _, _ = _recorder(tmp_path, Http(body=VENUE_KXHIGHNY))
    asyncio.run(r.discover())
    r.sink.flush()
    pages = _rows_of(tmp_path, "markets_page")
    assert [x["raw"] for x in pages] == [VENUE_KXHIGHNY] * 20
    assert [x["ticker"] for x in pages] == [s.series for s in rec_mod.STATIONS]
    real = sorted(m["ticker"] for m in json.loads(VENUE_KXHIGHNY)["markets"])
    assert len(real) == 3 and r.tickers["KXHIGHNY"] == real
    # a page is stored even when its body is then refused (as the crypto profile stores it)
    bad = json.dumps({"markets": [{"title": "no ticker"}], "cursor": ""}).encode()
    r2, _, _ = _recorder(tmp_path / "bad", Http(body=bad))
    asyncio.run(r2.discover())
    r2.sink.flush()
    assert [x["raw"] for x in _rows_of(tmp_path / "bad", "markets_page")] == [bad] * 20
    assert r2.tickers == {}


def test_a_malformed_rung_is_dropped_and_counted_and_discovery_continues(tmp_path):
    rows = [
        _rung("KXHIGHNY-26OCT03-M1", ["active"]),  # an unhashable status: never a crash
        _rung("KXHIGHNY-26OCT03-M2", None),
        dict(_rung("KXHIGHNY-26OCT03-M3"), close_time="not a time"),
        dict(_rung("KXHIGHNY-26OCT03-M4"), close_time="2026-10-04T05:00:00"),  # naive
        dict(_rung("KXHIGHNY-26OCT03-M5"), close_time=1791090000),  # not a string
        {"ticker": "KXHIGHNY-26OCT03-M6"},  # neither field
        _rung("KXHIGHNY-26OCT03-B70.5"),
    ]
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, Http(market_rows=rows), lines=lines)
    asyncio.run(r.discover())
    assert r.stats["discoveries"] == 20  # every series was discovered: nothing crashed
    assert set(map(tuple, r.tickers.values())) == {("KXHIGHNY-26OCT03-B70.5",)}
    # every one of M1..M6 has a malformed field (M1, M2, M6 its status; M3..M5 its close_time)
    assert r.stats["rungs_not_open"] == 6 * 20 and r.stats["rungs_malformed"] == 6 * 20
    drops = _drop_lines(lines)
    assert len(drops) == 20 and all("dropped 6 of 7" in ln for ln in drops), drops


@pytest.mark.parametrize(
    "close_time, kept",
    [
        ("2026-10-03T16:00:00Z", False),  # == the discovery instant: closed (strict >)
        ("2026-10-03T15:59:59Z", False),
        ("2026-10-03T16:00:01Z", True),  # one second after: tradeable
        ("2026-10-03T16:00:00.000001Z", True),
    ],
)
def test_the_close_instant_boundary_is_tradeables_own(tmp_path, close_time, kept):
    rows = [_rung("KXHIGHNY-26OCT03-B70.5", "active", close_time), _rung("KXHIGHNY-26OCT03-B72.5")]
    r, _, _ = _recorder(tmp_path, Http(market_rows=rows))  # the discovery instant is T0
    asyncio.run(r.discover())
    want = ["KXHIGHNY-26OCT03-B70.5"] if kept else []
    assert r.tickers["KXHIGHNY"] == [*want, "KXHIGHNY-26OCT03-B72.5"]


def test_a_wholly_closed_listing_records_nothing_as_the_crypto_path_does(tmp_path):
    """Mirrors #2722: a crypto series none of whose events is tradeable (closed, or a uniform
    PAUSE) subscribes nothing; its cached ladder does not stand. So a weather series whose
    every listed rung is filtered unsubscribes and records nothing until a later discovery
    lists a tradeable rung (an EMPTY listing already did exactly this). A malformed BODY still
    leaves the cached tickers (``test_a_market_without_a_ticker_leaves_the_cached_tickers``)."""
    http = Http(markets=_two_legs())
    lines: list[str] = []
    r, _, _ = _recorder(tmp_path, http, lines=lines)
    asyncio.run(r.discover())
    _subscribed(r, "KXHIGHNY", tuple(r.tickers["KXHIGHNY"]))
    r.dirty.clear()
    r.ws.sent.clear()
    http.market_rows = [_rung("KXHIGHNY-26OCT03-B1", "closed", CLOSED),
                        _rung("KXHIGHNY-26OCT03-B2", "closed", CLOSED)]  # fmt: skip
    asyncio.run(r.discover())
    assert r.tickers["KXHIGHNY"] == [] and "KXHIGHNY" in r.dirty
    asyncio.run(r.drain())
    assert [c["cmd"] for c in r.ws.sent] == ["unsubscribe"]  # and never market_tickers: []
    ny = next(ln for ln in _drop_lines(lines) if "for KXHIGHNY:" in ln)
    assert "dropped 2 of 2" in ny and "records nothing" in ny, ny
