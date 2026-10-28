"""The crypto profile of the one recorder engine (``scripts/weather_v4_book_recorder.py
--profile crypto``), against fakes only: no Kalshi, no gmk, no real key.

Covers G2 (paginated discovery, partial ladders never subscribed), G3 (raw market objects,
the per-event partition check stops the series), G4 (ET-aligned discovery), G6 (touch QA),
G7 (the asymmetric cross-tripwire: crypto yields to any weather stop and holds REST while
weather's is suspended, weather stops only on crypto's own 401/403/429 or WS 9/27; read failures
never trip), G8 (the byte cap and the
row flush), G12 (no order endpoint is reachable) and the probe mode. The market objects come
from ``tests/unit/research/weather_v4/test_book_registry.py``'s builders (provenance there).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pyarrow.parquet as pq
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from websockets.exceptions import ConnectionClosed

_ROOT = Path(__file__).resolve().parents[3]
_PATH = _ROOT / "scripts" / "weather_v4_book_recorder.py"
_spec = importlib.util.spec_from_file_location("weather_v4_book_recorder_crypto", _PATH)
rec_mod = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_book_recorder_crypto"] = rec_mod
_spec.loader.exec_module(rec_mod)
br = rec_mod.br
bk = rec_mod.bk

_reg_spec = importlib.util.spec_from_file_location(
    "_book_registry_fixtures", _ROOT / "tests/unit/research/weather_v4/test_book_registry.py"
)
fx = importlib.util.module_from_spec(_reg_spec)
_reg_spec.loader.exec_module(fx)

T0 = datetime(2026, 9, 21, 18, 10, tzinfo=UTC)  # 14:10 EDT
SIGNER = br.Signer("recorder-key-id", ed25519.Ed25519PrivateKey.generate())
CRYPTO = bk.load_profile("crypto")
WEATHER = bk.load_profile("weather")


def _event(series, hour, rungs="btc", close_at: datetime | None = None):
    ev = f"{series}-26SEP21{hour:02d}"
    ladder = fx.btc_ladder(ev) if rungs == "btc" else fx.eth_ladder(ev)
    at = close_at or datetime(2026, 9, 21, tzinfo=UTC) + timedelta(hours=hour + 4)
    close = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    for i, m in enumerate(ladder):
        m["close_time"] = close
        m["yes_bid_dollars"] = "0.0100" if i != 40 else "0.3000"
    return ladder


class Pages:
    """``GET /markets`` paginated on ``cursor`` (an offset here), per series."""

    def __init__(self, markets, fail_page=None, status=200):
        self.markets = markets  # series -> list of market objects
        self.requests: list[httpx.Request] = []
        self.fail_page = fail_page
        self.status = status

    def __call__(self, request):
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={})
        if request.url.path.endswith("/orderbook"):
            return httpx.Response(200, json={"orderbook_fp": {"yes_dollars": [["0.3000", "5.00"]]}})
        p = request.url.params
        rows = self.markets.get(p.get("series_ticker"), [])
        start = int(p.get("cursor") or 0)
        page = start // int(p["limit"])
        if self.fail_page is not None and page == self.fail_page:
            return httpx.Response(503, json={})
        chunk = rows[start : start + int(p["limit"])]
        nxt = str(start + len(chunk)) if start + len(chunk) < len(rows) else ""
        return httpx.Response(200, json={"markets": chunk, "cursor": nxt})


class FakeWS:
    def __init__(self, incoming=()):
        self.sent: list[dict] = []
        self.incoming = list(incoming)

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self, decode=None):
        if not self.incoming:
            await asyncio.sleep(3600)
        return self.incoming.pop(0)


def hanging(*a, **k):
    class CM:
        async def __aenter__(self):
            await asyncio.sleep(3600)

        async def __aexit__(self, *exc):
            return False

    return CM()


def _make(tmp_path, profile=CRYPTO, http=None, peer=None, lines=None, clock=None, **kw):
    http = http or Pages({})
    now = clock or [T0]

    async def sleep(s):
        await asyncio.sleep(0)

    def fresh(unit, cursor, since):
        return [(int(now[0].timestamp() * 1e6), "ok")], "c"

    client = httpx.AsyncClient(transport=httpx.MockTransport(http))
    r = rec_mod.Recorder(
        SIGNER, tmp_path, client, profile=profile, connect=hanging,
        journal=fresh, peer_journal=peer or (lambda u, c, s: ([], c)),
        now=lambda: now[0], sleep=sleep,
        out=(lines.append if lines is not None else (lambda s: None)),
        monotonic=lambda: 1000.0,
        peer_trip_files=kw.pop("peer_trip_files", (tmp_path / "no-capture-trip-file",)), **kw,
    )  # fmt: skip
    return r, http


def _rows(root):
    return [row for p in sorted(root.rglob("*.parquet")) for row in pq.read_table(p).to_pylist()]


def test_the_weather_profile_root_is_the_recorders_default_root():
    assert WEATHER.root == rec_mod.DEFAULT_ROOT  # the determinations capture reads DEFAULT_ROOT
    assert WEATHER.user_agent == rec_mod.USER_AGENT and WEATHER.label == "v4-forward"


def test_a_recorder_built_without_a_profile_is_the_weather_recorder(tmp_path):
    r = rec_mod.Recorder(SIGNER, tmp_path, httpx.AsyncClient())
    assert r.profile == WEATHER


_UNITS = _ROOT / "deploy" / "systemd-user"
_DAYROLL = "sibyl-crypto-kalshi-book-recorder-dayroll"


def _unit_lines(name):
    return (_UNITS / name).read_text().splitlines()


def test_the_crypto_unit_runs_the_crypto_profile_always_on():
    lines = _unit_lines("sibyl-crypto-kalshi-book-recorder.service")
    assert (
        "ExecStart=/home/sibyl/sibyl/.venv/bin/python "
        "/home/sibyl/sibyl/scripts/weather_v4_book_recorder.py --profile crypto "
        "--registry /home/sibyl/sibyl/configs/book_recorder_series.toml"
    ) in lines  # no probe flags: --max-runtime and --max-bytes are gone
    directives = [ln for ln in lines if not ln.startswith("#")]
    assert not any("--max-runtime" in ln or "--max-bytes" in ln for ln in directives)
    for want in ("Slice=sibyl-research.slice", "CPUQuota=100%", "MemoryMax=1G",
                 "Restart=always", "RestartSec=120", "TimeoutStopSec=60",
                 "StartLimitIntervalSec=3600", "StartLimitBurst=3",
                 "[Install]", "WantedBy=default.target"):  # fmt: skip
        assert want in lines, want
    assert not any(ln.startswith("EnvironmentFile") for ln in lines)  # never the prod key
    assert f"SyslogIdentifier={CRYPTO.unit}" in lines


@pytest.mark.parametrize(
    "unit", ["sibyl-crypto-kalshi-book-recorder.service", "sibyl-v4-kalshi-book-recorder.service"]
)
def test_each_recorder_unit_keeps_every_stop_code_down(unit):
    """Restart=always would restart an own-venue stop (3), the byte cap (4: straight into the
    same day's cap), a yield (5), a partition stop (6) or a limit stop (7). Each unit's list is
    exactly the config error plus the engine's StopForGood codes (weather shares the engine)."""
    (line,) = [ln for ln in _unit_lines(unit) if ln.startswith("RestartPreventExitStatus=")]
    codes = {int(c) for c in line.split("=", 1)[1].split()}
    assert codes == {2} | set(br.STOP_EXIT_CODES) == {2, 3, 4, 5, 6, 7}


def test_the_stop_codes_are_distinct_and_the_cap_line_is_not_a_stop_for_good():
    assert (br.OwnVenueStop.exit_code, br.ByteCapReached.exit_code, br.PeerYield.exit_code,
            br.PartitionStop.exit_code, br.StopForGood.exit_code) == (3, 4, 5, 6, 7)  # fmt: skip
    part_line = f"{CRYPTO.label} recorder: {br.PartitionStop.headline}: every series failed"
    assert bk.peer_any_stop(part_line) is None and bk.peer_stop(part_line) is None
    assert br.PeerYield.headline == "STOPPED FOR GOOD"  # the yield line reads as before
    cap_line = f"{WEATHER.label} recorder: {br.ByteCapReached.headline}: daily byte cap 1"
    assert bk.peer_any_stop(cap_line) is None  # a yield peer never stops on a byte cap
    assert bk.peer_stop(cap_line) is None


def test_the_dayroll_timer_starts_only_the_crypto_recorder_at_et_midnight():
    timer = _unit_lines(f"{_DAYROLL}.timer")
    assert "OnCalendar=*-*-* 00:02:00 America/New_York" in timer  # the cap is per ET day
    assert f"Unit={_DAYROLL}.service" in timer and "WantedBy=timers.target" in timer
    service = _unit_lines(f"{_DAYROLL}.service")
    assert (
        "ExecStart=/home/sibyl/sibyl/scripts/book_recorder_dayroll.sh "
        "sibyl-crypto-kalshi-book-recorder.service"
    ) in service
    assert "Type=oneshot" in service
    assert not any(ln.startswith(("WantedBy=", "[Install]")) for ln in service)  # timer-only


# ── G2: paginated discovery; a partial ladder is never subscribed ────────────────────────


def test_a_300_rung_eth_event_across_two_pages_is_subscribed_whole(tmp_path):
    eth = _event("KXETH", 15, "eth")
    http = Pages({"KXETH": eth, "KXBTC": _event("KXBTC", 15)})
    r, _ = _make(tmp_path, http=http)
    asyncio.run(r.discover())
    eth_gets = [q for q in http.requests if q.url.params.get("series_ticker") == "KXETH"]
    assert len(eth_gets) == 2 and eth_gets[1].url.params["cursor"] == "200"
    assert {q.url.params["limit"] for q in eth_gets} == {"200"}
    assert {q.url.params["status"] for q in eth_gets} == {"open"}
    assert len(r.tickers["KXETH"]) == 300 and len(r.tickers["KXBTC"]) == 188
    assert r.dirty == {"KXBTC", "KXETH"}


def test_a_listing_still_paged_at_the_bound_is_partial_and_never_subscribed(tmp_path):
    from dataclasses import replace

    prof = replace(CRYPTO, max_pages=1)
    lines: list[str] = []
    r, http = _make(tmp_path, profile=prof, http=Pages({"KXETH": _event("KXETH", 15, "eth")}),
                    lines=lines)  # fmt: skip
    asyncio.run(r.discover())
    assert "KXETH" not in r.tickers and "KXETH" not in r.dirty
    assert r.stats["discovery_partial"] == 1
    # partial is NOT a partition failure: no check ran, the series is not stopped, and the
    # next discovery tries again
    assert r.stopped_series == set()
    assert not [x for x in r.sink.rows if x["type"] == "partition_check"]
    assert any("PARTIAL" in ln and "KXETH" in ln for ln in lines)


def test_a_failed_second_page_is_partial_and_keeps_the_previous_ladder(tmp_path):
    http = Pages({"KXETH": _event("KXETH", 15, "eth")})
    r, _ = _make(tmp_path, http=http)
    asyncio.run(r.discover())
    before = list(r.tickers["KXETH"])
    r.dirty.clear()
    http.markets["KXETH"] = _event("KXETH", 16, "eth")
    http.fail_page = 1
    asyncio.run(r.discover())
    assert r.tickers["KXETH"] == before and r.dirty == set()  # nothing partial reaches the WS
    assert r.stats["discovery_partial"] == 1


def test_each_page_is_stored_raw_with_the_venues_strike_fields(tmp_path):
    http = Pages({"KXETH": _event("KXETH", 15, "eth")})
    r, _ = _make(tmp_path, http=http)
    asyncio.run(r.discover())
    asyncio.run(r.flush())
    pages = [x for x in _rows(tmp_path) if x["kind"] == "discovery" and x["type"] == "markets_page"]
    assert [p["ticker"] for p in pages] == ["KXBTC", "KXETH", "KXETH"]  # BTC: one empty page
    pages = pages[1:]
    objs = [m for p in pages for m in json.loads(p["raw"])["markets"]]
    assert len(objs) == 300
    for key in ("strike_type", "rules_primary", "close_time", "expected_expiration_time",
                "status", "ticker", "event_ticker"):  # fmt: skip
        assert all(key in m for m in objs), key
    assert all("floor_strike" in m or "cap_strike" in m for m in objs)
    checks = [x for x in _rows(tmp_path) if x["type"] == "partition_check"]
    assert len(checks) == 1 and json.loads(checks[0]["raw"])["ok"] is True


def test_only_the_earliest_closing_open_events_are_recorded(tmp_path):
    rows = _event("KXBTC", 17) + _event("KXBTC", 15) + _event("KXBTC", 16)
    r, _ = _make(tmp_path, http=Pages({"KXBTC": rows}))
    asyncio.run(r.discover())
    events = {t.rsplit("-", 1)[0] for t in r.tickers["KXBTC"]}
    assert events == {"KXBTC-26SEP2115", "KXBTC-26SEP2116"} and len(r.tickers["KXBTC"]) == 376


# ── G3: a failed partition check excludes that event until it passes again ────────────


def test_a_failed_partition_skips_that_series_and_not_the_other_until_it_passes(tmp_path):
    """2026-10-27 (tau): a failed check EXCLUDES the event (here the series' only one, its
    current-hour event, so the series records nothing and the failure counts), logged loudly,
    and the next discovery checks it again; a whole ladder records again (never a fix-up of
    the bad one). Per-event failure with a passing daily, PAUSED and the maintenance window:
    test_crypto_recorder_roll_race.py."""
    bad = _event("KXBTC", 15)
    del bad[60]  # a gap
    lines: list[str] = []
    http = Pages({"KXBTC": bad, "KXETH": _event("KXETH", 15, "eth")})
    r, _ = _make(tmp_path, http=http, lines=lines)
    asyncio.run(r.discover())
    assert "KXBTC" in r.stopped_series and "KXBTC" not in r.tickers
    assert len(r.tickers["KXETH"]) == 300
    assert any("PARTITION FAILED" in ln and "KXBTC" in ln and "gap" in ln for ln in lines)
    asyncio.run(r.discover())  # still bad: still skipped, logged again
    assert r.partition_fails["KXBTC"] == 2 and "KXBTC" not in r.tickers
    assert sum("PARTITION FAILED KXBTC-26SEP2115: " in ln for ln in lines) == 2
    http.markets["KXBTC"] = _event("KXBTC", 16)  # whole again: re-checked and recorded
    n = len(http.requests)
    asyncio.run(r.discover())
    assert any(q.url.params.get("series_ticker") == "KXBTC" for q in http.requests[n:])
    assert len(r.tickers["KXBTC"]) == 188 and r.stopped_series == set()
    assert any("PARTITION OK: KXBTC" in ln for ln in lines)


def test_a_series_stopped_while_subscribed_is_unsubscribed(tmp_path):
    http = Pages({"KXBTC": _event("KXBTC", 15), "KXETH": _event("KXETH", 15, "eth")})
    r, _ = _make(tmp_path, http=http)
    asyncio.run(r.discover())
    r.ws = FakeWS()
    r.sids = {("KXBTC", "orderbook_delta"): 7, ("KXBTC", "trade"): 8}
    bad = _event("KXBTC", 16)
    bad[0]["strike_type"] = "greater_or_equal"
    http.markets["KXBTC"] = bad
    asyncio.run(r.discover())
    asyncio.run(r.drain())
    assert {"id": r.ws.sent[0]["id"], "cmd": "unsubscribe", "params": {"sids": [7, 8]}} in r.ws.sent
    assert not any(c["cmd"] == "subscribe" and "KXBTC" in c["params"]["market_tickers"][0]
                   for c in r.ws.sent)  # fmt: skip


def test_every_series_failing_k_discoveries_in_a_row_is_a_partition_stop(tmp_path):
    a, b = _event("KXBTC", 15), _event("KXETH", 15, "eth")
    del a[0], b[-1]
    r, _ = _make(tmp_path, http=Pages({"KXBTC": a, "KXETH": b}))
    for _ in range(rec_mod.PARTITION_STOP_AFTER - 1):
        asyncio.run(r.discover())
    with pytest.raises(br.PartitionStop, match="every series"):
        asyncio.run(r.discover())


class _LoopDone(Exception):
    pass


#: The hourly_et checkpoints from T0 (18:10, a start): 0 is the first listing, then every
#: :30:30 and :00:30. Any closed hour holds at most 3 of them (both ends of one :30:30 to the
#: next are in, the RateWindow keeps an event exactly 1 h old).
CHECKPOINTS = ["18:10:00", "18:30:30", "19:00:30", "19:30:30", "20:00:30", "20:30:30"]


def _next_hour(now: datetime) -> datetime:
    """The schedule's current-hour close: the top of the hour after ``now``."""
    return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def _btc_open(base: int, relisted: dict[int, str], now: datetime = T0) -> list[dict]:
    """KXBTC with TWO open events (hours ``base`` and ``base + 1``, max_open_events = 2): the
    current hour's (closing at the next top of the hour after ``now``) and the next one.
    ``relisted`` maps an event's hour to a suffix put on one of its between rungs: the same
    geometry, another ticker (the venue relisted that rung)."""
    rows: list[dict] = []
    for k, hour in enumerate((base, base + 1)):
        ladder = _event("KXBTC", hour, close_at=_next_hour(now) + timedelta(hours=k))
        if hour in relisted:
            ladder[50]["ticker"] += relisted[hour]
        rows += ladder
    return rows


def _run_discovery_schedule(tmp_path, plan: dict[int, str], n: int = 4, late: dict | None = None):
    """Drive the REAL ``discovery_loop`` on a fake clock through ``n`` checkpoints. ``plan``
    maps a checkpoint to what the venue did before it: ``"roll"`` (the earlier event closed,
    the next hour's listed: the event SET changed), ``"relist"`` (both open events relisted a
    rung) or ``"relist1"`` (one open event did). ``late`` maps a checkpoint to seconds it runs
    late (jitter). Returns the checkpoints run, the exception that ended the loop, the recorder
    and its journal lines.

    At each checkpoint the base event closes at the next top of the hour (the current hour's
    slot, ``bk.chosen_events``) and never before it, so only the plan changes the ladder: a
    listing that still carries an event past its own close_time, or lacks the current hour's
    event, is the venue's roll race, covered on real pages by
    test_crypto_recorder_roll_race.py."""
    now = [T0]
    state: dict = {"base": 15, "sfx": {}}
    http = Pages({"KXBTC": _btc_open(15, {}),
                  "KXETH": _event("KXETH", 15, "eth", _next_hour(T0))})  # fmt: skip
    lines: list[str] = []
    r, _ = _make(tmp_path, http=http, clock=now, lines=lines)
    ticks = iter(range(0, 10**9, 1000))
    r.monotonic = lambda: float(next(ticks))  # REST pacing never sleeps
    real_discover = r.discover
    at: list[str] = []

    async def discover():
        k = len(at)
        at.append(now[0].strftime("%H:%M:%S"))
        what = plan.get(k)
        if what == "roll":
            state["base"] += 1
        elif what in ("relist", "relist1"):
            offs = (0, 1) if what == "relist" else (1,)
            state["sfx"].update({state["base"] + o: f"R{k}" for o in offs})
        http.markets["KXBTC"] = _btc_open(state["base"], state["sfx"], now[0])
        http.markets["KXETH"] = _event("KXETH", 15, "eth", _next_hour(now[0]))
        await real_discover()

    async def sleep(s):
        if len(at) == n:
            raise _LoopDone
        now[0] += timedelta(seconds=s + (late or {}).get(len(at), 0.0))

    r.discover, r.sleep = discover, sleep
    try:
        asyncio.run(r.discovery_loop())
    except (_LoopDone, br.StopForGood) as exc:
        return at, exc, r, lines
    raise AssertionError("the loop ended without an exception")


def test_the_roll_and_relist_budgets_are_the_registrys():
    assert CRYPTO.max_rolls_per_series_hour == 2
    assert CRYPTO.max_relists_per_series_hour == 4


def test_two_rolls_in_an_hour_keep_recording(tmp_path):
    """Review 2, finding 2: the tripwire must be reachable under hourly_et (3 checkpoints in
    any closed hour), and two rolls in one closed hour (18:30:30 and 19:00:30) are not over."""
    at, exc, r, _ = _run_discovery_schedule(tmp_path, {1: "roll", 2: "roll"})
    assert at == CHECKPOINTS[:4]
    assert isinstance(exc, _LoopDone), exc
    assert r.stats["discovery_changes"] == 4  # KXBTC and KXETH first listings + 2 KXBTC rolls


def test_three_rolls_in_an_hour_stop_for_good(tmp_path):
    at, exc, _r, _ = _run_discovery_schedule(tmp_path, {1: "roll", 2: "roll", 3: "roll"})
    assert at == CHECKPOINTS[:4]
    assert isinstance(exc, br.StopForGood) and "more than 2 ladder rolls of KXBTC" in str(exc)


def _relist_lines(lines):
    return [s for s in lines if "RUNG RELIST" in s]


def test_the_normal_schedule_roll_relist_roll_across_two_hours_keeps_recording(tmp_path):
    """Review 3 (tau): roll 19:00:30, relist 19:30:30, roll 20:00:30 is the NORMAL pattern, and
    3 changes in one closed hour. Both open events relist at each :30:30 here (4 relists in the
    closed hour 18:30:30-19:30:30), so one shared window, a relist budget of 2 and a roll limit
    of 1 each stop it."""
    plan = {1: "relist", 2: "roll", 3: "relist", 4: "roll", 5: "relist"}
    at, exc, r, lines = _run_discovery_schedule(tmp_path, plan, n=6)
    assert at == CHECKPOINTS
    assert isinstance(exc, _LoopDone), exc
    assert r.stats["rung_relists"] == 6
    assert r.stats["ladder_rolls"] == 2
    relists = _relist_lines(lines)
    assert len(relists) == 6  # every relist is logged: the probe measures the venue's rate
    head = "crypto-forward recorder: RUNG RELIST: KXBTC"
    assert relists[:2] == [
        f"{head} KXBTC-26SEP2115: rung diff 2 (+1 -1)",
        f"{head} KXBTC-26SEP2116: rung diff 2 (+1 -1)",
    ]


def test_the_normal_schedule_with_a_late_first_fetch_keeps_recording(tmp_path):
    """Jitter: the 19:00:30 roll lands 0.8 s late, so it and the 20:00:30 roll are less than an
    hour apart, with a relist between them."""
    plan = {2: "roll", 3: "relist", 4: "roll"}
    at, exc, r, _ = _run_discovery_schedule(tmp_path, plan, n=5, late={2: 0.8})
    assert at == CHECKPOINTS[:5]
    assert r.stats["ladder_rolls"] == 2 and r.stats["rung_relists"] == 2
    assert isinstance(exc, _LoopDone), exc


def test_four_relists_in_an_hour_keep_recording(tmp_path):
    plan = {1: "relist", 2: "relist1", 3: "relist1"}
    at, exc, r, lines = _run_discovery_schedule(tmp_path, plan)
    assert isinstance(exc, _LoopDone), exc
    assert r.stats["rung_relists"] == 4 and len(_relist_lines(lines)) == 4


def test_five_relists_in_an_hour_stop_for_good(tmp_path):
    plan = {1: "relist", 2: "relist", 3: "relist1"}
    at, exc, _r, _ = _run_discovery_schedule(tmp_path, plan)
    assert at == CHECKPOINTS[:4]
    assert isinstance(exc, br.StopForGood) and "more than 4 rung relists of KXBTC" in str(exc)


def test_a_mid_hour_change_inside_the_same_events_counts_as_a_relist(tmp_path):
    http = Pages({"KXBTC": _event("KXBTC", 15)})
    lines: list[str] = []
    r, _ = _make(tmp_path, http=http, lines=lines)
    asyncio.run(r.discover())
    rows = _event("KXBTC", 15)
    rows[50]["ticker"] += "X"  # the venue relisted one rung (same geometry)
    http.markets["KXBTC"] = rows
    asyncio.run(r.discover())
    assert r.stats["rung_relists"] == 1 and r.stats["ladder_rolls"] == 0
    assert _relist_lines(lines) == [
        "crypto-forward recorder: RUNG RELIST: KXBTC KXBTC-26SEP2115: rung diff 2 (+1 -1)"
    ]


# ── G4: ET-aligned discovery ─────────────────────────────────────────────────────────────


def test_hourly_discovery_runs_at_start_then_at_each_aligned_instant(tmp_path):
    now = [T0]
    waits: list[float] = []
    r, _ = _make(tmp_path, clock=now)
    calls: list[datetime] = []

    async def discover():
        calls.append(now[0])
        if len(calls) == 4:
            raise ConnectionClosed(None, None)

    async def sleep(s):
        waits.append(s)
        now[0] += timedelta(seconds=s)

    r.discover, r.sleep = discover, sleep
    with pytest.raises(ConnectionClosed):
        asyncio.run(r.discovery_loop())
    assert [c.strftime("%H:%M:%S") for c in calls] == [
        "18:10:00",
        "18:30:30",
        "19:00:30",
        "19:30:30",
    ]


# ── G6: touch QA ─────────────────────────────────────────────────────────────────────────


def test_touch_qa_samples_three_rungs_per_event_once_per_hour(tmp_path):
    http = Pages({"KXBTC": _event("KXBTC", 15) + _event("KXBTC", 16)})
    r, _ = _make(tmp_path, http=http)
    asyncio.run(r.discover())
    asyncio.run(r.discover())  # a second discovery in the same hour plans nothing new
    assert len(r.qa_queue) == 6
    order = r.ladders["KXBTC"]["KXBTC-26SEP2115"][0]
    assert list(r.qa_queue)[:3] == list(order[39:42])  # the 0.30 bid at index 40 + neighbours


def test_the_touch_qa_loop_paces_at_30_an_hour(tmp_path):
    r, http = _make(tmp_path)
    r.qa_queue.extend(["KXBTC-26SEP2115-B70750", "KXBTC-26SEP2115-B70850"])
    waits: list[float] = []

    async def sleep(s):
        if s <= br.QA_PER_HOUR and s <= rec_mod.REST_GAP_S:  # REST pacing between the GETs
            return
        waits.append(s)
        if len(waits) == 3:
            raise ConnectionClosed(None, None)

    r.sleep = sleep
    with pytest.raises(ConnectionClosed):
        asyncio.run(r.qa_loop())
    obs = [q for q in http.requests if q.url.path.endswith("/orderbook")]
    assert len(obs) == 2 and waits == [120.0, 120.0, 120.0]


# ── G7: the cross-tripwire ───────────────────────────────────────────────────────────────


def _stop_lines(tmp_path, profile, status):
    """The journal lines a recorder REALLY prints when its own REST GET gets ``status``: a
    stop status ends its run with exit 3; a 5xx only suspends REST (its GET returns None)."""
    lines: list[str] = []
    r, _ = _make(tmp_path / f"{profile.name}{status}", profile=profile,
                 http=Pages({}, status=status), lines=lines)  # fmt: skip
    if status in (401, 403, 429):
        assert asyncio.run(r.run(asyncio.Event())) == 3
    else:
        assert asyncio.run(r.rest_get(br.MARKETS_PATH)) is None
    return lines


def _peer(lines):
    ts = [int((T0 + timedelta(seconds=1)).timestamp() * 1e6)]
    return lambda unit, cursor, since: ([(ts[0], ln) for ln in lines], "c1")


@pytest.mark.parametrize("status", [429, 401, 403])
def test_a_crypto_venue_stop_stops_the_weather_recorder(tmp_path, status):
    crypto_lines = _stop_lines(tmp_path, CRYPTO, status)
    assert any(f"own REST {status}" in ln for ln in crypto_lines)
    w, _ = _make(tmp_path / "w", profile=WEATHER, peer=_peer(crypto_lines))
    with pytest.raises(br.StopForGood, match="sibyl-crypto-kalshi-book-recorder"):
        asyncio.run(w.peer_check())


@pytest.mark.parametrize("status", [429, 401, 403])
def test_a_weather_venue_stop_stops_the_crypto_recorder(tmp_path, status):
    weather_lines = _stop_lines(tmp_path, WEATHER, status)
    c, _ = _make(tmp_path / "c", profile=CRYPTO, peer=_peer(weather_lines))
    with pytest.raises(br.StopForGood, match="sibyl-v4-kalshi-book-recorder"):
        asyncio.run(c.peer_check())


# ── the asymmetric cross-tripwire (tau 10-24): crypto YIELDS to weather ────────────────


def _weather_rest_stop_line(tmp_path):
    """The line a weather recorder REALLY logs on its 4th REST suspension of one ET day: four
    book-error bursts an hour apart through ``trip_check``, then ``run``'s own format."""
    clock, err = [T0], [True]

    def journal(unit, cursor, since):
        msg = "Rate limited (attempt 1)" if err[0] else "ok"
        return [(int(clock[0].timestamp() * 1e6), msg)], cursor

    w, _ = _make(tmp_path / "wstop", profile=WEATHER, clock=clock)
    w.journal = journal
    with pytest.raises(br.StopForGood) as exc:
        for i in range(5):
            clock[0], err[0] = T0 + timedelta(hours=i, seconds=1), True
            asyncio.run(w.trip_check())  # suspend (the 4th: stop)
            clock[0], err[0] = clock[0] + timedelta(minutes=31), False
            asyncio.run(w.trip_check())  # 31 quiet minutes: resume
    assert "REST suspensions today" in str(exc.value)
    return f"{WEATHER.label} recorder: STOPPED FOR GOOD: {exc.value}"


def _weather_reconnect_limit_lines(tmp_path):
    """A weather run REALLY stopped by its reconnect limit (every WS connect fails)."""

    def refuse(*a, **k):
        raise OSError("refused")

    lines: list[str] = []
    w, _ = _make(tmp_path / "wrec", profile=WEATHER, lines=lines)
    w.connect = refuse
    assert asyncio.run(w.run(asyncio.Event())) == 7  # a limit, not the venue: never 3
    assert any("STOPPED FOR GOOD: more than 6 reconnects" in ln for ln in lines)
    return lines


def test_a_weather_rest_stop_stops_the_crypto_recorder(tmp_path):
    line = _weather_rest_stop_line(tmp_path)
    c, _ = _make(tmp_path / "c", profile=CRYPTO, peer=_peer([line]))
    with pytest.raises(br.StopForGood, match="sibyl-v4-kalshi-book-recorder"):
        asyncio.run(c.peer_check())


def test_a_weather_reconnect_limit_stops_the_crypto_recorder(tmp_path):
    lines = _weather_reconnect_limit_lines(tmp_path)
    c, _ = _make(tmp_path / "c", profile=CRYPTO, peer=_peer(lines))
    with pytest.raises(br.StopForGood, match="reconnects"):
        asyncio.run(c.peer_check())


@pytest.mark.parametrize(
    "why",
    [
        "more than 20 resubscribes or snapshot requests in an hour (gap on sid 3)",
        "weather-book journals unreadable 3 checks in a row",
        "own REST 500 on /trade-api/v2/markets",
    ],
)
def test_any_weather_stop_for_good_stops_the_crypto_recorder(tmp_path, why):
    c, _ = _make(tmp_path, profile=CRYPTO,
                 peer=_peer([f"v4-forward recorder: STOPPED FOR GOOD: {why}"]))  # fmt: skip
    with pytest.raises(br.StopForGood):
        asyncio.run(c.peer_check())


def test_the_weather_recorder_does_not_stop_on_a_crypto_rest_stop_or_reconnect_limit(tmp_path):
    rest_stop = _weather_rest_stop_line(tmp_path).replace("v4-forward", "crypto-forward", 1)
    reconnects = [
        ln.replace("v4-forward", "crypto-forward", 1)
        for ln in _weather_reconnect_limit_lines(tmp_path)
    ]
    assert any("STOPPED FOR GOOD" in ln for ln in reconnects)
    suspend = "crypto-forward recorder: REST suspend (own REST 503); suspensions today 1"
    lines: list[str] = []
    w, _ = _make(tmp_path / "w", profile=WEATHER, peer=_peer([suspend, rest_stop, *reconnects]),
                 lines=lines)  # fmt: skip
    asyncio.run(w.peer_check())  # no raise: weather stops only on crypto's auth/limit
    assert w.rest_allowed  # and never holds its REST for crypto
    assert lines == []


def _held_crypto(tmp_path, peer_lines, clock):
    ts = int((T0 + timedelta(seconds=1)).timestamp() * 1e6)
    entries = [(ts, ln) for ln in peer_lines]
    http = Pages({})
    lines: list[str] = []
    c, _ = _make(tmp_path, profile=CRYPTO, http=http, clock=clock, lines=lines,
                 peer=lambda u, cur, s: (entries if cur is None else [], "c1"))  # fmt: skip
    return c, http, lines


def test_crypto_holds_its_rest_while_weather_is_suspended_and_resumes_after(tmp_path):
    clock = [T0 + timedelta(seconds=2)]
    suspend = "v4-forward recorder: REST suspend (1 new book error line(s)); suspensions today 1"
    c, http, lines = _held_crypto(tmp_path, [suspend], clock)
    asyncio.run(c.peer_check())
    assert not c.rest_allowed
    assert asyncio.run(c.rest_get(br.MARKETS_PATH)) is None and http.requests == []
    assert c.stats["rest_skipped"] == 1 and c.susp.today == 0  # not one of crypto's own
    assert "rest_state=peer_held" in c.summary() and "rest_peer_held=1" in c.summary()
    # weather's own rule: it resumes once 30 min pass with no new error
    clock[0] = T0 + timedelta(seconds=1) + br.SUSPEND_QUIET - timedelta(seconds=1)
    asyncio.run(c.peer_check())
    assert asyncio.run(c.rest_get(br.MARKETS_PATH)) is None and http.requests == []
    clock[0] = T0 + timedelta(seconds=1) + br.SUSPEND_QUIET
    asyncio.run(c.peer_check())
    assert c.rest_allowed
    got = asyncio.run(c.rest_get(br.MARKETS_PATH, {"series_ticker": "KXBTC", "limit": 200}))
    assert got is not None and len(http.requests) == 1
    assert sum("REST held" in ln for ln in lines) == 1
    assert sum("REST released" in ln for ln in lines) == 1


def test_a_weather_extend_line_extends_the_hold(tmp_path):
    clock = [T0 + timedelta(seconds=2)]
    c, http, _ = _held_crypto(tmp_path, [], clock)
    t1 = int((T0 + timedelta(seconds=1)).timestamp() * 1e6)
    t2 = int((T0 + timedelta(minutes=20)).timestamp() * 1e6)
    c.peer_journal = lambda u, cur, s: ([
        (t1, "v4-forward recorder: REST suspend (1 new book error line(s)); suspensions today 1"),
        (t2, "v4-forward recorder: REST extend (1 new book error line(s)); suspensions today 1"),
    ], "c1")  # fmt: skip
    asyncio.run(c.peer_check())
    clock[0] = T0 + timedelta(minutes=40)  # 30 min after the suspend, 20 after the extend
    assert not c.rest_allowed
    clock[0] = T0 + timedelta(minutes=50)
    assert c.rest_allowed


def test_a_weather_resume_line_releases_the_hold_at_once(tmp_path):
    clock = [T0 + timedelta(minutes=2)]
    c, http, _ = _held_crypto(tmp_path, [
        "v4-forward recorder: REST suspend (own REST 503); suspensions today 1",
        "v4-forward recorder: REST resume (0 new book error line(s)); suspensions today 1",
    ], clock)  # fmt: skip
    asyncio.run(c.peer_check())
    assert c.rest_allowed


def test_a_real_weather_5xx_suspension_holds_crypto_rest(tmp_path):
    weather_lines = _stop_lines(tmp_path, WEATHER, 503)
    assert any("REST suspend" in ln for ln in weather_lines)
    clock = [T0 + timedelta(seconds=2)]
    c, http, _ = _held_crypto(tmp_path / "c", weather_lines, clock)
    asyncio.run(c.peer_check())  # a suspension is not a stop
    assert not c.rest_allowed


def test_a_weather_suspension_from_just_before_the_start_still_holds(tmp_path):
    """Weather's suspension window does not care when crypto started: a suspend line 10 min
    before the start still holds until its 30 min pass (a STOP line from before the start is
    still ignored)."""
    old = int((T0 - timedelta(minutes=10)).timestamp() * 1e6)
    stale = int((T0 - timedelta(minutes=31)).timestamp() * 1e6)
    sus = "v4-forward recorder: REST suspend (1 new book error line(s)); suspensions today 1"
    stop = "v4-forward recorder: STOPPED FOR GOOD: more than 6 reconnects in an hour"
    seen_since: list[int] = []
    clock = [T0]
    c, _ = _make(tmp_path, profile=CRYPTO, clock=clock,
                 peer=lambda u, cur, s: seen_since.append(s) or ([(stale, stop), (old, sus)], "c"))  # fmt: skip
    asyncio.run(c.peer_check())  # the pre-start stop: ignored
    assert seen_since == [int(T0.timestamp()) - int(br.SUSPEND_QUIET.total_seconds())]
    assert not c.rest_allowed
    clock[0] = T0 + timedelta(minutes=20)
    assert c.rest_allowed


def test_an_absent_or_unreadable_weather_journal_never_trips_or_holds_crypto(tmp_path):
    c, _ = _make(tmp_path, profile=CRYPTO, peer=lambda u, cur, s: None)
    for _ in range(5):
        asyncio.run(c.peer_check())
    assert c.rest_allowed and c.peer_unreadable == 5
    c.peer_journal = lambda u, cur, s: ([], cur)
    asyncio.run(c.peer_check())
    assert c.rest_allowed


def test_the_peer_journal_read_is_the_other_recorders_unit(tmp_path):
    seen: list[str] = []
    w, _ = _make(tmp_path / "w", profile=WEATHER, peer=lambda u, c, s: seen.append(u) or ([], c))
    c, _ = _make(tmp_path / "c", profile=CRYPTO, peer=lambda u, c_, s: seen.append(u) or ([], c_))
    asyncio.run(w.peer_check())
    asyncio.run(c.peer_check())
    assert seen == ["sibyl-crypto-kalshi-book-recorder", "sibyl-v4-kalshi-book-recorder"]


@pytest.mark.parametrize(
    "line",
    [
        "crypto-forward recorder: REST suspend (own REST 503); suspensions today 1",
        "crypto-forward recorder: REST network error ConnectError on /trade-api/v2/markets",
        "crypto-forward recorder: STOPPED FOR GOOD: own REST 500 on /trade-api/v2/markets",
        "crypto-forward recorder: STOPPED FOR GOOD: more than 3 REST suspensions today",
        "crypto-forward recorder: SERIES STOPPED: KXBTC partition check failed",
        "crypto-forward recorder: WS dropped: ConnectionClosedError",
    ],
)
def test_a_non_stop_crypto_line_never_stops_weather(tmp_path, line):
    w, _ = _make(tmp_path, profile=WEATHER, peer=_peer([line]))
    asyncio.run(w.peer_check())  # no raise


def test_a_real_crypto_5xx_run_never_stops_weather(tmp_path):
    crypto_lines = _stop_lines(tmp_path, CRYPTO, 503)
    w, _ = _make(tmp_path / "w", profile=WEATHER, peer=_peer(crypto_lines))
    asyncio.run(w.peer_check())


def test_an_absent_or_unreadable_peer_never_trips_and_is_logged(tmp_path):
    lines: list[str] = []
    w, _ = _make(tmp_path, profile=WEATHER, peer=lambda u, c, s: None, lines=lines)
    for _ in range(5):
        asyncio.run(w.peer_check())  # unreadable five times: never a stop
    assert w.peer_unreadable == 5 and "peer_unreadable" not in w.stats
    assert sum("peer journal" in ln and "unreadable" in ln for ln in lines) == 1  # transitions
    w.peer_journal = lambda u, c, s: ([], c)  # the unit does not exist: no entries
    asyncio.run(w.peer_check())
    assert any("readable again" in ln for ln in lines)
    assert not any(x["kind"] == "event" and b"peer" in x["raw"] for x in w.sink.rows)


def test_a_peer_line_from_before_the_start_is_ignored(tmp_path):
    old = int((T0 - timedelta(minutes=5)).timestamp() * 1e6)
    line = "crypto-forward recorder: STOPPED FOR GOOD: own REST 429 on /trade-api/v2/markets"
    w, _ = _make(tmp_path, profile=WEATHER, peer=lambda u, c, s: ([(old, line)], "c"))
    asyncio.run(w.peer_check())


def _fake_journalctl(tmp_path, monkeypatch, out=b"", rc=0):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "out").write_bytes(out)
    script = bindir / "journalctl"
    script.write_text(f"#!/bin/sh\ncat {bindir / 'out'}\nexit {rc}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("out, rc", [(b"", 0), (b"", 1), (b"garbage\n", 0)])
def test_the_real_journal_read_of_an_absent_or_broken_peer_never_trips(
    tmp_path, monkeypatch, out, rc
):
    _fake_journalctl(tmp_path, monkeypatch, out=out, rc=rc)
    w, _ = _make(tmp_path, profile=WEATHER, peer=rec_mod.read_journal)
    asyncio.run(w.peer_check())


def test_the_real_journal_read_of_a_peer_429_trips(tmp_path, monkeypatch):
    ts = int((T0 + timedelta(seconds=1)).timestamp() * 1e6)
    line = "crypto-forward recorder: STOPPED FOR GOOD: own REST 429 on /trade-api/v2/markets"
    rec = {"__CURSOR": "s=1", "__REALTIME_TIMESTAMP": str(ts), "MESSAGE": line}
    _fake_journalctl(tmp_path, monkeypatch, out=(json.dumps(rec) + "\n").encode())
    w, _ = _make(tmp_path, profile=WEATHER, peer=rec_mod.read_journal)
    with pytest.raises(br.StopForGood, match="venue 429"):
        asyncio.run(w.peer_check())


def test_the_weather_run_includes_the_peer_check(tmp_path):
    line = "crypto-forward recorder: STOPPED FOR GOOD: own WS handshake 429"
    lines: list[str] = []
    w, _ = _make(tmp_path, profile=WEATHER, peer=_peer([line]), lines=lines)
    assert asyncio.run(w.run(asyncio.Event())) == 5  # a peer stop: crypto's own 3 blocks
    assert any("STOPPED FOR GOOD: peer recorder sibyl-crypto-kalshi-book-recorder" in ln
               for ln in lines)  # fmt: skip


# ── G8: the byte cap and the row flush ───────────────────────────────────────────────────


def _sized(r, size):
    def write(rows):
        return (Path("x.parquet"), size, None) if rows else None

    r.sink.write = write


def test_the_daily_byte_cap_stops_at_the_cap(tmp_path):
    r, _ = _make(tmp_path)
    _sized(r, CRYPTO.daily_byte_cap)
    r.event("x")
    with pytest.raises(br.StopForGood, match="byte cap"):
        asyncio.run(r.flush())


def test_just_under_the_daily_byte_cap_continues(tmp_path):
    r, _ = _make(tmp_path)
    _sized(r, CRYPTO.daily_byte_cap - 1)
    r.event("x")
    asyncio.run(r.flush())
    assert r.stats["bytes"] == CRYPTO.daily_byte_cap - 1


def test_the_weather_profile_has_no_byte_cap(tmp_path):
    r, _ = _make(tmp_path, profile=WEATHER)
    _sized(r, 10**13)
    r.event("x")
    asyncio.run(r.flush())


def test_a_full_buffer_wakes_the_flush_before_the_timer(tmp_path):
    from dataclasses import replace

    r, _ = _make(tmp_path, profile=replace(CRYPTO, flush_rows=3))
    flushed: list[int] = []

    async def go():
        async def flush():
            flushed.append(len(r.sink.rows))
            r.sink.take()
            raise ConnectionClosed(None, None)

        r.flush = flush
        task = asyncio.create_task(r.flush_loop())
        await asyncio.sleep(0)
        await r.handle(b"1")
        await r.handle(b"2")
        await asyncio.sleep(0)
        assert flushed == []  # two rows: under the threshold
        await r.handle(b"3")
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(task, 1)

    asyncio.run(go())
    assert flushed == [3]


# ── G12: never an order ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/trade-api/v2/portfolio/orders",
        "/trade-api/v2/portfolio/orders/batched",
        "/trade-api/v2/portfolio/balance",
        "/trade-api/v2/portfolio/positions",
        "/trade-api/v2/markets/KXBTC-26SEP2115-B70750",
        "/trade-api/v2/events",
        "/trade-api/v2/markets/KXBTC-26SEP2115-B70750/orderbook/../../../portfolio/orders",
    ],
)
def test_no_other_path_reaches_the_network(tmp_path, path):
    r, http = _make(tmp_path)
    with pytest.raises(br.RefusedRequest):
        asyncio.run(r.rest_get(path))
    assert http.requests == []


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_no_other_method_is_allowed_on_an_allowlisted_path(method):
    with pytest.raises(br.RefusedRequest):
        br.check_request(method, br.MARKETS_PATH)
    with pytest.raises(br.RefusedRequest):
        br.check_request(method, br.orderbook_path("KXBTC-26SEP2115-B70750"))


def test_the_engine_sends_only_through_get():
    text = _PATH.read_text() + Path(bk.__file__).read_text()
    for call in (".post(", ".put(", ".delete(", ".patch(", ".request(", ".send_request("):
        assert call not in text, call
    assert "self.http.get(" in text


def test_a_fresh_interpreter_loads_no_order_client_with_the_registry():
    code = (
        "import importlib.util, json, sys\n"
        f"spec = importlib.util.spec_from_file_location('r', {str(_PATH)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "m.bk.load_profile('crypto')\n"
        "print(json.dumps(sorted(k for k in sys.modules if k.startswith('sibyl'))))\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    mods = json.loads(res.stdout.strip().splitlines()[-1])
    assert "sibyl.research.weather_v4.book_registry" in mods
    assert [m for m in mods if m.startswith("sibyl.exchanges")] == []


# ── probe mode ───────────────────────────────────────────────────────────────────────────


def _delta(sid, seq, ticker):
    msg = {"market_ticker": ticker, "market_id": "m", "price_dollars": "0.3000",
           "delta_fp": "1.00", "side": "yes"}  # fmt: skip
    return json.dumps({"type": "orderbook_delta", "sid": sid, "seq": seq, "msg": msg})


def test_the_probe_ends_at_max_runtime_and_prints_its_summary(tmp_path):
    lines: list[str] = []
    mono = [1000.0]
    http = Pages({"KXBTC": _event("KXBTC", 15), "KXETH": _event("KXETH", 15, "eth")})
    frames = [_delta(1, i + 1, "KXBTC-26SEP2115-B70750" if i % 3 else "KXETH-26SEP2115-B1010")
              for i in range(30)]  # fmt: skip
    ws = FakeWS(frames)

    class CM:
        async def __aenter__(self):
            return ws

        async def __aexit__(self, *exc):
            return False

    r, _ = _make(tmp_path, http=http, lines=lines, max_runtime_s=1800)
    r.connect = lambda *a, **k: CM()
    r.monotonic = lambda: mono[0]

    async def sleep(s):
        if s == 1800:  # the probe timer: let everything else run first
            for _ in range(200):
                await asyncio.sleep(0)
            mono[0] += 1800
            return
        if s <= 1:  # REST pacing
            await asyncio.sleep(0)
            return
        await asyncio.Event().wait()  # every periodic loop waits past the probe's end

    r.sleep = sleep
    assert asyncio.run(r.run(asyncio.Event())) == 0
    probe = [ln for ln in lines if "PROBE" in ln]
    assert len(probe) == 2 and "PROBE SUMMARY end=max-runtime" in probe[0]
    text = "\n".join(probe)
    assert re.search(r"msgs_per_s=\d", text) and "bytes_per_hour=" in text
    assert "rest_gets_per_hour=" in text and "tickers_subscribed=488" in text
    assert "rung_relists=0" in text
    per = [ln for ln in probe if "per_ticker" in ln]
    assert per and "KXBTC-26SEP2115-B70750=" in per[-1] and "KXETH-26SEP2115-B1010=" in per[-1]


def test_the_probe_ends_at_max_bytes(tmp_path):
    lines: list[str] = []
    r, _ = _make(tmp_path, lines=lines, max_bytes=1000)
    _sized(r, 1000)
    r.event("x")

    async def go():
        r._stop = asyncio.Event()
        await r.flush()
        return r._stop.is_set()

    assert asyncio.run(go()) is True and r.probe_end == "max-bytes"


def test_main_accepts_the_probe_flags(monkeypatch, tmp_path):
    seen = {}

    async def fake_amain(signer, root, profile, **kw):
        seen.update(root=root, profile=profile, **kw)
        return 0

    monkeypatch.setattr(rec_mod.br, "load_signer", lambda: SIGNER)
    monkeypatch.setattr(rec_mod, "_amain", fake_amain)
    argv = ["--profile", "crypto", "--root", str(tmp_path / "r"), "--max-runtime", "3600",
            "--max-bytes", "200000000", "--enable-series", "KXSOL"]  # fmt: skip
    assert rec_mod.main(argv) == 0
    assert seen["profile"].name == "crypto" and seen["max_runtime_s"] == 3600
    assert seen["max_bytes"] == 200_000_000
    assert [s.series for s in seen["profile"].enabled_series] == ["KXBTC", "KXETH", "KXSOL"]
    assert (tmp_path / "r").is_dir()


def test_main_starts_weather_past_a_bad_crypto_entry_and_logs_it(monkeypatch, tmp_path, capsys):
    """Review 2, finding 1a, driven through main(): a crypto-only bad key never exits weather
    with 2 (RestartPreventExitStatus=2 would keep the only live data down); crypto refuses."""
    text = bk.REGISTRY_PATH.read_text()
    assert text.count('qa = "touch"') == 1
    reg = tmp_path / "reg.toml"
    reg.write_text(text.replace('qa = "touch"', 'qa = "random"', 1))
    seen = {}

    async def fake_amain(signer, root, profile, **kw):
        seen["profile"] = profile
        return 0

    monkeypatch.setattr(rec_mod.br, "load_signer", lambda: SIGNER)
    monkeypatch.setattr(rec_mod, "_amain", fake_amain)
    assert rec_mod.main(["--registry", str(reg), "--root", str(tmp_path / "w")]) == 0
    assert seen["profile"] == WEATHER
    out = capsys.readouterr().out
    assert "v4-forward recorder: CONFIG WARNING" in out and "'crypto'" in out, out
    assert "STOPPED FOR GOOD" not in out  # a peer never reads a warning as a stop
    seen.clear()
    argv = ["--profile", "crypto", "--registry", str(reg), "--root", str(tmp_path / "c")]
    assert rec_mod.main(argv) == 2 and not seen
    assert "CONFIG ERROR (fail closed)" in capsys.readouterr().out


# ── review fixes (PR #2705) ──────────────────────────────────────────────────────────────


def test_the_crypto_ws_handshake_sends_the_crypto_user_agent(tmp_path):
    """The WS handshake carries the PROFILE's user agent, as the REST client does."""
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    seen: dict = {}

    def connect(url, **kw):
        seen.update(kw)
        raise InvalidStatus(Response(403, "x", Headers()))

    r, _ = _make(tmp_path)
    r.connect = connect
    with pytest.raises(br.StopForGood):
        asyncio.run(r.ws_loop())
    assert CRYPTO.user_agent != rec_mod.USER_AGENT
    assert seen["user_agent_header"] == CRYPTO.user_agent


def _t0_rows(n, fill=b"x"):
    base = int(T0.timestamp() * 1e9)
    return [dict(recv_ns=base + i, kind="event", type="event", raw=fill * 500) for i in range(n)]


def test_a_restarted_process_counts_the_days_bytes_already_on_disk(tmp_path, monkeypatch):
    """The daily cap is per ET day on this root, not per process: process 2 on the same root
    and ET day starts from the bytes process 1 already wrote, and stops at the cap."""
    import dataclasses

    r1, _ = _make(tmp_path)
    for row in _t0_rows(2000):
        r1.sink.add(**row)
    asyncio.run(r1.flush())
    written = r1.stats["bytes"]
    assert written > 0
    monkeypatch.setattr(br.os, "getpid", lambda: 99999)  # a restarted process
    prof = dataclasses.replace(CRYPTO, daily_byte_cap=written + 1)
    r2, _ = _make(tmp_path, profile=prof)
    for row in _t0_rows(10, fill=b"y"):
        r2.sink.add(**row)
    with pytest.raises(br.StopForGood, match="byte cap"):
        asyncio.run(r2.flush())
    # must-survive control: the same cap on an EMPTY root does not stop
    r3, _ = _make(tmp_path / "fresh", profile=prof)
    for row in _t0_rows(10, fill=b"y"):
        r3.sink.add(**row)
    asyncio.run(r3.flush())


def test_the_on_disk_day_total_is_the_et_day_not_the_utc_folder(tmp_path):
    """Files are foldered by UTC date and named by their first row's UTC time; the day total
    sums exactly the files whose first row falls in the ET day."""
    from datetime import date

    def put(folder, name, size):
        p = tmp_path / folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"z" * size)

    put("2026-09-21", "035959_1_1.parquet", 1)  # 23:59:59 EDT 09-20: yesterday
    put("2026-09-21", "040000_1_2.parquet", 10)  # 00:00 EDT 09-21: today
    put("2026-09-21", "181000_1_3.parquet", 100)  # today
    put("2026-09-21", ".181000_1_4.parquet.tmp", 1000)  # an unpublished temp: never
    put("2026-09-22", "035959_1_5.parquet", 10000)  # 23:59:59 EDT 09-21: today
    put("2026-09-22", "040000_1_6.parquet", 100000)  # 00:00 EDT 09-22: tomorrow
    put("2026-09-21", "junk.parquet", 1000000)  # not the sink's name: never
    assert br.day_bytes_on_disk(tmp_path, date(2026, 9, 21)) == 10110
    assert br.day_bytes_on_disk(tmp_path / "absent", date(2026, 9, 21)) == 0


def test_the_day_seed_is_recomputed_at_the_et_rollover(tmp_path):
    import dataclasses

    clock = [T0]
    r1, _ = _make(tmp_path, clock=clock)
    for row in _t0_rows(2000):
        r1.sink.add(**row)
    asyncio.run(r1.flush())
    written = r1.stats["bytes"]
    prof = dataclasses.replace(CRYPTO, daily_byte_cap=written + 1)
    r2, _ = _make(tmp_path, profile=prof, clock=clock)
    assert r2.day_bytes_seed == written
    clock[0] = T0 + timedelta(days=1)
    r2.roll_day()
    assert r2.day_bytes_seed == 0  # yesterday's files never count toward today's cap


def _summary_keys(lines):
    (line,) = [ln for ln in lines if "SUMMARY" in ln]
    return {kv.split("=", 1)[0] for kv in line.split()[3:] if "=" in kv}


def test_an_unreadable_peer_never_changes_the_weather_summary_keys(tmp_path):
    """The weather recorder's health line is unchanged by the cross-tripwire: an unreadable
    peer journal is logged on transitions only, never a SUMMARY key."""
    base: list[str] = []
    w0, _ = _make(tmp_path / "a", profile=WEATHER, lines=base)
    asyncio.run(w0.peer_check())
    base.append(w0.summary())
    blind: list[str] = []
    w1, _ = _make(tmp_path / "b", profile=WEATHER, peer=lambda u, c, s: None, lines=blind)
    for _ in range(3):
        asyncio.run(w1.peer_check())
    blind.append(w1.summary())
    assert _summary_keys(blind) == _summary_keys(base)
    assert w1.peer_unreadable == 3


# ── always-on: distinct exits for the byte cap (4) and the yield (5) ──────────────────────


def test_a_run_without_probe_flags_exits_4_at_the_byte_cap_and_says_so(tmp_path):
    """The registry's 3 GB/day cap applies with no --max-bytes; it exits 4 (not 3), its line
    is a BYTE CAP line (never STOPPED FOR GOOD) and the final SUMMARY carries byte_cap=1."""
    lines: list[str] = []
    r, _ = _make(tmp_path, lines=lines)
    assert r.max_bytes is None and r.max_runtime_s is None and not r.probe
    _sized(r, CRYPTO.daily_byte_cap)
    r.event("x")
    r.flush_now.set()  # the first flush runs at once
    assert asyncio.run(r.run(asyncio.Event())) == 4
    assert any(
        ln.startswith(f"{CRYPTO.label} recorder: BYTE CAP (down until the ET day rolls): "
                      f"daily byte cap {CRYPTO.daily_byte_cap} reached")
        for ln in lines
    )  # fmt: skip
    assert not any("STOPPED FOR GOOD" in ln for ln in lines)
    (final,) = [ln for ln in lines if "SUMMARY recorder final" in ln]
    assert " byte_cap=1" in final


def test_just_under_the_cap_the_summary_has_no_byte_cap_key(tmp_path):
    lines: list[str] = []
    r, _ = _make(tmp_path, lines=lines)
    _sized(r, CRYPTO.daily_byte_cap - 1)
    r.event("x")
    asyncio.run(r.flush())
    assert "byte_cap" not in r.summary()


def test_a_crypto_yield_and_a_weather_cross_stop_both_exit_5(tmp_path):
    """2026-10-27 (tau): the capture blocks only on a recorder's OWN venue answer (3). A
    cross-stop is the PEER's answer under either policy, so both exit 5 (#2714 had kept
    weather's cross-stop at 3; the peer's own 3 still blocks the capture while it is down)."""
    weather_stop = f"{WEATHER.label} recorder: STOPPED FOR GOOD: own REST 429 on /x"
    lines: list[str] = []
    c, _ = _make(tmp_path / "c", profile=CRYPTO, peer=_peer([weather_stop]), lines=lines)
    assert asyncio.run(c.run(asyncio.Event())) == 5
    assert any("STOPPED FOR GOOD: peer recorder sibyl-v4-kalshi-book-recorder" in ln
               for ln in lines)  # fmt: skip
    crypto_stop = f"{CRYPTO.label} recorder: STOPPED FOR GOOD: own REST 429 on /x"
    w, _ = _make(tmp_path / "w", profile=WEATHER, peer=_peer([crypto_stop]))
    assert asyncio.run(w.run(asyncio.Event())) == 5
    # control: crypto's own REST 429 is still exit 3 (the capture blocks on it)
    assert any("own REST 429" in ln for ln in _stop_lines(tmp_path, CRYPTO, 429))


def test_a_peer_check_stop_is_a_peer_yield_under_either_policy(tmp_path):
    weather_stop = f"{WEATHER.label} recorder: STOPPED FOR GOOD: own REST 429 on /x"
    c, _ = _make(tmp_path / "c", profile=CRYPTO, peer=_peer([weather_stop]))
    with pytest.raises(br.PeerYield):
        asyncio.run(c.peer_check())
    crypto_stop = f"{CRYPTO.label} recorder: STOPPED FOR GOOD: own REST 429 on /x"
    w, _ = _make(tmp_path / "w", profile=WEATHER, peer=_peer([crypto_stop]))
    with pytest.raises(br.StopForGood) as exc:
        asyncio.run(w.peer_check())
    assert type(exc.value) is br.PeerYield


@pytest.mark.parametrize("code", [3, 4, 5, 6, 7])
def test_the_shutdown_deadline_keeps_each_stop_code(tmp_path, code):
    """Past the write deadline the hard exit keeps the stop's own code, not 1."""
    seen: list[int] = []
    r, _ = _make(tmp_path, hard_exit=seen.append)

    async def never():
        await asyncio.Event().wait()

    r._final_writes = never

    async def go():
        loop = asyncio.get_running_loop()
        return await r._bounded_final_writes(code, loop.time())

    assert asyncio.run(go()) is False
    assert seen == [code]


def test_the_shutdown_deadline_maps_a_non_stop_code_to_1(tmp_path):
    seen: list[int] = []
    r, _ = _make(tmp_path, hard_exit=seen.append)

    async def never():
        await asyncio.Event().wait()

    r._final_writes = never

    async def go():
        return await r._bounded_final_writes(0, asyncio.get_running_loop().time())

    asyncio.run(go())
    assert seen == [1]
