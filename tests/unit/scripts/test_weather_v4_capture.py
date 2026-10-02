"""The gmk forward capture (#2445, #2472 round 1): readiness, acquisition vs derivation, the
sticky stops, the IEM-only opener, the blind-aware tripwire, the read-only venue query, and the
units. No network beyond a localhost socket, no gmk, no real journal."""

from __future__ import annotations

import configparser
import fcntl
import gzip
import http.client
import http.server
import importlib.util
import json
import socket
import subprocess
import sys
import threading
import urllib.request
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

_REPO = Path(__file__).resolve().parents[3]
_PATH = _REPO / "scripts" / "weather_v4_capture.py"
_spec = importlib.util.spec_from_file_location("weather_v4_capture", _PATH)
cap = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_capture"] = cap
_spec.loader.exec_module(cap)

NOW = datetime(2026, 10, 3, 17, 30, tzinfo=UTC)  # 10-02 became ready at 10-03 17:00Z
UNITS = ["sibyl-paper-weather", "sibyl-paper-weather-ensemble"]


def _cli(high=80, day="2026-10-02", product="P"):
    return json.dumps(
        {"results": [{"valid": day, "high": high, "high_time": "2 PM", "product": product}]}
    ).encode()


METAR = b"station,valid,metar\n" + b"".join(
    f"{s.iem_id},2026-10-02 18:53,{s.icao} 021853Z 27/10 RMK AO2 T02670100\n".encode()
    for s in cap.STATIONS
)
AFOS = json.dumps(
    {
        "data": [
            {"entered": "2026-10-03T08:24:00Z", "pil": "CLIMIA", "product_id": "M1"},
            {"entered": "2026-10-03T09:10:00Z", "pil": "CLIMIA", "product_id": "M2"},
            {"entered": "2026-10-03T08:30:00Z", "pil": "CLIMDW", "product_id": "C1"},
            {"entered": "2026-10-03T20:25:00Z", "pil": "CLIMDW", "product_id": "C-PM"},
        ]
    }
).encode()
VENUE = "KXHIGHMIA-26OCT02-B79.5|finalized|no|80\nKXHIGHCHI-26OCT02-B79.5|finalized|yes|81.00\n"


_DEFAULT = object()


class Clock:
    def __init__(self, t=NOW):
        self.t, self.mono = t, 1000.0

    def __call__(self):
        return self.t


class Fake:
    """The network and the tripwire. ``bad`` maps a 1-based request number to (status, body)."""

    def __init__(self, bad=None, trip_rows=_DEFAULT, fire_after=None, cli=None):
        self.urls: list[str] = []
        self.trips: list[tuple[datetime, datetime]] = []
        self.dispatch: list[float] = []
        self.bad = bad or {}
        self.trip_rows = trip_rows
        self.fire_after = fire_after
        self.cli = cli or _cli()
        self.clock = Clock()

    def fetch(self, url):
        self.urls.append(url)
        self.dispatch.append(self.clock.mono)
        n = len(self.urls)
        if n in self.bad:
            got = self.bad[n]
            if isinstance(got, BaseException):
                raise got
            return got
        if "cli.py" in url:
            return 200, self.cli
        return 200, (AFOS if "afos/list.json" in url else METAR)

    def trip(self, count_since, control_since):
        self.trips.append((count_since, control_since))
        if self.trip_rows is not _DEFAULT:
            return self.trip_rows
        if self.fire_after is not None and len(self.urls) >= self.fire_after:
            return {UNITS[0]: (9, 1, 0), UNITS[1]: (9, 0, 0)}
        return {u: (9, 0, 0) for u in UNITS}

    def sleep(self, s):
        self.clock.mono += s


def _runner(root, f, out=None, **kw):
    return cap.Runner(
        root,
        fetch=f.fetch,
        trip=f.trip,
        sleep=f.sleep,
        out=out if out is not None else (lambda s: None),
        now=f.clock,
        monotonic=lambda: f.clock.mono,
        **kw,
    )


def _daily(root, f, out=None, venue=None):
    calls: list[date] = []

    def venue_fn(d):
        calls.append(d)
        return venue(d) if venue else (0, VENUE, "")

    r = _runner(root, f, out)
    return r, cap.run_daily(r, venue_fn), calls


def _join(root, day="2026-10-02"):
    return json.loads((root / "daily" / f"{day}.json").read_text())


def _station(root, series, day="2026-10-02"):
    return next(s for s in _join(root, day)["stations"] if s["series"] == series)


# ── readiness and the window ────────────────────────────────────────────────────────────


def test_readiness_is_17z_on_the_next_day_from_both_sides():
    assert cap.ready_at(date(2026, 10, 2)) == datetime(2026, 10, 3, 17, 0, tzinfo=UTC)
    assert cap.window(datetime(2026, 10, 3, 16, 59, 59, tzinfo=UTC)) == []  # 10-01 < FIRST_DAY
    assert cap.window(datetime(2026, 10, 3, 17, 0, tzinfo=UTC)) == [date(2026, 10, 2)]


def test_the_window_is_at_most_10_days():
    win = cap.window(datetime(2026, 10, 20, 17, 30, tzinfo=UTC))
    assert win[0] == date(2026, 10, 10) and win[-1] == date(2026, 10, 19) and len(win) == 10


def test_a_run_before_readiness_fetches_nothing_and_logs_the_deferral(tmp_path):
    f = Fake()
    f.clock.t = datetime(2026, 10, 3, 16, 0, tzinfo=UTC)
    lines: list[str] = []
    _, done, calls = _daily(tmp_path, f, lines.append)
    assert done == [] and f.urls == [] and f.trips == [] and calls == []
    assert "deferred 2026-10-02: ready at 20261003T170000Z" in lines


# ── the happy path, acquisition and derivation ──────────────────────────────────────────


def test_a_normal_day_makes_22_paced_iem_requests_and_writes_the_join(tmp_path):
    f = Fake()
    lines: list[str] = []
    r, done, calls = _daily(tmp_path, f, lines.append)
    assert done == [date(2026, 10, 2)] and calls == [date(2026, 10, 2)]
    assert len(f.urls) == 22
    assert (
        sum("json/cli.py" in u for u in f.urls) == 20 and sum("asos.py" in u for u in f.urls) == 1
    )
    assert [u for u in f.urls if "afos" in u] == [
        "https://mesonet.agron.iastate.edu/api/1/nws/afos/list.json?pil=CLI&date=2026-10-03"
    ]
    assert {urllib.request.urlparse(u).netloc for u in f.urls} == {"mesonet.agron.iastate.edu"}
    gaps = [b - a for a, b in zip(f.dispatch, f.dispatch[1:], strict=False)]
    assert gaps and min(gaps) >= 10.0  # the dispatch spacing itself, on a virtual clock
    assert f.trips[0][0] == NOW - timedelta(hours=6)  # first run: the literal 6 h precheck
    assert len(f.trips) == 5  # pre, after 6/12/18 requests, final
    chi = _station(tmp_path, "KXHIGHCHI")
    assert (chi["cli_high"], chi["metar_max_f_round"], chi["venue_values"]) == (80, 80, ["81.00"])
    assert chi["cli_morning_issuances"] == {"count": 1, "ids": ["C1"]}  # the 20:25Z one is D+1's
    assert _station(tmp_path, "KXHIGHMIA")["cli_morning_issuances"] == {
        "count": 2,
        "ids": ["M1", "M2"],
    }
    summary = [ln for ln in lines if ln.startswith("v4-forward SUMMARY day=")]
    assert summary == [
        "v4-forward SUMMARY day=2026-10-02 acquired=yes missing=[] cli=20/20 metar=20/20 "
        "label_gaps=[] venue=OK(2) venue_ne_cli=['KXHIGHCHI'] "
        "cli_morning_issuances_gt1=['KXHIGHMIA'] requests=22 tripwire=clean"
    ]
    assert len((tmp_path / "manifest.jsonl").read_text().splitlines()) == 22
    assert json.loads((tmp_path / "state.json").read_text())["last_end"] == NOW.isoformat()


def test_an_acquired_day_is_not_refetched_but_is_rederived(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    (tmp_path / "daily" / "2026-10-02.json").write_text("{not json")  # unparseable: rebuildable
    _, done, calls = _daily(tmp_path, f)
    assert done == [] and len(f.urls) == 22 and calls == []  # nothing to acquire, venue included
    assert _station(tmp_path, "KXHIGHCHI")["cli_high"] == 80


def test_a_label_gap_is_reported_and_never_refetched(tmp_path):
    f = Fake(cli=_cli(high="M"))
    lines: list[str] = []
    _daily(tmp_path, f, lines.append)
    assert "label_gaps=['KXHIGHAUS'" in next(ln for ln in lines if "SUMMARY day=" in ln)
    _daily(tmp_path, f)
    assert len(f.urls) == 22  # the day is acquired: an "M" high is a label gap, not a refetch


def test_a_pre_readiness_snapshot_does_not_acquire_a_day(tmp_path):
    early = tmp_path / "cli" / "20261003T160000Z"
    early.mkdir(parents=True)
    for s in cap.STATIONS:
        (early / f"{s.icao}_2026.json.gz").write_bytes(gzip.compress(_cli()))
    assert cap.Raw(tmp_path).parts(date(2026, 10, 2))["cli"] is False
    f = Fake()
    _daily(tmp_path, f)
    assert sum("json/cli.py" in u for u in f.urls) == 20


def test_acquisition_needs_every_station_in_one_post_readiness_snapshot(tmp_path):
    snap = tmp_path / "cli" / "20261003T173000Z"
    snap.mkdir(parents=True)
    for s in cap.STATIONS[1:]:  # 19 of 20
        (snap / f"{s.icao}_2026.json.gz").write_bytes(gzip.compress(_cli()))
    assert cap.Raw(tmp_path).parts(date(2026, 10, 2))["cli"] is False
    (snap / f"{cap.STATIONS[0].icao}_2026.json.gz").write_bytes(gzip.compress(_cli()))
    assert cap.Raw(tmp_path).parts(date(2026, 10, 2))["cli"] is True


def test_a_pre_readiness_afos_list_does_not_acquire_a_day(tmp_path):
    early = tmp_path / "afos" / "2026-10-03.20261003T160000Z.json.gz"  # before 10-03 17:00Z
    early.parent.mkdir(parents=True)
    early.write_bytes(gzip.compress(AFOS))
    assert cap.Raw(tmp_path).parts(date(2026, 10, 2))["afos"] is False
    f = Fake()
    _daily(tmp_path, f)
    assert sum("afos/list.json" in u for u in f.urls) == 1


def test_the_watermark_moves_only_after_a_run_that_made_requests(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    f.clock.t = NOW + timedelta(hours=1)
    _daily(tmp_path, f)  # nothing to acquire: no request
    assert len(f.urls) == 22
    assert json.loads((tmp_path / "state.json").read_text())["last_end"] == NOW.isoformat()


def test_a_later_cli_correction_reaches_cli_history(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    g = Fake(cli=json.dumps({"results": [
        {"valid": "2026-10-02", "high": 82, "product": "P-COR"},
        {"valid": "2026-10-03", "high": 75, "product": "Q"},
    ]}).encode())  # fmt: skip
    g.clock.t = NOW + timedelta(days=1)
    _daily(tmp_path, g)
    chi = _station(tmp_path, "KXHIGHCHI")
    assert chi["cli_high"] == 82
    assert chi["cli_history"] == [["20261003T173000Z", 80, "P"], ["20261004T173000Z", 82, "P-COR"]]


def test_catch_up_spans_every_zones_climate_day_over_several_days(tmp_path):
    f = Fake()
    f.clock.t = datetime(2026, 10, 4, 17, 30, tzinfo=UTC)
    _daily(tmp_path, f)
    url = next(u for u in f.urls if "asos.py" in u)
    assert "sts=2026-10-02T05%3A00Z" in url and "ets=2026-10-04T08%3A00Z" in url
    assert sum("afos" in u for u in f.urls) == 2 and len(f.urls) == 23


def test_a_day_aged_out_unacquired_is_reported(tmp_path):
    f = Fake()
    f.clock.t = datetime(2026, 10, 14, 17, 30, tzinfo=UTC)
    lines: list[str] = []
    _daily(tmp_path, f, lines.append)
    assert "v4-forward SUMMARY gap day=2026-10-03 aged out of the window unacquired" in lines


def test_the_summary_rounds_venue_values_half_up():
    j = {"day": "D", "stations": [{"series": "S", "cli_high": 81, "metar_n": 3,
                                   "venue_values": ["80.50"], "cli_morning_issuances": None}]}  # fmt: skip
    line = cap.summary_line(j, dict.fromkeys(cap.PARTS, True), "OK(1)", 0, "clean")
    assert "venue_ne_cli=[]" in line  # round(80.5) == 80 would have flagged it


# ── the venue ───────────────────────────────────────────────────────────────────────────


def test_a_venue_failure_is_logged_and_requeried_next_run_without_iem(tmp_path):
    f = Fake()
    lines: list[str] = []
    _, _, calls = _daily(
        tmp_path, f, lines.append, venue=lambda d: (1, "", "psql: connection refused")
    )
    s = next(ln for ln in lines if "SUMMARY day=" in ln)
    assert "venue=ERR(rc=1: psql: connection refused)" in s and "missing=['venue']" in s
    assert not (tmp_path / "venue").exists()
    _, _, calls2 = _daily(tmp_path, f)
    assert calls2 == [date(2026, 10, 2)] and len(f.urls) == 22  # re-queried, no IEM refetch
    assert _station(tmp_path, "KXHIGHMIA")["venue_values"] == ["80"]


def test_the_venue_query_is_local_read_only_and_passes_rc_through(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"], seen["timeout"] = cmd, kw["timeout"]
        return subprocess.CompletedProcess(cmd, seen.get("rc", 0), VENUE, "boom\nmore")

    monkeypatch.setattr(cap.subprocess, "run", run)
    assert cap.gmk_venue(date(2026, 10, 2)) == (0, VENUE, "boom")
    cmd = seen["cmd"]
    assert cmd[:2] == ["docker", "exec"] and "ssh" not in cmd and "-X" in cmd
    assert cmd[cmd.index("-e") + 1] == "PGOPTIONS=-c default_transaction_read_only=on"
    sql = cmd[-1].lower()
    assert sql.startswith("select ") and "-26oct02-" in sql
    assert not any(w in sql for w in ("insert", "update", "delete", "create", "drop", "alter"))
    assert seen["timeout"] == 60
    seen["rc"] = 1
    assert cap.gmk_venue(date(2026, 10, 2))[0] == 1


# ── sticky stops ────────────────────────────────────────────────────────────────────────


def test_stopped_refuses_at_the_top_even_with_nothing_to_do(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    (tmp_path / "STOPPED").write_text("x\n")
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == 22


@pytest.mark.parametrize("status", [429, 403, 503, 302, 204])
def test_any_non_200_with_a_valid_body_stops_writes_stopped_and_blocks_the_next_run(
    tmp_path, status
):
    f = Fake(bad={3: (status, _cli())})
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == 3
    assert f"HTTP {status}" in (tmp_path / "STOPPED").read_text()
    assert len(list((tmp_path / "cli").rglob("*.gz"))) == 2
    assert f.trips[-1][0] == f.clock.t  # the final tripwire check still ran
    with pytest.raises(cap.Stop):
        _daily(tmp_path, f)
    assert len(f.urls) == 3


@pytest.mark.parametrize(
    ("n", "body"),
    [
        (1, json.dumps({"results": []}).encode()),
        (1, json.dumps({"results": [{"valid": "2026-10-02"}]}).encode()),
        (21, b"station,valid,metar\n"),  # header only
        (21, b"station,valid,metar\nMDW,not-a-time,KMDW x\n"),
        (
            22,
            json.dumps(
                {"data": [{"entered": "2026-10-03T08:24:00Z", "pil": "", "product_id": "x"}]}
            ).encode(),
        ),
    ],
)
def test_an_invalid_body_stops_and_is_not_stored(tmp_path, n, body):
    f = Fake(bad={n: (200, body)})
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == n
    assert "invalid body" in (tmp_path / "STOPPED").read_text()
    assert (
        len(list(tmp_path.rglob("*.gz")))
        + len(list((tmp_path / "metar").glob("*.csv")) if (tmp_path / "metar").exists() else [])
        == n - 1
    )


@pytest.mark.parametrize(
    "exc", [TimeoutError(), http.client.IncompleteRead(b"x"), ConnectionResetError()]
)
def test_a_network_error_stops_with_4(tmp_path, exc):
    f = Fake(bad={2: exc})
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 4 and len(f.urls) == 2 and not (tmp_path / "STOPPED").exists()


def test_a_second_concurrent_run_is_refused_by_the_lock(tmp_path):
    with open(tmp_path / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        f = Fake()
        with pytest.raises(cap.Stop) as e:
            _daily(tmp_path, f)
    assert e.value.code == 6 and f.urls == []


# ── the IEM-only opener ─────────────────────────────────────────────────────────────────


def test_only_https_on_the_iem_host_is_dispatched():
    cap.check_iem("https://mesonet.agron.iastate.edu/json/cli.py?station=KMDW&year=2026")
    for url in (
        "https://api.weather.gov/stations/KMDW/observations/latest",
        "http://mesonet.agron.iastate.edu/json/cli.py",
        "https://mesonet.agron.iastate.edu.evil.example/x",
        "https://api.elections.kalshi.com/trade-api/v2/markets",
    ):
        with pytest.raises(cap.Stop):
            cap.check_iem(url)
    assert (cap.IEM_SCHEME, cap.IEM_HOST) == ("https", "mesonet.agron.iastate.edu")


def test_the_opener_uses_no_proxy_even_when_the_env_sets_one_and_follows_no_redirect(
    monkeypatch,
):
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    for opener in (cap.make_opener(), cap._OPENER):
        assert not [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        redirect = urllib.request.HTTPRedirectHandler
        assert [type(h) for h in opener.handlers if isinstance(h, redirect)] == [cap._NoRedirect]
    plain = urllib.request.build_opener()  # control: the default opener WOULD proxy
    assert [h for h in plain.handlers if isinstance(h, urllib.request.ProxyHandler)]


@pytest.mark.enable_socket
def test_a_real_302_is_returned_as_a_status_and_never_followed(monkeypatch):
    hits: list[str] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(302)
            self.send_header(
                "Location", "https://api.weather.gov/stations/KMDW/observations/latest"
            )
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        host = f"127.0.0.1:{srv.server_address[1]}"
        monkeypatch.setattr(cap, "IEM_SCHEME", "http")
        monkeypatch.setattr(cap, "IEM_HOST", host)
        status, _ = cap.fetch_url(f"http://{host}/json/cli.py")
    finally:
        srv.shutdown()
    assert status == 302 and hits == ["/json/cli.py"]


# ── the tripwire ────────────────────────────────────────────────────────────────────────


def test_tripwire_firing_before_the_first_request_stops_it(tmp_path):
    f = Fake(fire_after=0)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and f.urls == [] and (tmp_path / "STOPPED").exists()


def test_tripwire_is_rechecked_every_6_requests(tmp_path):
    f = Fake(fire_after=6)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == 6


def test_the_check_after_the_last_request_can_stop_the_run(tmp_path):
    f = Fake(fire_after=22)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == 22 and (tmp_path / "STOPPED").exists()
    assert not (tmp_path / "state.json").exists()


@pytest.mark.parametrize(
    "row",
    [None, {UNITS[0]: (0, 0, 0), UNITS[1]: (5, 0, 0)}, {UNITS[0]: (5, 0, 0)}],
)
def test_a_blind_tripwire_stops_with_5_and_writes_no_stopped(tmp_path, row):
    f = Fake(trip_rows=row)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 5 and f.urls == [] and not (tmp_path / "STOPPED").exists()


def test_a_hit_in_either_book_or_either_column_fires():
    for row in (
        {UNITS[0]: (5, 0, 1), UNITS[1]: (5, 0, 0)},
        {UNITS[0]: (5, 0, 0), UNITS[1]: (5, 1, 0)},
    ):
        f = Fake(trip_rows=row)
        r = _runner(Path("/nonexistent"), f)
        r.stopped = lambda reason: None
        with pytest.raises(cap.Stop) as e:
            r.check_trip(NOW)
        assert e.value.code == 3


def _entries(*ages_min, msg="ok"):
    return [(cap._us(NOW - timedelta(minutes=a)), msg) for a in ages_min]


@pytest.mark.parametrize(("age", "blind"), [(29.99, False), (30.01, True), (None, True)])
def test_the_positive_control_looks_back_30_minutes_from_both_sides(
    monkeypatch, tmp_path, age, blind
):
    entries = [] if age is None else _entries(age)  # None: journalctl rc 0 and NO line at all
    monkeypatch.setattr(cap, "journal_json", lambda unit, since: entries)
    f = Fake()
    r = cap.Runner(
        tmp_path,
        fetch=f.fetch,
        trip=cap.gmk_tripwire,
        sleep=f.sleep,
        out=lambda s: None,
        now=lambda: NOW,
    )
    if blind:
        with pytest.raises(cap.Stop) as e:
            r.check_trip(NOW - timedelta(minutes=2))  # a mid-run window of 2 min
        assert e.value.code == 5
    else:
        r.check_trip(NOW - timedelta(minutes=2))
        assert r.trip_state == "clean"


def test_gmk_tripwire_counts_errors_only_in_the_counting_window(monkeypatch):
    seen: list[tuple[str, datetime]] = []

    def journal(unit, since):
        seen.append((unit, since))
        return _entries(50, 10, msg="IEM fallback failed for KMDW/2026-10-02")[:1] + _entries(5)

    monkeypatch.setattr(cap, "journal_json", journal)
    row = cap.gmk_tripwire(NOW - timedelta(minutes=20), NOW - timedelta(minutes=60))
    assert row == {UNITS[0]: (2, 0, 0), UNITS[1]: (2, 0, 0)}  # the 50-min-old failure is outside
    assert [u for u, _ in seen] == UNITS and all(s == NOW - timedelta(minutes=60) for _, s in seen)


def test_book_errors_counts_every_nws_failure_but_a_404():
    lines = [
        "IEM fallback failed for KMDW/2026-10-02",
        "NWS fetch failed for chicago/2026-10-02: ",  # httpx ReadTimeout: an EMPTY message
        "NWS fetch failed for denver/2026-10-02: Client error '429 Too Many Requests' for url 'x'",
        "NWS fetch failed for miami/2026-10-02: Server error '503 Service Unavailable' for url 'x'",
        "NWS fetch failed for nyc/2026-10-02: Client error '404 Not Found' for url 'x'",
        "NWS fetch failed for la/2026-10-02: trace=a1f404b",  # 404 inside a word: still counted
        "NWS fetch failed for sf/2026-10-02: trace=404abc",  # 404 starting a word: still counted
        "METAR fetch failed for la (KLAX): 503",  # api.weather.gov, PR-C's tripwire, not this one
    ]
    assert cap.book_errors(lines) == (1, 5)
    assert cap.book_errors([]) == (0, 0)


@pytest.mark.enable_socket
def test_a_real_httpx_read_timeout_prints_an_empty_message_and_still_counts():
    import asyncio

    import httpx

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    async def go():
        async with httpx.AsyncClient(timeout=0.3) as c:
            try:
                await c.get(f"http://127.0.0.1:{port}/")
            except httpx.ReadTimeout as exc:
                return exc
        return None

    try:
        exc = asyncio.run(go())
    finally:
        srv.close()
    assert isinstance(exc, httpx.ReadTimeout)
    line = f"NWS fetch failed for chicago/2026-10-02: {exc}"  # the book's logger format
    assert cap.book_errors([line]) == (0, 1)


def test_journal_json_reads_the_user_journal_in_utc_and_fails_closed(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"], seen["timeout"] = cmd, kw["timeout"]
        return subprocess.CompletedProcess(cmd, seen.get("rc", 0), seen.get("out", ""), "")

    monkeypatch.setattr(cap.subprocess, "run", run)
    seen["out"] = json.dumps({"__REALTIME_TIMESTAMP": "5", "MESSAGE": [72, 105]}) + "\n"
    assert cap.journal_json("sibyl-paper-weather", NOW) == [(5, "Hi")]
    cmd = seen["cmd"]
    assert cmd[:4] == ["journalctl", "--user", "-u", "sibyl-paper-weather"] and "ssh" not in cmd
    assert cmd[cmd.index("--since") + 1] == "2026-10-03 17:30:00 UTC" and "json" in cmd
    assert seen["timeout"] == 30
    seen["out"] = "{bad json\n"
    assert cap.journal_json("u", NOW) is None
    seen["rc"], seen["out"] = 1, ""
    assert cap.journal_json("u", NOW) is None


def test_the_precheck_window_is_the_watermark_capped_at_26h(tmp_path):
    assert cap.precheck_since(tmp_path, NOW) == NOW - timedelta(hours=6)
    (tmp_path / "state.json").write_text(
        json.dumps({"last_end": (NOW - timedelta(hours=2)).isoformat()})
    )
    assert cap.precheck_since(tmp_path, NOW) == NOW - timedelta(hours=2)
    (tmp_path / "state.json").write_text(
        json.dumps({"last_end": (NOW - timedelta(hours=30)).isoformat()})
    )
    assert cap.precheck_since(tmp_path, NOW) == NOW - timedelta(hours=26)
    assert (cap.PRECHECK_FIRST, cap.PRECHECK_CAP, cap.CONTROL_LOOKBACK) == (
        timedelta(hours=6), timedelta(hours=26), timedelta(minutes=30),
    )  # fmt: skip


# ── pacing, exclusive create, exit codes ────────────────────────────────────────────────


def test_the_interval_floor_is_exactly_10_seconds(tmp_path):
    with pytest.raises(ValueError):
        _runner(tmp_path, Fake(), min_interval=9.99)
    _runner(tmp_path, Fake(), min_interval=10.0)
    assert cap.MIN_INTERVAL_S == 10.0


def test_put_exclusive_never_overwrites(tmp_path):
    p = tmp_path / "a" / "x.tsv"
    assert cap.put_exclusive(p, b"first") is True
    assert cap.put_exclusive(p, b"second") is False
    assert p.read_bytes() == b"first" and list(p.parent.iterdir()) == [p]


@pytest.mark.parametrize("code", [3, 4, 5, 6])
def test_main_maps_each_stop_to_its_exit_code(monkeypatch, tmp_path, code):
    def boom(r):
        raise cap.Stop(code, "x")

    monkeypatch.setattr(cap, "run_daily", boom)
    assert cap.main(["--root", str(tmp_path), "daily"]) == code
    monkeypatch.setattr(cap, "run_daily", lambda r: [])
    assert cap.main(["--root", str(tmp_path), "daily"]) == 0


# ── the units (deploy) ──────────────────────────────────────────────────────────────────


def _unit(name):
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str  # type: ignore[assignment,method-assign]
    cp.read(_REPO / "deploy" / "systemd-user" / name)
    return cp


def test_the_units_are_oneshot_timer_activated_and_not_persistent():
    svc, tmr = _unit("sibyl-v4-forward-capture.service"), _unit("sibyl-v4-forward-capture.timer")
    assert svc["Service"]["Type"] == "oneshot" and not svc.has_section("Install")
    assert svc["Service"]["ExecStart"].endswith("scripts/weather_v4_capture.py daily")
    assert int(svc["Service"]["TimeoutStartSec"]) >= 4320  # the computed worst case
    assert tmr["Timer"]["Persistent"] == "false"
    assert tmr["Install"]["WantedBy"] == "timers.target"


@pytest.mark.parametrize("day", [date(2026, 10, 5), date(2026, 12, 7)])  # EDT, EST
def test_the_timer_fires_after_readiness_in_both_dst_states(day):
    spec = _unit("sibyl-v4-forward-capture.timer")["Timer"]["OnCalendar"]
    assert spec.startswith("*-*-* ") and spec.endswith(" America/New_York")
    hh, mm, ss = (int(x) for x in spec.split()[1].split(":"))
    fire = datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=ZoneInfo("America/New_York"))
    assert fire.astimezone(UTC) >= cap.ready_at(day - timedelta(days=1))
