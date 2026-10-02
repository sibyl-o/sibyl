"""The NBM fetch runner: trims to the stations, records Last-Modified, and every stop/pause it
promises (no network; the bulletin bytes are the real 2026-07-15 fixtures)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "weather_v4_fetch_nbm.py"
_spec = importlib.util.spec_from_file_location("weather_v4_fetch_nbm", _PATH)
fn = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_fetch_nbm"] = fn
_spec.loader.exec_module(fn)

FIX = Path(__file__).resolve().parents[2] / "unit" / "research" / "weather_v4" / "fixtures"
STATIONS = ("KMDW", "KNYC", "KPHX")
C12 = datetime(2026, 7, 15, 12, tzinfo=UTC)
C13 = datetime(2026, 7, 15, 13, tzinfo=UTC)
LM = "Wed, 15 Jul 2026 13:05:51 GMT"


def _bytes(name: str) -> bytes:
    return "".join(
        x for x in (FIX / name).read_text().splitlines(True) if not x.startswith("#")
    ).encode()


def _serving(status_for=lambda url: 200, body_for=None):
    calls: list[str] = []

    def download(url: str, dest: Path):
        calls.append(url)
        status = status_for(url)
        body = (
            body_for(url)
            if body_for
            else _bytes("nbs_20260715_12z.txt" if "/12/" in url else "nbs_20260715_13z.txt")
        )
        dest.write_bytes(body if status == 200 else b"<Error>SlowDown</Error>")
        return status, {"last-modified": LM, "etag": '"abc"'}

    return download, calls


def _run(tmp_path, needs, download, **kw):
    lines: list[str] = []
    rc = fn.run(
        tmp_path,
        needs,
        download=download,
        stations=STATIONS,
        sleep=kw.pop("sleep", lambda s: None),
        out=lines.append,
        **kw,
    )
    man = (
        [json.loads(x) for x in (tmp_path / "manifest.jsonl").read_text().splitlines()]
        if (tmp_path / "manifest.jsonl").exists()
        else []
    )
    return rc, lines, man


def test_the_key_is_the_archive_layout() -> None:
    assert fn.key("nbs", C12) == "blend.20260715/12/text/blend_nbstx.t12z"
    assert fn.key("nbh", C13) == "blend.20260715/13/text/blend_nbhtx.t13z"
    with pytest.raises(ValueError):
        fn.key("nbe", C12)


def test_a_fetch_keeps_only_the_stations_and_its_landing_stamp(tmp_path) -> None:
    download, calls = _serving()
    rc, _, man = _run(tmp_path, [("nbs", C12)], download)
    assert rc == 0 and calls == [f"{fn.BUCKET}/blend.20260715/12/text/blend_nbstx.t12z"]
    text = (tmp_path / "nbs_20260715_12z.txt").read_text()
    assert [ln.split()[0] for ln in text.splitlines() if "NBM V" in ln] == list(STATIONS)
    side = json.loads((tmp_path / "nbs_20260715_12z.json").read_text())
    assert side["last_modified"] == LM and len(side["sha256"]) == 64
    assert not list(tmp_path.glob("*.full")) and man[-1]["status"] == 200


def test_a_404_is_a_missing_cycle_and_the_run_goes_on(tmp_path) -> None:
    download, calls = _serving(status_for=lambda url: 404 if "/13/" in url else 200)
    rc, _, man = _run(tmp_path, [("nbs", C13), ("nbs", C12)], download)
    assert rc == 0 and len(calls) == 2
    assert [m["status"] for m in man] == [200, 404]  # sorted by cycle: 12Z first
    assert not (tmp_path / "nbs_20260715_13z.txt").exists()


@pytest.mark.parametrize("status", [403, 429, 500, 503, 206])
def test_any_other_status_stops(tmp_path, status) -> None:
    download, calls = _serving(status_for=lambda url: status)
    rc, lines, man = _run(tmp_path, [("nbs", C12), ("nbs", C13)], download)
    assert rc == 3 and len(calls) == 1 and man[-1]["status"] == status
    assert man[-1]["body_head"] == "<Error>SlowDown</Error>"


def test_a_bulletin_missing_a_station_stops(tmp_path) -> None:
    download, _ = _serving()
    lines: list[str] = []
    rc = fn.run(
        tmp_path,
        [("nbs", C12)],
        download=download,
        stations=(*STATIONS, "KXXX"),
        sleep=lambda s: None,
        out=lines.append,
    )
    assert rc == 3 and not (tmp_path / "nbs_20260715_12z.txt").exists()


def test_a_network_error_stops_resumably(tmp_path) -> None:
    def boom(url, dest):
        raise OSError("curl rc 6")

    rc, _, man = _run(tmp_path, [("nbs", C12)], boom)
    assert rc == 4 and man[-1]["error"] == "OSError"


def test_a_rerun_skips_what_is_saved(tmp_path) -> None:
    download, calls = _serving()
    _run(tmp_path, [("nbs", C12)], download)
    rc, lines, _ = _run(tmp_path, [("nbs", C12)], download)
    assert rc == 0 and len(calls) == 1 and "0 files" in lines[0]


def test_the_stop_file_stops_and_the_pause_file_waits(tmp_path) -> None:
    download, calls = _serving()
    (tmp_path / "PAUSE").write_text("gmk slow")
    waits: list[float] = []

    def sleep(s: float) -> None:
        waits.append(s)
        if len(waits) == 3:
            (tmp_path / "PAUSE").unlink()  # the watcher clears it

    rc, lines, _ = _run(tmp_path, [("nbs", C12)], download, sleep=sleep)
    assert rc == 0 and waits[:3] == [fn.PAUSE_POLL_S] * 3 and len(calls) == 1
    assert any("paused" in x for x in lines) and any("resumed" in x for x in lines)
    (tmp_path / "STOPPED").write_text("x")
    rc, _, _ = _run(tmp_path, [("nbs", C13)], download)
    assert rc == 3 and len(calls) == 1


def test_the_pace_floor(tmp_path) -> None:
    download, _ = _serving()
    with pytest.raises(ValueError):
        fn.run(tmp_path, [("nbs", C12)], download=download, stations=STATIONS, min_interval=0.5)
    assert (
        fn.main(
            ["--root", str(tmp_path), "--needs", str(tmp_path / "n.json"), "--min-interval", "0.1"]
        )
        == 1
    )
