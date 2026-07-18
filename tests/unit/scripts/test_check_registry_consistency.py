"""Tests for scripts/check_registry_consistency.py.

The script is a thin CLI over :mod:`sibyl.models.registry_diff`. These
tests run it in a subprocess (so argparse + exit codes + Rich output
are exercised end-to-end) with a stub PG via the ``compare_backends``
shape that triggers when ``db=None`` and import-time PG access fails.

PG is intentionally not reachable from Mac/CI — the script's
graceful-degradation path is what these tests exercise. Live PG diffing
runs on gmk via routine 15 (pipeline audit).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_registry_consistency.py"


def _run(
    *args: str,
    cwd: Path | None = None,
    force_pg_unavailable: bool = True,
) -> subprocess.CompletedProcess:
    """Invoke the script with PG forced unreachable by default.

    The Mac dev box runs a local Docker PG, so the bare CLI would connect
    successfully (just to an empty ``model_registry``) and exit non-zero
    because every JSON entry shows up as ``only_in_json``. These tests
    are about CLI plumbing — argparse, exit codes, output shape — so we
    deterministically force PG-unavailable via ``DB_HOST=...invalid``.
    Live-DB diffing is exercised end-to-end via the gmk routine, not unit
    tests.
    """
    env = _safe_env()
    if force_pg_unavailable:
        env["DB_HOST"] = "nonexistent.invalid.test"
        env["DB_PORT"] = "1"
        env["DB_CONNECT_TIMEOUT"] = "1"
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(cwd) if cwd else None,
        env=env,
    )


def _safe_env() -> dict[str, str]:
    """Minimal env that lets `uv run` work, with .env loader bypassed.

    ``SIBYL_TEST_MODE=1`` makes ``sibyl.db._load_dotenv`` skip injecting
    .env values into ``os.environ`` — without this the test would
    inherit the real DB_HOST from the developer's .env file.
    """
    import os

    out = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "HOME", "USER", "LANG", "LC_ALL", "PYTHONPATH"}
    }
    out["SIBYL_TEST_MODE"] = "1"
    return out


@pytest.fixture
def registry(tmp_path: Path) -> Path:
    p = tmp_path / "models" / "registry.json"
    p.parent.mkdir(parents=True)
    p.write_text(
        json.dumps(
            {
                "economics_bayesian_v3": {"domain": "economics", "status": "deprecated"},
                "equities_v7": {"domain": "equities", "status": "production"},
            }
        )
    )
    return p


def test_missing_registry_exits_2(tmp_path: Path) -> None:
    proc = _run("--registry", str(tmp_path / "nope.json"))
    assert proc.returncode == 2
    assert "not found" in proc.stderr


def test_pg_unavailable_exits_0(registry: Path) -> None:
    """Mac-side: no PG host reachable → INFO-OK, exit 0."""
    proc = _run("--registry", str(registry))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PG backend unavailable" in proc.stdout


def test_json_mode_emits_machine_readable(registry: Path) -> None:
    proc = _run("--registry", str(registry), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(proc.stdout)
    assert report["pg_available"] is False
    assert report["json_count"] == 2
    assert "live_statuses" in report
    # WS1: paper_active is a trader-serving tier, so it joins the live/serving set.
    assert sorted(report["live_statuses"]) == ["paper_active", "production", "shadow_production"]
    assert report["drift_count"] == 0  # no diff possible without PG


def test_help_flag_works() -> None:
    """Sanity check: argparse wiring doesn't crash at import time."""
    proc = _run("--help")
    assert proc.returncode == 0
    assert "JSON and PG model registries" in proc.stdout


def test_severity_floor_choices_validated(registry: Path) -> None:
    proc = _run("--registry", str(registry), "--severity-floor", "info")
    # argparse exits 2 on choice error
    assert proc.returncode == 2
    assert "invalid choice" in proc.stderr.lower()
