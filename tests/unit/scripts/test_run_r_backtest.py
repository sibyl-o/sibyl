"""Subprocess tests for the offline strict R-backtest CLI."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/run_r_backtest.py"
RSCRIPT = shutil.which("Rscript")


def _fixture(tmp_path: Path):
    helper_path = ROOT / "tests/unit/research/test_r_backtest_runner.py"
    spec = importlib.util.spec_from_file_location("strict_runner_test_helpers", helper_path)
    assert spec and spec.loader
    helpers = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = helpers
    spec.loader.exec_module(helpers)
    return helpers._fixture(tmp_path)


@pytest.mark.skipif(RSCRIPT is None, reason="Rscript is not installed")
def test_cli_runs_real_offline_reference_and_prints_only_report_json(tmp_path: Path) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input")
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "SIBYL_TEST_SECRET": "do-not-print"}

    process = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--dataset-manifest",
            str(manifest),
            "--protocol",
            str(protocol),
            "--as-of",
            days[4].isoformat(),
            "--out-dir",
            str(tmp_path / "output"),
            "--rscript",
            RSCRIPT or "Rscript",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert process.returncode == 0, process.stderr
    report = json.loads(process.stdout)
    assert report["promotion_eligible"] is False
    assert report["evidence"]["n_observations"] == 3
    assert "do-not-print" not in process.stdout + process.stderr


def test_cli_failure_is_nonzero_concise_and_does_not_print_environment(tmp_path: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "SIBYL_TEST_SECRET": "do-not-print"}
    process = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--dataset-manifest",
            str(tmp_path / "missing.json"),
            "--protocol",
            str(tmp_path / "missing-protocol.json"),
            "--as-of",
            "2026-03-06",
            "--out-dir",
            str(tmp_path / "output"),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert process.returncode != 0
    assert process.stdout == ""
    assert "cannot read protocol" in process.stderr
    assert "do-not-print" not in process.stderr
