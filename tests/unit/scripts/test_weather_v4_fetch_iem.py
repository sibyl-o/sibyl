"""The IEM fetch runner: pacing floor, resume, and every stop it promises (no network)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

import pytest

from sibyl.research.weather_v4.fetch_plan import iem_requests

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "weather_v4_fetch_iem.py"
_spec = importlib.util.spec_from_file_location("weather_v4_fetch_iem", _PATH)
fi = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_fetch_iem"] = fi
_spec.loader.exec_module(fi)

OK = b"station,valid,metar\nMDW,2026-08-01 05:53,KMDW 010553Z 00000KT 10SM CLR 22/18 A3001 RMK AO2 T02220178\n"
REQS = iem_requests([date(2026, 8, 1)])  # 4 requests


def _run(tmp_path, fetch, **kw):
    lines: list[str] = []
    rc = fi.run(tmp_path, REQS, fetch=fetch, sleep=lambda s: None, out=lines.append, **kw)
    return (
        rc,
        lines,
        [json.loads(x) for x in (tmp_path / "manifest.jsonl").read_text().splitlines()],
    )


def test_complete_writes_every_file_and_a_manifest_line(tmp_path) -> None:
    rc, _, man = _run(tmp_path, lambda url: (200, OK))
    assert rc == 0
    assert sorted(p.name for p in tmp_path.glob("*.csv")) == sorted(f"{r.name}.csv" for r in REQS)
    assert [m["status"] for m in man] == [200] * 4 and all(m["rows"] == 1 for m in man)


def test_a_rerun_skips_what_is_saved(tmp_path) -> None:
    _run(tmp_path, lambda url: (200, OK))
    calls: list[str] = []
    rc, lines, _ = _run(tmp_path, lambda url: calls.append(url) or (200, OK))
    assert rc == 0 and calls == [] and "0 of 4" in lines[0]


@pytest.mark.parametrize("status", [429, 403, 500, 503, 404])
def test_any_non_200_stops_at_once(tmp_path, status) -> None:
    calls: list[str] = []
    rc, lines, man = _run(tmp_path, lambda url: calls.append(url) or (status, b"busy"))
    assert rc == 3 and len(calls) == 1
    assert man[-1]["status"] == status and man[-1]["body_head"] == "busy"
    assert not list(tmp_path.glob("*.csv"))


@pytest.mark.parametrize("status", [429, 403, 404, 206])
def test_a_non_200_stops_even_with_a_csv_shaped_body(tmp_path, status) -> None:
    """The status check stands on its own: a header-shaped body does not let it pass."""
    rc, _, man = _run(tmp_path, lambda url: (status, OK))
    assert rc == 3 and man[-1]["status"] == status
    assert not list(tmp_path.glob("*.csv"))


def test_an_unexpected_body_stops(tmp_path) -> None:
    rc, _, man = _run(tmp_path, lambda url: (200, b"<html>maintenance</html>"))
    assert rc == 3 and man[-1]["status"] == 200 and not list(tmp_path.glob("*.csv"))


def test_a_network_error_stops_resumably(tmp_path) -> None:
    def boom(url):
        raise fi.urllib.error.URLError("down")

    rc, lines, man = _run(tmp_path, boom)
    assert rc == 4 and man[-1]["error"] == "URLError"


def test_the_stop_file_stops_before_the_next_request(tmp_path) -> None:
    calls: list[str] = []

    def fetch(url):
        calls.append(url)
        (tmp_path / "STOPPED").write_text("watcher")
        return 200, OK

    rc, _, _ = _run(tmp_path, fetch)
    assert rc == 3 and len(calls) == 1


def test_the_pace_floor_cannot_be_lowered(tmp_path) -> None:
    with pytest.raises(ValueError):
        fi.run(tmp_path, REQS, fetch=lambda url: (200, OK), min_interval=4.9, sleep=lambda s: None)
    assert fi.main(["--root", str(tmp_path), "--min-interval", "1"]) == 1


def test_requests_are_spaced_by_the_floor(tmp_path) -> None:
    waits: list[float] = []
    fi.run(tmp_path, REQS, fetch=lambda url: (200, OK), sleep=waits.append, out=lambda s: None)
    assert len(waits) == 3 and all(4.9 < w <= 5.0 for w in waits)
