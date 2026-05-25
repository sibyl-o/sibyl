"""Unit tests for scripts/retrain_sports_weekly.sh.

This is a bash wrapper that drives `sibyl train <domain>` from a timer.
The interesting behavior is:

  1. Seasons window MUST include the current year — otherwise the
     temporal split returns an empty val set (caught 2026-05-25 in NHL
     retry: `Validation set is empty`).
  2. Domain validation: only mlb/nhl accepted.
  3. Exec replacement (script ends with `exec`) so the trainer's exit
     code becomes the unit's exit code (systemd marks failed on
     non-zero, no retry loop).

We test (1) and (2) by stubbing `uv` to echo the args instead of
running the real trainer.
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
    """Build a sandbox where the script's `uv` call writes to a log
    instead of invoking the real trainer.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv-call.log"
    uv_stub = bin_dir / "uv"
    uv_stub.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{log}"\n')
    uv_stub.chmod(0o755)

    # Mimic the repo layout the script expects.
    repo = tmp_path / "repo"
    repo.mkdir()
    return {
        "log_path": str(log),
        "repo": str(repo),
        "uv_bin": str(uv_stub),
    }


def _run(domain: str, stubbed_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["SIBYL_REPO_DIR"] = stubbed_env["repo"]
    env["SIBYL_UV_BIN"] = stubbed_env["uv_bin"]
    return subprocess.run(
        ["bash", str(SCRIPT), domain],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_mlb_invokes_uv_with_5_seasons_including_current_year(stubbed_env):
    """Regression guard for 2026-05-25 NHL retry: --val-season must be in --seasons."""
    result = _run("mlb", stubbed_env)
    assert result.returncode == 0, result.stderr
    log = Path(stubbed_env["log_path"]).read_text().splitlines()
    # `uv run sibyl train mlb --seasons <list> --val-season <year>`
    assert log[0] == "run"
    assert log[1] == "sibyl"
    assert log[2] == "train"
    assert log[3] == "mlb"
    assert log[4] == "--seasons"
    seasons = log[5].split(",")
    assert len(seasons) == 5, f"expected 5 seasons (trailing 4 + current), got: {seasons}"
    current = datetime.now(UTC).year
    # Current year MUST be in the list — otherwise val set is empty.
    assert str(current) in seasons, f"current year {current} missing from {seasons}"
    # Trailing 4 also present.
    for offset in range(1, 5):
        assert str(current - offset) in seasons, (
            f"trailing year {current - offset} missing from {seasons}"
        )
    # --val-season must match current year.
    assert log[6] == "--val-season"
    assert log[7] == str(current)


def test_nhl_invokes_uv_with_5_seasons_including_current_year(stubbed_env):
    result = _run("nhl", stubbed_env)
    assert result.returncode == 0, result.stderr
    log = Path(stubbed_env["log_path"]).read_text().splitlines()
    assert log[3] == "nhl"
    assert log[6] == "--val-season"
    assert log[7] == str(datetime.now(UTC).year)


def test_rejects_unsupported_domain(stubbed_env):
    """Whitelisted to mlb/nhl — protects against drift later when someone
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
