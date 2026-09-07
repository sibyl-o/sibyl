"""Unit tests for scripts/retrain_sports_weekly.sh.

This is a bash wrapper that drives a weekly sports retrain from a timer.
The interesting behavior is:

  1. Seasons window MUST include the current year — otherwise the
     temporal split returns an empty val set (caught 2026-05-25 in NHL
     retry: `Validation set is empty`).
  2. Domain validation: only mlb/nhl accepted.
  3. It trains into a VERSIONED candidate dir (models/<domain>_<UTC-date>),
     never the fixed models/<domain>_v1 — so a retrain can't blind-overwrite
     a production artifact.
  4. It then runs the Phase-2 gate (`sibyl model auto-promote <domain>
     --candidate <id>`) which promotes the fresh candidate iff it beats
     production. Two `uv` calls, in order; train failure aborts before the gate.

We test these by stubbing `uv` to log each invocation's args.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "retrain_sports_weekly.sh"


@pytest.fixture
def stubbed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Build a sandbox where each `uv` call appends its args to a log
    (one call per ``CALL``-delimited block) instead of invoking the real
    trainer / gate.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv-call.log"
    uv_stub = bin_dir / "uv"
    # Append a `CALL` marker then one line per arg, so multiple invocations
    # are all captured and separable.
    uv_stub.write_text(
        f'#!/usr/bin/env bash\n{{ printf "CALL\\n"; printf "%s\\n" "$@"; }} >> "{log}"\n'
    )
    uv_stub.chmod(0o755)

    # A `date` stub honoring SIBYL_TEST_DATE=YYYY-MM-DD makes the NFL
    # season-start-year rule table-testable at fixed anchor dates (panel:
    # deriving the expectation from the wall clock only proves the script
    # agrees with itself). Unset → delegates to the real date. Portable
    # across BSD/GNU because it never uses `-d`.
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
        '      +%Y%m%d) echo "$Y$M$D"; exit 0;;\n'
        '      +%Y-%m-%dT%H:%M:%SZ) echo "${SIBYL_TEST_DATE}T00:00:00Z"; exit 0;;\n'
        "    esac\n"
        "  done\n"
        "fi\n"
        'exec /bin/date "$@"\n'
    )
    date_stub.chmod(0o755)

    # Mimic the repo layout the script expects.
    repo = tmp_path / "repo"
    repo.mkdir()
    return {
        "log_path": str(log),
        "repo": str(repo),
        "uv_bin": str(uv_stub),
        "bin_dir": str(bin_dir),
    }


def _run(
    domain: str, stubbed_env: dict[str, str], *, test_date: str | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["SIBYL_REPO_DIR"] = stubbed_env["repo"]
    env["SIBYL_UV_BIN"] = stubbed_env["uv_bin"]
    if test_date is not None:
        env["SIBYL_TEST_DATE"] = test_date
        env["PATH"] = stubbed_env["bin_dir"] + os.pathsep + env["PATH"]
    return subprocess.run(
        ["bash", str(SCRIPT), domain],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _calls(log_path: str) -> list[list[str]]:
    """Parse the stub log into a list of per-invocation arg lists."""
    text = Path(log_path).read_text()
    calls: list[list[str]] = []
    for block in text.split("CALL\n"):
        block = block.strip("\n")
        if block:
            calls.append(block.splitlines())
    return calls


def test_mlb_trains_versioned_dir_then_gates(stubbed_env):
    """Regression guard for 2026-05-25 NHL retry (--val-season must be in
    --seasons) plus the Phase-2 wiring: train into a versioned dir, then gate."""
    result = _run("mlb", stubbed_env)
    assert result.returncode == 0, result.stderr
    calls = _calls(stubbed_env["log_path"])
    assert len(calls) == 2, f"expected train + auto-promote, got {calls}"

    # --- call 1: uv run sibyl train mlb --seasons <list> --val-season <y> --output <dir>
    train = calls[0]
    assert train[:4] == ["run", "sibyl", "train", "mlb"]
    assert train[4] == "--seasons"
    seasons = train[5].split(",")
    assert len(seasons) == 5, f"expected 5 seasons (trailing 4 + current), got: {seasons}"
    current = datetime.now(UTC).year
    assert str(current) in seasons, f"current year {current} missing from {seasons}"
    for offset in range(1, 5):
        assert str(current - offset) in seasons, (
            f"trailing year {current - offset} missing from {seasons}"
        )
    assert train[6] == "--val-season"
    assert train[7] == str(current)
    # Versioned candidate dir, NOT the fixed models/mlb_v1.
    assert train[8] == "--output"
    out_dir = train[9]
    assert out_dir.startswith("models/mlb_"), out_dir
    assert out_dir != "models/mlb_v1", "must not write the fixed production-name dir"
    candidate_id = Path(out_dir).name

    # --- call 2: uv run sibyl model auto-promote mlb --candidate <id>
    gate = calls[1]
    assert gate[:5] == ["run", "sibyl", "model", "auto-promote", "mlb"]
    assert gate[5] == "--candidate"
    assert gate[6] == candidate_id, "gate must target the dir just trained"


def test_nhl_trains_versioned_dir_then_gates(stubbed_env):
    result = _run("nhl", stubbed_env)
    assert result.returncode == 0, result.stderr
    calls = _calls(stubbed_env["log_path"])
    assert len(calls) == 2
    assert calls[0][:4] == ["run", "sibyl", "train", "nhl"]
    assert calls[0][6] == "--val-season"
    assert calls[0][7] == str(datetime.now(UTC).year)
    assert calls[0][9].startswith("models/nhl_")
    assert calls[0][9] != "models/nhl_v1"
    assert calls[1][:5] == ["run", "sibyl", "model", "auto-promote", "nhl"]


def test_nfl_uses_season_start_year_not_calendar_year(stubbed_env):
    """NFL v5 wiring: NFL seasons are labeled by START year (month >= 9
    convention, matching the R ingest scripts). An offseason run (Jan-Aug)
    must validate on the COMPLETE prior season — passing the bare calendar
    year would fail with 'No completed games found' until mid-September.
    """
    result = _run("nfl", stubbed_env)
    assert result.returncode == 0, result.stderr
    calls = _calls(stubbed_env["log_path"])
    assert len(calls) == 2
    assert calls[0][:4] == ["run", "sibyl", "train", "nfl"]

    now = datetime.now(UTC)
    # Step back for Jan-Aug (full offseason) AND early September (Week 1 not yet
    # complete — see the script's day < 15 cutoff and OPS #3173).
    if now.month < 9 or (now.month == 9 and now.day < 15):
        expected_season = now.year - 1
    else:
        expected_season = now.year
    assert calls[0][6] == "--val-season"
    assert calls[0][7] == str(expected_season)
    seasons = calls[0][5].split(",")
    assert len(seasons) == 5
    assert str(expected_season) in seasons
    assert calls[0][9].startswith("models/nfl_")
    assert calls[0][9] != "models/nfl_v1"
    assert calls[1][:5] == ["run", "sibyl", "model", "auto-promote", "nfl"]


@pytest.mark.parametrize(
    ("test_date", "expected_val"),
    [
        ("2026-08-15", "2025"),  # offseason: complete prior season = v5 holdout
        ("2026-09-06", "2025"),  # Sep gap: no 2026 games (Week 1 starts Sep 10, OPS #3173)
        ("2026-09-13", "2025"),  # Sep gap: Week 1 Sunday games haven't kicked off at 06:30 UTC
        ("2026-09-14", "2025"),  # boundary: last stepped-back day (14 < 15)
        ("2026-09-15", "2026"),  # boundary: first lifted day (15 is not < 15)
        ("2026-09-08", "2025"),  # September day "08": the %d octal guard (10#08) is on the path
        ("2026-09-20", "2026"),  # Sep 15+: Week 1 complete, step-back lifts
        ("2026-10-15", "2026"),  # in-season: rolls to the live season
        ("2027-02-15", "2026"),  # post-Super-Bowl: freshest COMPLETE season
        ("2027-07-15", "2026"),  # deep offseason: still the complete 2026
    ],
)
def test_nfl_val_season_anchor_dates(stubbed_env, test_date, expected_val):
    """Table-driven anchors (panel): pins the INTENDED rule at fixed dates —
    including the post-Super-Bowl case and the early-Sep gap closed by OPS #3173
    (Sep 1 → week-1 completion: step back until day >= 15 so Week 1 is always
    complete before we use the current season as the validation holdout).
    """
    result = _run("nfl", stubbed_env, test_date=test_date)
    assert result.returncode == 0, result.stderr
    train = _calls(stubbed_env["log_path"])[0]
    assert train[6] == "--val-season"
    assert train[7] == expected_val
    assert expected_val in train[5].split(",")


def test_rejects_unsupported_domain(stubbed_env):
    """Whitelisted to mlb/nhl/nfl — protects against drift later when someone
    adds e.g. nba and forgets the seasons-window assumption holds.
    """
    result = _run("nba", stubbed_env)
    assert result.returncode == 64
    assert "unsupported domain" in result.stderr.lower()


def test_rejects_empty_domain(stubbed_env):
    env = os.environ.copy()
    env["SIBYL_REPO_DIR"] = stubbed_env["repo"]
    env["SIBYL_UV_BIN"] = stubbed_env["uv_bin"]
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 64
    assert "usage" in result.stderr.lower()


def test_script_is_executable():
    """Systemd ExecStart won't fall back to bash automatically — the
    script itself needs +x. This is the one mode that's easy to lose on
    a `git restore`.
    """
    assert os.access(SCRIPT, os.X_OK), f"{SCRIPT} must be executable"


def test_failure_emits_exit_summary(tmp_path: Path, stubbed_env: dict[str, str]) -> None:
    """On trainer failure the exit trap must emit a one-liner summary as the
    final stderr line, so the OPS journal_tail always surfaces the domain and
    val-season that were actually used.

    Forensic: OPS #3200 showed only a truncated partial timestamp before EOF —
    the actual ValueError was invisible to the operator. The trap closes that
    gap: even when the structlog output is byte-capped, the final journal line
    is parseable without digging through the full journal.
    """
    # Replace the success-logging uv stub with a minimal failing one.
    fail_uv = Path(stubbed_env["uv_bin"])
    fail_uv.write_text("#!/usr/bin/env bash\nexit 1\n")
    fail_uv.chmod(0o755)

    # Oct 15 → in-season: no step-back, val=2026
    result = _run("nfl", stubbed_env, test_date="2026-10-15")
    assert result.returncode == 1

    last_stderr = result.stderr.strip().splitlines()[-1]
    assert "retrain-sports: FAILED" in last_stderr
    assert "domain=nfl" in last_stderr
    assert "val=2026" in last_stderr


def test_failure_in_sep_gap_shows_stepped_back_val(
    tmp_path: Path, stubbed_env: dict[str, str]
) -> None:
    """The trap must report the RESOLVED val-season (after any NFL step-back),
    not the raw calendar year — so the operator knows what year the trainer
    actually attempted, not what the clock says.
    """
    fail_uv = Path(stubbed_env["uv_bin"])
    fail_uv.write_text("#!/usr/bin/env bash\nexit 1\n")
    fail_uv.chmod(0o755)

    # Sep 6 → early-Sep step-back: val must be 2025, not 2026
    result = _run("nfl", stubbed_env, test_date="2026-09-06")
    assert result.returncode == 1

    last_stderr = result.stderr.strip().splitlines()[-1]
    assert "retrain-sports: FAILED" in last_stderr
    assert "val=2025" in last_stderr, (
        f"trap must show stepped-back val (2025), not raw year 2026; stderr={result.stderr!r}"
    )
