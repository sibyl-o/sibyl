"""The recorder's runtime half, against fakes only (no Kalshi, no gmk, no real key): no
sibyl.exchanges module in its process, a fail-closed key, signed GETs on the allowlist, the
split tripwire, sequence-gap resubscribes, and subscribe/unsubscribe as the only WS commands."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "weather_v4_book_recorder.py"
_spec = importlib.util.spec_from_file_location("weather_v4_book_recorder", _PATH)
rec_mod = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_book_recorder"] = rec_mod
_spec.loader.exec_module(rec_mod)
br = rec_mod.br

T0 = datetime(2026, 10, 3, 16, 0, tzinfo=UTC)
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

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.incoming:
            raise StopAsyncIteration
        return self.incoming.pop(0)


class Http:
    """An httpx.MockTransport that answers per path and records every request."""

    def __init__(self, status=200, markets=None):
        self.requests: list[httpx.Request] = []
        self.status = status
        self.markets = markets or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={})
        if request.url.path.endswith("/orderbook"):
            return httpx.Response(200, json={"orderbook": {"yes": [[1, 5]], "no": [[97, 9]]}})
        series = request.url.params.get("series_ticker")
        ticks = self.markets.get(series, [])
        return httpx.Response(200, json={"markets": [{"ticker": t} for t in ticks], "cursor": ""})


def _recorder(tmp_path, http=None, journal=None, connect=None, clock=None, lines=None):
    http = http or Http()
    sleeps: list[float] = []

    async def sleep(s):
        sleeps.append(s)
        await asyncio.sleep(0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(http))
    r = rec_mod.Recorder(
        SIGNER,
        tmp_path,
        client,
        connect=connect or (lambda *a, **k: None),
        journal=journal or (lambda unit, after: ([], after)),
        now=clock or Clock(),
        sleep=sleep,
        out=(lines.append if lines is not None else (lambda s: None)),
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
    assert req.method == "GET" and req.url.host == "api.elections.kalshi.com"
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
    assert all(s >= 0 for s in sleeps)
    cmds = r.ws.sent
    assert len(cmds) == 40 and {c["cmd"] for c in cmds} == {"subscribe"}
    assert {tuple(c["params"]["channels"]) for c in cmds} == {("orderbook_delta",), ("trade",)}
    asyncio.run(r.discover())  # unchanged: no new commands
    assert len(r.ws.sent) == 40


def test_a_sequence_gap_resubscribes_that_series_and_too_many_stop(tmp_path):
    clock = Clock()
    r, _, _ = _recorder(tmp_path, clock=clock)
    r.ws = FakeWS()
    r.tickers = {"KXHIGHNY": ["N1", "N2"]}
    asyncio.run(r.subscribe("KXHIGHNY"))
    ob_id, tr_id = r.ws.sent[0]["id"], r.ws.sent[1]["id"]

    def frame(**d):
        return json.dumps(d)

    async def feed():
        await r.handle(
            frame(id=ob_id, type="subscribed", msg={"channel": "orderbook_delta", "sid": 7})
        )
        await r.handle(frame(id=tr_id, type="subscribed", msg={"channel": "trade", "sid": 8}))
        await r.handle(frame(type="orderbook_snapshot", sid=7, seq=1, msg={"market_ticker": "N1"}))
        await r.handle(frame(type="orderbook_delta", sid=7, seq=2, msg={"market_ticker": "N1"}))
        await r.handle(frame(type="orderbook_delta", sid=7, seq=5, msg={"market_ticker": "N1"}))

    asyncio.run(feed())
    after = r.ws.sent[2:]
    assert after[0] == {"id": after[0]["id"], "cmd": "unsubscribe", "params": {"sids": [7, 8]}}
    assert [c["cmd"] for c in after[1:]] == ["subscribe", "subscribe"]
    assert r.stats["seq_gaps"] == 1

    async def gaps(n):
        for _ in range(n):
            await r.handle(frame(id=r.ws.sent[-2]["id"], type="subscribed", msg={"sid": 9}))
            await r.handle(frame(type="orderbook_snapshot", sid=9, seq=1, msg={}))
            await r.handle(frame(type="orderbook_delta", sid=9, seq=3, msg={}))

    asyncio.run(gaps(19))  # 20 gaps in the hour: still running
    with pytest.raises(br.StopForGood, match="resubscribes"):
        asyncio.run(gaps(1))
    assert {c["cmd"] for c in r.ws.sent} <= br.WS_COMMANDS


# ── the book-side tripwire ──────────────────────────────────────────────────────────────


def test_a_book_burst_suspends_rest_keeps_ws_and_resumes_after_30_quiet_minutes(tmp_path):
    clock = Clock()
    burst = {"on": True}

    def journal(unit, after):
        if burst["on"] and unit == "sibyl-paper-weather":
            return ["Rate limited (attempt 1), backing off 500ms"], after + 1
        return [], after

    lines: list[str] = []
    r, http, _ = _recorder(
        tmp_path, Http(markets=_two_legs()), journal=journal, clock=clock, lines=lines
    )
    r.trip_check()
    assert r.susp.suspended
    asyncio.run(r.discover())
    assert http.requests == []  # discovery suspended
    burst["on"] = False
    clock.t += timedelta(minutes=29)
    r.trip_check()
    assert r.susp.suspended
    clock.t += timedelta(minutes=1)
    r.trip_check()
    assert not r.susp.suspended
    assert any("REST suspend" in ln for ln in lines) and any("REST resume" in ln for ln in lines)


def test_unreadable_journals_suspend_then_stop_on_the_third(tmp_path):
    r, _, _ = _recorder(tmp_path, journal=lambda unit, after: None)
    r.trip_check()
    assert r.susp.suspended
    r.trip_check()
    with pytest.raises(br.StopForGood, match="unreadable"):
        r.trip_check()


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
    assert seen["url"] == "wss://api.elections.kalshi.com/trade-api/ws/v2"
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
