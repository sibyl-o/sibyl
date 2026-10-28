"""The capture's 429 trip file is a PEER 429 for both order-book recorders (#2706).

``scripts/crypto_capture_determinations.py`` writes ``DEFAULT_TRIP_FILE`` ONLY on a venue
429, one line ``<iso> HTTP 429 from the venue``. One account, one IP: both recorders
(``scripts/weather_v4_book_recorder.py``, profiles ``weather`` and ``crypto``) read it at
startup, before any venue request, and on every peer check:

- a READABLE file with an ``HTTP 429`` line stops the recorder for good as a PEER stop
  (``br.PeerYield``, exit 5: the capture's 429, never this recorder's own; tau 2026-10-27) with
  ``PEER TRIP FILE <path> (capture HTTP 429 at <ts>): remove it after review to resume``;
- an ABSENT file, an UNREADABLE one (no permission, a directory, undecodable bytes), an EMPTY
  one or one without the marker never trips (weather's asymmetry, tau 10-25; crypto's
  existing unreadable-peer rule). Unreadable / no-marker is logged once per transition.

Fakes only: no Kalshi, no gmk, no real key, no systemctl.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pyarrow.parquet as pq
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

_ROOT = Path(__file__).resolve().parents[3]
_PATH = _ROOT / "scripts" / "weather_v4_book_recorder.py"
_spec = importlib.util.spec_from_file_location("weather_v4_book_recorder_tripfile", _PATH)
rec_mod = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_book_recorder_tripfile"] = rec_mod
_spec.loader.exec_module(rec_mod)
br = rec_mod.br
bk = rec_mod.bk

_CAP_PATH = _ROOT / "scripts" / "crypto_capture_determinations.py"

T0 = datetime(2026, 10, 25, 14, 10, tzinfo=UTC)
SIGNER = br.Signer("recorder-key-id", ed25519.Ed25519PrivateKey.generate())
WEATHER = bk.load_profile("weather")
CRYPTO = bk.load_profile("crypto")
TS = "2026-10-25T13:59:58.123456+00:00"
LINE_429 = f"{TS} HTTP 429 from the venue\n"  # the capture's own line format


def _capture_module():
    spec = importlib.util.spec_from_file_location("crypto_capture_tripfile", _CAP_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class Http:
    def __init__(self):
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        return httpx.Response(200, json={"markets": [], "cursor": ""})


def _make(tmp_path, profile, trip, *, peer=None, stop_after=None):
    """A recorder on fakes whose ONLY trip file is ``trip``. ``stop_after``: the fake sleep
    sets the run's stop event after that many sleeps (a bounded run)."""
    lines: list[str] = []
    http = Http()
    connects: list[object] = []
    sleeps = [0]
    stop = asyncio.Event()

    async def sleep(s):
        sleeps[0] += 1
        if stop_after is not None and sleeps[0] >= stop_after:
            stop.set()
        await asyncio.sleep(0)

    def connect(*a, **k):
        connects.append(a)

        class CM:
            async def __aenter__(self):
                await asyncio.sleep(3600)

            async def __aexit__(self, *exc):
                return False

        return CM()

    def fresh(unit, cursor, since):
        return [(int(T0.timestamp() * 1e6), "ok")], "c"

    client = httpx.AsyncClient(transport=httpx.MockTransport(http))
    root = tmp_path / f"root-{profile.name}"
    r = rec_mod.Recorder(
        SIGNER, root, client, profile=profile, connect=connect, journal=fresh,
        peer_journal=peer or (lambda u, c, s: ([], c)), now=lambda: T0, sleep=sleep,
        out=lines.append, monotonic=lambda: 1000.0, peer_trip_files=(trip,),
    )  # fmt: skip
    return r, http, connects, lines, stop


def _message(path, ts=TS):
    return f"PEER TRIP FILE {path} (capture HTTP 429 at {ts}): remove it after review to resume"


def _rows(root):
    return [row for p in sorted(root.rglob("*.parquet")) for row in pq.read_table(p).to_pylist()]


# ── the config path is the capture's own constant ────────────────────────────────────────


def test_the_registry_trip_file_is_the_captures_default_for_both_recorders():
    cap = _capture_module()
    assert WEATHER.peer_trip_files == (cap.DEFAULT_TRIP_FILE,)
    assert CRYPTO.peer_trip_files == (cap.DEFAULT_TRIP_FILE,)


def test_a_recorder_built_without_the_override_reads_the_profiles_trip_files(tmp_path):
    client = httpx.AsyncClient(transport=httpx.MockTransport(Http()))
    r = rec_mod.Recorder(SIGNER, tmp_path, client, profile=CRYPTO, now=lambda: T0)
    assert r.peer_trip_files == CRYPTO.peer_trip_files


# ── weather (auth_only): a REAL 429 line trips, nothing else does ────────────────────────


@pytest.mark.parametrize("profile", [WEATHER, CRYPTO], ids=["weather", "crypto"])
def test_a_trip_file_at_startup_stops_before_any_venue_request(tmp_path, profile):
    trip = tmp_path / "crypto_determinations.429-TRIPPED"
    trip.write_text(LINE_429)
    r, http, connects, lines, stop = _make(tmp_path, profile, trip)
    assert asyncio.run(r.run(stop)) == 5  # a PEER stop (the capture's 429): never 3, never 7
    assert http.requests == [] and connects == []  # no REST GET, no WS handshake
    want = f"{profile.label} recorder: STOPPED FOR GOOD: {_message(trip)}"
    assert want in lines, lines
    # the same stop record as every other tripwire: the parquet event row and the SUMMARY
    events = [row["raw"] for row in _rows(r.root) if row["kind"] == "event"]
    assert want.split(" recorder: ", 1)[1].encode() in events
    assert any(ln.startswith(f"{profile.label} SUMMARY recorder") for ln in lines)


@pytest.mark.parametrize("profile", [WEATHER, CRYPTO], ids=["weather", "crypto"])
def test_a_trip_file_written_while_running_stops_at_the_next_peer_check(tmp_path, profile):
    trip = tmp_path / "TRIPPED"
    calls = [0]

    def peer(unit, cursor, since):  # the capture 429s while the recorder runs
        calls[0] += 1
        if calls[0] == 1:
            trip.write_text(LINE_429)
        return [], cursor

    r, http, _, lines, stop = _make(tmp_path, profile, trip, peer=peer, stop_after=500)
    assert asyncio.run(r.run(stop)) == 5
    assert http.requests  # it had started: this is the in-loop check, not the startup one
    assert f"{profile.label} recorder: STOPPED FOR GOOD: {_message(trip)}" in lines


@pytest.mark.parametrize("profile", [WEATHER, CRYPTO], ids=["weather", "crypto"])
def test_an_absent_trip_file_never_trips_and_the_run_proceeds(tmp_path, profile):
    trip = tmp_path / "absent"
    r, http, connects, lines, stop = _make(tmp_path, profile, trip, stop_after=60)
    assert asyncio.run(r.run(stop)) == 0
    assert http.requests and connects
    assert not any("TRIP FILE" in ln or "trip file" in ln for ln in lines)


def _unreadable(tmp_path, how):
    trip = tmp_path / f"TRIPPED-{how}"
    if how == "chmod000":
        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file")
        trip.write_text(LINE_429)
        trip.chmod(0)
    elif how == "directory":
        trip.mkdir()
        (trip / "x").write_text(LINE_429)
    elif how == "undecodable":
        trip.write_bytes(b"\xff\xfe" + LINE_429.encode())
    return trip


@pytest.mark.parametrize("how", ["chmod000", "directory", "undecodable"])
@pytest.mark.parametrize("profile", [WEATHER, CRYPTO], ids=["weather", "crypto"])
def test_an_unreadable_trip_file_never_trips_and_is_logged_once(tmp_path, profile, how):
    trip = _unreadable(tmp_path, how)
    try:
        r, http, _, lines, stop = _make(tmp_path, profile, trip, stop_after=60)
        for _ in range(3):
            asyncio.run(r.peer_check())  # no raise
        assert asyncio.run(r.run(stop)) == 0  # startup too: no stop
        assert http.requests
        warned = [ln for ln in lines if "trip file" in ln and "unreadable" in ln]
        assert len(warned) == 1, lines  # once, not per poll
        assert str(trip) in warned[0]
    finally:
        if how == "chmod000":
            trip.chmod(0o644)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        f"{TS} HTTP 500 from the venue\n",
        f"{TS} HTTP 4290 from the venue\n",  # not the token HTTP 429
        f"{TS} HTTP 42 from the venue\n",
        f"{TS} XHTTP 429 from the venue\n",
        f"{TS} http 429 from the venue\n",  # the capture writes it upper-case
    ],
)
@pytest.mark.parametrize("profile", [WEATHER, CRYPTO], ids=["weather", "crypto"])
def test_a_trip_file_without_the_429_marker_never_trips(tmp_path, profile, text):
    trip = tmp_path / "TRIPPED"
    trip.write_text(text)
    r, http, _, lines, stop = _make(tmp_path, profile, trip, stop_after=60)
    asyncio.run(r.peer_check())
    asyncio.run(r.peer_check())
    assert asyncio.run(r.run(stop)) == 0 and http.requests
    noted = [ln for ln in lines if "trip file" in ln and "no HTTP 429 line" in ln]
    assert len(noted) == 1, lines  # surfaced once, never a stop


@pytest.mark.parametrize(
    "text, ts",
    [
        (LINE_429, TS),
        (f"{TS} HTTP 429\n", TS),  # the token alone
        (f"first line\n{TS} HTTP 429 from the venue", TS),  # a later line, no newline
        ("2026-10-25T13:00:00+00:00 HTTP 429 from the venue\n" + LINE_429, TS),  # the latest
        ("garbage HTTP 429 from the venue\n", "<unparsed: garbage HTTP 429 from the venue>"),
        (
            "2026-10-25T13:00:00 HTTP 429 from the venue\n",  # no offset: not a UTC instant
            "<unparsed: 2026-10-25T13:00:00 HTTP 429 from the venue>",
        ),
    ],
)
@pytest.mark.parametrize("profile", [WEATHER, CRYPTO], ids=["weather", "crypto"])
def test_a_429_line_trips_with_the_named_message(tmp_path, profile, text, ts):
    trip = tmp_path / "TRIPPED"
    trip.write_text(text)
    r, _, _, _, _ = _make(tmp_path, profile, trip)
    with pytest.raises(br.PeerYield) as exc:
        asyncio.run(r.peer_check())
    assert str(exc.value) == _message(trip, ts)
    assert exc.value.exit_code == 5 and exc.value.headline == "STOPPED FOR GOOD"


def test_an_unparsed_line_is_truncated_in_the_message(tmp_path):
    trip = tmp_path / "TRIPPED"
    trip.write_text("x" * 300 + " HTTP 429\n")
    r, _, _, _, _ = _make(tmp_path, WEATHER, trip)
    with pytest.raises(br.StopForGood) as exc:
        asyncio.run(r.peer_check())
    msg = str(exc.value)
    assert msg.startswith(f"PEER TRIP FILE {trip} (capture HTTP 429 at <unparsed: xxx")
    assert msg.endswith("): remove it after review to resume") and len(msg) < 300


def test_the_trip_file_is_read_again_after_it_becomes_readable(tmp_path):
    trip = tmp_path / "TRIPPED"
    trip.mkdir()  # unreadable first
    r, _, _, lines, _ = _make(tmp_path, WEATHER, trip)
    asyncio.run(r.peer_check())
    trip.rmdir()
    asyncio.run(r.peer_check())  # absent: still no trip
    trip.write_text(LINE_429)
    with pytest.raises(br.StopForGood, match="PEER TRIP FILE"):
        asyncio.run(r.peer_check())


# ── the pure predicate (book_registry) ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text, want",
    [
        (LINE_429, TS),
        (f"{TS} HTTP 429", TS),
        ("HTTP 429", "<unparsed: HTTP 429>"),
        ("", None),
        (f"{TS} HTTP 4290 from the venue", None),
        (f"{TS} HTTP 42 from the venue", None),
        (f"{TS} XHTTP 429 from the venue", None),
        (f"{TS} HTTP 503 from the venue", None),
    ],
)
def test_trip_file_429_boundaries(text, want):
    assert bk.trip_file_429(text) == want
