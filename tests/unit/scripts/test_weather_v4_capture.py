"""The gmk forward capture: the pacing floor, the self-check tripwire, every stop, the AFOS
re-issue flag, the read-only venue query, and append-only storage (no network, no gmk)."""

from __future__ import annotations

import gzip
import importlib.util
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "weather_v4_capture.py"
_spec = importlib.util.spec_from_file_location("weather_v4_capture", _PATH)
cap = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_capture"] = cap
_spec.loader.exec_module(cap)

NOW = datetime(2026, 10, 3, 17, 0, tzinfo=UTC)
CLEAN = "sibyl-paper-weather 0 0 | sibyl-paper-weather-ensemble 0 0"
CLI = json.dumps(
    {"results": [{"valid": "2026-10-02", "high": 80, "high_time": "2 PM", "product": "P"}]}
).encode()
METAR = b"station,valid,metar\n" + b"".join(
    f"{s.iem_id},2026-10-02 18:53,{s.icao} 021853Z 27/10 RMK AO2 T02670100\n".encode()
    for s in cap.STATIONS
)
AFOS = json.dumps(
    {
        "data": [
            {"entered": "2026-10-03T08:24:00Z", "pil": "CLIMIA", "product_id": "P1-CLIMIA"},
            {"entered": "2026-10-03T09:10:00Z", "pil": "CLIMIA", "product_id": "P2-CLIMIA"},
            {"entered": "2026-10-03T08:30:00Z", "pil": "CLIMDW", "product_id": "P1-CLIMDW"},
            {"entered": "2026-10-03T20:25:00Z", "pil": "CLIMDW", "product_id": "PM-CLIMDW"},
        ]
    }
).encode()
VENUE = "KXHIGHMIA-26OCT02-B79.5|finalized|no|80\nKXHIGHCHI-26OCT02-B79.5|finalized|yes|81.00\n"


class Fake:
    def __init__(self, status=200, bad_after=None, trip=CLEAN, trip_fire_after=None):
        self.urls: list[str] = []
        self.sleeps: list[float] = []
        self.trips: list[datetime] = []
        self.status, self.bad_after = status, bad_after
        self.trip_row, self.fire_after = trip, trip_fire_after

    def fetch(self, url):
        self.urls.append(url)
        if self.bad_after is not None and len(self.urls) > self.bad_after:
            return self.status, b"nope"
        if "cli.py" in url:
            return 200, CLI
        return 200, (AFOS if "afos/list.json" in url else METAR)

    def trip(self, since):
        self.trips.append(since)
        if self.fire_after is not None and len(self.urls) >= self.fire_after:
            return "sibyl-paper-weather 1 0 | sibyl-paper-weather-ensemble 0 0"
        return self.trip_row


def _runner(tmp_path, f, out=None, **kw):
    return cap.Runner(
        tmp_path,
        fetch=f.fetch,
        trip=f.trip,
        sleep=f.sleeps.append,
        out=out or (lambda s: None),
        now=lambda: NOW,
        **kw,
    )


def _daily(tmp_path, f, today=date(2026, 10, 3), out=None):
    r = _runner(tmp_path, f, out)
    return r, cap.run_daily(r, today, venue_fn=lambda d: VENUE)


def _station(tmp_path, series):
    j = json.loads((tmp_path / "daily" / "2026-10-02.json").read_text())
    return next(s for s in j["stations"] if s["series"] == series)


def test_the_interval_floor_cannot_be_lowered(tmp_path):
    with pytest.raises(ValueError):
        _runner(tmp_path, Fake(), min_interval=9.9)


def test_daily_happy_path_makes_22_paced_requests_and_writes_the_join(tmp_path):
    f = Fake()
    lines: list[str] = []
    _, done = _daily(tmp_path, f, out=lines.append)
    assert done == [date(2026, 10, 2)]
    assert sum("cli.py" in u for u in f.urls) == 20
    assert sum("asos.py" in u for u in f.urls) == 1
    assert [u for u in f.urls if "afos" in u] == [
        "https://mesonet.agron.iastate.edu/api/1/nws/afos/list.json?pil=CLI&date=2026-10-03"
    ]
    assert len(f.sleeps) == 21 and min(f.sleeps) > 9.9  # every request after the first waits
    assert all("kalshi" not in u and "weather.gov" not in u for u in f.urls)
    chi = _station(tmp_path, "KXHIGHCHI")
    assert (chi["cli_high"], chi["metar_max_f_round"], chi["venue_values"]) == (80, 80, ["81.00"])
    assert chi["cli_history"] == [["2026-10-03", 80, "P"]]
    assert len((tmp_path / "manifest.jsonl").read_text().splitlines()) == 22
    assert f.trips[0] == NOW - cap.PRECHECK and f.trips[-1] == NOW
    summary = [ln for ln in lines if ln.startswith("v4-forward SUMMARY")]
    assert summary == [
        "v4-forward SUMMARY day=2026-10-02 cli=20/20 metar=20/20 venue_series=2 "
        "venue_ne_cli=['KXHIGHCHI'] cli_reissued=['KXHIGHMIA'] requests=22 tripwire=clean"
    ]


def test_a_morning_reissue_is_flagged_and_the_afternoon_preliminary_is_not(tmp_path):
    _daily(tmp_path, Fake())
    mia, chi = _station(tmp_path, "KXHIGHMIA"), _station(tmp_path, "KXHIGHCHI")
    assert mia["cli_issuances"] == ["P1-CLIMIA", "P2-CLIMIA"] and mia["cli_reissued"] is True
    assert chi["cli_issuances"] == ["P1-CLIMDW"] and chi["cli_reissued"] is False
    assert _station(tmp_path, "KXHIGHDEN")["cli_issuances"] == []


def test_the_metar_request_spans_every_zones_climate_day(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    url = next(u for u in f.urls if "asos.py" in u)
    assert "sts=2026-10-02T05%3A00Z" in url and "ets=2026-10-03T08%3A00Z" in url
    assert url.count("station=") == 20


def test_first_day_floor_and_rerun_is_a_no_op(tmp_path):
    f = Fake()
    assert _daily(tmp_path, f, today=date(2026, 10, 2))[1] == [] and f.urls == [] and f.trips == []
    _daily(tmp_path, f)
    n = len(f.urls)
    assert _daily(tmp_path, f)[1] == [] and len(f.urls) == n  # complete: nothing refetched


def test_existing_raw_files_are_never_refetched_or_rewritten(tmp_path):
    f = Fake()
    _daily(tmp_path, f)
    snap = tmp_path / "cli" / "2026-10-03" / "KMDW_2026.json.gz"
    before = snap.read_bytes()
    (tmp_path / "daily" / "2026-10-02.json").unlink()  # force the day to be redone
    _daily(tmp_path, f)
    assert snap.read_bytes() == before
    assert len(f.urls) == 22  # same fetch date, METAR and AFOS coverage: nothing new requested


@pytest.mark.parametrize("status", [429, 500, 403])
def test_a_non_200_stops_without_retry_and_writes_nothing(tmp_path, status):
    f = Fake(status=status, bad_after=2)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == 3
    assert len(list((tmp_path / "cli").rglob("*.gz"))) == 2
    assert (
        json.loads((tmp_path / "manifest.jsonl").read_text().splitlines()[-1])["status"] == status
    )


def test_an_invalid_body_stops(tmp_path):
    f = Fake(status=200, bad_after=0)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == 1 and not list((tmp_path / "cli").rglob("*.gz"))


def test_a_network_error_stops_with_4(tmp_path):
    f = Fake()

    def boom(url):
        f.urls.append(url)
        raise TimeoutError

    r = cap.Runner(
        tmp_path,
        fetch=boom,
        trip=f.trip,
        sleep=f.sleeps.append,
        out=lambda s: None,
        now=lambda: NOW,
    )
    with pytest.raises(cap.Stop) as e:
        cap.run_daily(r, date(2026, 10, 3), venue_fn=lambda d: None)
    assert e.value.code == 4 and len(f.urls) == 1


def test_tripwire_firing_before_the_first_request_stops_it(tmp_path):
    f = Fake(trip_fire_after=0)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and f.urls == [] and (tmp_path / "STOPPED").exists()


def test_an_unreadable_journal_fails_closed(tmp_path):
    f = Fake(trip=None)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 5 and f.urls == []


def test_tripwire_is_rechecked_every_6_requests(tmp_path):
    f = Fake(trip_fire_after=6)
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and len(f.urls) == 6  # the 7th request is never made


def test_stopped_file_stops_and_blocks_later_runs(tmp_path):
    (tmp_path / "STOPPED").write_text("x\n")
    f = Fake()
    with pytest.raises(cap.Stop) as e:
        _daily(tmp_path, f)
    assert e.value.code == 3 and f.urls == []


def test_book_errors_counts_only_the_named_failures():
    lines = [
        "IEM fallback failed for KMDW/2026-10-02",
        "NWS fetch failed for chicago/2026-10-02: Server error '503 Service Unavailable'",
        "NWS fetch failed for denver/2026-10-02: Client error '429 Too Many Requests'",
        "NWS fetch failed for miami/2026-10-02: ReadTimeout: timed out",
        "NWS fetch failed for nyc/2026-10-02: Client error '404 Not Found' trace=a5f503b",
        "METAR fetch failed for la (KLAX): 503",  # not an NWS-forecast line: not counted here
    ]
    assert cap.book_errors(lines) == (1, 3)
    assert cap.book_errors([]) == (0, 0)


def test_journal_lines_reads_the_user_journal_and_fails_closed(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, seen.get("rc", 0), "a\nb\n", "")

    monkeypatch.setattr(cap.subprocess, "run", run)
    assert cap.journal_lines("sibyl-paper-weather", NOW) == ["a", "b"]
    assert seen["cmd"][:4] == ["journalctl", "--user", "-u", "sibyl-paper-weather"]
    assert "ssh" not in seen["cmd"]
    seen["rc"] = 1
    assert cap.journal_lines("sibyl-paper-weather", NOW) is None
    assert cap.gmk_tripwire(NOW) is None


def test_the_venue_query_is_local_and_read_only(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, VENUE, "")

    monkeypatch.setattr(cap.subprocess, "run", run)
    assert cap.gmk_venue(date(2026, 10, 2)) == VENUE
    cmd = seen["cmd"]
    assert cmd[:2] == ["docker", "exec"] and "ssh" not in cmd
    assert cmd[cmd.index("-e") + 1] == "PGOPTIONS=-c default_transaction_read_only=on"
    sql = cmd[-1].lower()
    assert sql.startswith("select ") and "-26oct02-" in sql
    assert not any(w in sql for w in ("insert", "update", "delete", "create", "drop", "alter"))


def test_span_makes_one_metar_request_per_station(tmp_path):
    f = Fake()
    r = _runner(tmp_path, f)
    days = cap.run_span(r, date(2026, 10, 1), date(2026, 10, 2))
    assert len(days) == 2 and sum("asos.py" in u for u in f.urls) == 20
    assert (tmp_path / "metar_span" / "KMDW_2026-10-01_2026-10-02.csv").exists()
    assert (tmp_path / "daily" / "2026-10-02.json").exists()


def test_cli_history_records_a_correction_across_snapshots(tmp_path):
    _daily(tmp_path, Fake())
    later = tmp_path / "cli" / "2026-10-04"
    later.mkdir(parents=True)
    body = json.dumps({"results": [{"valid": "2026-10-02", "high": 82, "product": "P-COR"}]})
    (later / "KMDW_2026.json.gz").write_bytes(gzip.compress(body.encode()))
    cap.write_joins(tmp_path, [date(2026, 10, 2)], {})
    chi = _station(tmp_path, "KXHIGHCHI")
    assert chi["cli_high"] == 82
    assert chi["cli_history"] == [["2026-10-03", 80, "P"], ["2026-10-04", 82, "P-COR"]]
