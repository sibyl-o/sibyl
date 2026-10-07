"""The recorder's pure half: the signer against the VENUE's spec, the fail-closed key loader,
the request and command allowlists, the book-side suspension rule, the rate windows, QA
rotation and append-only parquet. Every key here is GENERATED; no real key is ever read."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

from sibyl.research.weather_v4 import book_recorder as br

T0 = datetime(2026, 10, 3, 16, 0, tzinfo=UTC)  # 12:00 ET
KEY_ID = "0f8c3a52-9d1e-4b7a-8c2d-5e6f7a8b9c0d"  # a made-up UUID, the venue's key-ID form
#: The REST order book as the venue served it on 2026-10-02 (gmk, #2473's capture), verbatim.
VENUE_ORDERBOOK = Path(__file__).parent / "fixtures" / "kalshi_orderbook_fp_20261002T211721Z.json"
VENUE_ORDERBOOK_SHA256 = "35e25515f1b40ecd3f0c9d20cf4575307e59959f657d1e62d18261a55100c0d8"
#: asyncapi.yaml's tradeNotification example, verbatim (the 2026-10-02 re-read).
ASYNCAPI_TRADE = {
    "type": "trade",
    "sending_ts_ms": 1669149841123,
    "sid": 11,
    "seq": 2,
    "msg": {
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
    },
}


def _ed25519_pem() -> tuple[ed25519.Ed25519PrivateKey, bytes]:
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return key, pem


def _key_files(tmp_path, pem: bytes, key_id: str = KEY_ID):
    k, i = tmp_path / "rec.pem", tmp_path / "rec_id"
    k.write_bytes(pem)
    i.write_text(key_id + "\n")
    return {br.KEY_PATH_ENV: str(k), br.KEY_ID_PATH_ENV: str(i)}


# ── the signer, pinned to the venue's spec ──────────────────────────────────────────────


def test_rest_signature_is_ed25519_over_ts_method_and_path_without_query():
    key, _ = _ed25519_pem()
    h = br.Signer("kid", key).headers("get", "/trade-api/v2/markets?series_ticker=KXHIGHNY", 17)
    assert h["KALSHI-ACCESS-KEY"] == "kid" and h["KALSHI-ACCESS-TIMESTAMP"] == "17"
    sig = base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"])
    key.public_key().verify(sig, b"17GET/trade-api/v2/markets")
    with pytest.raises(InvalidSignature):  # the query string is NOT part of the message
        key.public_key().verify(sig, b"17GET/trade-api/v2/markets?series_ticker=KXHIGHNY")


def test_ws_handshake_signs_get_on_the_ws_path():
    key, _ = _ed25519_pem()
    h = br.Signer("kid", key).ws_headers()
    msg = f"{h['KALSHI-ACCESS-TIMESTAMP']}GET/trade-api/ws/v2".encode()
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg)


def test_the_signer_never_shows_its_key():
    key, _ = _ed25519_pem()
    assert "Ed25519" not in repr(br.Signer("kid", key)) and "kid" in repr(br.Signer("kid", key))


# ── the key loader fails closed and never falls back to the prod key ────────────────────


def test_load_signer_reads_the_two_files(tmp_path):
    key, pem = _ed25519_pem()
    s = br.load_signer(_key_files(tmp_path, pem))
    assert s.key_id == KEY_ID
    h = s.headers("GET", "/x", 1)
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), b"1GET/x")


def test_load_signer_never_falls_back_to_the_prod_key():
    _, pem = _ed25519_pem()
    env = {"KALSHI_KEY_ID": "prod", "KALSHI_PRIVATE_KEY": pem.decode()}
    with pytest.raises(br.ConfigError, match="never uses KALSHI_KEY_ID"):
        br.load_signer(env)


@pytest.mark.parametrize("broken", ["no_key_file", "no_id_file", "empty_id", "not_pem", "rsa"])
def test_load_signer_fails_closed_without_showing_key_material(tmp_path, broken):
    _, pem = _ed25519_pem()
    env = _key_files(tmp_path, pem)
    if broken == "no_key_file":
        env[br.KEY_PATH_ENV] = str(tmp_path / "missing.pem")
    elif broken == "no_id_file":
        env[br.KEY_ID_PATH_ENV] = str(tmp_path / "missing_id")
    elif broken == "empty_id":
        (tmp_path / "rec_id").write_text("  \n")
    elif broken == "not_pem":
        (tmp_path / "rec.pem").write_bytes(b"not a key")
    else:
        rsa_pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        (tmp_path / "rec.pem").write_bytes(rsa_pem)
    with pytest.raises(br.ConfigError) as e:
        br.load_signer(env)
    text = str(e.value)
    assert "BEGIN" not in text and "PRIVATE" not in text and e.value.__cause__ is None


# ── what the recorder may send ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    ["/trade-api/v2/markets", "/trade-api/v2/markets?status=open",
     "/trade-api/v2/markets/KXHIGHNY-26OCT03-B70.5/orderbook"],
)  # fmt: skip
def test_allowed_gets(path):
    br.check_request("GET", path)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/trade-api/v2/markets"),
        ("DELETE", "/trade-api/v2/markets/KXHIGHNY-26OCT03-B70.5/orderbook"),
        ("PUT", "/trade-api/v2/markets"),
        ("GET", "/trade-api/v2/portfolio/orders"),
        ("GET", "/trade-api/v2/portfolio/balance"),
        ("GET", "/trade-api/v2/markets/KXHIGHNY-26OCT03-B70.5"),
        ("GET", "/trade-api/v2/markets/../portfolio/orders/orderbook"),
        ("GET", "/trade-api/v2/markets/kxhighny/orderbook"),
        ("GET", "/trade-api/v2/events"),
        ("GET", "/trade-api/v2/markets\n"),  # fullmatch: no trailing newline
        ("GET", "/trade-api/v2/marketsX"),
        ("GET", "/trade-api/v2/markets/KXHIGHNY-26OCT03-B70.5/orderbook\n"),
        ("GET", "/trade-api/v2/markets/KXHIGHNY-26OCT03-B70.5/orderbook/x"),
        ("GET", "/trade-api/v2/markets/KXHIGHNY-26OCT03-B70.5/orderbookX"),
    ],
)
def test_everything_else_is_refused(method, path):
    with pytest.raises(br.RefusedRequest):
        br.check_request(method, path)


def test_ws_commands_are_subscribe_unsubscribe_and_snapshot_requests_only():
    sub = json.loads(br.ws_command(1, "subscribe", channels=["trade"], market_tickers=["T"]))
    assert sub == {
        "id": 1,
        "cmd": "subscribe",
        "params": {"channels": ["trade"], "market_tickers": ["T"]},
    }
    assert json.loads(br.ws_command(2, "unsubscribe", sids=[5]))["cmd"] == "unsubscribe"
    snap = json.loads(
        br.ws_command(
            3, "update_subscription", sids=[5], market_tickers=["T"], action="get_snapshot"
        )
    )
    assert snap["params"]["action"] == "get_snapshot"
    for action in ("add_markets", "delete_markets", None):
        with pytest.raises(br.RefusedRequest):
            br.ws_command(4, "update_subscription", sids=[5], action=action)
    for cmd in ("order", "create_order", ""):
        with pytest.raises(br.RefusedRequest):
            br.ws_command(5, cmd)


def test_the_hosts_are_the_venues_recommended_dedicated_ones():
    assert br.REST_BASE == "https://external-api.kalshi.com"
    assert br.WS_URL == "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
    assert (br.WS_STOP_CODES, br.WS_TERMINAL_CODES) == (frozenset({9, 27}), frozenset({10, 25}))


def test_decimal_str_keeps_the_venues_string_and_never_goes_through_a_float():
    assert br.decimal_str("0.29") == "0.29" and br.decimal_str("-54.00") == "-54.00"
    for bad in (0.29, None, "NaN", "Infinity", "abc"):
        with pytest.raises((ValueError, ArithmeticError)):
            br.decimal_str(bad)


def test_parse_frame_reads_the_asyncapi_fields():
    snap = br.parse_frame(
        {
            "type": "orderbook_snapshot",
            "msg": {"market_ticker": "T", "no_dollars_fp": [["0.5400", "20.00"]]},
        }
    )
    assert json.loads(snap["levels"]) == {"yes": [], "no": [["0.5400", "20.00"]]}
    delta = br.parse_frame({"type": "orderbook_delta", "msg": {
        "market_ticker": "T", "market_id": "m", "price_dollars": "0.9600", "delta_fp": "-54.00", "side": "yes"}})  # fmt: skip
    assert delta == {"ticker": "T", "side": "yes", "price": "0.9600", "qty": "-54.00"}
    trade = br.parse_frame(ASYNCAPI_TRADE)
    assert trade == {
        "ticker": "HIGHNY-22DEC23-B53.5",
        "side": "no",
        "price": "0.3600",
        "qty": "136.00",
    }
    for bad_msg in ({"market_ticker": "T"}, {"market_ticker": "T", "market_id": "m", "price_dollars": "0.96",
                                             "delta_fp": "1", "side": "maybe"}):  # fmt: skip
        with pytest.raises((KeyError, ValueError)):
            br.parse_frame({"type": "orderbook_delta", "msg": bad_msg})


@pytest.mark.parametrize(
    ("utc", "inside"),
    [
        (datetime(2026, 10, 8, 6, 59, tzinfo=UTC), False),  # Thu 02:59 EDT
        (datetime(2026, 10, 8, 7, 0, tzinfo=UTC), True),  # Thu 03:00 EDT
        (datetime(2026, 10, 8, 8, 59, tzinfo=UTC), True),  # Thu 04:59 EDT
        (datetime(2026, 10, 8, 9, 0, tzinfo=UTC), False),  # Thu 05:00 EDT
        (datetime(2026, 10, 7, 8, 0, tzinfo=UTC), False),  # a Wednesday
        (datetime(2026, 12, 3, 8, 0, tzinfo=UTC), True),  # Thu 03:00 EST
    ],
)
def test_the_maintenance_window_is_thursday_03_to_05_et(utc, inside):
    assert br.in_maintenance(utc) is inside


@pytest.mark.parametrize(
    ("status", "kind"),
    [(200, "ok"), (401, "stop"), (403, "stop"), (429, "stop"), (500, "venue"), (503, "venue"),
     (404, "other"), (400, "other")],
)  # fmt: skip
def test_classify_status(status, kind):
    assert br.classify_status(status) == kind


# ── the book-side tripwire ──────────────────────────────────────────────────────────────


def test_book_error_markers_are_the_clients_exact_lines():
    lines = [
        "Rate limited (attempt 1), backing off 500ms",
        "Server error 502 (attempt 2), retrying in 1000ms",
        "Connection error (attempt 1), retrying in 500ms: boom",
        "Timeout (attempt 3), retrying in 2000ms",
        "trade-id 4290f2 settled",  # a bare 429 is not a marker
        "rate limited by nobody",  # case and wording matter
    ]
    assert br.count_book_errors(lines) == 4


def _jrec(ts, msg, cursor):
    return json.dumps({"__REALTIME_TIMESTAMP": str(ts), "MESSAGE": msg, "__CURSOR": cursor})


def test_journal_entries_keeps_every_line_and_returns_the_last_cursor():
    lines = [_jrec(100, "a", "c1"), _jrec(100, "tied", "c2"), _jrec(99, [72, 105], "c3"), ""]
    assert br.journal_entries(lines) == ([(100, "a"), (100, "tied"), (99, "Hi")], "c3")
    assert br.journal_entries([]) == ([], None)
    for bad in ("{not json", json.dumps({"__REALTIME_TIMESTAMP": "1", "MESSAGE": "x"}),
                json.dumps({"__REALTIME_TIMESTAMP": "x", "MESSAGE": "x", "__CURSOR": "c"}),
                json.dumps({"__REALTIME_TIMESTAMP": "1", "MESSAGE": "x", "__CURSOR": 5})):  # fmt: skip
        with pytest.raises((ValueError, KeyError, TypeError)):
            br.journal_entries([bad])


def test_suspender_suspends_extends_and_resumes_after_30_quiet_minutes():
    s = br.Suspender()
    assert s.observe(T0, 0) is None and s.rest_allowed
    assert s.observe(T0, 2) == "suspend" and not s.rest_allowed
    assert s.observe(T0 + timedelta(minutes=20), 1) == "extend"  # the quiet clock restarts
    assert s.observe(T0 + timedelta(minutes=49, seconds=59), 0) is None  # 29:59 quiet
    assert s.observe(T0 + timedelta(minutes=50), 0) == "resume" and s.rest_allowed  # 30:00


def test_more_than_3_suspensions_in_an_et_day_stops_and_the_count_resets_next_day():
    s = br.Suspender()
    t = T0
    for k in range(3):
        assert s.observe(t, 1) == "suspend"
        t += timedelta(minutes=31)
        assert s.observe(t, 0) == "resume"
        t += timedelta(minutes=1)
    assert s.observe(t, 1) == "stop"
    s2 = br.Suspender()
    for k in range(3):
        s2.observe(T0 + timedelta(hours=k), 1)
        s2.observe(T0 + timedelta(hours=k, minutes=31), 0)
    nxt = datetime(2026, 10, 4, 4, 1, tzinfo=UTC)  # 00:01 ET the next day
    assert s2.observe(nxt, 1) == "suspend" and s2.today == 1


def test_rate_window_trips_above_the_limit_within_an_hour_only():
    w = br.RateWindow(limit=2)
    assert not w.add(T0) and not w.add(T0 + timedelta(minutes=10))
    assert w.add(T0 + timedelta(minutes=20))  # 3 in the hour > 2
    w2 = br.RateWindow(limit=2)
    w2.add(T0)
    w2.add(T0 + timedelta(minutes=30))
    assert not w2.add(T0 + timedelta(minutes=61))  # the first fell out of the window


def test_qa_next_rotates_one_ticker_at_a_time_and_wraps():
    ticks = ["A", "B", "C"]
    got, pos = [], 0
    for _ in range(5):
        t, pos = br.qa_next(ticks, pos)
        got.append(t)
    assert got == ["A", "B", "C", "A", "B"] and pos == 2
    assert br.qa_next(ticks, 7) == ("B", 2)  # a stale position after the list shrank
    assert br.qa_next([], 7) == (None, 0)


def test_parquet_sink_is_append_only_and_round_trips(tmp_path):
    import pyarrow.parquet as pq

    sink = br.ParquetSink(tmp_path)
    assert sink.flush() is None
    ns = int(T0.timestamp() * 1e9)
    sink.add(recv_ns=ns, kind="ws", type="trade", sid=3, seq=9, ticker="T", raw=b"{}")
    p1 = sink.flush()
    sink.add(recv_ns=ns, kind="qa", type="orderbook", ticker="T", raw=b"{}")
    p2 = sink.flush()
    assert p1 != p2 and p1.parent.name == "2026-10-03" and p2.exists()
    rows = pq.read_table(p1).to_pylist()
    blank = dict.fromkeys(
        ("use_yes_price", "price_convention", "side", "price", "qty", "levels", "parse_error")
    )
    assert rows == [
        {
            "recv_ns": ns,
            "kind": "ws",
            "type": "trade",
            "sid": 3,
            "seq": 9,
            "ticker": "T",
            "raw": b"{}",
            **blank,
        }
    ]
    assert sink.files == 2
    sink.add(recv_ns=ns, kind="event", type="event", raw=b"x")
    path, size, note = sink.write(sink.take())
    assert size == path.stat().st_size and note is None and sink.rows == []
    assert sink.write([]) is None


def test_summary_line_is_greppable():
    line = br.summary_line(T0.date(), {"b": 2, "a": 1})
    assert line == "v4-forward SUMMARY recorder day=2026-10-03 a=1 b=2"
    final = br.summary_line(T0.date(), {"a": 1}, final=True)
    assert final == "v4-forward SUMMARY recorder final day=2026-10-03 a=1"


@pytest.mark.parametrize("only", [br.KEY_PATH_ENV, br.KEY_ID_PATH_ENV])
def test_load_signer_needs_both_paths_not_just_one(tmp_path, only):
    _, pem = _ed25519_pem()
    env = _key_files(tmp_path, pem)
    with pytest.raises(br.ConfigError, match="must both be set"):
        br.load_signer({only: env[only]})


def test_a_no_side_level_in_yes_leg_pricing_is_a_no_bid_at_one_minus_p():
    assert br.USE_YES_PRICE is True  # the convention every stored orderbook frame carries
    assert br.no_leg_price("0.4600") == "0.5400"
    assert br.no_leg_price("0.0100") == "0.9900" and br.no_leg_price("0.9900") == "0.0100"
    with pytest.raises((ValueError, ArithmeticError)):
        br.no_leg_price(0.46)  # never a float


# ── round-1 fold (tau, 2026-10-06) ──────────────────────────────────────────────────────


def test_the_trade_side_is_the_canonical_taker_outcome_side():
    import copy

    without = copy.deepcopy(ASYNCAPI_TRADE)
    del without["msg"]["taker_side"]  # the deprecated field, removed: still parses cleanly
    assert br.parse_frame(without)["side"] == "no"
    disagree = copy.deepcopy(ASYNCAPI_TRADE)
    disagree["msg"]["taker_side"] = "yes"  # the canonical field wins whenever it is present
    assert br.parse_frame(disagree)["side"] == "no"
    legacy = copy.deepcopy(ASYNCAPI_TRADE)
    del legacy["msg"]["taker_outcome_side"]
    legacy["msg"]["taker_side"] = "yes"  # the fallback, ONLY when the canonical field is absent
    assert br.parse_frame(legacy)["side"] == "yes"
    assert br.parse_frame(disagree)["price"] == "0.3600"  # direction never inverts the price
    neither = copy.deepcopy(legacy)
    del neither["msg"]["taker_side"]
    with pytest.raises(KeyError):
        br.parse_frame(neither)


@pytest.mark.parametrize("typ", ["orderbook_snapshot", "orderbook_delta", "trade"])
@pytest.mark.parametrize("msg", [[1, 2], "x", 5])
def test_a_non_object_msg_is_a_parse_error_never_an_attribute_error(typ, msg):
    with pytest.raises(TypeError):
        br.parse_frame({"type": typ, "msg": msg})


def test_the_rest_orderbook_parses_the_venues_real_bytes():
    raw = VENUE_ORDERBOOK.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == VENUE_ORDERBOOK_SHA256
    levels = json.loads(br.parse_rest_orderbook(json.loads(raw))["levels"])
    assert levels["yes"] == [["0.0100", "371.38"]]
    assert levels["no"][0] == ["0.0100", "729.00"] and levels["no"][-1] == ["0.9800", "28.00"]
    assert len(levels["no"]) == 53
    assert json.loads(br.parse_rest_orderbook({"orderbook_fp": {}})["levels"]) == {
        "yes": [],
        "no": [],
    }  # an absent side is empty
    removed = {"orderbook": {"yes": [[1, 5]], "no": [[97, 9]]}}  # the REMOVED integer shape
    with pytest.raises(KeyError):
        br.parse_rest_orderbook(removed)
    for bad in ([], {"orderbook_fp": [1]}, {"orderbook_fp": {"no_dollars": [[0.01, "1.00"]]}}):
        with pytest.raises((TypeError, ValueError)):
            br.parse_rest_orderbook(bad)


def test_the_conventions_are_the_three_declared_strings():
    assert (br.CONV_WS_BOOK, br.CONV_TRADE, br.CONV_QA) == (
        "yes_leg",
        "yes_price",
        "rest_bids_no_leg",
    )


@pytest.mark.parametrize(
    ("value", "out"),
    [(0, 0), (2**63 - 1, 2**63 - 1), (-(2**63), -(2**63)), (2**63, None), (-(2**63) - 1, None),
     (True, None), (False, None), ("3", None), (3.0, None), (None, None), ([3], None)],
)  # fmt: skip
def test_as_int64_takes_only_a_real_int64(value, out):
    assert br.as_int64(value) == out and (out is None) is (br.as_int64(value) is None)


def test_a_poisoned_row_is_coerced_and_never_fails_the_write(tmp_path):
    import pyarrow.parquet as pq

    sink = br.ParquetSink(tmp_path)
    ns = int(T0.timestamp() * 1e9)
    sink.add(recv_ns=ns, kind="ws", type=5, sid="7", seq=2**63, ticker=["T"], raw=b"a",
             use_yes_price="yes", parse_error="KeyError: 'x'")  # fmt: skip
    sink.add(recv_ns=ns, kind="ws", type="orderbook_delta", sid=7, seq=3, raw=b"b")
    rows = pq.read_table(sink.flush()).to_pylist()
    bad, good = rows
    assert (bad["type"], bad["sid"], bad["seq"], bad["ticker"], bad["use_yes_price"]) == (
        None, None, None, None, None,
    )  # fmt: skip
    assert bad["parse_error"].startswith(
        "KeyError: 'x'; type: int '5'; sid: str '7'; seq: int '9223372036854775808'; ticker: list"
    )
    assert (good["sid"], good["seq"], good["parse_error"]) == (7, 3, None)


def test_a_failed_write_restores_the_batch_ahead_of_newer_rows(tmp_path, monkeypatch):
    sink = br.ParquetSink(tmp_path)
    ns = int(T0.timestamp() * 1e9)
    sink.add(recv_ns=ns, kind="event", raw=b"1")
    monkeypatch.setattr(sink, "write", lambda rows: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        sink.flush()
    sink.add(recv_ns=ns, kind="event", raw=b"2")
    assert [r["raw"] for r in sink.rows] == [b"1", b"2"]


def test_the_rate_window_keeps_an_event_exactly_an_hour_old():
    w = br.RateWindow(limit=1)
    assert not w.add(T0)
    assert w.add(T0 + timedelta(hours=1))  # T0 is exactly 3600 s old: still in the window
    w2 = br.RateWindow(limit=1)
    w2.add(T0)
    assert not w2.add(T0 + timedelta(hours=1, microseconds=1))  # just past: it fell out


def test_the_backoff_schedule_and_the_reconnect_stop_are_reachable():
    assert [br.backoff_s(n) for n in range(1, 9)] == [30, 60, 120, 240, 480, 480, 480, 480]
    assert br.MAX_RECONNECTS_PER_HOUR == 6 and br.MAX_RESUBSCRIBES_PER_HOUR == 20
    # the 7th reconnect (the stop) comes after the first six waits: about 24 minutes
    assert sum(br.backoff_s(n) for n in range(1, 7)) == 1410 < 3600


def test_the_control_lookback_and_the_journal_timeout():
    assert br.CONTROL_LOOKBACK == timedelta(minutes=30)
    assert br.JOURNAL_TIMEOUT_S == 20  # two units x 20 s fit inside TimeoutStopSec=60


@pytest.mark.parametrize(
    "key_id",
    ["recorder-key-id", "-----BEGIN PRIVATE KEY-----", KEY_ID + "x", KEY_ID[:-1], "z" * 36],
)
def test_a_key_id_that_is_not_a_uuid_fails_closed_without_echoing_it(tmp_path, key_id):
    _, pem = _ed25519_pem()
    with pytest.raises(br.ConfigError, match="UUID") as e:
        br.load_signer(_key_files(tmp_path, pem, key_id))
    assert key_id not in str(e.value)


def test_an_undecodable_key_id_file_fails_closed(tmp_path):
    _, pem = _ed25519_pem()
    env = _key_files(tmp_path, pem)
    Path(env[br.KEY_ID_PATH_ENV]).write_bytes(b"\xff\xfe\x00garbage")
    with pytest.raises(br.ConfigError, match="UnicodeDecodeError"):
        br.load_signer(env)
    assert br.load_signer(_key_files(tmp_path, pem, KEY_ID.upper())).key_id == KEY_ID.upper()
