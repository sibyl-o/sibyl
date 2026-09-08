"""Unit tests for deploy/scripts/nfl-odds-backfill.sh.

This wrapper is the weekly in-season producer of the ``market_type='opening'``
rows the NFL v5 market features read. Its whole job is two decisions:

  1. **Is it in season?** Sep-Mar runs, Apr-Aug skips with exit 0. An
     over-broad window burns process spawns (and, on a catch-up week, credits)
     on months with no schedule; an under-broad one drops the playoff/Super
     Bowl games whose kickoff−7d snapshots land in early February. March is
     inside the window on purpose — it is the drain for that February tail,
     which the next scheduled run (September, new season year) could never
     revisit.
  2. **Which season year?** NFL seasons are labeled by START year, so a
     January run must target the PREVIOUS calendar year. Passing the bare
     calendar year in January would ask for a season with no games and
     silently backfill nothing — the exact class of silent gap this unit
     exists to close (2026 sat at 0/272 for ~7 months).

Both are tested by stubbing ``date`` (SIBYL_TEST_DATE) and the sibyl binary on
PATH and asserting the argv, mirroring
``tests/unit/scripts/test_retrain_sports_weekly.py``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "scripts" / "nfl-odds-backfill.sh"


@pytest.fixture
def stubbed_env(tmp_path: Path) -> dict[str, str]:
    """Sandbox where the sibyl binary logs its argv instead of hitting the API,
    and ``date`` answers from SIBYL_TEST_DATE so the month/season rules are
    testable at fixed anchors rather than against the wall clock.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "sibyl-call.log"

    sibyl_stub = bin_dir / "sibyl"
    sibyl_stub.write_text(
        f'#!/usr/bin/env bash\n{{ printf "CALL\\n"; printf "%s\\n" "$@"; }} >> "{log}"\n'
    )
    sibyl_stub.chmod(0o755)

    # Honors SIBYL_TEST_DATE=YYYY-MM-DD for the format strings the script
    # actually uses; anything else (the log timestamp) delegates to real date.
    # Never uses `-d`, so it is portable across BSD + GNU.
    date_stub = bin_dir / "date"
    date_stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -n "${SIBYL_TEST_DATE:-}" ]; then\n'
        "  Y=${SIBYL_TEST_DATE%%-*}; rest=${SIBYL_TEST_DATE#*-}\n"
        "  M=${rest%%-*}; D=${rest#*-}\n"
        '  for arg in "$@"; do\n'
        '    case "$arg" in\n'
        '      +%Y) echo "$Y"; exit 0;;\n'
        '      +%m) echo "$M"; exit 0;;\n'
        '      +%d) echo "$D"; exit 0;;\n'
        "    esac\n"
        "  done\n"
        "fi\n"
        'exec /bin/date "$@"\n'
    )
    date_stub.chmod(0o755)

    return {
        "log_path": str(log),
        "sibyl_bin": str(sibyl_stub),
        "bin_dir": str(bin_dir),
    }


def _run(stubbed_env: dict[str, str], test_date: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["SIBYL_BIN"] = stubbed_env["sibyl_bin"]
    env["SIBYL_TEST_DATE"] = test_date
    env["PATH"] = stubbed_env["bin_dir"] + os.pathsep + env["PATH"]
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _calls(log_path: str) -> list[list[str]]:
    p = Path(log_path)
    if not p.exists():
        return []
    calls: list[list[str]] = []
    for block in p.read_text().split("CALL\n"):
        block = block.strip("\n")
        if block:
            calls.append(block.splitlines())
    return calls


# --- season window (month boundaries) ----------------------------------------


@pytest.mark.parametrize(
    "test_date",
    [
        "2026-09-01",  # first day in season — Week 1 openings are already due
        "2026-09-08",  # the day the 0/272 gap was found by hand
        "2026-12-31",  # late regular season
        "2027-01-15",  # playoffs
        "2027-02-08",  # Super Bowl week — its kickoff−7d snapshot is here
    ],
)
def test_in_season_runs_the_backfill(stubbed_env, test_date):
    result = _run(stubbed_env, test_date)
    assert result.returncode == 0, result.stderr
    calls = _calls(stubbed_env["log_path"])
    assert len(calls) == 1, f"expected exactly one backfill invocation, got {calls}"
    assert calls[0][:3] == ["ingest", "nfl", "odds-backfill"]


@pytest.mark.parametrize(
    "test_date",
    [
        "2026-04-01",  # first off-season day
        "2026-06-15",  # deep off-season
        "2026-08-31",  # last off-season day — Sep 1 flips it on
    ],
)
def test_off_season_skips_with_exit_zero(stubbed_env, test_date):
    """A skip must be exit 0 so systemd records success, and must place NO
    call — an odds-backfill in July would just spend credits proving the
    schedule is empty."""
    result = _run(stubbed_env, test_date)
    assert result.returncode == 0, result.stderr
    assert "skipping" in result.stdout.lower()
    assert _calls(stubbed_env["log_path"]) == []


@pytest.mark.parametrize("test_date", ["2027-03-01", "2027-03-02", "2027-03-30"])
def test_march_drains_the_february_tail(stubbed_env, test_date):
    """The Feb→Mar boundary strands work if March skips.

    February is in-season and March was not, so a February snapshot the
    February runs missed — the Super Bowl's kickoff−7d, or anything left by a
    host outage — had no run left that would ask for it: the next scheduled
    run is in September, and September targets the NEW season. Permanent loss,
    silently, which is the failure class this whole unit exists to end.

    March must therefore RUN, and it must target the season that just ended.
    """
    result = _run(stubbed_env, test_date)
    assert result.returncode == 0, result.stderr
    calls = _calls(stubbed_env["log_path"])
    assert len(calls) == 1, f"March must drain the February tail, got {calls}"
    assert calls[0] == [
        "ingest",
        "nfl",
        "odds-backfill",
        "--start-season",
        "2026",
        "--end-season",
        "2026",
    ]


def test_the_window_closes_on_april_first(stubbed_env):
    """The boundary is pinned on BOTH sides: Mar 31 still drains, Apr 1 stops.
    By April the tail has had four Tuesdays and the next schedule has not
    landed, so a further run would only spawn a process to learn nothing."""
    assert _run(stubbed_env, "2027-03-31").returncode == 0
    assert len(_calls(stubbed_env["log_path"])) == 1

    result = _run(stubbed_env, "2027-04-01")
    assert result.returncode == 0, result.stderr
    assert "skipping" in result.stdout.lower()
    assert len(_calls(stubbed_env["log_path"])) == 1, "April must not place a call"


# --- season year rule --------------------------------------------------------


@pytest.mark.parametrize(
    ("test_date", "expected_season"),
    [
        ("2026-09-08", "2026"),  # Sep-Dec: season == calendar year
        ("2026-12-20", "2026"),
        ("2027-01-10", "2026"),  # Jan: PREVIOUS calendar year
        ("2027-02-08", "2026"),  # Feb (Super Bowl): still the 2026 season
        ("2027-03-02", "2026"),  # Mar catch-up: the season that just ENDED
    ],
)
def test_season_year_uses_start_year_not_calendar_year(stubbed_env, test_date, expected_season):
    """January/February belong to the season that STARTED the previous autumn
    (mirrors src/sibyl/domains/nfl_props/parser.py). Passing the calendar year
    in January would target a season with zero games and write nothing."""
    result = _run(stubbed_env, test_date)
    assert result.returncode == 0, result.stderr
    call = _calls(stubbed_env["log_path"])[0]
    assert call[:3] == ["ingest", "nfl", "odds-backfill"]
    assert call[3] == "--start-season"
    assert call[4] == expected_season
    assert call[5] == "--end-season"
    assert call[6] == expected_season


def test_script_is_executable():
    """systemd ExecStart does not fall back to bash — the script needs +x, and
    that mode is easy to lose on a `git restore`."""
    assert os.access(SCRIPT, os.X_OK), f"{SCRIPT} must be executable"
