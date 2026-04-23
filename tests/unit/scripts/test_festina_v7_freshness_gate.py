"""Tests for scripts/festina_v7_freshness_gate.sh (Phase B4).

The gate is an ExecStartPre= for sibyl-festina-run.service.  It exits 0
when data/festina/equities_v7.json is <72h old, exit 1 (fail-closed)
when missing or stale.  Tests stand the shell script up end-to-end so
a refactor that breaks its exit contract fails loudly.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "festina_v7_freshness_gate.sh"


def _run_gate(
    *, artifact_path: Path | None = None, max_age_hours: str = "72"
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if artifact_path is not None:
        env["_TEST_PATH"] = str(artifact_path)
    env["SIBYL_FESTINA_V7_MAX_AGE_HOURS"] = max_age_hours
    return subprocess.run(
        ["/bin/bash", str(_SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )


class TestFreshnessGate:
    def test_fresh_artifact_passes(self, tmp_path: Path):
        artifact = tmp_path / "equities_v7.json"
        artifact.write_text('{"fresh": true}')
        result = _run_gate(artifact_path=artifact)
        assert result.returncode == 0, (
            f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )
        assert "OK" in result.stdout

    def test_missing_artifact_fails_closed(self, tmp_path: Path):
        missing = tmp_path / "nonexistent.json"
        result = _run_gate(artifact_path=missing)
        assert result.returncode == 1
        assert "ABORT" in result.stderr
        assert "does not exist" in result.stderr

    def test_stale_artifact_fails_closed(self, tmp_path: Path):
        artifact = tmp_path / "equities_v7.json"
        artifact.write_text('{"stale": true}')
        # Set mtime to 100 hours ago, max_age_hours=72 → stale
        import time

        mtime = time.time() - 100 * 3600
        os.utime(artifact, (mtime, mtime))
        result = _run_gate(artifact_path=artifact, max_age_hours="72")
        assert result.returncode == 1
        assert "ABORT" in result.stderr
        assert "100h old" in result.stderr

    def test_boundary_hour_passes(self, tmp_path: Path):
        # Artifact just under the limit (70h old, limit 72h) must pass.
        artifact = tmp_path / "equities_v7.json"
        artifact.write_text('{"boundary": true}')
        import time

        mtime = time.time() - 70 * 3600
        os.utime(artifact, (mtime, mtime))
        result = _run_gate(artifact_path=artifact, max_age_hours="72")
        assert result.returncode == 0
        assert "OK" in result.stdout

    def test_symlink_rejected(self, tmp_path: Path):
        """TOCTOU defense: symlinks are refused outright."""
        target = tmp_path / "real.json"
        target.write_text("{}")
        link = tmp_path / "link.json"
        link.symlink_to(target)
        result = _run_gate(artifact_path=link)
        assert result.returncode == 1
        assert "symlink" in result.stderr.lower()

    def test_custom_max_age_env_honored(self, tmp_path: Path):
        artifact = tmp_path / "equities_v7.json"
        artifact.write_text('{"custom": true}')
        import time

        mtime = time.time() - 10 * 3600  # 10h old
        os.utime(artifact, (mtime, mtime))
        # Fresh under default 72h, stale under 8h.
        assert _run_gate(artifact_path=artifact, max_age_hours="72").returncode == 0
        assert _run_gate(artifact_path=artifact, max_age_hours="8").returncode == 1
