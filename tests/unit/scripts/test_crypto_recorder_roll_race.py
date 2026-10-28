"""The 2026-10-26 roll race, driven through the crypto recorder's REAL discovery path
(``discover_verified`` -> ``fetch_listing`` -> ``rest_get``) with a fake venue that serves the
recorder's OWN stored discovery pages, byte for byte, at their recorded instants.

THE INCIDENT (tau, 2026-10-27, the recorder's journal on gmk): at 10-25 22:00:31 ET KXBTC and
at 10-26 02:00:31 ET KXETH were "SERIES STOPPED" on a partition "gap", then "STOPPED FOR GOOD:
every series stopped on a failed partition check", exit 3, which the determination capture
read as a recorder 429 trip and refused on for ~36 h. The pages say why: 30 s after an hourly
close the venue's ``status=open`` listing still returned part of the just-closed event, every
rung ``status: "closed"`` with ``close_time`` already past, and the next hour's event was not
listed yet. A closing event is not a partition failure.

Fixtures: ``fixtures/crypto_roll_race_2026-10-26/`` (README: gmk source path, parquet file,
recv_ns, sha256 of each page's raw bytes; pinned below). Every DERIVED case says so.
"""

from __future__ import annotations

import asyncio
import copy
import gzip
import hashlib
import importlib.util
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

_ROOT = Path(__file__).resolve().parents[3]
_PATH = _ROOT / "scripts" / "weather_v4_book_recorder.py"
_spec = importlib.util.spec_from_file_location("weather_v4_book_recorder_roll_race", _PATH)
rec_mod = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_book_recorder_roll_race"] = rec_mod
_spec.loader.exec_module(rec_mod)
br = rec_mod.br
bk = rec_mod.bk

_CAP_PATH = _ROOT / "scripts" / "crypto_capture_determinations.py"
_cspec = importlib.util.spec_from_file_location("crypto_capture_roll_race", _CAP_PATH)
cap_mod = importlib.util.module_from_spec(_cspec)
sys.modules["crypto_capture_roll_race"] = cap_mod
_cspec.loader.exec_module(cap_mod)

FIX = Path(__file__).resolve().parent / "fixtures" / "crypto_roll_race_2026-10-26"
SIGNER = br.Signer("recorder-key-id", ed25519.Ed25519PrivateKey.generate())
CRYPTO = bk.load_profile("crypto")
ETH_ONLY = replace(
    CRYPTO, series=tuple(replace(s, enabled=s.series == "KXETH") for s in CRYPTO.series)
)

#: fixture -> (recv_ns, sha256 of the raw page bytes), as the README records them.
PAGES = {
    "005830_KXBTC_p1": (1792976430170372437, "692fedb01e7531eeb4d959d76cffb0a7c8d1cdd9f336031a22f685d3817de553"),
    "005830_KXBTC_p2": (1792976431047075543, "9c3798ee60753e461cb17b8f55f265ab28e010c87aefb842791169947f501d6a"),
    "005830_KXETH_p1": (1792976432050677187, "4d31aa63b6427fd66d298271181161a6559edf031d8475923d154952a536e490"),
    "005830_KXETH_p2": (1792976433056539605, "2b10385c5a11ecdeb2c10cad7ee441cbf909c3e120cd24873f0269c038c9b714"),
    "015831_KXBTC_p1": (1792980030227512281, "fc41482fd93d52ed0657f003a52ff0f6e379f3cfe3a7cd8edae42a812d2fa245"),
    "015831_KXBTC_p2": (1792980031050690012, "aa4d84de4828f5aaf4c9db290d06eab490aad1ba5aa902bc9d8aca37147b5a8c"),
    "015831_KXETH_p1": (1792980032056895990, "08a91c411ce5527532dd5703cdf52c6f75e2538ad2fcd1a3df5094d8267dd02c"),
    "015831_KXETH_p2": (1792980033059171740, "d734995b8517a66f017deb511997b448b0966f88ecfaf6ea2263a670299f27f5"),
    "055833_KXETH_p1": (1792994430173449586, "c7be1f97126089f464a34679d1ceac6dd4883bc95efdf9bf6172d57902fce561"),
    "055833_KXETH_p2": (1792994431045479190, "eeb9ddf074576fe7a9fdfcb2e670e982ecbbf36dd5c448089cf19609defcc051"),
}  # fmt: skip


def _raw(name: str) -> bytes:
    return gzip.decompress((FIX / f"{name}.json.gz").read_bytes())


def _at(name: str) -> datetime:
    return datetime.fromtimestamp(PAGES[name][0] / 1e9, UTC)


def _pages(stamp: str, series: str) -> list[bytes]:
    return [_raw(f"{stamp}_{series}_p1"), _raw(f"{stamp}_{series}_p2")]


def _derive(pages: list[bytes], edit) -> list[bytes]:
    """DERIVED from real bytes: ``edit`` changes the parsed market objects of both pages (in
    order), the cursors stay the venue's."""
    docs = [json.loads(p) for p in pages]
    edit([m for d in docs for m in d["markets"]], docs)
    return [json.dumps(d).encode() for d in docs]


class Venue:
    """``GET /markets`` serving recorded pages: per series, a list of page lists; each
    listing walks one page list on the venue's OWN cursor (page 2 is served only for the cursor
    page 1 carried). ``current`` picks the page list for a series (default: the next one)."""

    def __init__(self, listings: dict[str, list[list[bytes]]], pick=None):
        self.listings = listings
        self.pick = pick
        self.used: dict[str, int] = {}
        self.requests: list[httpx.Request] = []
        self.page_of: dict[str, list[bytes]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("/orderbook"):  # QA's touch sample of a recorded event
            book = {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}
            return httpx.Response(200, json=book)
        p = request.url.params
        series = p["series_ticker"]
        assert p["status"] == "open"
        cursor = p.get("cursor")
        if not cursor:
            if self.pick is not None:
                pages = self.pick(series)
            else:
                k = self.used.get(series, 0)
                choices = self.listings[series]
                pages = choices[min(k, len(choices) - 1)]
                self.used[series] = k + 1
            self.page_of[series] = pages
            body = pages[0]
        else:
            pages = self.page_of[series]
            i = next(i for i, b in enumerate(pages) if json.loads(b).get("cursor") == cursor)
            body = pages[i + 1]
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})


def _make(tmp_path, venue, clock, profile=CRYPTO, lines=None):
    async def sleep(s):
        await asyncio.sleep(0)

    ticks = iter(range(0, 10**9, 1000))
    client = httpx.AsyncClient(transport=httpx.MockTransport(venue))
    r = rec_mod.Recorder(
        SIGNER, tmp_path, client, profile=profile,
        journal=lambda u, c, s: ([(int(clock[0].timestamp() * 1e6), "ok")], "c"),
        peer_journal=lambda u, c, s: ([], c), now=lambda: clock[0], sleep=sleep,
        out=(lines.append if lines is not None else (lambda s: None)),
        monotonic=lambda: float(next(ticks)),
        peer_trip_files=(tmp_path / "no-trip-file",),
    )  # fmt: skip
    return r


def _events(r, series):
    return {t.rsplit("-", 1)[0] for t in r.tickers.get(series, [])}


def _checks(r):
    return [json.loads(x["raw"]) for x in r.sink.rows if x.get("type") == "partition_check"]


# ── the fixtures are the recorder's own bytes ──────────────────────────────────────────


def test_the_fixture_pages_are_the_recorded_bytes():
    for name, (_ns, sha) in PAGES.items():
        assert hashlib.sha256(_raw(name)).hexdigest() == sha, name
    readme = (FIX / "README.md").read_text()
    for name, (ns, sha) in PAGES.items():
        assert f"{name}.json.gz" in readme and str(ns) in readme and sha in readme, name


def test_every_status_in_the_recorded_pages_is_active_or_closed_and_only_active_trades():
    seen = {m["status"] for n in PAGES for m in json.loads(_raw(n))["markets"]}
    assert seen == {"active", "closed"}
    assert bk.TRADEABLE_STATUSES == frozenset({"active"})


# ── 01:00:30: the real ladders pass ─────────────────────────────────────────────────────


def test_the_0100_pages_pass_and_are_subscribed_whole(tmp_path):
    clock = [_at("005830_KXBTC_p1")]
    venue = Venue({"KXBTC": [_pages("005830", "KXBTC")], "KXETH": [_pages("005830", "KXETH")]})
    r = _make(tmp_path, venue, clock)
    asyncio.run(r.discover())
    assert r.stopped_series == set()
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2522", "KXBTC-26OCT2617"}
    assert len(r.tickers["KXBTC"]) == 188 + 80 and len(r.tickers["KXETH"]) == 300 + 40
    assert all(c["ok"] for c in _checks(r)) and len(_checks(r)) == 4


# ── 02:00:30 KXBTC and 06:00:30 KXETH: a closing event is not a partition failure ──────


def _btc_0100_then_0200(tmp_path, lines=None):
    clock = [_at("005830_KXBTC_p1")]
    venue = Venue({
        "KXBTC": [_pages("005830", "KXBTC"), _pages("015831", "KXBTC")],
        "KXETH": [_pages("005830", "KXETH"), _pages("015831", "KXETH")],
    })  # fmt: skip
    r = _make(tmp_path, venue, clock, lines=lines)
    asyncio.run(r.discover())
    r.sink.rows.clear()
    clock[0] = _at("015831_KXBTC_p1")
    asyncio.run(r.discover())
    return r, venue, clock


def test_the_0200_btc_pages_do_not_stop_the_series(tmp_path):
    lines: list[str] = []
    r, _, _ = _btc_0100_then_0200(tmp_path, lines)
    assert r.stopped_series == set()
    assert not any("PARTITION FAILED" in ln or "STOPPED" in ln for ln in lines), lines
    # the closed rungs are neither checked nor subscribed
    assert "KXBTC-26OCT2522" not in {c["event_ticker"] for c in _checks(r)}
    assert not any(t.startswith("KXBTC-26OCT2522-") for t in r.tickers["KXBTC"])
    # the next hourly is not listed yet, and the far weekly is NOT pulled in in its place
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2617"} and len(r.tickers["KXBTC"]) == 80
    assert (
        "crypto-forward recorder: discovery: 120 rungs of KXBTC-26OCT2522 are closed or past "
        "close_time (statuses ['closed']); not checked, not subscribed"
    ) in lines
    # an event closing with no successor yet is not a roll (no budget spent)
    assert r.stats["ladder_rolls"] == 1  # KXETH's real roll 2522 -> 2523
    assert "KXBTC" not in r.rolls or not r.rolls["KXBTC"].events
    assert r.awaiting_roll == {"KXBTC"}
    # ETH at 02:00:32 had already rolled: recorded as a normal roll
    assert _events(r, "KXETH") == {"KXETH-26OCT2523", "KXETH-26OCT2617"}


def test_the_0600_eth_pages_do_not_stop_the_series(tmp_path):
    lines: list[str] = []
    clock = [_at("055833_KXETH_p1")]
    r = _make(tmp_path, Venue({"KXETH": [_pages("055833", "KXETH")]}), clock, ETH_ONLY, lines)
    asyncio.run(r.discover())  # a fresh start in the race: the recorder must not stop
    assert r.stopped_series == set()
    assert not any(t.startswith("KXETH-26OCT2602-") for t in r.tickers["KXETH"])
    assert "KXETH-26OCT2602" not in {c["event_ticker"] for c in _checks(r)}
    # review fold F1: a fresh start records what a steady-state recorder would: the hourly
    # slot is empty (KXETH-26OCT2602 closed, its successor not listed yet), so only the daily
    # KXETH-26OCT2617 is kept; the far weekly KXETH-26OCT3017 never stands in for the hourly
    assert _events(r, "KXETH") == {"KXETH-26OCT2617"} and r.awaiting_roll == {"KXETH"}
    assert any("200 rungs of KXETH-26OCT2602 are closed or past close_time" in ln for ln in lines)


# ── the venue's fields, each one load-bearing (DERIVED instants and edits) ──────────────


def test_a_closed_status_before_close_time_is_not_tradeable(tmp_path):
    """DERIVED: the real 02:00:30 KXBTC pages served one second BEFORE their close_time, so
    only the status (``closed``) can drop the 120 KXBTC-26OCT2522 rungs."""
    clock = [datetime(2026, 10, 26, 1, 59, 59, tzinfo=UTC)]
    r = _make(tmp_path, Venue({"KXBTC": [_pages("015831", "KXBTC")], "KXETH": [_pages(
        "005830", "KXETH")]}), clock)  # fmt: skip
    asyncio.run(r.discover())
    assert r.stopped_series == set()
    assert not any(t.startswith("KXBTC-26OCT2522-") for t in r.tickers["KXBTC"])


@pytest.mark.parametrize("at", ["2026-10-26T02:00:00+00:00", "2026-10-26T02:00:30+00:00"])
def test_an_active_rung_at_or_past_its_close_time_is_not_tradeable(tmp_path, at):
    """DERIVED: the real 01:00:30 KXBTC pages (every rung ``active``) served AT
    KXBTC-26OCT2522's close instant (02:00:00Z) and after it: only close_time drops them."""
    clock = [datetime.fromisoformat(at)]
    r = _make(tmp_path, Venue({"KXBTC": [_pages("005830", "KXBTC")], "KXETH": [_pages(
        "015831", "KXETH")]}), clock)  # fmt: skip
    asyncio.run(r.discover())
    assert not any(t.startswith("KXBTC-26OCT2522-") for t in r.tickers["KXBTC"])
    assert r.stopped_series == set()


def test_an_active_rung_one_microsecond_before_its_close_is_still_recorded(tmp_path):
    """Control (must survive the boundary mutant): DERIVED, the 01:00:30 pages at 01:59:59.999999."""
    clock = [datetime(2026, 10, 26, 1, 59, 59, 999999, tzinfo=UTC)]
    r = _make(tmp_path, Venue({"KXBTC": [_pages("005830", "KXBTC")], "KXETH": [_pages(
        "005830", "KXETH")]}), clock)  # fmt: skip
    asyncio.run(r.discover())
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2522", "KXBTC-26OCT2617"}


def _one_rung(field: str, value: str):
    """DERIVED: the real 01:00:30 KXBTC pages with ONE KXBTC-26OCT2522 rung's ``field`` set."""

    def edit(markets, _docs):
        next(m for m in markets if m["event_ticker"] == "KXBTC-26OCT2522")[field] = value

    return _derive(_pages("005830", "KXBTC"), edit)


@pytest.mark.parametrize(
    ("field", "value"),
    [("status", "closed"), ("close_time", "2026-10-26T01:00:00Z")],
    ids=["a-closed-status", "a-past-close-time"],
)
def test_a_mixed_event_with_closing_evidence_is_skipped_and_never_partition_checked(
    tmp_path, field, value
):
    """DERIVED (one rung edited): the venue's own fields say the event is CLOSING (a rung
    ``closed``, or a rung whose close_time is at or before the discovery instant): MIXED,
    skipped for this discovery, never partition-checked, never a partition failure."""
    lines: list[str] = []
    clock = [_at("005830_KXBTC_p1")]
    venue = Venue({"KXBTC": [_one_rung(field, value)], "KXETH": [_pages("005830", "KXETH")]})
    r = _make(tmp_path, venue, clock, lines=lines)
    asyncio.run(r.discover())
    assert r.stopped_series == set() and r.partition_fails.get("KXBTC", 0) == 0
    assert "KXBTC-26OCT2522" not in {c["event_ticker"] for c in _checks(r)}
    assert "KXBTC-26OCT2522" not in _events(r, "KXBTC")
    assert any("1 of 188 rungs of KXBTC-26OCT2522" in ln and "MIXED" in ln for ln in lines)
    assert not any("PARTITION FAILED" in ln for ln in lines)
    assert r.stats["events_mixed"] == 1


@pytest.mark.parametrize("status", ["inactive", "paused"])
def test_a_non_active_rung_on_an_event_not_closing_is_a_partition_failure(tmp_path, status):
    """Review fold F2 (the review's probe P2), DERIVED: one KXBTC-26OCT2522 rung ``inactive``
    (or a status we have never seen) while its close_time is in the future. Nothing says the
    event is closing, so it is NOT skipped as MIXED (which would leave the hourly dark forever
    with no failure counted): it fails the check, loudly, every discovery, toward K."""
    lines: list[str] = []
    clock = [_at("005830_KXBTC_p1")]
    venue = Venue({"KXBTC": [_one_rung("status", status)], "KXETH": [_pages("005830", "KXETH")]})
    r = _make(tmp_path, venue, clock, lines=lines)
    for n in range(1, 9):
        asyncio.run(r.discover())
        assert r.partition_fails["KXBTC"] == n
    # second fold (tau, finding B): the failure is PER EVENT, so the healthy daily records on
    assert r.stopped_series == {"KXBTC"} and _events(r, "KXBTC") == {"KXBTC-26OCT2617"}
    assert r.stats["events_mixed"] == 0
    failed = [ln for ln in lines if "PARTITION FAILED KXBTC-26OCT2522: " in ln]
    assert len(failed) == 8 and all("KXBTC-26OCT2522" in ln for ln in failed), failed
    assert all(f"1 of 188 rungs not tradeable (statuses ['{status}'])" in ln for ln in failed)
    assert len(r.tickers["KXETH"]) == 340  # one series failing never stops the recorder


def test_a_non_active_rung_on_every_series_escalates_to_the_partition_stop(tmp_path):
    """Review fold F2, DERIVED: one ``inactive`` rung (close_time in the future) in KXBTC's and
    KXETH's hourly: both fail K discoveries in a row, so the recorder stops (exit 6)."""

    def edit(markets, _docs):
        next(m for m in markets if m["event_ticker"].endswith("-26OCT2522"))["status"] = "inactive"

    venue = Venue({"KXBTC": [_derive(_pages("005830", "KXBTC"), edit)],
                   "KXETH": [_derive(_pages("005830", "KXETH"), edit)]})  # fmt: skip
    r = _make(tmp_path, venue, [_at("005830_KXBTC_p1")])
    for _ in range(rec_mod.PARTITION_STOP_AFTER - 1):
        asyncio.run(r.discover())
    with pytest.raises(br.PartitionStop):
        asyncio.run(r.discover())
    assert br.PartitionStop.exit_code == 6


# ── a genuine gap still fails; a failed series is re-checked; all failing: exit 6 ───────


def _gap(pages):
    """DERIVED: one ACTIVE between rung deleted from the real KXBTC-26OCT2522 ladder (and the
    KXETH-26OCT2522 ladder for ETH pages): a real hole among tradeable rungs."""

    def edit(markets, docs):
        ev = next(m["event_ticker"] for m in markets if m["event_ticker"].endswith("26OCT2522"))
        bands = sorted(
            (m for m in markets if m["event_ticker"] == ev and m["strike_type"] == "between"),
            key=lambda m: m["floor_strike"],
        )
        victim = bands[len(bands) // 2]["ticker"]
        for d in docs:
            d["markets"] = [m for m in d["markets"] if m["ticker"] != victim]

    return _derive(pages, edit)


def test_a_genuine_gap_among_active_rungs_still_fails_that_series(tmp_path):
    lines: list[str] = []
    clock = [_at("005830_KXBTC_p1")]
    venue = Venue(
        {"KXBTC": [_gap(_pages("005830", "KXBTC"))], "KXETH": [_pages("005830", "KXETH")]}
    )
    r = _make(tmp_path, venue, clock, lines=lines)
    asyncio.run(r.discover())
    # the hourly (slot 1) failed: counted; second fold (finding B): the daily records on
    assert r.stopped_series == {"KXBTC"} and r.partition_fails["KXBTC"] == 1
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2617"}
    assert any("PARTITION FAILED KXBTC-26OCT2522: gap" in ln for ln in lines), lines
    assert len(r.tickers["KXETH"]) == 340  # the other series records on


def test_a_failed_series_is_rechecked_at_the_next_discovery_and_recovers(tmp_path):
    lines: list[str] = []
    clock = [_at("005830_KXBTC_p1")]
    venue = Venue({"KXBTC": [_gap(_pages("005830", "KXBTC")), _pages("005830", "KXBTC")],
                   "KXETH": [_pages("005830", "KXETH")]})  # fmt: skip
    r = _make(tmp_path, venue, clock, lines=lines)
    asyncio.run(r.discover())
    assert r.stopped_series == {"KXBTC"}
    n = len(venue.requests)
    asyncio.run(r.discover())
    assert any(q.url.params["series_ticker"] == "KXBTC" for q in venue.requests[n:])
    assert r.stopped_series == set() and len(r.tickers["KXBTC"]) == 268
    assert r.partition_fails.get("KXBTC", 0) == 0
    assert "KXBTC" in r.dirty


def _gaps_venue():
    return Venue({"KXBTC": [_gap(_pages("005830", "KXBTC"))],
                  "KXETH": [_gap(_pages("005830", "KXETH"))]})  # fmt: skip


def test_every_series_failing_k_discoveries_in_a_row_is_a_partition_stop(tmp_path):
    k = rec_mod.PARTITION_STOP_AFTER
    assert k == 4
    r = _make(tmp_path, _gaps_venue(), [_at("005830_KXBTC_p1")])
    for _ in range(k - 1):
        asyncio.run(r.discover())  # failing, re-checked, not yet a stop
    assert r.stopped_series == {"KXBTC", "KXETH"}
    with pytest.raises(br.PartitionStop, match="partition"):
        asyncio.run(r.discover())


def test_one_series_failing_forever_never_stops_the_recorder(tmp_path):
    venue = Venue(
        {"KXBTC": [_gap(_pages("005830", "KXBTC"))], "KXETH": [_pages("005830", "KXETH")]}
    )
    r = _make(tmp_path, venue, [_at("005830_KXBTC_p1")])
    for _ in range(3 * rec_mod.PARTITION_STOP_AFTER):
        asyncio.run(r.discover())
    assert r.partition_fails["KXBTC"] == 3 * rec_mod.PARTITION_STOP_AFTER
    assert len(r.tickers["KXETH"]) == 340


def test_a_partition_stop_exits_6_never_3_and_says_partition(tmp_path):
    lines: list[str] = []
    r = _make(tmp_path, _gaps_venue(), [_at("005830_KXBTC_p1")], lines=lines)

    def hanging(*a, **k):
        class CM:
            async def __aenter__(self):
                await asyncio.sleep(3600)

            async def __aexit__(self, *exc):
                return False

        return CM()

    r.connect = hanging
    assert asyncio.run(r.run(asyncio.Event())) == 6
    stop = [ln for ln in lines if "every series failed its partition check" in ln]
    assert stop and "partition" in stop[0].split(": ", 1)[1].split(":")[0].lower(), stop
    assert any("partition_stop=1" in ln and "SUMMARY" in ln for ln in lines)


# ── the next hour not listed yet: a bounded early re-discovery ─────────────────────────


class _Done(Exception):
    pass


def test_a_series_with_no_successor_is_rediscovered_early_within_its_budget(tmp_path):
    """Drive the REAL discovery_loop on a fake clock from 01:00:30. The venue (real pages)
    lags for KXBTC from 02:00:00 on (it keeps serving the 02:00:30 listing), KXETH has rolled.
    KXBTC gets exactly ``max_rolls_per_series_hour`` early GET-only re-discoveries before the
    next aligned one; KXETH gets none."""
    clock = [_at("005830_KXBTC_p1")]
    cut = datetime(2026, 10, 26, 2, 0, tzinfo=UTC)

    def pick(series):
        stamp = "005830" if clock[0] < cut else "015831"
        return _pages(stamp, series)

    venue = Venue({}, pick=pick)
    r = _make(tmp_path, venue, clock)
    at: list[tuple[str, tuple[str, ...]]] = []
    real = r.discover_verified

    async def spy(only=None):
        at.append((clock[0].strftime("%H:%M:%S"), tuple(sorted(only or ("all",)))))
        await real(only)

    async def sleep(s):
        if clock[0] >= datetime(2026, 10, 26, 2, 30, 30, tzinfo=UTC):
            raise _Done
        clock[0] += timedelta(seconds=s)

    r.discover_verified, r.sleep = spy, sleep
    with pytest.raises(_Done):
        asyncio.run(r.discovery_loop())
    early = [a for a in at if a[1] != ("all",)]
    assert early == [("02:01:30", ("KXBTC",)), ("02:02:30", ("KXBTC",))], at
    assert len(early) == CRYPTO.max_rolls_per_series_hour
    assert [a[0] for a in at if a[1] == ("all",)][-2:] == ["02:00:30", "02:30:30"]
    assert {q.method for q in venue.requests} == {"GET"}
    assert r.stopped_series == set()


def test_a_successor_listed_with_the_closed_rungs_is_recorded_as_one_roll(tmp_path):
    """DERIVED: the real 02:00:30 KXBTC pages plus the real 01:00:30 KXBTC-26OCT2522 ladder
    relabelled as the next hour's event (KXBTC-26OCT2523, close 03:00:00Z): the successor is
    taken (it closes within the hour: the hourly slot), the far weekly is not."""

    def add_successor(markets, docs):
        old = [m for p in _pages("005830", "KXBTC") for m in json.loads(p)["markets"]]
        src = [m for m in old if m["event_ticker"] == "KXBTC-26OCT2522"]
        nxt = []
        for m in copy.deepcopy(src):
            m["event_ticker"] = "KXBTC-26OCT2523"
            m["ticker"] = m["ticker"].replace("26OCT2522", "26OCT2523")
            m["close_time"] = "2026-10-26T03:00:00Z"
            nxt.append(m)
        docs[-1]["markets"].extend(nxt)

    clock = [_at("005830_KXBTC_p1")]
    venue = Venue({
        "KXBTC": [_pages("005830", "KXBTC"), _derive(_pages("015831", "KXBTC"), add_successor)],
        "KXETH": [_pages("005830", "KXETH"), _pages("015831", "KXETH")],
    })  # fmt: skip
    r = _make(tmp_path, venue, clock)
    asyncio.run(r.discover())
    clock[0] = _at("015831_KXBTC_p1")
    asyncio.run(r.discover())
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2523", "KXBTC-26OCT2617"}
    assert len(r.rolls["KXBTC"].events) == 1 and r.awaiting_roll == set()


# ── review fold F1: the ladder is cadence slots, never "the N earliest whatever is listed" ──

BTC_ONLY = replace(
    CRYPTO, series=tuple(replace(s, enabled=s.series == "KXBTC") for s in CRYPTO.series)
)


def _succ(src_stamp: str, src_ev: str, new_ev: str, close: str) -> list[dict]:
    """DERIVED: the real ``src_ev`` ladder of the ``src_stamp`` KXBTC pages relabelled as
    ``new_ev`` closing at ``close`` (the next hourly event, which the recorded pages lack)."""
    old = [m for p in _pages(src_stamp, "KXBTC") for m in json.loads(p)["markets"]]
    out = []
    for m in copy.deepcopy([m for m in old if m["event_ticker"] == src_ev]):
        m["event_ticker"] = new_ev
        m["ticker"] = m["ticker"].replace(src_ev.split("-")[1], new_ev.split("-")[1])
        m["close_time"] = close
        out.append(m)
    return out


def _listed(*events: list[dict]):
    """An edit: the closed rungs are gone from the listing, and ``events`` are listed."""

    def edit(_markets, docs):
        for d in docs:
            d["markets"] = [m for m in d["markets"] if m["status"] == "active"]
        for ev in events:
            docs[-1]["markets"].extend(ev)

    return edit


def test_the_hourly_slot_waits_for_its_successor_and_each_close_is_one_roll(tmp_path):
    """Review fold F1 (the review's probe P1), DERIVED from the real 02:00:30 KXBTC pages:
    01:00:30 real; 02:00:30 real (the closed KXBTC-26OCT2522 rungs still listed, the next hourly
    not); 02:01:30 the early re-discovery, the closed rungs GONE and KXBTC-26OCT2523 still not
    listed; 02:30:30 KXBTC-26OCT2523 listed; 03:00:30 KXBTC-26OCT2600 listed, 2523 gone.

    Before the fold, 02:01:30 (no closed rung left to arm the horizon guard) took the far
    weekly KXBTC-26OCT3017 into the hourly's place and spent a roll on it, so 02:30:30 and
    03:00:30 made three rolls in an hour: StopForGood, exit 7, recorder down."""
    late = _pages("015831", "KXBTC")
    s2523 = _succ("005830", "KXBTC-26OCT2522", "KXBTC-26OCT2523", "2026-10-26T03:00:00Z")
    s2600 = _succ("005830", "KXBTC-26OCT2522", "KXBTC-26OCT2600", "2026-10-26T04:00:00Z")
    venue = Venue({"KXBTC": [
        _pages("005830", "KXBTC"), late, _derive(late, _listed()),
        _derive(late, _listed(s2523)), _derive(late, _listed(s2600)),
    ]})  # fmt: skip
    clock = [_at("005830_KXBTC_p1")]
    lines: list[str] = []
    r = _make(tmp_path, venue, clock, BTC_ONLY, lines)
    seen: list[tuple[str, set[str], set[str]]] = []

    def step(at: datetime, only=None):
        clock[0] = at
        asyncio.run(r.discover() if only is None else r.discover_verified(only))
        seen.append((at.strftime("%H:%M:%S"), _events(r, "KXBTC"), set(r.awaiting_roll)))

    step(_at("005830_KXBTC_p1"))
    step(_at("015831_KXBTC_p1"))
    step(datetime(2026, 10, 26, 2, 1, 30, tzinfo=UTC), {"KXBTC"})
    step(datetime(2026, 10, 26, 2, 30, 30, tzinfo=UTC))
    step(datetime(2026, 10, 26, 3, 0, 30, tzinfo=UTC))  # never raises
    hourly, daily = "KXBTC-26OCT25", "KXBTC-26OCT2617"
    assert [(t, e) for t, e, _ in seen] == [
        ("01:00:30", {f"{hourly}22", daily}),
        ("02:00:30", {daily}),
        ("02:01:30", {daily}),  # the hourly slot stays EMPTY: no far-event substitution
        ("02:30:30", {f"{hourly}23", daily}),
        ("03:00:30", {"KXBTC-26OCT2600", daily}),
    ], seen
    assert [a for _, _, a in seen] == [set(), {"KXBTC"}, {"KXBTC"}, set(), set()]
    assert "KXBTC-26OCT3017" not in {e for _, ev, _ in seen for e in ev}
    # one roll per hourly close: 2522's (its successor's arrival) and 2523's; the expiry and
    # the awaiting re-discovery are not rolls
    assert [t.strftime("%H:%M:%S") for t in r.rolls["KXBTC"].events] == ["02:30:30", "03:00:30"]
    assert r.stats["ladder_rolls"] == 2 and r.stats["ladder_expiries"] == 1
    assert not any("STOPPED" in ln for ln in lines), lines


def test_a_fresh_start_with_the_closed_rungs_gone_keeps_the_hourly_slot_empty(tmp_path):
    """Review fold F1, DERIVED: a fresh start at 02:01:30 on the 02:00:30 KXBTC pages with
    the closed rungs gone (no closed rung, no prior ladder: neither armed the old guard). A
    steady-state recorder holds {the hourly, the daily}; with the hourly not listed yet it
    holds the daily alone and awaits the successor. The weekly is not in its ladder."""
    venue = Venue({"KXBTC": [_derive(_pages("015831", "KXBTC"), _listed())]})
    clock = [datetime(2026, 10, 26, 2, 1, 30, tzinfo=UTC)]
    r = _make(tmp_path, venue, clock, BTC_ONLY)
    asyncio.run(r.discover())
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2617"} and r.awaiting_roll == {"KXBTC"}


def test_the_hourly_slot_is_the_event_closing_within_one_cadence_period(tmp_path):
    """Control, DERIVED: the real 01:00:30 KXBTC pages read at 01:00:00 (the hourly closes in
    exactly one period: in the slot) and at 00:59:59 (in 1 h 0 m 1 s: not yet the current
    hour's, so the slot is empty and the weekly still does not stand in)."""
    for at, want, awaiting in (
        (datetime(2026, 10, 26, 1, 0, 0, tzinfo=UTC),
         {"KXBTC-26OCT2522", "KXBTC-26OCT2617"}, set()),
        (datetime(2026, 10, 26, 0, 59, 59, tzinfo=UTC), {"KXBTC-26OCT2522"}, {"KXBTC"}),
    ):  # fmt: skip
        r = _make(tmp_path, Venue({"KXBTC": [_pages("005830", "KXBTC")]}), [at], BTC_ONLY)
        asyncio.run(r.discover())
        assert (_events(r, "KXBTC"), r.awaiting_roll) == (want, awaiting), at


# ── second review fold (tau rulings 2026-10-27): roll = slot 1, per-event failure, PAUSED,
#    maintenance ──────────────────────────────────────────────────────────────────────────


def _drop(*evs: str):
    """An edit: ``evs`` are not in the listing (the venue had not listed them yet, or they are
    gone)."""

    def edit(_markets, docs):
        for d in docs:
            d["markets"] = [m for m in d["markets"] if m["event_ticker"] not in evs]

    return edit


def _then(*edits):
    def edit(markets, docs):
        for e in edits:
            e([m for d in docs for m in d["markets"]], docs)

    return edit


def _add(*events: list[dict]):
    def edit(_markets, docs):
        for ev in events:
            docs[-1]["markets"].extend(copy.deepcopy(ev))

    return edit


def test_a_slot2_change_is_never_a_roll_and_each_hourly_close_is_one_roll(tmp_path):
    """Second fold, finding A (tau's probe through the real discover()), DERIVED from the real
    01:00:30 and 02:00:30 KXBTC pages (each series lists the current hourly, the next 17:00 ET
    daily, the weekly 3017):

    - 00:00:30 a fresh start: KXBTC-26OCT2521 (the real 2522 ladder relabelled, close 01:00Z),
      the real 2522 and 3017; the daily 2617 not listed yet -> slots {2521, 2522};
    - 01:00:30 the real pages without 2617 -> {2522, 3017}: slot 1 rolled (roll 1), slot 2
      2522 -> 3017;
    - 01:30:30 the real pages (the daily 2617 listed) -> {2522, 2617}: slot 2 only;
    - 02:00:30 the real 02:00:30 pages, closed rungs gone, KXBTC-26OCT2523 listed (derived) ->
      {2523, 2617}: roll 2;
    - 03:00:30 KXBTC-26OCT2600 (derived) -> {2600, 2617}: roll 3.

    Before the fold every change of EITHER slot was a roll, so 01:30:30 was roll 2 and 02:00:30
    roll 3 in one sliding hour: StopForGood "more than 2 ladder rolls", exit 7."""
    real, late = _pages("005830", "KXBTC"), _pages("015831", "KXBTC")
    s2521 = _succ("005830", "KXBTC-26OCT2522", "KXBTC-26OCT2521", "2026-10-26T01:00:00Z")
    s2523 = _succ("005830", "KXBTC-26OCT2522", "KXBTC-26OCT2523", "2026-10-26T03:00:00Z")
    s2600 = _succ("005830", "KXBTC-26OCT2522", "KXBTC-26OCT2600", "2026-10-26T04:00:00Z")
    venue = Venue({"KXBTC": [
        _derive(real, _then(_drop("KXBTC-26OCT2617"), _add(s2521))),
        _derive(real, _drop("KXBTC-26OCT2617")),
        real,
        _derive(late, _listed(s2523)),
        _derive(late, _listed(s2600)),
    ]})  # fmt: skip
    clock = [datetime(2026, 10, 26, 0, 0, 30, tzinfo=UTC)]
    lines: list[str] = []
    r = _make(tmp_path, venue, clock, BTC_ONLY, lines)
    seen, rolls = [], []
    for hh, mm in ((0, 0), (1, 0), (1, 30), (2, 0), (3, 0)):
        clock[0] = datetime(2026, 10, 26, hh, mm, 30, tzinfo=UTC)
        asyncio.run(r.discover())  # never raises
        seen.append(_events(r, "KXBTC"))
        rolls.append(r.stats["ladder_rolls"])
    assert seen == [
        {"KXBTC-26OCT2521", "KXBTC-26OCT2522"},
        {"KXBTC-26OCT2522", "KXBTC-26OCT3017"},
        {"KXBTC-26OCT2522", "KXBTC-26OCT2617"},
        {"KXBTC-26OCT2523", "KXBTC-26OCT2617"},
        {"KXBTC-26OCT2600", "KXBTC-26OCT2617"},
    ], seen
    # exactly one roll per hourly close; the slot-2 changes are logged, never windowed
    assert rolls == [0, 1, 1, 2, 3], rolls
    # the sliding hour at 03:00:30 holds the 02:00:30 and 03:00:30 rolls (01:00:30 aged out)
    assert [t.strftime("%H:%M:%S") for t in r.rolls["KXBTC"].events] == ["02:00:30", "03:00:30"]
    assert r.stats["slot2_changes"] == 2
    slot2 = [ln.split("recorder: ", 1)[1] for ln in lines if "SLOT2 CHANGE" in ln]
    assert slot2 == [
        "SLOT2 CHANGE KXBTC: KXBTC-26OCT2522 -> KXBTC-26OCT3017",
        "SLOT2 CHANGE KXBTC: KXBTC-26OCT3017 -> KXBTC-26OCT2617",
    ], slot2
    assert not any("STOPPED" in ln for ln in lines), lines


def _gap_in(pages, suffix: str):
    """DERIVED: one ACTIVE between rung deleted from the real ladder of the event ending
    ``suffix`` (a real hole among tradeable rungs)."""

    def edit(markets, docs):
        ev = next(m["event_ticker"] for m in markets if m["event_ticker"].endswith(suffix))
        bands = sorted(
            (m for m in markets if m["event_ticker"] == ev and m["strike_type"] == "between"),
            key=lambda m: m["floor_strike"],
        )
        victim = bands[len(bands) // 2]["ticker"]
        for d in docs:
            d["markets"] = [m for m in d["markets"] if m["ticker"] != victim]

    return _derive(pages, edit)


def test_a_bad_daily_leaves_the_hourly_subscribed_and_is_never_counted(tmp_path):
    """Second fold, finding B, DERIVED: the real 01:00:30 pages of BOTH series with a gap in
    the slot-2 daily (26OCT2617). Before the fold the whole series was dropped (the healthy
    hourly too: ~20 h dark) and the failure counted; now only the daily is excluded, loudly,
    and K never advances, so no partition stop however long it lasts."""
    lines: list[str] = []
    venue = Venue({"KXBTC": [_gap_in(_pages("005830", "KXBTC"), "26OCT2617")],
                   "KXETH": [_gap_in(_pages("005830", "KXETH"), "26OCT2617")]})  # fmt: skip
    r = _make(tmp_path, venue, [_at("005830_KXBTC_p1")], lines=lines)
    for _ in range(2 * rec_mod.PARTITION_STOP_AFTER):
        asyncio.run(r.discover())  # never a PartitionStop
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2522"} and len(r.tickers["KXBTC"]) == 188
    assert _events(r, "KXETH") == {"KXETH-26OCT2522"} and len(r.tickers["KXETH"]) == 300
    assert r.partition_fails.get("KXBTC", 0) == 0 and r.partition_fails.get("KXETH", 0) == 0
    assert r.stopped_series == set()
    failed = [ln for ln in lines if "PARTITION FAILED KXBTC-26OCT2617: gap" in ln]
    assert len(failed) == 2 * rec_mod.PARTITION_STOP_AFTER, lines
    # the journal says why it is not counted (never "counted toward ... 1 in a row")
    tail = "KXBTC: not counted toward the partition stop (not the current-hour event; records "
    assert all(f"{tail}['KXBTC-26OCT2522'])" in ln for ln in failed), failed
    assert r.stats["series_stopped"] == 0


def test_a_bad_daily_with_no_current_hourly_is_counted(tmp_path):
    """Second fold, finding B, DERIVED: the real 02:00:30 KXBTC pages (the hourly closed, its
    successor not listed: slot 1 empty) with a gap in the daily. The series has NO passing
    event, so the failure counts toward K."""
    venue = Venue({"KXBTC": [_gap_in(_pages("015831", "KXBTC"), "26OCT2617")]})
    r = _make(tmp_path, venue, [_at("015831_KXBTC_p1")], BTC_ONLY)
    asyncio.run(r.discover())
    assert r.partition_fails["KXBTC"] == 1 and "KXBTC" not in r.tickers


def _all_rungs(suffix: str, status: str):
    """An edit: EVERY rung of the event ending ``suffix`` gets ``status`` (close_time
    untouched, in the future): a uniform pause, no closing evidence."""

    def edit(markets, _docs):
        for m in markets:
            if m["event_ticker"].endswith(suffix):
                m["status"] = status

    return edit


def test_a_wholly_paused_hourly_is_skipped_logged_once_and_never_counted(tmp_path):
    """Second fold, ruling (1), DERIVED: the real 01:00:30 pages of both series with EVERY
    rung of the hourly (26OCT2522) ``inactive``, close_time in the future. A uniform pause is
    not a partition failure: skipped (never checked, never subscribed), logged once per state
    change, never counted, so no partition stop however long it lasts. When it trades again
    (the real pages) it is recorded, and it is not a roll: slot 1 never changed."""
    lines: list[str] = []
    paused = {s: _derive(_pages("005830", s), _all_rungs("26OCT2522", "inactive"))
              for s in ("KXBTC", "KXETH")}  # fmt: skip
    k = rec_mod.PARTITION_STOP_AFTER
    venue = Venue({s: [paused[s]] * (2 * k) + [_pages("005830", s)] for s in paused})
    r = _make(tmp_path, venue, [_at("005830_KXBTC_p1")], lines=lines)
    for _ in range(2 * k):
        asyncio.run(r.discover())  # never a PartitionStop
    assert r.partition_fails.get("KXBTC", 0) == 0 and r.stopped_series == set()
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2617"} and _events(r, "KXETH") == {"KXETH-26OCT2617"}
    assert "KXBTC-26OCT2522" not in {c["event_ticker"] for c in _checks(r)}
    assert not any("PARTITION FAILED" in ln for ln in lines), lines
    once = [ln for ln in lines if "PAUSED KXBTC-26OCT2522: all 188 rungs ['inactive']" in ln]
    assert len(once) == 1, lines
    assert r.awaiting_roll == set()  # the paused hourly still holds slot 1
    asyncio.run(r.discover())  # trades again
    assert len(r.tickers["KXBTC"]) == 268 and r.stats["ladder_rolls"] == 0
    assert sum("PAUSE ENDED KXBTC-26OCT2522" in ln for ln in lines) == 1


def _shift(pages, delta: timedelta):
    """DERIVED: every close_time of the real pages moved by ``delta`` (the recorder never reads
    a ticker's date letters), so the real ladders can be read inside the maintenance window."""

    def edit(markets, _docs):
        for m in markets:
            t = datetime.fromisoformat(m["close_time"]) + delta
            m["close_time"] = t.strftime("%Y-%m-%dT%H:%M:%SZ")

    return _derive(pages, edit)


#: Monday 2026-10-26 01:00:30Z + 3 d 6 h = Thursday 2026-10-29 07:00:30Z = 03:00:30 EDT: inside
#: Kalshi's weekly maintenance (``br.in_maintenance``, G11: Thursday 03:00-05:00 ET). + 3 d 8 h
#: is 05:00:30 EDT: just outside it.
IN_MAINT, OUT_MAINT = timedelta(days=3, hours=6), timedelta(days=3, hours=8)


def _partial_shifted(series: str, delta: timedelta):
    def edit(markets, _docs):
        next(m for m in markets if m["event_ticker"].endswith("26OCT2522"))["status"] = "inactive"

    return _shift(_derive(_pages("005830", series), edit), delta)


def test_a_partial_failure_in_the_maintenance_window_is_logged_and_never_counted(tmp_path):
    """Second fold, ruling (2), DERIVED: the real 01:00:30 pages of both series, one hourly rung
    ``inactive`` (a PARTIAL ladder: a counted failure outside maintenance), all close_times
    moved into Thursday's 03:00-05:00 ET maintenance window. Logged every discovery, never
    counted toward K: no partition stop however many discoveries fail inside the window."""
    lines: list[str] = []
    clock = [_at("005830_KXBTC_p1") + IN_MAINT]
    assert br.in_maintenance(clock[0])
    venue = Venue({s: [_partial_shifted(s, IN_MAINT)] for s in ("KXBTC", "KXETH")})
    r = _make(tmp_path, venue, clock, lines=lines)
    k = rec_mod.PARTITION_STOP_AFTER
    for _ in range(2 * k):
        asyncio.run(r.discover())  # never a PartitionStop
    assert r.partition_fails.get("KXBTC", 0) == 0 and r.partition_fails.get("KXETH", 0) == 0
    failed = [ln for ln in lines if "PARTITION FAILED KXBTC-26OCT2522: 1 of 188" in ln]
    assert len(failed) == 2 * k and all("maintenance" in ln for ln in failed), failed
    assert _events(r, "KXBTC") == {"KXBTC-26OCT2617"}  # the passing daily records on


def test_the_same_partial_failure_just_after_the_maintenance_window_is_counted(tmp_path):
    """Control for ruling (2), DERIVED as above but at 05:00:30 EDT (the window has ended):
    every series' slot 1 fails K in a row -> the partition stop (exit 6)."""
    clock = [_at("005830_KXBTC_p1") + OUT_MAINT]
    assert not br.in_maintenance(clock[0])
    venue = Venue({s: [_partial_shifted(s, OUT_MAINT)] for s in ("KXBTC", "KXETH")})
    r = _make(tmp_path, venue, clock)
    for n in range(1, rec_mod.PARTITION_STOP_AFTER):
        asyncio.run(r.discover())
        assert r.partition_fails["KXBTC"] == n
    with pytest.raises(br.PartitionStop):
        asyncio.run(r.discover())


# ── the exit codes: 3 is the recorder's OWN venue answer, nothing else ─────────────────


def test_the_stop_classes_and_their_codes():
    assert br.OwnVenueStop.exit_code == 3
    assert (br.ByteCapReached.exit_code, br.PeerYield.exit_code) == (4, 5)
    assert br.PartitionStop.exit_code == 6
    assert br.StopForGood.exit_code == 7  # every other stop for good: a limit, not the venue
    assert br.STOP_EXIT_CODES == frozenset({3, 4, 5, 6, 7})
    assert "partition" in br.PartitionStop.headline.lower()


@pytest.mark.parametrize("code", ["0", "1", "2", "4", "5", "6", "7"])
def test_the_capture_is_not_blocked_by_any_code_but_3(code):
    state = {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": code}
    assert cap_mod.recorder_tripped(state) is False


def test_the_capture_is_blocked_by_the_recorders_own_venue_stop():
    assert cap_mod.RECORDER_TRIPPED_STATUS == str(br.OwnVenueStop.exit_code) == "3"
    state = {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "3"}
    assert cap_mod.recorder_tripped(state) is True
