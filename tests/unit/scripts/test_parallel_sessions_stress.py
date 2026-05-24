"""Wraps ``scripts/test_parallel_sessions.sh`` so PR CI runs the guard stress test.

The shell test verifies the three layers of the session guard (`scripts/_session-guard.sh`)
fire correctly under conditions equivalent to the 2026-05-14 branch-hijack bug:

  Test A — claude/* branch in main checkout → guard refuses
  Test B — branch ≠ session metadata → guard refuses
  Test C — wrong cwd vs session.worktree → guard refuses
  Test D — dual-session registry claim on same branch → guard refuses
  Test E — clean session in own worktree → guard passes (×4)
  Test F — SIBYL_SESSION_GUARD_DISABLE=1 bypass → guard skips
  Test G — CLAUDE_CODE_REMOTE=true cloud bypass → guard skips

CI runners may not always have ``jq``; the shell test exits 77 (autotools
"skip" convention) — we map that to a pytest skip so missing-jq doesn't fail
the build.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_STRESS_SCRIPT = _REPO_ROOT / "scripts" / "test_parallel_sessions.sh"


def test_parallel_session_guard_stress():
    if not _STRESS_SCRIPT.exists():
        pytest.fail(f"stress test script missing: {_STRESS_SCRIPT}")
    if shutil.which("jq") is None:
        pytest.skip("jq not installed — session guard requires it; skipping stress test")
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")

    result = subprocess.run(
        ["bash", str(_STRESS_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode == 77:
        pytest.skip("stress test self-skipped (missing prereq)")
    if result.returncode != 0:
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        pytest.fail(
            f"parallel-session stress test failed (exit {result.returncode}). "
            "See stdout/stderr above; the shell test prints PASS/FAIL per case."
        )
    # Sanity — at least the expected pass count is present in output
    assert "passed: 10" in result.stdout, (
        f"stress test claimed success but didn't pass all 10 cases. stdout=\n{result.stdout}"
    )
