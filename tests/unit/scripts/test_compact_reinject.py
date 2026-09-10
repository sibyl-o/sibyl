"""Tests for the post-compaction re-read hook (H2): ``scripts/_claude_compact_reinject.sh``.

Drives the script with a canned SessionStart payload and env overrides so it
reads a tmp MEMORY.md + handoff dir, never the operator's real ones.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "_claude_compact_reinject.sh"


def _run(payload: dict | None, env: dict[str, str]) -> subprocess.CompletedProcess:
    full_env = {**os.environ, **env}
    full_env.pop("SIBYL_COMPACT_REINJECT_DISABLE", None)
    return subprocess.run(
        ["bash", str(_SCRIPT)],
        input=json.dumps(payload) if payload is not None else "",
        capture_output=True,
        text=True,
        env=full_env,
        timeout=30,
    )


@pytest.fixture
def fixture_dirs(tmp_path: Path) -> dict[str, Path]:
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text("- [lesson one](feedback_one.md) — SENTINEL_MEMORY_LINE\n")
    handoff_root = tmp_path / "handoff"
    day = handoff_root / "2026-09-09"
    day.mkdir(parents=True)
    old = day / "older.md"
    old.write_text("# older\nOLD_HANDOFF_BODY\n")
    new = day / "newest.md"
    new.write_text("# newest\nNEW_HANDOFF_BODY\n")
    # Make mtimes unambiguous.
    os.utime(old, (1_700_000_000, 1_700_000_000))
    os.utime(new, (1_800_000_000, 1_800_000_000))
    return {"mem": mem, "handoff_root": handoff_root}


def test_emits_memory_handoff_and_reinjected_line(fixture_dirs):
    env = {
        "SIBYL_MEMORY_DIR": str(fixture_dirs["mem"]),
        "SIBYL_HANDOFF_ROOT": str(fixture_dirs["handoff_root"]),
        "SIBYL_TODAY": "2026-09-09",
    }
    res = _run({"hook_event_name": "SessionStart", "source": "compact"}, env)
    assert res.returncode == 0, res.stderr
    out = res.stdout
    assert out.startswith("RE-INJECTED AFTER COMPACTION at ")
    assert "claim after an Edit is FALSE for files whose Read was evicted; Read before Edit." in out
    assert "SENTINEL_MEMORY_LINE" in out
    assert "--- MEMORY.md (" in out
    assert "NEW_HANDOFF_BODY" in out
    assert "OLD_HANDOFF_BODY" not in out
    assert "newest handoff: " in out and "newest.md" in out
    assert "[TRUNCATED" not in out


def test_truncates_large_memory_at_25kb(fixture_dirs):
    big = fixture_dirs["mem"] / "MEMORY.md"
    big.write_text("x" * 30_000 + "\nTAIL_MARKER\n")
    env = {
        "SIBYL_MEMORY_DIR": str(fixture_dirs["mem"]),
        "SIBYL_HANDOFF_ROOT": str(fixture_dirs["handoff_root"]),
    }
    res = _run({"source": "compact"}, env)
    assert res.returncode == 0
    assert "[TRUNCATED: showed the first 25600 of" in res.stdout
    assert "TAIL_MARKER" not in res.stdout


def test_non_compact_source_is_a_noop(fixture_dirs):
    env = {"SIBYL_MEMORY_DIR": str(fixture_dirs["mem"])}
    res = _run({"source": "startup"}, env)
    assert res.returncode == 0
    assert res.stdout == ""


def test_missing_memory_fails_open(tmp_path: Path):
    env = {
        "SIBYL_MEMORY_DIR": str(tmp_path / "nope"),
        "SIBYL_HANDOFF_ROOT": str(tmp_path / "nohandoff"),
    }
    res = _run({"source": "compact"}, env)
    assert res.returncode == 0
    assert "RE-INJECTED AFTER COMPACTION" in res.stdout
    assert "MEMORY.md not found" in res.stderr


def test_bypass_env(fixture_dirs):
    env = {"SIBYL_MEMORY_DIR": str(fixture_dirs["mem"]), "SIBYL_COMPACT_REINJECT_DISABLE": "1"}
    res = subprocess.run(
        ["bash", str(_SCRIPT)],
        input="{}",
        capture_output=True,
        text=True,
        env={**os.environ, **env},
    )
    assert res.returncode == 0 and res.stdout == ""
