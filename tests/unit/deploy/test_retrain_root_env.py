"""Dashboard audit 2026-06-09 finding #37: the three system-scope weekly
retrain units ran as root with no ``$HOME`` and no ``uv`` on ``PATH``, so
every fire aborted in ~12ms.

- ``sibyl-autopilot-retrain``: ``ExecStart=… bash -lc 'uv run …'`` exited
  127 — ``uv`` lives at ``/home/sibyl/.local/bin/uv`` (not on root's PATH).
- ``sibyl-retrain-{mlb,nhl}``: ``retrain_sports_weekly.sh`` runs
  ``set -euo pipefail`` then ``UV_BIN="${SIBYL_UV_BIN:-$HOME/.local/bin/uv}"``
  — with ``$HOME`` unset under ``set -u`` it aborts before any training.

The fix runs each unit as ``User=sibyl`` with an explicit ``HOME`` and a
``PATH`` that includes ``~/.local/bin``, and invokes ``uv`` by absolute path
in the autopilot ExecStart. ``User=sibyl`` also stops root-owned artifacts
landing in the repo (the daily ownership-sweep red, finding #41).

Parse-only: this NEVER starts a unit — it guards the unit-file contract so a
future edit can't silently reintroduce the root-context regression. Matches
the deploy/ ``systemd-root-no-HOME`` pattern.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIR = REPO_ROOT / "deploy" / "systemd"
SCRIPT = REPO_ROOT / "scripts" / "retrain_sports_weekly.sh"

# sibyl-retrain-{mlb,nhl} were retired 2026-11-28 (deploy/SYSTEM_UNITS_TRIAGE.md Skip
# table); sibyl-retrain-nfl runs the same retrain_sports_weekly.sh and carries the contract.
RETRAIN_UNITS = [
    "sibyl-autopilot-retrain.service",
    "sibyl-retrain-nfl.service",
]

UV_ABS = "/home/sibyl/.local/bin/uv"
LOCAL_BIN = "/home/sibyl/.local/bin"


def _service_lines(content: str) -> list[str]:
    """Lines inside the ``[Service]`` section. Read raw (not via configparser)
    because a unit carries multiple ``Environment=`` keys that configparser's
    last-wins option handling would collapse."""
    lines: list[str] = []
    in_service = False
    for raw in content.splitlines():
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_service = stripped == "[Service]"
            continue
        if in_service:
            lines.append(raw)
    return lines


def _directive(lines: list[str], key: str) -> list[str]:
    """Every value assigned to a systemd directive (e.g. all ``Environment=``
    lines, in file order)."""
    prefix = f"{key}="
    return [s[len(prefix) :] for line in lines if (s := line.strip()).startswith(prefix)]


@pytest.fixture(params=RETRAIN_UNITS, ids=lambda n: n)
def service(request: pytest.FixtureRequest) -> list[str]:
    path = UNIT_DIR / request.param
    assert path.is_file(), f"{path} missing"
    return _service_lines(path.read_text())


def test_runs_as_sibyl(service: list[str]) -> None:
    """``User=sibyl`` ends the root-context run (no ``$HOME``, root-owned files)."""
    assert _directive(service, "User") == ["sibyl"], (
        "retrain unit must set User=sibyl — as root it has no $HOME and no uv on PATH"
    )


def test_sets_home(service: list[str]) -> None:
    """``HOME=/home/sibyl`` — the sports script reads ``$HOME`` under ``set -u``."""
    env = " ".join(_directive(service, "Environment"))
    assert "HOME=/home/sibyl" in env, "retrain unit must set Environment=HOME=/home/sibyl"


def test_path_includes_local_bin(service: list[str]) -> None:
    """``uv`` lives at ``~/.local/bin/uv``, absent from the systemd default PATH."""
    env = " ".join(_directive(service, "Environment"))
    assert "PATH=" in env, "retrain unit must set an explicit Environment=PATH"
    assert LOCAL_BIN in env, f"PATH must include {LOCAL_BIN} so uv resolves"


def test_uv_invoked_by_absolute_path(service: list[str]) -> None:
    """Any ``uv run`` in ExecStart must be the absolute interpreter path — a
    bare ``uv`` resolves against PATH and exited 127 under root."""
    for execstart in _directive(service, "ExecStart"):
        if "uv run" not in execstart:
            continue  # nfl calls the script, which resolves uv itself
        residual = execstart.replace(f"{UV_ABS} run", "")
        assert "uv run" not in residual, f"bare `uv` in ExecStart: {execstart!r} — use {UV_ABS}"


def test_script_defaults_home_under_set_u() -> None:
    """``retrain_sports_weekly.sh`` must default ``$HOME`` before reading it, so
    it is safe even if a future unit drops the explicit Environment=HOME."""
    content = SCRIPT.read_text()
    assert ': "${HOME:=/home/sibyl}"' in content, (
        'retrain_sports_weekly.sh must guard $HOME with `: "${HOME:=/home/sibyl}"` '
        "before UV_BIN reads it under `set -u`"
    )
    # The guard must precede the first $HOME read (the UV_BIN default).
    guard_at = content.index(': "${HOME:=/home/sibyl}"')
    uv_bin_at = content.index("SIBYL_UV_BIN:-$HOME")
    assert guard_at < uv_bin_at, "the HOME default must come before UV_BIN reads $HOME"


def test_coverage_is_total() -> None:
    """Sanity: guard against a vacuous pass if a unit is renamed/removed."""
    present = [u for u in RETRAIN_UNITS if (UNIT_DIR / u).is_file()]
    assert present == RETRAIN_UNITS, f"missing retrain units: {set(RETRAIN_UNITS) - set(present)}"
