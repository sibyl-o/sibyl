"""The recorder's pure half: the signer against the VENUE's spec, the fail-closed key loader,
the request and command allowlists, the book-side suspension rule, the rate windows, QA
rotation and append-only parquet. Every key here is GENERATED; no real key is ever read."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

from sibyl.research.weather_v4 import book_recorder as br

T0 = datetime(2026, 10, 3, 16, 0, tzinfo=UTC)  # 12:00 ET


def _ed25519_pem() -> tuple[ed25519.Ed25519PrivateKey, bytes]:
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return key, pem


def _key_files(tmp_path, pem: bytes, key_id: str = "a" * 36):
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
    assert s.key_id == "a" * 36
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
    trade = br.parse_frame({"type": "trade", "msg": {"market_ticker": "T", "yes_price_dollars": "0.3600",
                                                      "no_price_dollars": "0.6400", "count_fp": "136.00", "taker_side": "no"}})  # fmt: skip
    assert trade == {"ticker": "T", "side": "no", "price": "0.3600", "qty": "136.00"}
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


def test_journal_messages_keeps_only_newer_entries():
    def rec(ts, msg):
        return json.dumps({"__REALTIME_TIMESTAMP": str(ts), "MESSAGE": msg})

    lines = [rec(100, "old"), rec(101, "new"), rec(102, [72, 105]), ""]
    assert br.journal_messages(lines, 100) == (["new", "Hi"], 102)
    assert br.journal_messages([], 100) == ([], 100)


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


def test_qa_batch_rotates_at_most_30_distinct_tickers():
    ticks = [f"T{i:03d}" for i in range(70)]
    b1, nxt = br.qa_batch(ticks, 0)
    b2, nxt2 = br.qa_batch(ticks, nxt)
    b3, _ = br.qa_batch(ticks, nxt2)
    assert len(b1) == len(set(b1)) == 30 and b1[0] == "T000" and b2[0] == "T030"
    assert b3[:10] == ticks[60:] and b3[10:] == ticks[:20]  # wraps
    assert br.qa_batch(ticks[:5], 3) == (["T003", "T004", "T000", "T001", "T002"], 3)
    assert br.qa_batch([], 7) == ([], 0)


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
    blank = dict.fromkeys(("use_yes_price", "side", "price", "qty", "levels", "parse_error"))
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
    assert sink.files == 2 and sink.bytes_written == p1.stat().st_size + p2.stat().st_size


def test_summary_line_is_greppable():
    line = br.summary_line(T0.date(), {"b": 2, "a": 1})
    assert line == "v4-forward SUMMARY recorder day=2026-10-03 a=1 b=2"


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
