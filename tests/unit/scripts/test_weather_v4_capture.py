"""The gmk forward capture (#2445, #2472 round 1): readiness, acquisition vs derivation, the
sticky stops, the IEM-only opener, the blind-aware tripwire, the read-only venue query, and the
units. No network beyond a localhost socket, no gmk, no real journal."""

from __future__ import annotations

import calendar
import configparser
import contextlib
import fcntl
import gzip
import http.client
import http.server
import importlib.util
import io
import json
import socket
import subprocess
import sys
import threading
import urllib.error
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
    # VENUE is a read from before the rules column (4 fields): the venue-vs-CLI check cannot
    # read either settled event's geometry, so it records both as unreadable and the day is
    # not clean (every other field as before).
    assert summary == [
        "v4-forward SUMMARY day=2026-10-02 acquired=yes clean=no missing=[] cli=20/20 "
        "metar=20/20 label_gaps=[] venue=OK(2: CHI,MIA) venue_ne_cli=['KXHIGHCHI'] "
        "venue_value_unparsed=[] venue_label_bounds_unknown=[] venue_label_mismatch=[] "
        "cli_morning_issuances_gt1=['KXHIGHMIA'] requests=22 tripwire=clean "
        "venue_cli_checked=2 venue_cli_disagree=[] venue_cli_e4_exempt=[] "
        'venue_cli_unreadable=[{"date":"2026-10-02","series":"KXHIGHCHI",'
        '"tickers":["KXHIGHCHI-26OCT02-B79.5"]},{"date":"2026-10-02","series":"KXHIGHMIA",'
        '"tickers":["KXHIGHMIA-26OCT02-B79.5"]}] venue_cli_incomplete=[]'
    ]
    assert len((tmp_path / "manifest.jsonl").read_text().splitlines()) == 22
    assert json.loads((tmp_path / "state.json").read_text())["last_end"] == NOW.isoformat()


def test_an_acquired_day_is_not_refetched_but_is_rederived(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    (tmp_path / "daily" / "2026-10-02.json").write_text("{not json")  # unparseable: rebuildable
    f.clock.t = NOW + timedelta(hours=1)  # a later run: distinct stamps, same window
    _, done, calls = _daily(tmp_path, f)
    assert done == [] and len(f.urls) == 22 and calls == [date(2026, 10, 2)]  # venue re-read (S2)
    assert _station(tmp_path, "KXHIGHCHI")["cli_high"] == 80


def test_a_label_gap_is_reported_and_never_refetched(tmp_path):
    f = Fake(cli=_cli(high="M"))
    lines: list[str] = []
    _daily(tmp_path, f, lines.append)
    assert "label_gaps=['KXHIGHAUS'" in next(ln for ln in lines if "SUMMARY day=" in ln)
    f.clock.t = NOW + timedelta(hours=1)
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
        {"valid": "2026-10-02", "high": 82, "high_time": "3 PM", "product": "P-COR"},
        {"valid": "2026-10-03", "high": 75, "high_time": "1 PM", "product": "Q"},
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
    assert "sts=2026-10-02T04%3A00Z" in url and "ets=2026-10-04T09%3A01Z" in url  # ±60 min, +1 min
    assert sum("afos" in u for u in f.urls) == 2 and len(f.urls) == 23


def test_a_day_aged_out_unacquired_is_reported(tmp_path):
    f = Fake()
    f.clock.t = datetime(2026, 10, 14, 17, 30, tzinfo=UTC)
    lines: list[str] = []
    _daily(tmp_path, f, lines.append)
    assert (
        "v4-forward SUMMARY gap day=2026-10-03 aged out of the window unacquired "
        "missing=['cli', 'metar', 'afos']"
    ) in lines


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
    assert "venue=ERR(rc=1: psql: connection refused)" in s and "acquired=yes" in s
    assert not (tmp_path / "venue").exists()
    f.clock.t = NOW + timedelta(hours=1)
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
    # the rules text rides along, its separators and line breaks made spaces (5 fields a row)
    assert "translate(coalesce(venue_rules_primary,''), e'|\\n\\r', '   ')" in sql


# ── a venue value that is not a number (KXHIGHLAX-26OCT22, real rows) ───────────────────

_LABEL_ROWS = json.loads(
    (_REPO / "tests/unit/research/weather_v4/fixtures/kxhighlax_26oct22_label.json").read_text(
        "utf-8"
    )
)["venue_determination_rows"]


def _lax_venue(yes_rules: str | None = None) -> str:
    """The capture's read of the real 12 rows (latest per ticker), moved from 26OCT22 to the
    harness's day 26OCT02 (the ticker's date token only; every other field verbatim)."""
    latest: dict[str, dict] = {}
    for r in sorted(_LABEL_ROWS, key=lambda r: r["fetched_at"]):
        latest[r["venue_ticker"].replace("-26OCT22-", "-26OCT02-")] = r
    out = ""
    for t, r in sorted(latest.items()):
        rules = r["venue_rules_primary"]
        if yes_rules is not None and r["venue_result"] == "yes":
            rules = yes_rules
        out += (f"{t}|{r['venue_status']}|{r['venue_result']}|"
                f"{r['venue_expiration_value']}|{rules}\n")  # fmt: skip
    return out


def _summary(lines: list[str]) -> str:
    (line,) = [ln for ln in lines if ln.startswith("v4-forward SUMMARY day=")]
    return line


@pytest.mark.parametrize(
    ("high", "ne", "clean"),
    [(70, "[]", "yes"), (71, "[]", "yes"), (72, "['KXHIGHLAX']", "no")],  # 72: venue != CLI
)
def test_the_real_label_no_longer_crashes_and_is_read_as_its_interval(tmp_path, high, ne, clean):
    f = Fake(cli=_cli(high=high))
    lines: list[str] = []
    _, done, _ = _daily(tmp_path, f, lines.append, venue=lambda d: (0, _lax_venue(), ""))
    assert done == [date(2026, 10, 2)]
    s = _summary(lines)
    assert f"acquired=yes clean={clean} " in s and f"venue_ne_cli={ne} " in s
    assert ("venue_cli_disagree=[] " in s) is (clean == "yes") and "venue_cli_checked=1 " in s
    assert "venue_value_unparsed=[] venue_label_bounds_unknown=[] venue_label_mismatch=[] " in s
    lax = _station(tmp_path, "KXHIGHLAX")
    assert (lax["venue_values"], lax["venue_yes_bounds"]) == (["70° to 71°"], [[70, 71]])


def test_an_unparsed_value_is_recorded_the_run_continues_and_the_day_is_not_clean(tmp_path):
    f = Fake()
    lines: list[str] = []
    venue = VENUE + "KXHIGHNY-26OCT02-T71|finalized|yes|72° or above|is greater than 71°\n"
    _, done, _ = _daily(tmp_path, f, lines.append, venue=lambda d: (0, venue, ""))
    assert done == [date(2026, 10, 2)]
    s = _summary(lines)
    assert "acquired=yes clean=no " in s
    assert "venue_value_unparsed=[('KXHIGHNY', '72° or above')] " in s
    assert "venue_label_bounds_unknown=[] venue_label_mismatch=[] " in s
    assert "venue_ne_cli=['KXHIGHCHI'] " in s  # the other series are still compared
    assert not (tmp_path / "STOPPED").exists()


def test_a_label_its_own_yes_rung_contradicts_refuses_after_every_days_summary(tmp_path):
    f = Fake(cli=_cli(high=71))
    lines: list[str] = []
    bad = _lax_venue(yes_rules="is between 68-69° fahrenheit")
    with pytest.raises(cap.Refused) as exc:
        _daily(tmp_path, f, lines.append, venue=lambda d: (0, bad, ""))
    assert exc.value.code == cap.REFUSE_EXIT == 8
    s = _summary(lines)  # the day's line was written before the refusal
    assert "clean=no " in s and "venue_ne_cli=[] " in s  # a mismatched label is never compared
    assert "venue_label_mismatch=[('KXHIGHLAX', '70° to 71°', [[68, 69]])] " in s
    assert "2026-10-02 ('KXHIGHLAX', '70° to 71°', [[68, 69]])" in str(exc.value)
    assert not (tmp_path / "STOPPED").exists()


def test_a_label_with_no_yes_rung_read_is_bounds_unknown_and_the_run_goes_on(tmp_path):
    """tau's fold 1: the venue read that would carry the YES rung's rules failed (here the only
    file is from before the rules column, 4 fields), so there is nothing to check the label
    against. That is not a contradiction: exit 0, the day not clean, the label not compared."""
    f = Fake(cli=_cli(high=80))
    lines: list[str] = []
    old = "".join("|".join(ln.split("|")[:4]) + "\n" for ln in _lax_venue().splitlines())
    _, done, _ = _daily(tmp_path, f, lines.append, venue=lambda d: (0, old, ""))
    assert done == [date(2026, 10, 2)]
    s = _summary(lines)
    assert "acquired=yes clean=no " in s and "venue_ne_cli=[] " in s  # 80 is not compared
    assert "venue_label_bounds_unknown=[('KXHIGHLAX', '70° to 71°')] " in s
    assert "venue_label_mismatch=[] " in s
    assert _station(tmp_path, "KXHIGHLAX")["venue_yes_bounds"] == []
    assert not (tmp_path / "STOPPED").exists()


def test_a_failed_venue_read_keeps_the_label_unknown_never_refused(tmp_path):
    """The run's venue query fails (rc 1) and no earlier file exists: no values, no bounds."""
    f = Fake()
    lines: list[str] = []
    _daily(tmp_path, f, lines.append, venue=lambda d: (1, "", "psql: down"))
    s = _summary(lines)
    assert "venue=ERR(rc=1: psql: down)" in s and "venue_label_mismatch=[] " in s


def test_main_says_refused_and_exits_8_on_a_label_mismatch(tmp_path, monkeypatch, capsys):
    def refuse(r):
        raise cap.Refused("venue_label_mismatch ['x']")

    monkeypatch.setattr(cap, "run_daily", refuse)
    assert cap.main(["--root", str(tmp_path), "daily"]) == 8
    assert "v4-forward REFUSED (8): venue_label_mismatch ['x']" in capsys.readouterr().out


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
        (
            1,
            json.dumps(
                {"results": [{"valid": "2026-10-02", "high": 80, "high_time": "x"}]}
            ).encode(),
        ),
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


def _serve(handler_cls):
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.mark.enable_socket
def test_a_real_302_is_returned_as_a_status_and_never_followed(monkeypatch):
    # Inert by construction: the Location is a SECOND LOCAL server, never a public host, so even
    # a regression that followed redirects could not leave the box (#2472 R2 T1).
    hits: dict[str, list[str]] = {"first": [], "second": []}

    def handler(name, location=None):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                hits[name].append(self.path)
                self.send_response(302 if location else 200)
                if location:
                    self.send_header("Location", location)
                self.end_headers()

            def log_message(self, *a):
                pass

        return H

    second = _serve(handler("second"))
    target = f"http://127.0.0.1:{second.server_address[1]}/followed"
    first = _serve(handler("first", target))
    try:
        host = f"127.0.0.1:{first.server_address[1]}"
        monkeypatch.setattr(cap, "IEM_SCHEME", "http")
        monkeypatch.setattr(cap, "IEM_HOST", host)
        status, _ = cap.fetch_url(f"http://{host}/json/cli.py")
    finally:
        first.shutdown()
        second.shutdown()
    assert status == 302 and hits == {"first": ["/json/cli.py"], "second": []}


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


def test_a_sticky_hit_in_either_book_fires():  # the skip column: the 2026-10-06 section
    for row in (
        {UNITS[0]: (5, 1, 0), UNITS[1]: (5, 0, 0)},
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


def test_book_errors_sorts_every_counted_line_and_ignores_a_404():
    lines = [
        "IEM fallback failed for KMDW/2026-10-02",
        "NWS fetch failed for chicago/2026-10-02: ",  # httpx ReadTimeout: an EMPTY message
        "NWS fetch failed for denver/2026-10-02: Client error '429 Too Many Requests' for url 'x'",
        "NWS fetch failed for miami/2026-10-02: Server error '503 Service Unavailable' for url 'x'",
        "NWS fetch failed for nyc/2026-10-02: Client error '404 Not Found' for url 'x'",
        "NWS fetch failed for la/2026-10-02: trace=a1f404b",  # an unknown cause: sticky
        "NWS fetch failed for sf/2026-10-02: trace=404abc",  # an unknown cause: sticky
        "METAR fetch failed for la (KLAX): 503",  # api.weather.gov, PR-C's tripwire, not this one
    ]
    # plain text has no logger, so nothing here can SKIP (round 1, C2): the IEM fallback, the
    # empty timeout, the 429, the 503, la and sf are sticky; the 404 is ignored
    assert cap.book_errors(lines) == (6, 0)
    assert cap.book_errors([]) == (0, 0)


@pytest.mark.enable_socket
def test_a_real_httpx_read_timeout_prints_an_empty_message_and_skips():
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
    event = f"NWS fetch failed for chicago/2026-10-02: {exc}"  # the book's logger format
    line = json.dumps({"event": event, "logger": cap.NWS_LOGGER, "level": "warning"})
    assert cap.book_errors([line]) == (0, 1) and cap.book_class(line) == "skip"
    assert cap.book_class(event) == "sticky"  # the same text with no logger never skips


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


# ═══ round 2 (#2472 ADJUDICATION_R2) ════════════════════════════════════════════════════

T0_US = calendar.timegm((2026, 10, 3, 17, 30, 0, 0, 0, 0)) * 1_000_000  # not via cap._us


def test_t0_us_is_now():
    assert datetime.fromtimestamp(T0_US / 1_000_000, tz=UTC) == NOW


def _run(tmp_path, f, t, **kw):
    f.clock.t = t
    return _daily(tmp_path, f, **kw)


# R1 ── the venue part waits for a decided value ─────────────────────────────────────────


@pytest.mark.parametrize(
    "tsv",
    [
        "KXHIGHMIA-26OCT02-B79.5|active||\n",
        "KXHIGHMIA-26OCT02-B79.5|finalized|no|\n",  # decided, but no value yet
        "KXHIGHMIA-26OCT02-B79.5|finalized|no|80\nKXHIGHNY-26OCT02-B70.5|closed||\n",  # NY not decided
        "",
    ],
)
def test_an_undecided_venue_is_re_read_every_run_without_iem(tmp_path, tsv):
    f = Fake()
    lines: list[str] = []
    _, _, calls = _daily(tmp_path, f, lines.append, venue=lambda d: (0, tsv, ""))
    assert "venue" not in cap.Raw(tmp_path, lambda s: None).parts(
        date(2026, 10, 2)
    )  # not a part (S2)
    s = next(ln for ln in lines if "SUMMARY day=" in ln)
    assert "acquired=yes" in s and ("venue=PENDING(" in s or "venue=NONE" in s)
    lines2: list[str] = []
    _, _, calls2 = _run(tmp_path, f, NOW + timedelta(hours=1), out=lines2.append)
    assert calls2 == [date(2026, 10, 2)] and len(f.urls) == 22  # re-read, 0 IEM
    assert "venue=OK(2: CHI,MIA)" in next(ln for ln in lines2 if "SUMMARY day=" in ln)


def test_a_venue_timeout_is_never_stored(tmp_path):
    f = Fake()
    lines: list[str] = []
    _daily(tmp_path, f, lines.append, venue=lambda d: (None, "", "TimeoutExpired"))
    assert not (tmp_path / "venue").exists()
    assert "venue=ERR(rc=None: TimeoutExpired)" in next(ln for ln in lines if "SUMMARY day=" in ln)


# R2 ── derivation honours each day's readiness; the latest eligible METAR wins ──────────


def _put_metar(root, span, ts, f_tenths, hhmm="18:53"):
    p = root / "metar" / f"{span}.{ts}.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(
        f"{s.iem_id},2026-10-02 {hhmm},{s.icao} 02{hhmm.replace(':', '')}Z 27/10 RMK AO2 T0{f_tenths:03d}0100\n"
        for s in cap.STATIONS
    )
    p.write_text("station,valid,metar\n" + rows)


def test_derive_ignores_a_pre_readiness_metar_and_takes_the_latest_eligible(tmp_path):
    f = Fake()
    _daily(tmp_path, f)  # its own METAR: 26.7 C = 80 F, stamped 20261003T173000Z
    _put_metar(
        tmp_path, "2026-10-02_2026-10-02", "20261003T165959Z", 400, "20:53"
    )  # pre-readiness, own key
    cap.derive(tmp_path, [date(2026, 10, 2)], lambda s: None)
    assert _station(tmp_path, "KXHIGHCHI")["metar_max_f_round"] == 80
    _put_metar(
        tmp_path, "2026-10-01_2026-10-02", "20261004T000000Z", 300
    )  # latest stamp, FIRST by name: 86 F
    cap.derive(tmp_path, [date(2026, 10, 2)], lambda s: None)
    assert _station(tmp_path, "KXHIGHCHI")["metar_max_f_round"] == 86
    _put_metar(
        tmp_path, "2026-10-02_2026-10-02", "20261003T180000Z", 350
    )  # eligible but EARLIER than the 86 file
    cap.derive(tmp_path, [date(2026, 10, 2)], lambda s: None)
    assert _station(tmp_path, "KXHIGHCHI")["metar_max_f_round"] == 86  # by stamp, not by name order


def test_each_day_reads_only_metar_files_after_its_own_readiness(tmp_path):
    # a 10-03T18:00Z file is ready for 10-02 but NOT for 10-03; it holds a hot 10-03 reading
    (tmp_path / "metar").mkdir()

    def put(name, valid, tenths):
        rows = "".join(
            f"{s.iem_id},{valid},{s.icao} 031853Z 27/10 RMK AO2 T0{tenths:03d}0100\n"
            for s in cap.STATIONS
        )
        (tmp_path / "metar" / name).write_text("station,valid,metar\n" + rows)

    put("2026-10-02_2026-10-03.20261003T180000Z.csv", "2026-10-03 19:53", 400)  # 40.0 C
    put("2026-10-03_2026-10-03.20261004T173000Z.csv", "2026-10-03 18:53", 270)  # 27.0 C
    cap.derive(tmp_path, [date(2026, 10, 2), date(2026, 10, 3)], lambda s: None)
    assert _station(tmp_path, "KXHIGHCHI", "2026-10-03")["metar_max_f_round"] == 81


def test_each_day_reads_only_snapshots_after_its_own_readiness(tmp_path):
    # window 10-02..10-03: a 10-03T18:00Z snapshot is ready for 10-02 but NOT for 10-03
    def snap(ts, rows):
        d = tmp_path / "cli" / ts
        d.mkdir(parents=True)
        body = json.dumps({"results": rows}).encode()
        for s in cap.STATIONS:
            (d / f"{s.icao}_2026.json.gz").write_bytes(gzip.compress(body))

    row = lambda day, high, prod: {"valid": day, "high": high, "high_time": "x", "product": prod}  # noqa: E731
    snap("20261003T180000Z", [row("2026-10-02", 80, "F2"), row("2026-10-03", 70, "PRELIM")])
    snap("20261004T173000Z", [row("2026-10-02", 80, "F2"), row("2026-10-03", 75, "F3")])
    cap.derive(tmp_path, [date(2026, 10, 2), date(2026, 10, 3)], lambda s: None)
    d3 = _station(tmp_path, "KXHIGHCHI", "2026-10-03")
    assert d3["cli_high"] == 75 and d3["cli_history"] == [["20261004T173000Z", 75, "F3"]]
    assert _station(tmp_path, "KXHIGHCHI")["cli_history"] == [["20261003T180000Z", 80, "F2"]]


def test_cli_history_skips_a_snapshot_from_before_the_days_readiness(tmp_path):
    early = tmp_path / "cli" / "20261003T120000Z"
    early.mkdir(parents=True)
    for s in cap.STATIONS:
        (early / f"{s.icao}_2026.json.gz").write_bytes(
            gzip.compress(_cli(high=77, product="PRELIM"))
        )
    _daily(tmp_path, Fake())
    chi = _station(tmp_path, "KXHIGHCHI")
    assert chi["cli_high"] == 80 and chi["cli_history"] == [["20261003T173000Z", 80, "P"]]


# R3 ── stamps come from the post-lock now ───────────────────────────────────────────────


def test_a_run_straddling_17z_stamps_its_files_after_the_lock(tmp_path):
    f = Fake()
    f.clock.t = datetime(2026, 10, 3, 16, 59, 50, tzinfo=UTC)
    r = _runner(tmp_path, f)  # started before readiness
    f.clock.t = datetime(2026, 10, 3, 17, 0, 10, tzinfo=UTC)
    cap.run_daily(r, lambda d: (0, VENUE, ""))
    assert len(f.urls) == 22
    assert all(cap.Raw(tmp_path, lambda s: None).parts(date(2026, 10, 2)).values())
    assert (tmp_path / "cli" / "20261003T170010Z").is_dir()


# R4 ── a non-200 whose body cannot be read still stops and writes STOPPED ──────────────


class _Resp:
    def __init__(self, url, status=200, body=b"x"):
        self._url, self.status, self._body = url, status, body

    def geturl(self):
        return self._url

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Opener:
    def __init__(self, result):
        self.result, self.calls = result, []

    def open(self, req, timeout):
        self.calls.append((req.full_url, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class _BadBody(io.BytesIO):
    def read(self, *a):
        raise http.client.IncompleteRead(b"")


def test_a_429_with_an_unreadable_body_keeps_its_status_and_writes_stopped(monkeypatch, tmp_path):
    url = "https://mesonet.agron.iastate.edu/json/cli.py?station=KAUS&year=2026"
    err = urllib.error.HTTPError(url, 429, "Too Many", {}, _BadBody())
    monkeypatch.setattr(cap, "_OPENER", _Opener(err))
    assert cap.fetch_url(url) == (429, b"")
    f = Fake()
    r = _runner(tmp_path, f)
    r.fetch = cap.fetch_url
    with pytest.raises(cap.Stop) as e:
        cap.run_daily(r, lambda d: (0, VENUE, ""))
    assert e.value.code == 3 and "HTTP 429 " + url in (tmp_path / "STOPPED").read_text()


def test_a_long_error_body_is_read_bounded(monkeypatch):
    url = "https://mesonet.agron.iastate.edu/x"
    err = urllib.error.HTTPError(url, 503, "x", {}, io.BytesIO(b"a" * 10_000))
    monkeypatch.setattr(cap, "_OPENER", _Opener(err))
    status, body = cap.fetch_url(url)
    assert status == 503 and len(body) == cap.ERROR_BODY_MAX == 2048


# T4 ── drive fetch_url: both host checks and the timeout ───────────────────────────────


def test_fetch_url_refuses_before_dispatch_and_on_the_response_url(monkeypatch):
    op = _Opener(_Resp("https://mesonet.agron.iastate.edu/json/cli.py"))
    monkeypatch.setattr(cap, "_OPENER", op)
    with pytest.raises(cap.Stop):
        cap.fetch_url("https://api.weather.gov/stations/KMDW/observations/latest")
    assert op.calls == []  # refused BEFORE dispatch
    assert cap.fetch_url("https://mesonet.agron.iastate.edu/json/cli.py") == (200, b"x")
    assert (
        op.calls == [("https://mesonet.agron.iastate.edu/json/cli.py", 60)] and cap.URLOPEN_S == 60
    )
    monkeypatch.setattr(cap, "_OPENER", _Opener(_Resp("https://evil.example/json/cli.py")))
    with pytest.raises(cap.Stop):
        cap.fetch_url("https://mesonet.agron.iastate.edu/json/cli.py")  # refused on geturl()


# R5 ── the watermark ─────────────────────────────────────────────────────────────────────


def test_the_watermark_is_the_start_of_the_final_check(tmp_path):
    f = Fake()
    real = f.trip
    began: list[datetime] = []

    def slow_trip(count_since, control_since):
        began.append(f.clock.t)
        out = real(count_since, control_since)
        f.clock.t += timedelta(minutes=2)  # each journal read takes time
        return out

    f.trip = slow_trip
    _daily(tmp_path, f)
    last_end = json.loads((tmp_path / "state.json").read_text())["last_end"]
    assert last_end == began[-1].isoformat() and began[-1] < f.clock.t  # the START, not the end


@pytest.mark.parametrize(
    "last_end",
    [
        "2026-10-03T12:00:00",
        "2026-10-04T12:00:00+00:00",
        "not a time",
        None,
    ],  # naive, future, junk, absent
)
def test_an_unusable_watermark_on_an_existing_root_checks_26h_and_logs(tmp_path, last_end):
    (tmp_path / "manifest.jsonl").write_text("{}\n")
    state = {} if last_end is None else {"last_end": last_end}
    (tmp_path / "state.json").write_text(json.dumps(state))
    lines: list[str] = []
    assert cap.precheck_since(tmp_path, NOW, lines.append) == NOW - timedelta(hours=26)
    assert any("no usable watermark" in ln for ln in lines)


def test_a_brand_new_root_checks_6h(tmp_path):
    assert cap.precheck_since(tmp_path, NOW, lambda s: None) == NOW - timedelta(hours=6)


# R6 ── STOPPED is re-checked after the lock ─────────────────────────────────────────────


def test_stopped_written_while_waiting_for_the_lock_stops_the_run(monkeypatch, tmp_path):
    real = cap.single_instance

    @contextlib.contextmanager
    def racing(root):
        with real(root):
            (root / "STOPPED").write_text("written by the run that just released the lock\n")
            yield

    monkeypatch.setattr(cap, "single_instance", racing)
    f = Fake()
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and f.urls == [] and f.trips == []  # nothing after the lock ran


# R7 ── validators cover every key derive reads, and accept the real IEM bytes ──────────


_FIXTURES = _REPO / "tests" / "unit" / "research" / "weather_v4" / "fixtures"


def fixture_text(name):
    """A committed real-bytes fixture with its '#' provenance header removed."""
    lines = (_FIXTURES / name).read_text().splitlines(keepends=True)
    return "".join(ln for ln in lines if not ln.startswith("#"))


def test_the_validators_accept_real_iem_bytes():
    assert cap.check_cli(fixture_text("iem_cli_KMIA_2026_trim.json").encode()) is None
    assert cap.check_metar(fixture_text("iem_metar_MDW_20260715.csv").encode()) is None
    assert cap.check_metar(fixture_text("iem_metar_PHL_NYC_20260709.csv").encode()) is None
    assert cap.check_afos(fixture_text("iem_afos_CLI_20260830.json").encode()) is None


@pytest.mark.parametrize(
    ("check", "body"),
    [
        (
            cap.check_cli,
            b'{"results": [{"valid": "2026-10-02", "high": 80, "high_time": "x"}]}',
        ),  # no product
        (cap.check_cli, b'{"results": {}}'),
        (cap.check_metar, b"station,valid,metar\nMDW,2026-10-02 18:53\n"),  # a short row
        (cap.check_metar, b"station,valid,metar\nMDW,2026-10-02 18:53,\n"),  # no report
        (cap.check_metar, b"station,valid,metar\n,2026-10-02 18:53,KMDW x\n"),  # no station
        (cap.check_metar, b"station,valid,metar\nMDW,2026-10-02 18:53,a,b\n"),  # 4 fields
        (
            cap.check_afos,
            b'{"data": [{"entered": "2026-10-03T08:24:00", "pil": "CLIMIA", "product_id": "x"}]}',
        ),
    ],
)
def test_the_validators_refuse_what_derive_cannot_read(check, body):
    assert check(body) is not None


def test_a_metar_row_with_the_wrong_field_count_is_named():
    assert (
        cap.check_metar(b"station,valid,metar\nMDW,2026-10-02 18:53\n")
        == "METAR row has 2 fields, not 3"
    )
    assert (
        cap.check_metar(b"station,valid,metar\nMDW,2026-10-02 18:53,a,b\n")
        == "METAR row has 4 fields, not 3"
    )


def test_an_empty_cli_year_is_a_label_gap_not_a_stop(tmp_path):
    f = Fake(cli=json.dumps({"results": []}).encode())
    lines: list[str] = []
    _daily(tmp_path, f, lines.append)
    s = next(ln for ln in lines if "SUMMARY day=" in ln)
    assert "acquired=yes" in s and "cli=0/20" in s and not (tmp_path / "STOPPED").exists()


# R8 ── stray names are skipped and logged ────────────────────────────────────────────────


def test_stray_names_are_skipped_and_logged_not_a_crash(tmp_path):
    for p in (
        "cli/notastamp/x",
        "metar/garbage.csv",
        "afos/x.json.gz",
        "venue/2026-13-40.20261003T173000Z.tsv",
    ):
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text("x")
    lines: list[str] = []
    _daily(tmp_path, Fake(), lines.append)
    stray = [ln for ln in lines if "stray name" in ln]
    for name in ("notastamp", "garbage.csv", "afos/x.json.gz", "2026-13-40"):
        assert any(name in ln for ln in stray), name


# R10 ── every aged-out day is reported ───────────────────────────────────────────────────


def test_every_day_that_aged_out_unacquired_is_reported(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"win0": "2026-10-02"}))
    lines: list[str] = []
    _run(tmp_path, Fake(), datetime(2026, 10, 20, 17, 30, tzinfo=UTC), out=lines.append)
    gaps = [ln for ln in lines if "SUMMARY gap day=" in ln]
    assert [g.split("day=")[1][:10] for g in gaps] == [f"2026-10-{d:02d}" for d in range(2, 10)]
    assert json.loads((tmp_path / "state.json").read_text())["win0"] == "2026-10-10"


def test_a_first_run_ages_out_from_first_day(tmp_path):
    lines: list[str] = []
    _run(tmp_path, Fake(), datetime(2026, 10, 13, 17, 30, tzinfo=UTC), out=lines.append)
    assert [ln for ln in lines if "SUMMARY gap day=" in ln] == [
        "v4-forward SUMMARY gap day=2026-10-02 aged out of the window unacquired "
        "missing=['cli', 'metar', 'afos']"
    ]


# R12 ── the run deadline ─────────────────────────────────────────────────────────────────


def test_the_run_deadline_stops_cleanly_and_still_checks_and_records(tmp_path):
    f = Fake()
    r = _runner(tmp_path, f)
    calls = {"n": 0}
    real = f.fetch

    def slow(url):
        calls["n"] += 1
        if calls["n"] == 3:
            f.clock.mono += cap.TIMEOUT_START_S  # the third request took forever
        return real(url)

    r.fetch = slow
    with pytest.raises(cap.Stop) as e:
        cap.run_daily(r, lambda d: (0, VENUE, ""))
    assert e.value.code == 4 and "deadline" in str(e.value) and len(f.urls) == 3
    assert "last_end" in json.loads((tmp_path / "state.json").read_text())  # the final check ran
    assert (cap.TIMEOUT_START_S, cap.DEADLINE_MARGIN_S) == (4800, 300)


# R13 ── the positive control is always the last 30 minutes ──────────────────────────────


def test_the_control_window_is_the_last_30_minutes_whatever_the_count_window(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    count, control = f.trips[0]
    assert count == NOW - timedelta(hours=6) and control == NOW - timedelta(minutes=30)
    assert all(c == NOW for c, _ in f.trips[1:])  # mid and final checks count since the run start


@pytest.mark.parametrize(("age_s", "blind"), [(1800, False), (1801, True)])
def test_the_control_includes_a_line_exactly_30_minutes_old(monkeypatch, tmp_path, age_s, blind):
    entries = [(T0_US - age_s * 1_000_000, "ok")]
    monkeypatch.setattr(cap, "journal_json", lambda unit, since: entries)
    r = cap.Runner(
        tmp_path, fetch=Fake().fetch, trip=cap.gmk_tripwire, out=lambda s: None, now=lambda: NOW
    )
    if blind:
        with pytest.raises(cap.Stop):
            r.check_trip(NOW - timedelta(hours=26))  # a 26 h count window cannot rescue it
    else:
        assert r.check_trip(NOW - timedelta(hours=26)) == NOW


# exit-code precedence ──────────────────────────────────────────────────────────────────


def test_the_first_stop_decides_the_exit_code_but_a_final_hit_still_writes_stopped(tmp_path):
    f = Fake(bad={2: TimeoutError()}, fire_after=2)
    f.fire_after = None
    seen = {"n": 0}
    real = f.trip

    def trip(count_since, control_since):
        seen["n"] += 1
        if seen["n"] == 2:  # the final check
            return {UNITS[0]: (9, 1, 0), UNITS[1]: (9, 0, 0)}
        return real(count_since, control_since)

    f.trip = trip
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 4 and "tripwire" in (tmp_path / "STOPPED").read_text()


# T3 ── book errors produce non-zero columns; 403 counts, 404 does not ───────────────────


def test_an_in_window_book_error_produces_non_zero_columns(monkeypatch):
    entries = [
        (T0_US - 60_000_000, "IEM fallback failed for KMDW/2026-10-02"),
        (
            T0_US - 50_000_000,
            "NWS fetch failed for den/2026-10-02: Client error '403 Forbidden' for url 'x'",
        ),
        (
            T0_US - 40_000_000,
            "NWS fetch failed for nyc/2026-10-02: Client error '404 Not Found' for url 'x'",
        ),
        (T0_US - 30_000_000, "ok"),
    ]
    monkeypatch.setattr(cap, "journal_json", lambda unit, since: entries)
    row = cap.gmk_tripwire(NOW - timedelta(minutes=5), NOW - timedelta(minutes=30))
    assert row == {UNITS[0]: (4, 2, 0), UNITS[1]: (4, 2, 0)}  # the IEM fallback and the 403


def test_a_404_is_excluded_only_through_httpx_status_phrase():
    assert cap.book_errors(["NWS fetch failed for x/2026-10-02: trace=x404"]) == (1, 0)
    assert cap.book_errors(["NWS fetch failed for x/2026-10-02: trace=404x"]) == (1, 0)
    assert cap.book_errors(["NWS fetch failed for x/2026-10-02: 404"]) == (1, 0)  # was exempt
    line = "NWS fetch failed for x/2026-10-02: Client error '404 Not Found' for url 'x'"
    assert cap.book_errors([line]) == (0, 0)


# T5 pins ────────────────────────────────────────────────────────────────────────────────


def test_the_lock_is_exclusive_even_against_a_shared_holder(tmp_path):
    with open(tmp_path / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with pytest.raises(cap.Stop) as e:
            _daily(tmp_path, Fake())
    assert e.value.code == 6


def test_stopped_is_checked_before_every_request(tmp_path):
    f = Fake()
    real = f.fetch

    def fetch(url):
        out = real(url)
        (tmp_path / "STOPPED").write_text("another run stopped\n")
        return out

    f.fetch = fetch
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == 1


@pytest.mark.parametrize("delta_s", [0, -1])
def test_acquisition_needs_every_part_fetched_at_or_after_readiness(tmp_path, delta_s):
    ts = cap.stamp(datetime(2026, 10, 3, 17, 0, tzinfo=UTC) + timedelta(seconds=delta_s))
    snap = tmp_path / "cli" / ts
    snap.mkdir(parents=True)
    for s in cap.STATIONS:
        (snap / f"{s.icao}_2026.json.gz").write_bytes(gzip.compress(_cli()))
    (tmp_path / "metar").mkdir()
    (tmp_path / "metar" / f"2026-10-02_2026-10-02.{ts}.csv").write_bytes(METAR)
    (tmp_path / "afos").mkdir()
    (tmp_path / "afos" / f"2026-10-03.{ts}.json.gz").write_bytes(gzip.compress(AFOS))
    (tmp_path / "venue").mkdir()
    (tmp_path / "venue" / f"2026-10-02.{ts}.tsv").write_text(VENUE)
    parts = cap.Raw(tmp_path, lambda s: None).parts(date(2026, 10, 2))
    assert parts == dict.fromkeys(
        cap.PARTS, delta_s == 0
    )  # exactly at readiness: in; a second before: out


@pytest.mark.parametrize(("span", "covers"), [("2026-10-01_2026-10-01", False), ("2026-10-03_2026-10-04", False),
                                              ("2026-10-02_2026-10-02", True), ("2026-10-01_2026-10-03", True)])  # fmt: skip
def test_metar_coverage_is_inclusive_at_both_ends(tmp_path, span, covers):
    (tmp_path / "metar").mkdir()
    (tmp_path / "metar" / f"{span}.20261003T173000Z.csv").write_bytes(METAR)
    assert cap.Raw(tmp_path, lambda s: None).parts(date(2026, 10, 2))["metar"] is covers


def test_derive_takes_the_latest_eligible_afos_and_venue(tmp_path):
    _daily(tmp_path, Fake())
    later = json.dumps(
        {"data": [{"entered": "2026-10-03T08:24:00Z", "pil": "CLIMIA", "product_id": "ONLY"}]}
    )
    (tmp_path / "afos" / "2026-10-03.20261004T000000Z.json.gz").write_bytes(
        gzip.compress(later.encode())
    )
    (tmp_path / "venue" / "2026-10-02.20261003T120000Z.tsv").write_text(
        "KXHIGHMIA-26OCT02-B79.5|finalized|no|99\n"
    )  # pre-readiness
    cap.derive(tmp_path, [date(2026, 10, 2)], lambda s: None)
    mia = _station(tmp_path, "KXHIGHMIA")
    assert mia["cli_morning_issuances"] == {"count": 1, "ids": ["ONLY"]} and mia[
        "venue_values"
    ] == ["80"]


def test_put_atomic_replaces_whole_and_leaves_no_temp(tmp_path):
    p = tmp_path / "d" / "x.json"
    cap.put_atomic(p, "first")
    cap.put_atomic(p, "second")
    assert p.read_text() == "second" and list(p.parent.iterdir()) == [p]


def test_a_partial_metar_day_is_a_label_gap_and_still_acquired(tmp_path):
    some = b"station,valid,metar\n" + b"".join(
        f"{s.iem_id},2026-10-02 18:53,{s.icao} 021853Z 27/10 RMK AO2 T02670100\n".encode()
        for s in cap.STATIONS[1:]
    )
    f = Fake()
    f.metar = some
    lines: list[str] = []
    real = f.fetch
    f.fetch = lambda url: (200, some) if "asos.py" in url else real(url)
    _daily(tmp_path, f, lines.append)
    s = next(ln for ln in lines if "SUMMARY day=" in ln)
    assert "acquired=yes" in s and "metar=19/20" in s and "KXHIGHAUS" in s.split("label_gaps=")[1]


def test_a_10_day_catch_up_makes_31_requests(tmp_path):
    f = Fake()
    _run(tmp_path, f, datetime(2026, 10, 12, 17, 30, tzinfo=UTC))
    assert len(f.urls) == 31 and sum("afos" in u for u in f.urls) == 10


def test_a_new_year_catch_up_makes_51_requests_in_two_year_files(monkeypatch, tmp_path):
    monkeypatch.setattr(cap, "FIRST_DAY", date(2026, 12, 20))
    f = Fake()
    _run(tmp_path, f, datetime(2027, 1, 5, 17, 30, tzinfo=UTC))  # window 12-26 .. 01-04
    assert len(f.urls) == 51
    names = sorted(p.name for p in (tmp_path / "cli" / "20270105T173000Z").iterdir())
    assert len(names) == 40 and {n.split("_")[1] for n in names} == {"2026.json.gz", "2027.json.gz"}


def test_the_unit_has_no_restart_and_its_timeout_equals_the_deadline_constant():
    svc = _unit("sibyl-v4-forward-capture.service")["Service"]
    assert "Restart" not in svc and int(svc["TimeoutStartSec"]) == cap.TIMEOUT_START_S
    assert "SuccessExitStatus" not in svc  # exit 7 (a skip) must show as a failed unit


# ═══ round 3 (#2472 ADJUDICATION_R3) ════════════════════════════════════════════════════


def test_a_stamp_shaped_bad_dir_and_a_stamp_named_file_under_cli_are_stray(tmp_path):
    (tmp_path / "cli" / "20261399T000000Z").mkdir(parents=True)  # stamp-shaped, not a time
    (tmp_path / "cli" / "20261003T120000Z").write_text("a file, not a snapshot dir")
    lines: list[str] = []
    _daily(tmp_path, Fake(), lines.append)
    stray = [ln for ln in lines if "stray name" in ln]
    assert any("20261399T000000Z" in ln for ln in stray) and any(
        "cli/20261003T120000Z" in ln for ln in stray
    )


@pytest.mark.parametrize(
    ("tsv", "err", "token"),
    [
        (VENUE, None, "OK(2: CHI,MIA)"),
        (
            "KXHIGHMIA-26OCT02-B79.5|finalized|no|80\nKXHIGHNY-26OCT02-B70.5|active||\n",
            None,
            "PENDING(1: MIA)",
        ),
        ("KXHIGHNY-26OCT02-B70.5|active||\n", None, "PENDING(0)"),
        ("", None, "NONE"),
        (None, None, "NONE"),
        (VENUE, "ERR(rc=1: x)", "ERR(rc=1: x)"),
    ],
)
def test_the_venue_summary_tokens_are_exact(tsv, err, token):
    assert cap.venue_state(tsv, date(2026, 10, 2), err) == token


def test_the_venue_is_re_read_every_run_and_kept_only_on_a_change(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    _run(tmp_path, f, NOW + timedelta(hours=1))  # the same answer: no new file
    assert len(list((tmp_path / "venue").iterdir())) == 1
    _run(
        tmp_path, f, NOW + timedelta(hours=2), venue=lambda d: (0, VENUE.replace("|80", "|79"), "")
    )
    assert len(list((tmp_path / "venue").iterdir())) == 2
    assert _station(tmp_path, "KXHIGHMIA")["venue_values"] == ["79", "80"]  # the union only grows


def test_two_eligible_venue_files_give_the_union_of_decided_values(tmp_path):
    (tmp_path / "venue").mkdir()
    (tmp_path / "venue" / "2026-10-02.20261003T180000Z.tsv").write_text(
        "KXHIGHMIA-26OCT02-B79.5|finalized|no|80\n"
    )
    (tmp_path / "venue" / "2026-10-02.20261003T190000Z.tsv").write_text(
        "KXHIGHMIA-26OCT02-B79.5|finalized|no|81\n"
    )
    cap.derive(tmp_path, [date(2026, 10, 2)], lambda s: None)
    assert _station(tmp_path, "KXHIGHMIA")["venue_values"] == ["80", "81"]


def test_derive_with_only_pre_readiness_afos_and_venue_files_has_neither(tmp_path):
    (tmp_path / "afos").mkdir()
    (tmp_path / "afos" / "2026-10-03.20261003T165959Z.json.gz").write_bytes(gzip.compress(AFOS))
    (tmp_path / "venue").mkdir()
    (tmp_path / "venue" / "2026-10-02.20261003T165959Z.tsv").write_text(VENUE)
    cap.derive(tmp_path, [date(2026, 10, 2)], lambda s: None)
    mia = _station(tmp_path, "KXHIGHMIA")
    assert mia["cli_morning_issuances"] is None and mia["venue_values"] is None


@pytest.mark.parametrize(("elapsed", "stops"), [(4500.0, False), (4500.001, True)])
def test_the_deadline_boundary_is_exactly_timeout_minus_margin(tmp_path, elapsed, stops):
    f = Fake()
    r = _runner(tmp_path, f)
    f.clock.mono = r.t0 + elapsed
    r.last = None  # no pacing wait: the comparison alone decides
    if stops:
        with pytest.raises(cap.Stop) as e:
            r.get(
                "https://mesonet.agron.iastate.edu/json/cli.py",
                tmp_path / "x.json.gz",
                cap.check_cli,
                gz=True,
            )
        assert e.value.code == 4 and f.urls == []
    else:
        r.get(
            "https://mesonet.agron.iastate.edu/json/cli.py",
            tmp_path / "x.json.gz",
            cap.check_cli,
            gz=True,
        )
        assert len(f.urls) == 1


def test_the_deadline_is_checked_after_the_pacing_wait(tmp_path):
    f = Fake()
    r = _runner(tmp_path, f)
    f.clock.mono = r.t0 + 4495.0
    r.last = f.clock.mono  # a request just went: the 10 s pacing wait crosses the deadline
    with pytest.raises(cap.Stop) as e:
        r.get(
            "https://mesonet.agron.iastate.edu/json/cli.py",
            tmp_path / "x.json.gz",
            cap.check_cli,
            gz=True,
        )
    assert e.value.code == 4 and f.urls == []


class _BadRead:
    def read(self, *a):
        raise http.client.IncompleteRead(b"")


def test_a_206_with_an_unreadable_body_keeps_its_status(monkeypatch):
    resp = _Resp("https://mesonet.agron.iastate.edu/x", status=206)
    resp.read = _BadRead().read
    monkeypatch.setattr(cap, "_OPENER", _Opener(resp))
    assert cap.fetch_url("https://mesonet.agron.iastate.edu/x") == (206, b"")


def test_an_oversized_2xx_body_is_read_bounded_and_excerpted_into_stopped(monkeypatch, tmp_path):
    body = b"Z" * 10_000
    resp = _Resp("https://mesonet.agron.iastate.edu/x", status=206)
    resp.read = io.BytesIO(body).read
    monkeypatch.setattr(cap, "_OPENER", _Opener(resp))
    status, got = cap.fetch_url("https://mesonet.agron.iastate.edu/x")
    assert status == 206 and got == body[:2048]
    f = Fake(bad={1: (206, got)})
    with pytest.raises(cap.Stop):
        _daily(tmp_path, f)
    assert f"body={got[:200]!r}" in (tmp_path / "STOPPED").read_text()


@pytest.mark.parametrize(
    "artifact",
    ["manifest.jsonl", "cli", "metar", "afos", "venue", "daily", "STOPPED", "state.json"],
)
def test_any_capture_artifact_makes_a_root_existing(tmp_path, artifact):
    (tmp_path / artifact).mkdir() if "." not in artifact and artifact != "STOPPED" else (
        tmp_path / artifact
    ).write_text("x")
    lines: list[str] = []
    assert cap.precheck_since(tmp_path, NOW, lines.append) == NOW - timedelta(hours=26)
    assert any("no usable watermark" in ln for ln in lines)


def test_the_metar_window_is_padded_so_a_pt_24h_group_after_midnight_is_kept(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    url = next(u for u in f.urls if "asos.py" in u)
    assert (
        "sts=2026-10-02T04%3A00Z" in url and "ets=2026-10-03T09%3A01Z" in url
    )  # end + 60 inclusive
    p = next((tmp_path / "metar").iterdir())  # one single-day file
    p2 = p.with_name("2026-10-02_2026-10-02.20261003T180000Z.csv")
    p2.write_text(
        p.read_text() + "LAX,2026-10-03 08:59,KLAX 030859Z 18/12 RMK AO2 403100150 T01800120\n"
    )
    cap.derive(tmp_path, [date(2026, 10, 2)], lambda s: None)
    assert (
        _station(tmp_path, "KXHIGHLAX")["metar_t24_max_f_round"] == 88
    )  # 31.0 C, 59 min after 08:00Z


def test_check_metar_turns_a_csv_error_into_a_reason():
    huge = (
        b"station,valid,metar\nMDW,2026-10-02 18:53," + b"x" * 200_000 + b"\n"
    )  # over the field limit
    assert cap.check_metar(huge) is not None


def test_mid_and_final_checks_count_since_the_run_start_with_a_moving_clock(tmp_path):
    f = Fake()
    at_call: list[datetime] = []
    real_fetch, real_trip = f.fetch, f.trip

    def fetch(url):
        f.clock.t += timedelta(seconds=7)  # the wall clock moves during the run
        return real_fetch(url)

    def trip(count_since, control_since):
        at_call.append(f.clock.t)
        return real_trip(count_since, control_since)

    f.fetch, f.trip = fetch, trip
    _daily(tmp_path, f)
    assert len(f.trips) == 5
    for (count, control), now in zip(f.trips[1:], at_call[1:], strict=True):
        assert count == NOW and control == now - timedelta(minutes=30) and now > NOW


@pytest.mark.parametrize("key", ["valid", "high", "high_time", "product"])
def test_each_cli_key_is_required_on_its_own(key):
    row = {"valid": "2026-10-02", "high": 80, "high_time": "2 PM", "product": "P"}
    del row[key]
    assert cap.check_cli(json.dumps({"results": [row]}).encode()) is not None


def test_a_bad_metar_date_name_and_a_stray_in_a_snapshot_are_skipped(tmp_path):
    (tmp_path / "metar").mkdir()
    (tmp_path / "metar" / "2026-13-40_2026-13-40.20261003T173000Z.csv").write_bytes(METAR)
    lines: list[str] = []
    f = Fake()
    _daily(tmp_path, f, lines.append)
    snap = next((tmp_path / "cli").iterdir())
    (snap / "junk.txt").write_text("x")
    lines2: list[str] = []
    raw = cap.Raw(tmp_path, lines2.append)
    assert raw.parts(date(2026, 10, 2))["cli"] is True  # still 20 station files
    assert any("2026-13-40" in ln for ln in lines) and any("junk.txt" in ln for ln in lines2)


def test_the_counting_window_includes_its_lower_bound(monkeypatch):
    entries = [(T0_US - 300_000_000, "IEM fallback failed for KMDW/2026-10-02"), (T0_US, "ok")]
    monkeypatch.setattr(cap, "journal_json", lambda unit, since: entries)
    row = cap.gmk_tripwire(NOW - timedelta(minutes=5), NOW - timedelta(minutes=30))
    assert row[UNITS[0]] == (2, 1, 0)  # an error exactly at count_since counts


def test_a_failed_publish_leaves_the_old_join_intact(monkeypatch, tmp_path):
    p = tmp_path / "daily" / "x.json"
    cap.put_atomic(p, "old")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(cap.os, "replace", boom)
    with pytest.raises(OSError):
        cap.put_atomic(p, "new")
    assert p.read_text() == "old" and list(p.parent.iterdir()) == [p]


def test_exit_5_from_a_mid_check_and_a_final_hit_still_writes_stopped(tmp_path):
    f = Fake()
    calls = {"n": 0}

    def trip(count_since, control_since):
        calls["n"] += 1
        if calls["n"] == 2:  # the mid check after 6 requests: blind
            return None
        if calls["n"] == 3:  # the final check: a hit
            return {UNITS[0]: (9, 1, 0), UNITS[1]: (9, 0, 0)}
        return {u: (9, 0, 0) for u in UNITS}

    f.trip = trip
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert (
        e.value.code == 5 and len(f.urls) == 6 and "tripwire" in (tmp_path / "STOPPED").read_text()
    )


# ═══ round 4 polish (#2472, tau: MERGEABLE with folds) ══════════════════════════════════


def test_a_later_empty_read_never_erases_a_decided_value_but_the_token_follows_it(tmp_path):
    f = Fake()
    _daily(tmp_path, f)  # MIA 80, CHI 81.00: both decided
    later = "KXHIGHMIA-26OCT02-B79.5|finalized|no|\nKXHIGHCHI-26OCT02-B79.5|finalized|yes|81.00\n"
    lines: list[str] = []
    _run(tmp_path, f, NOW + timedelta(hours=1), out=lines.append, venue=lambda d: (0, later, ""))
    assert _station(tmp_path, "KXHIGHMIA")["venue_values"] == ["80"]  # the union keeps it
    s = next(ln for ln in lines if "SUMMARY day=" in ln)
    assert "venue=PENDING(1: CHI)" in s  # the newest read: MIA undecided there


def test_a_two_day_window_ignores_an_afos_list_from_before_the_later_days_readiness(tmp_path):
    (tmp_path / "afos").mkdir()
    (tmp_path / "afos" / "2026-10-04.20261004T120000Z.json.gz").write_bytes(gzip.compress(AFOS))
    cap.derive(tmp_path, [date(2026, 10, 2), date(2026, 10, 3)], lambda s: None)
    assert _station(tmp_path, "KXHIGHMIA", "2026-10-03")["cli_morning_issuances"] is None


def test_a_failed_temp_write_leaves_the_old_join_intact(monkeypatch, tmp_path):
    p = tmp_path / "daily" / "x.json"
    cap.put_atomic(p, "old")
    real = Path.write_text

    def boom(self, *a, **k):
        if self.name.endswith(".tmp"):
            real(self, "partial")  # the temp file exists, half-written, when the disk fills
            raise OSError("disk full")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", boom)
    with pytest.raises(OSError):
        cap.put_atomic(p, "new")
    assert p.read_text() == "old" and list(p.parent.iterdir()) == [p]


# ═══ the gentler stop-check (tau, operator-approved 2026-10-06) ═════════════════════════
# A book's NWS timeout or 5xx SKIPS the run (exit 7, no STOPPED, the watermark advances);
# an IEM fallback failure, a 403/429, any other 4xx, the settler's cause-less line and any
# unknown shape stay a sticky STOPPED.

_NWS_LOGGER = "sibyl.domains.weather.data.nws_fetcher"
#: Today's four lines, VERBATIM from the books' journals (MESSAGE, -o json, read 2026-10-06).
TODAY_1006 = [
    '{"event": "NWS fetch failed for LAX/2026-10-05: ", "logger": "sibyl.domains.weather.data.nws_fetcher", "level": "warning", "timestamp": "2026-10-06T12:01:26.254809Z"}',  # noqa: E501
    '{"event": "NWS fetch failed for DEN/2026-10-05: ", "logger": "sibyl.domains.weather.data.nws_fetcher", "level": "warning", "timestamp": "2026-10-06T13:00:18.166713Z"}',  # noqa: E501
    '{"event": "NWS fetch failed for DEN/2026-10-05: ", "logger": "sibyl.domains.weather.data.nws_fetcher", "level": "warning", "timestamp": "2026-10-06T13:00:23.258808Z"}',  # noqa: E501
    '{"event": "NWS fetch failed for LAX/2026-10-05: ", "logger": "sibyl.domains.weather.data.nws_fetcher", "level": "warning", "timestamp": "2026-10-06T13:00:33.282823Z"}',  # noqa: E501
]
_URL = "https://api.weather.gov/stations/KDEN/observations?start=2026-10-04T12:00:00Z"


def _sl(event, logger=_NWS_LOGGER, **extra):
    """A book's structlog JSON line, in the shape the journal holds."""
    rec = {"event": event, "logger": logger, "level": "warning"}
    rec.update(extra, timestamp="2026-10-06T13:00:23.258808Z")
    return json.dumps(rec)


def _nws(cause):
    return _sl(f"NWS fetch failed for DEN/2026-10-05: {cause}")


def _status(code, phrase, kind=None):
    kind = kind or ("Server error" if code >= 500 else "Client error")
    more = f"https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/{code}"
    return _nws(f"{kind} '{code} {phrase}' for url '{_URL}'\nFor more information check: {more}")


@pytest.mark.parametrize(
    ("line", "cls"),
    [
        (TODAY_1006[0], "skip"),  # httpx ReadTimeout: an EMPTY text
        (_nws("timed out"), "skip"),
        (_nws("The read operation timed out"), "skip"),
        (_status(500, "Internal Server Error"), "skip"),
        (_status(502, "Bad Gateway"), "skip"),
        (_status(503, "Service Unavailable"), "skip"),
        (_status(504, "Gateway Timeout"), "skip"),
        (_status(599, "Unknown"), "skip"),
        (_status(403, "Forbidden"), "sticky"),
        (_status(429, "Too Many Requests"), "sticky"),
        (_status(400, "Bad Request"), "sticky"),
        (_status(401, "Unauthorized"), "sticky"),
        (_status(408, "Request Timeout"), "sticky"),
        (_status(499, "Unknown"), "sticky"),
        (_status(301, "Moved Permanently", "Redirect response"), "sticky"),
        (_status(404, "Not Found"), None),
        (_nws("[Errno 111] Connection refused"), "sticky"),  # a ConnectError: maybe a block
        (_nws("All connection attempts failed"), "sticky"),
        (_nws("[Errno -3] Temporary failure in name resolution"), "sticky"),
        (_nws("Expecting value: line 1 column 1 (char 0)"), "sticky"),  # an unknown cause
        (_sl("IEM fallback failed for KDEN/2026-10-05", exception="Traceback…"), "sticky"),
        (
            _sl(
                "weather_settler: NWS fetch failed for DEN/2026-10-05",
                logger="sibyl.cli.factory",
                exception="Traceback… httpx.ReadTimeout",
            ),
            "sticky",
        ),  # the settler's line carries no inline cause
        (_sl("NWS fetch failed"), "sticky"),  # an unknown shape
        (_sl("weather_settler: NWS fetch failed for DEN/2026-10-05: "), "sticky"),  # not anchored
        (_sl("NWS fetch failed for DEN/2026-10-05: x", exception="Traceback…"), "sticky"),
        (json.dumps({"msg": "NWS fetch failed for DEN/2026-10-05: "}), "sticky"),  # no event
        ("NWS fetch failed for DEN/2026-10-05: ", "sticky"),  # plain text: no logger, no skip
        # C1: a timeout's cause is matched EXACTLY, from both sides
        (_nws("[Errno 110] Connection timed out"), "sticky"),
        (_nws("connection refused; then the read timed out"), "sticky"),
        (_nws("_ssl.c:989: The handshake operation timed out"), "sticky"),
        (_nws("Timed out"), "sticky"),
        (_nws("timed out "), "sticky"),
        (_nws(" timed out"), "sticky"),
        (_nws("The read operation timed out."), "sticky"),
        (_nws(" "), "sticky"),  # whitespace is not the empty cause
        (_nws("\t"), "sticky"),
        # C2: only nws_fetcher's lines may skip
        (_sl("NWS fetch failed for DEN/2026-10-05: ", logger="sibyl.cli.factory"), "sticky"),
        (_sl("NWS fetch failed for DEN/2026-10-05: timed out", logger="x"), "sticky"),
        (json.dumps({"event": "NWS fetch failed for DEN/2026-10-05: "}), "sticky"),  # no logger
        (_sl("NWS fetch failed for DEN/2026-10-05: ", logger=None), "sticky"),
        (json.dumps({"event": "NWS fetch failed for DEN/2026-10-05: ", "logger": 5}), "sticky"),
        (
            _sl(
                f"NWS fetch failed for DEN/2026-10-05: Server error '503 Service Unavailable' "
                f"for url '{_URL}'",
                logger="sibyl.something.else",
            ),
            "sticky",
        ),
        (
            _sl(
                f"NWS fetch failed for DEN/2026-10-05: Client error '404 Not Found' for url '{_URL}'",
                logger="sibyl.something.else",
            ),
            None,
        ),  # the 404 exemption does not depend on the producer
        # the shape, pinned at each part
        (_nws(f"upstream: Server error '503 Service Unavailable' for url '{_URL}'"), "sticky"),
        (_status(600, "Unknown"), "sticky"),
        (_sl("NWS fetch failed for DEN/X/2026-10-05: "), "sticky"),  # a city with a slash
        (_sl("NWS fetch failed for DEN/2026-1-05: "), "sticky"),  # a malformed date
        (_sl("NWS fetch failed for DEN/2026-10-05:"), "sticky"),  # no space before the cause
        (_nws("Client error '404'"), "sticky"),  # the bare phrase is not httpx's
        # C3: anything that is not a structlog object is raw text, and fails closed
        ("123", None),
        ("[1,2]", None),
        ('["NWS fetch failed for DEN/2026-10-05: "]', "sticky"),
        (json.dumps({"event": 123}), None),
        (json.dumps({"event": 123, "note": "NWS fetch failed for DEN/2026-10-05: "}), "sticky"),
        (json.dumps({"event": ["NWS fetch failed for DEN/2026-10-05: "]}), "sticky"),
        ("[" * 100000, None),  # nested too deep to parse: raw text, no marker
        ("[" * 100000 + "IEM fallback failed", "sticky"),
        (123, None),
        ("NWS fetch failed for DEN/2026-10-05: Client error '429 Too Many' for url 'x'", "sticky"),
        (_sl("Fetched 12 observations for DEN"), None),
        (_sl("METAR fetch failed for la (KLAX): 503"), None),  # PR-C's family, not this one
        ("ok", None),
    ],
)
def test_book_class_reads_the_structlog_event_and_httpx_status_phrase(line, cls):
    assert cap.book_class(line) == cls


def test_todays_four_timeouts_skip_instead_of_stopping(monkeypatch, tmp_path):
    entries = [(T0_US - (40 - i) * 1_000_000, m) for i, m in enumerate(TODAY_1006)]
    entries.append((T0_US, "ok"))
    monkeypatch.setattr(cap, "journal_json", lambda unit, since: entries)
    row = cap.gmk_tripwire(NOW - timedelta(minutes=5), NOW - timedelta(minutes=30))
    assert row == {u: (5, 0, 4) for u in UNITS}
    r = cap.Runner(
        tmp_path, fetch=Fake().fetch, trip=cap.gmk_tripwire, out=lambda s: None, now=lambda: NOW
    )
    with pytest.raises(cap.Stop) as e:
        r.check_trip(NOW - timedelta(minutes=5))
    assert e.value.code == cap.SKIP_EXIT == 7 and not (tmp_path / "STOPPED").exists()


def test_a_status_digit_outside_httpx_phrase_never_moves_the_class():
    url_404 = f"{_URL}&end=2026-10-06T12:00:00Z&x=404"
    assert cap.book_class(_nws(f"Client error '429 Too Many Requests' for url '{url_404}'")) == (
        "sticky"
    )  # the old `\b404\b` over the whole line exempted this 429
    assert (
        cap.book_class(_nws(f"Server error '503 Service Unavailable' for url '{_URL}&x=429'"))
        == "skip"
    )
    assert cap.book_class(_sl("NWS fetch failed for DEN/2026-10-05: ", pid=403, trace="429")) == (
        "skip"
    )
    assert cap.book_class(_nws("404")) == "sticky"  # a bare 404 is no longer an exemption


def test_book_errors_counts_sticky_and_skip_lines():
    lines = [*TODAY_1006, _status(503, "Service Unavailable"), _status(404, "Not Found")]
    assert cap.book_errors(lines) == (0, 5)
    assert cap.book_errors([*lines, _status(429, "Too Many Requests")]) == (1, 5)
    assert cap.book_errors([]) == (0, 0)


@pytest.mark.parametrize(
    ("row", "code", "latched"),
    [
        ({UNITS[0]: (5, 0, 2), UNITS[1]: (5, 0, 0)}, 7, False),
        ({UNITS[0]: (5, 0, 0), UNITS[1]: (5, 0, 1)}, 7, False),
        ({UNITS[0]: (5, 1, 0), UNITS[1]: (5, 0, 0)}, 3, True),
        ({UNITS[0]: (5, 0, 0), UNITS[1]: (5, 1, 0)}, 3, True),
        ({UNITS[0]: (5, 1, 3), UNITS[1]: (5, 0, 0)}, 3, True),  # sticky outranks skip
        ({UNITS[0]: (5, 0, 3), UNITS[1]: (5, 1, 0)}, 3, True),  # ... across the books too
        ({UNITS[0]: (0, 0, 3), UNITS[1]: (5, 0, 0)}, 5, False),  # blind outranks both
        ({UNITS[0]: (0, 1, 0), UNITS[1]: (5, 0, 0)}, 5, False),  # ... a sticky line included
    ],
)
def test_check_trip_precedence_is_blind_then_sticky_then_skip(tmp_path, row, code, latched):
    r = _runner(tmp_path, Fake(trip_rows=row))
    with pytest.raises(cap.Stop) as e:
        r.check_trip(NOW)
    assert e.value.code == code and (tmp_path / "STOPPED").exists() is latched


def _slow(f, rows):
    """A trip that returns ``rows[i]`` on its i-th call (the last one repeats) and takes 2 min,
    recording each check's START."""
    began: list[datetime] = []

    def trip(count_since, control_since):
        f.trips.append((count_since, control_since))
        began.append(f.clock.t)
        f.clock.t += timedelta(minutes=2)
        return rows[min(len(began), len(rows)) - 1]

    f.trip = trip
    return began


CLEAN = {u: (9, 0, 0) for u in UNITS}
SKIP = {UNITS[0]: (9, 0, 4), UNITS[1]: (9, 0, 0)}
FIRE = {UNITS[0]: (9, 1, 0), UNITS[1]: (9, 0, 0)}


def test_a_precheck_skip_sends_nothing_latches_nothing_and_advances_the_watermark(tmp_path):
    f = Fake()
    began = _slow(f, [SKIP])
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 7 and f.urls == [] and not (tmp_path / "STOPPED").exists()
    state = json.loads((tmp_path / "state.json").read_text())
    assert len(began) == 1 and state["last_end"] == began[0].isoformat()  # its START


def test_a_mid_run_skip_stops_the_requests_and_advances_to_the_last_skip(tmp_path):
    f = Fake()
    began = _slow(f, [CLEAN, SKIP])  # the precheck is clean; the check after 6 requests skips
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 7 and len(f.urls) == 6 and not (tmp_path / "STOPPED").exists()
    state = json.loads((tmp_path / "state.json").read_text())
    assert len(began) == 3 and state["last_end"] == began[2].isoformat()  # the final check's


def test_a_skip_then_a_sticky_final_check_latches_and_never_advances_past_it(tmp_path):
    f = Fake()
    began = _slow(f, [CLEAN, SKIP, FIRE])
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 7 and "tripwire" in (tmp_path / "STOPPED").read_text()
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["last_end"] == began[1].isoformat()  # the skip's start, before the hit


def test_a_skip_after_a_hit_never_moves_the_watermark_past_the_hit(tmp_path):
    f = Fake()
    _slow(f, [CLEAN, FIRE, SKIP])  # the mid check fires; an (artificial) final check skips
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and (tmp_path / "STOPPED").exists()
    assert not (tmp_path / "state.json").exists()  # last_end stays where it was: unset


def test_after_a_skip_the_next_run_counts_from_the_skip_and_decides_afresh(tmp_path):
    f = Fake()
    began = _slow(f, [SKIP])
    with pytest.raises(cap.Stop):
        _daily(tmp_path, f)
    f.clock.t += timedelta(hours=20)  # the next day's run: the condition is gone
    f2 = Fake()
    f2.clock.t = f.clock.t
    _slow(f2, [CLEAN])
    assert _daily(tmp_path, f2)[1] and f2.urls  # it proceeds
    assert f2.trips[0][0] == began[0]  # the precheck counts from the skip, not from before it
    f3 = Fake()
    f3.clock.t = NOW + timedelta(days=1)  # 10-03 is ready: the run has work again
    assert f3.clock.t > f2.clock.t
    began3 = _slow(f3, [SKIP])  # a persistent condition writes NEW lines: it keeps skipping
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f3)
    assert e.value.code == 7 and f3.urls == [] and not (tmp_path / "STOPPED").exists()
    assert json.loads((tmp_path / "state.json").read_text())["last_end"] == began3[0].isoformat()


def test_main_says_skipped_with_exit_7_and_stopped_when_a_latch_exists(
    monkeypatch, tmp_path, capsys
):
    def skip(r):
        raise cap.Skip("4 book NWS timeouts")

    monkeypatch.setattr(cap, "run_daily", skip)
    assert cap.main(["--root", str(tmp_path), "daily"]) == 7
    assert "v4-forward SKIPPED (7): 4 book NWS timeouts" in capsys.readouterr().out
    (tmp_path / "STOPPED").write_text("x tripwire\n")
    assert cap.main(["--root", str(tmp_path), "daily"]) == 7
    assert "v4-forward STOPPED (7)" in capsys.readouterr().out  # never "SKIPPED" over a latch


def test_a_byte_array_message_is_decoded_and_classified_end_to_end(monkeypatch):
    def run(cmd, **kw):
        out = "".join(
            json.dumps({"__REALTIME_TIMESTAMP": str(T0_US - 1000 + i), "MESSAGE": msg}) + "\n"
            for i, msg in enumerate([list(TODAY_1006[0].encode()), "ok"])
        )
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(cap.subprocess, "run", run)
    row = cap.gmk_tripwire(NOW - timedelta(minutes=5), NOW - timedelta(minutes=30))
    assert row == {u: (2, 0, 1) for u in UNITS}  # journald's byte-array form: still a skip


@pytest.mark.parametrize(
    ("timeout_age_min", "skips"),
    [(119.9, True), (120.1, False), (600, False)],
)
def test_a_skip_line_counts_only_in_the_last_two_hours(monkeypatch, timeout_age_min, skips):
    """2026-10-11 (operator: loosen the rule). An NWS timeout hours before the check no longer
    skips the run; one inside the last 2 h still does. Pinned at the bound from both sides."""
    timeout = _nws("")  # the async backend's empty-text timeout: a SKIP-class line
    entries = [(cap._us(NOW - timedelta(minutes=timeout_age_min)), timeout)] + _entries(5)
    monkeypatch.setattr(cap, "journal_json", lambda unit, since: entries)
    # A precheck over the 26 h window, as at 17:18Z after a morning of settler fetches.
    row = cap.gmk_tripwire(NOW - timedelta(hours=26), NOW - cap.CONTROL_LOOKBACK)
    assert all(v[2] == (1 if skips else 0) for v in row.values()), row
    assert all(v[1] == 0 for v in row.values()), row


def test_a_sticky_line_still_counts_over_the_whole_window(monkeypatch):
    """The loosening is SKIP-only: a possible block 20 h ago still fires the tripwire."""
    sticky = _sl("IEM fallback failed for KMDW/2026-10-02")
    entries = [(cap._us(NOW - timedelta(hours=20)), sticky)] + _entries(5)
    monkeypatch.setattr(cap, "journal_json", lambda unit, since: entries)
    row = cap.gmk_tripwire(NOW - timedelta(hours=26), NOW - cap.CONTROL_LOOKBACK)
    assert all(v[1] == 1 and v[2] == 0 for v in row.values()), row


# ── venue vs CLI: the standing reality-contact check in the SUMMARY (ADR-031) ──────────


def _mia_rules(phrase):
    return (
        f"If the maximum temperature recorded at Miami (CLIMIA) for Oct 2, 2026, is {phrase}° "
        "fahrenheit according to The Weather Company, then the market resolves to Yes."
    )


def _mia_ladder(venue_high=90, rules=True, status="finalized"):
    """KXHIGHMIA 2026-10-02 as the venue lists it: less than 88, 88-89 .. 96-97, greater than
    97; each leg's result from ``venue_high`` (the MIA 2026-08-29 strikes, moved to 26OCT02)."""
    legs = [("T88", "less than 88", venue_high < 88)]
    legs += [
        (f"B{a}.5", f"between {a}-{a + 1}", a <= venue_high <= a + 1) for a in range(88, 98, 2)
    ]
    legs += [("T97", "greater than 97", venue_high > 97)]
    return "".join(
        f"KXHIGHMIA-26OCT02-{sfx}|{status}|{'yes' if y else 'no'}|{venue_high}|"
        f"{_mia_rules(p) if rules else ''}\n"
        for sfx, p, y in legs
    )


_NO_VC = (" venue_cli_checked=0 venue_cli_disagree=[] venue_cli_e4_exempt=[] "
          "venue_cli_unreadable=[] venue_cli_incomplete=[]")  # fmt: skip


def _cli2(high_d2, high_d3=75):
    return json.dumps({"results": [
        {"valid": "2026-10-02", "high": high_d2, "high_time": "3 PM", "product": f"P{high_d2}"},
        {"valid": "2026-10-03", "high": high_d3, "high_time": "1 PM", "product": "Q"},
    ]}).encode()  # fmt: skip


def _two_runs(tmp_path, first, latest, venue):
    """Run 1 at NOW sees ``first`` for 10-02; run 2 a day later (10-03 still to acquire, so it
    re-fetches the CLI year) sees ``latest``: the day's cli_history holds both issuances."""
    _daily(tmp_path, Fake(cli=_cli(high=first)), venue=lambda d: (0, venue, ""))
    g = Fake(cli=_cli2(latest))
    g.clock.t = NOW + timedelta(days=1)
    lines: list[str] = []
    _, done, _ = _daily(tmp_path, g, lines.append, venue=lambda d: (0, venue, ""))
    return done, next(ln for ln in lines if ln.startswith("v4-forward SUMMARY day=2026-10-02 "))


def test_the_summary_keeps_every_old_field_and_appends_the_venue_cli_fields_last():
    j = {"day": "2026-10-02", "stations": [{"series": "S", "cli_high": 81, "metar_n": 3,
         "venue_values": ["81"], "cli_morning_issuances": None}]}  # fmt: skip
    line = cap.summary_line(j, dict.fromkeys(cap.PARTS, True), "OK(1)", 4, "clean")
    assert line == (
        "v4-forward SUMMARY day=2026-10-02 acquired=yes clean=yes missing=[] cli=1/1 "
        "metar=1/1 label_gaps=[] venue=OK(1) venue_ne_cli=[] venue_value_unparsed=[] "
        "venue_label_bounds_unknown=[] venue_label_mismatch=[] cli_morning_issuances_gt1=[] "
        "requests=4 tripwire=clean" + _NO_VC
    )


def test_a_venue_that_agrees_with_the_cli_is_checked_and_clean(tmp_path):
    lines: list[str] = []
    _, done, _ = _daily(tmp_path, Fake(cli=_cli(high=90)), lines.append,
                        venue=lambda d: (0, _mia_ladder(90), ""))  # fmt: skip
    s = _summary(lines)
    assert done == [date(2026, 10, 2)] and " clean=yes " in s
    assert s.endswith(
        " venue_cli_checked=1 venue_cli_disagree=[] venue_cli_e4_exempt=[] venue_cli_unreadable=[]"
        " venue_cli_incomplete=[]"
    )


def test_a_disagreement_makes_the_day_not_clean_and_never_changes_the_exit_code(
    tmp_path, monkeypatch, capsys
):
    f = Fake(cli=_cli(high=92))
    real = cap.run_daily
    monkeypatch.setattr(
        cap,
        "run_daily",
        lambda r: real(_runner(tmp_path, f, r.out), lambda d: (0, _mia_ladder(90), "")),
    )
    assert cap.main(["--root", str(tmp_path), "daily"]) == 0
    out = capsys.readouterr().out
    s = next(ln for ln in out.splitlines() if ln.startswith("v4-forward SUMMARY day="))
    assert " acquired=yes clean=no " in s and "venue_cli_checked=1 " in s
    assert s.endswith(
        ' venue_cli_disagree=[{"cli_high_first":92,"cli_high_latest":92,'
        '"cli_yes":["KXHIGHMIA-26OCT02-B92.5"],"date":"2026-10-02","series":"KXHIGHMIA",'
        '"venue_yes":["KXHIGHMIA-26OCT02-B90.5"]}] venue_cli_e4_exempt=[] venue_cli_unreadable=[]'
        " venue_cli_incomplete=[]"
    )
    assert "done: 1 day(s) worked" in out and not (tmp_path / "STOPPED").exists()


def test_the_mia_08_29_shape_90_then_85_venue_on_90_is_e4_exempt_and_clean(tmp_path):
    done, s = _two_runs(tmp_path, 90, 85, _mia_ladder(90))
    assert done == [date(2026, 10, 3)] and " clean=yes " in s
    assert s.endswith(
        ' venue_cli_checked=1 venue_cli_disagree=[] venue_cli_e4_exempt=[{"cli_high_first":90,'
        '"cli_high_latest":85,"cli_yes":["KXHIGHMIA-26OCT02-T88"],"date":"2026-10-02",'
        '"series":"KXHIGHMIA","venue_yes":["KXHIGHMIA-26OCT02-B90.5"]}] venue_cli_unreadable=[]'
        " venue_cli_incomplete=[]"
    )
    assert [h[1] for h in _station(tmp_path, "KXHIGHMIA")["cli_history"]] == [90, 85]


def test_e4_with_the_venue_on_neither_issuance_is_a_disagreement(tmp_path):
    done, s = _two_runs(tmp_path, 92, 85, _mia_ladder(90))
    assert " clean=no " in s and "venue_cli_e4_exempt=[] " in s
    assert '"cli_high_first":92,"cli_high_latest":85' in s


def test_no_checkable_event_is_checked_0_and_stays_clean(tmp_path):
    lines: list[str] = []
    open_ = _mia_ladder(90, status="active").replace("|yes|", "||").replace("|no|", "||")
    _daily(tmp_path, Fake(cli=_cli(high=90)), lines.append, venue=lambda d: (0, open_, ""))
    s = _summary(lines)
    assert " clean=yes " in s and s.endswith(_NO_VC)


def test_unreadable_rules_are_recorded_and_the_day_is_not_clean(tmp_path):
    lines: list[str] = []
    bad = _mia_ladder(90).replace("between 92-93°", "between 92 and 93°")
    _, done, _ = _daily(tmp_path, Fake(cli=_cli(high=50)), lines.append,
                        venue=lambda d: (0, bad, ""))  # fmt: skip
    s = _summary(lines)
    assert done == [date(2026, 10, 2)] and " clean=no " in s and "venue_cli_disagree=[] " in s
    assert s.endswith(
        ' venue_cli_unreadable=[{"date":"2026-10-02","series":"KXHIGHMIA",'
        '"tickers":["KXHIGHMIA-26OCT02-B92.5"]}] venue_cli_incomplete=[]'
    )


def test_a_crash_inside_the_check_is_recorded_never_raised(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise KeyError("x")

    monkeypatch.setattr(cap.fw, "venue_cli_check", boom)
    lines: list[str] = []
    _, done, _ = _daily(tmp_path, Fake(cli=_cli(high=90)), lines.append,
                        venue=lambda d: (0, _mia_ladder(90), ""))  # fmt: skip
    s = _summary(lines)
    assert done == [date(2026, 10, 2)] and " clean=no " in s
    assert s.endswith('venue_cli_checked=0 venue_cli_disagree=[] venue_cli_e4_exempt=[] '
                      'venue_cli_unreadable=[{"error":"KeyError"}] venue_cli_incomplete=[]')  # fmt: skip
