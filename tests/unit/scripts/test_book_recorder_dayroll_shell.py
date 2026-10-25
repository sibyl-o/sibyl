"""``scripts/book_recorder_dayroll.sh``: at the ET day roll it starts a recorder again ONLY
when the recorder is down with ``ExecMainStatus=4`` (the daily byte cap). Driven through bash
with a fake ``systemctl`` on PATH that prints a scripted ``show`` and logs every ``start``."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "book_recorder_dayroll.sh"
UNIT = "sibyl-crypto-kalshi-book-recorder.service"


def _run(tmp_path: Path, show: str, *, show_rc: int = 0, start_rc: int = 0):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    show_file = tmp_path / "show.txt"
    show_file.write_text(show)
    fake = bin_dir / "systemctl"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> {str(log)!r}\n'
        'case "$2" in\n'
        f"  show) cat {str(show_file)!r}; exit {show_rc} ;;\n"
        f"  start) exit {start_rc} ;;\n"
        "esac\n"
        "exit 9\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    res = subprocess.run(  # noqa: S603 - fixed argv, test fixture
        ["bash", str(SCRIPT), UNIT],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        timeout=30,
        check=False,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return res, calls


def _show(active: str, status: str, load: str = "loaded") -> str:
    return f"LoadState={load}\nActiveState={active}\nExecMainStatus={status}\n"


@pytest.mark.parametrize("active", ["failed", "inactive"])
def test_a_recorder_down_at_the_byte_cap_is_started(tmp_path, active):
    res, calls = _run(tmp_path, _show(active, "4"))
    assert res.returncode == 0, res.stdout
    assert calls[-1] == f"--user start {UNIT}"
    assert "last exited 4 (byte cap)" in res.stdout


@pytest.mark.parametrize(
    ("active", "status"),
    [
        ("failed", "3"),  # stopped for good: waits for tau
        ("failed", "5"),  # yielded to weather: waits for tau
        ("failed", "2"),  # a config error
        ("inactive", "0"),  # stopped by hand
        ("failed", "1"),  # a crash past StartLimitBurst
        ("active", "4"),  # running (a stale status from earlier): left alone
        ("activating", "4"),
    ],
)
def test_anything_else_is_left_alone(tmp_path, active, status):
    res, calls = _run(tmp_path, _show(active, status))
    assert res.returncode == 0, res.stdout
    assert not any(c.startswith("--user start") for c in calls), calls


def test_an_unreadable_unit_starts_nothing_and_fails(tmp_path):
    res, calls = _run(tmp_path, "", show_rc=1)
    assert res.returncode == 1
    assert not any(c.startswith("--user start") for c in calls)
    assert "cannot read" in res.stdout


def test_a_unit_that_is_not_loaded_starts_nothing_and_fails(tmp_path):
    res, calls = _run(tmp_path, _show("inactive", "4", load="not-found"))
    assert res.returncode == 1
    assert not any(c.startswith("--user start") for c in calls)


def test_a_failed_start_is_reported(tmp_path):
    res, calls = _run(tmp_path, _show("failed", "4"), start_rc=1)
    assert res.returncode == 1
    assert calls[-1] == f"--user start {UNIT}"
    assert "start" in res.stdout and "failed" in res.stdout


def test_the_script_names_the_engines_byte_cap_code():
    from sibyl.research.weather_v4 import book_recorder as br

    assert f"BYTE_CAP_STATUS={br.ByteCapReached.exit_code}\n" in SCRIPT.read_text()
