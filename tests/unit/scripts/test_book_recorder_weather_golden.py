"""THE WEATHER RECORDER RECORDS EXACTLY WHAT IT RECORDED BEFORE THE SERIES REGISTRY.

The weather recorder is our only live data, so the crypto generalisation must not move one
byte of what it records. This is a characterization test: one scripted session (discovery of
all 20 series, the subscribe pump, acks, a snapshot, deltas with a gap, a trade, a terminal
error, a junk frame, a QA GET, a tripwire check with a book error line, a changed discovery, a
flush) is driven against fakes, and everything observable is hashed:

- every HTTP request (method, host, path, sorted query params);
- every WS command sent, in order;
- every parquet row, every column, except ``recv_ns`` (the wall clock);
- every journal line printed (the SUMMARY with ``bytes`` removed: a parquet file's size).

``GOLDEN`` was computed on origin/main ef6b0be16 (before the registry) and did not change
until ONE deliberate re-pin (#2719, on origin/main d1c8db7a3, pre-approved by tau): each
weather discovery page is now stored raw (``kind="discovery", type="markets_page"``), and only
the rungs ``bk.tradeable`` at the discovery instant are kept. The canonical record moved by
exactly 40 added rows, one ``markets_page`` row before each of the 40 ``markets`` tickers rows
(20 series x 2 discoveries); with those rows removed it equals the ef6b0be16 record line for
line (requests, WS commands, every other row, every journal line). The filter itself moves
nothing here: every listed rung is ``active`` and closes after T0, as on the venue's real page;
``test_a_just_closed_events_rungs_are_listed_raw_but_never_subscribed`` drives it. Any other
change is the weather recorder's output changing: if this test goes red, find out why.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pyarrow.parquet as pq
from cryptography.hazmat.primitives.asymmetric import ed25519

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "weather_v4_book_recorder.py"
_spec = importlib.util.spec_from_file_location("weather_v4_book_recorder_golden", _PATH)
rec_mod = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_book_recorder_golden"] = rec_mod
_spec.loader.exec_module(rec_mod)
br = rec_mod.br

#: sha256 of the canonical session record. ef6b0be16: 22be5335a3f3febd...; re-pinned for
#: #2719 (base d1c8db7a3: + the 40 raw ``markets_page`` rows, nothing else).
GOLDEN = "eeb62965ff67c3cae2a467a5da1c647b20588de811693be98dddfad88beb2770"

T0 = datetime(2026, 10, 3, 16, 0, tzinfo=UTC)
VENUE_OB = (
    Path(__file__).resolve().parents[1]
    / "research" / "weather_v4" / "fixtures" / "kalshi_orderbook_fp_20261002T211721Z.json"
).read_bytes()  # fmt: skip


class FakeWS:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, text):
        self.sent.append(json.loads(text))


#: Each listed rung carries the venue fields the discovery filter reads (#2719), as the venue's
#: real KXHIGHNY page does (tests/fixtures/kalshi/venue_20261002T211721Z/
#: markets_open_kxhighny.json): ``active``, closing 2026-10-04T05:00:00Z, after T0.
OPEN_CLOSE = "2026-10-04T05:00:00Z"


def _rung(ticker: str, status: str = "active", close_time: str = OPEN_CLOSE) -> dict:
    return {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "status": status,
            "close_time": close_time}  # fmt: skip


def _session(tmp_path: Path, extra: dict[str, list[dict]] | None = None) -> dict:
    """The scripted session. ``extra``: more listed rungs per series (the just-closed case)."""
    markets = {
        s.series: [f"{s.series}-26OCT03-B1", f"{s.series}-26OCT03-B2"] for s in rec_mod.STATIONS
    }
    extra = extra or {}
    requests: list[list] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(
            [request.method, request.url.host, request.url.path, sorted(request.url.params.items())]
        )
        if request.url.path.endswith("/orderbook"):
            return httpx.Response(200, content=VENUE_OB)
        series = request.url.params.get("series_ticker")
        listed = [_rung(t) for t in markets.get(series, [])] + extra.get(series, [])
        return httpx.Response(200, json={"markets": listed, "cursor": ""})

    lines: list[str] = []
    now = [T0]

    async def sleep(s):
        await asyncio.sleep(0)

    def journal(unit, cursor, since):
        ts = int(now[0].timestamp() * 1_000_000)
        return [(ts, "ok"), (ts, "Rate limited (attempt 1/3)")], f"c-{unit}"

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = rec_mod.Recorder(
        br.Signer("recorder-key-id", ed25519.Ed25519PrivateKey.generate()),
        tmp_path,
        client,
        connect=lambda *a, **k: None,
        journal=journal,
        now=lambda: now[0],
        sleep=sleep,
        out=lines.append,
        monotonic=lambda: 1000.0,
    )
    r.start_us -= 1  # the journal's lines are after the start

    async def go():
        await r.discover()
        r.ws = FakeWS()
        r.wake = asyncio.Event()
        await r.drain()
        for i, (cid, (_series, ch, _g)) in enumerate(sorted(r.pending.items())):
            await r.handle(
                json.dumps(
                    {"id": cid, "type": "subscribed", "msg": {"channel": ch, "sid": 100 + i}}
                )
            )
        ob_sid = r.sids[("KXHIGHNY", "orderbook_delta")]
        tr_sid = r.sids[("KXHIGHNY", "trade")]
        snap = {"market_ticker": "KXHIGHNY-26OCT03-B1", "market_id": "m",
                "yes_dollars_fp": [["0.0800", "300.00"]], "no_dollars_fp": [["0.9000", "5.00"]]}  # fmt: skip
        await r.handle(
            json.dumps({"type": "orderbook_snapshot", "sid": ob_sid, "seq": 1, "msg": snap})
        )
        for seq, price, delta, side in (
            (2, "0.0900", "10.00", "yes"),
            (5, "0.9100", "-3.00", "no"),
        ):
            msg = {"market_ticker": "KXHIGHNY-26OCT03-B1", "market_id": "m",
                   "price_dollars": price, "delta_fp": delta, "side": side}  # fmt: skip
            await r.handle(
                json.dumps({"type": "orderbook_delta", "sid": ob_sid, "seq": seq, "msg": msg})
            )
        trade = {"trade_id": "t", "market_ticker": "KXHIGHNY-26OCT03-B2", "yes_price_dollars": "0.3600",
                 "no_price_dollars": "0.6400", "count_fp": "136.00", "taker_outcome_side": "no"}  # fmt: skip
        await r.handle(json.dumps({"type": "trade", "sid": tr_sid, "seq": 1, "msg": trade}))
        await r.handle(
            json.dumps({"type": "error", "sid": ob_sid, "msg": {"code": 10, "msg": "x"}})
        )
        await r.handle(b"not json")
        await r.drain()
        await r.qa_one("KXHIGHNY-26OCT03-B1")
        markets["KXHIGHCHI"] = ["KXHIGHCHI-26OCT03-B9"]
        await r.discover()
        await r.drain()
        await r.trip_check()  # a book error line: REST suspends
        await r.flush()
        await client.aclose()

    asyncio.run(go())
    rows = [
        {k: (v.hex() if isinstance(v, bytes) else v) for k, v in row.items() if k != "recv_ns"}
        for p in sorted(tmp_path.rglob("*.parquet"))
        for row in pq.read_table(p).to_pylist()
    ]
    lines.append(r.summary(final=True))
    return {
        "requests": requests,
        "ws": r.ws.sent,
        "rows": rows,
        "lines": [re.sub(r" bytes=\d+", "", ln) for ln in lines],
    }


def test_the_weather_session_record_is_byte_for_byte_unchanged(tmp_path):
    record = _session(tmp_path)
    assert len(record["requests"]) == 41 and len(record["rows"]) > 30  # the scenario really ran
    pages = [r for r in record["rows"] if r["type"] == "markets_page"]
    assert len(pages) == 40  # #2719: one raw page per series per discovery
    digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    assert digest == GOLDEN, digest


def test_a_just_closed_events_rungs_are_listed_raw_but_never_subscribed(tmp_path):
    """The second scripted case (#2719): the same session, with KXHIGHNY's listing also
    returning the just-closed KXHIGHNY-26OCT02 event (each rung ``closed``, close_time before
    T0), as the venue's ``status=open`` listing does for a while after a close (#2722)."""
    closed = [_rung(f"KXHIGHNY-26OCT02-B{i}", "closed", "2026-10-03T05:00:00Z") for i in (1, 2)]
    record = _session(tmp_path, extra={"KXHIGHNY": closed})
    subs = [c for c in record["ws"] if c["cmd"] == "subscribe"]
    named = {t for c in subs for t in c["params"]["market_tickers"]}
    assert "KXHIGHNY-26OCT03-B1" in named  # the scenario really subscribed KXHIGHNY
    assert not any(t.startswith("KXHIGHNY-26OCT02-") for t in named), named
    ny = [r for r in record["rows"] if r["kind"] == "discovery" and r["ticker"] == "KXHIGHNY"]
    lists = [json.loads(bytes.fromhex(r["raw"])) for r in ny if r["type"] == "markets"]
    assert lists == [["KXHIGHNY-26OCT03-B1", "KXHIGHNY-26OCT03-B2"]] * 2  # the FILTERED list
    pages = [json.loads(bytes.fromhex(r["raw"])) for r in ny if r["type"] == "markets_page"]
    assert len(pages) == 2 and all(
        {m["ticker"] for m in p["markets"]} >= {m["ticker"] for m in closed} for p in pages
    )  # the raw page keeps what the venue listed: diagnosable afterwards
    drops = [ln for ln in record["lines"] if "rungs not tradeable at" in ln]
    assert len(drops) == 2 and all("KXHIGHNY: dropped 2 of 4" in ln for ln in drops), drops
