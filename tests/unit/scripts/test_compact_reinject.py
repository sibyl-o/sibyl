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

MEMORY_CAP = 6144
HANDOFF_CAP = 2560
TOTAL_CAP = 9500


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


def _touch(path: Path, when: int) -> None:
    os.utime(path, (when, when))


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
    _touch(old, 1_700_000_000)
    _touch(new, 1_800_000_000)
    return {"mem": mem, "handoff_root": handoff_root, "day": day}


def _env(fx: dict[str, Path]) -> dict[str, str]:
    return {
        "SIBYL_MEMORY_DIR": str(fx["mem"]),
        "SIBYL_HANDOFF_ROOT": str(fx["handoff_root"]),
        "SIBYL_TODAY": "2026-09-09",
    }


def test_emits_memory_handoff_and_reinjected_line(fixture_dirs):
    res = _run({"hook_event_name": "SessionStart", "source": "compact"}, _env(fixture_dirs))
    assert res.returncode == 0, res.stderr
    out = res.stdout
    assert out.startswith("RE-INJECTED AFTER COMPACTION at ")
    assert "claim after an Edit is FALSE for files whose Read was evicted; Read before Edit." in out
    assert "SENTINEL_MEMORY_LINE" in out
    assert "--- MEMORY.md (" in out
    assert "NEW_HANDOFF_BODY" in out
    assert "OLD_HANDOFF_BODY" not in out
    assert "handoff: " in out and "newest.md" in out
    assert "[TRUNCATED" not in out


# A12 — caps


def test_truncates_large_memory_at_6kb(fixture_dirs):
    big = fixture_dirs["mem"] / "MEMORY.md"
    big.write_text("x" * 30_000 + "\nTAIL_MARKER\n")
    res = _run({"source": "compact"}, _env(fixture_dirs))
    assert res.returncode == 0
    assert f"[TRUNCATED: showed the first {MEMORY_CAP} of" in res.stdout
    assert "TAIL_MARKER" not in res.stdout


def test_total_output_never_exceeds_9500_chars(fixture_dirs):
    (fixture_dirs["mem"] / "MEMORY.md").write_text("m" * 40_000)
    (fixture_dirs["day"] / "progress.md").write_text("h" * 40_000)
    res = _run({"source": "compact"}, _env(fixture_dirs))
    assert res.returncode == 0
    assert len(res.stdout) <= TOTAL_CAP
    assert "m" * MEMORY_CAP in res.stdout and "m" * (MEMORY_CAP + 1) not in res.stdout
    assert "h" * HANDOFF_CAP in res.stdout and "h" * (HANDOFF_CAP + 1) not in res.stdout
    assert res.stdout.rstrip().endswith("--- end handoff ---")  # nothing was cut by the ceiling


# A12 — stable handoff preference


def test_progress_md_wins_over_newer_files(fixture_dirs):
    prog = fixture_dirs["day"] / "progress.md"
    prog.write_text("# progress\nPROGRESS_BODY\n")
    _touch(prog, 1_600_000_000)  # OLDEST of the three
    out = _run({"source": "compact"}, _env(fixture_dirs)).stdout
    assert "PROGRESS_BODY" in out and "NEW_HANDOFF_BODY" not in out
    assert "handoff: " in out and "progress.md" in out


# R11 — the size cap applies at EVERY preference step


def test_oversized_progress_md_injects_its_TAIL(fixture_dirs):
    """progress.md is APPENDED to, so its head is the OLDEST 2.5 KB — a 40 KB running
    log was injecting the start of the day and calling it the state of the session."""
    prog = fixture_dirs["day"] / "progress.md"
    prog.write_text("OLDEST_PROGRESS_LINE\n" + ("filler line\n" * 4000) + "NEWEST_PROGRESS_LINE\n")
    _touch(prog, 1_600_000_000)
    out = _run({"source": "compact"}, _env(fixture_dirs)).stdout
    assert "NEWEST_PROGRESS_LINE" in out
    assert "OLDEST_PROGRESS_LINE" not in out
    assert "[tail]" in out and "last 2560 of" in out


def test_small_progress_md_still_injects_its_head(fixture_dirs):
    prog = fixture_dirs["day"] / "progress.md"
    prog.write_text("FIRST_PROGRESS_LINE\nPROGRESS_BODY\n")
    out = _run({"source": "compact"}, _env(fixture_dirs)).stdout
    assert "FIRST_PROGRESS_LINE" in out and "[tail]" not in out
    assert "first 2560 of" in out


def test_oversized_record_md_is_skipped_not_injected(fixture_dirs):
    """A *_record.md had NO size cap at all: a 70 KB dump named *_record.md won
    outright, and its first 2.5 KB is a header."""
    big = fixture_dirs["day"] / "panel_record.md"
    big.write_text("BIG_RECORD_HEAD\n" + ("x" * 40_000))
    _touch(big, 1_950_000_000)  # newest of everything
    out = _run({"source": "compact"}, _env(fixture_dirs)).stdout
    assert "BIG_RECORD_HEAD" not in out
    assert "NEW_HANDOFF_BODY" in out  # fell through to the next small candidate


# R11 / X3 — MEMORY.md keeps the HEAD, and the convention that makes that right


def test_memory_md_head_is_injected_and_the_convention_is_stated(fixture_dirs):
    """The index is NEWEST-FIRST, which is the ONLY reason the head is the live part.
    Reversing the file's order without revisiting this hook would silently start
    injecting the oldest 6 KB, so the convention is pinned here as well as in the
    script's own comment."""
    mem = fixture_dirs["mem"] / "MEMORY.md"
    mem.write_text("NEWEST_INDEX_LINE\n" + ("- filler entry\n" * 2000) + "OLDEST_INDEX_LINE\n")
    out = _run({"source": "compact"}, _env(fixture_dirs)).stdout
    assert "NEWEST_INDEX_LINE" in out
    assert "OLDEST_INDEX_LINE" not in out
    assert "newest-first, head shown" in out
    source = _SCRIPT.read_text(encoding="utf-8")
    assert "NEWEST-FIRST" in source and "the head IS the live part" in source


def test_record_wins_over_a_newer_raw_dump(fixture_dirs):
    rec = fixture_dirs["day"] / "panel_record.md"
    rec.write_text("# record\nRECORD_BODY\n")
    _touch(rec, 1_650_000_000)
    dump = fixture_dirs["day"] / "panel_raw.md"
    dump.write_text("RAW_DUMP_BODY " * 6000)  # ~84 KB, newest
    _touch(dump, 1_900_000_000)
    out = _run({"source": "compact"}, _env(fixture_dirs)).stdout
    assert "RECORD_BODY" in out and "RAW_DUMP_BODY" not in out


def test_newest_md_over_10kb_is_skipped_for_the_next_small_one(fixture_dirs):
    dump = fixture_dirs["day"] / "panel_raw.md"
    dump.write_text("RAW_DUMP_BODY " * 6000)
    _touch(dump, 1_900_000_000)
    out = _run({"source": "compact"}, _env(fixture_dirs)).stdout
    assert "NEW_HANDOFF_BODY" in out and "RAW_DUMP_BODY" not in out


def test_handoff_omitted_when_only_oversized_files_exist(fixture_dirs):
    for p in fixture_dirs["day"].glob("*.md"):
        p.unlink()
    (fixture_dirs["day"] / "huge.md").write_text("Z" * 20_000)
    out = _run({"source": "compact"}, _env(fixture_dirs)).stdout
    assert "handoff: " not in out and "Z" * 100 not in out
    assert "SENTINEL_MEMORY_LINE" in out


# source guard


def test_non_compact_source_is_a_noop(fixture_dirs):
    res = _run({"source": "startup"}, {"SIBYL_MEMORY_DIR": str(fixture_dirs["mem"])})
    assert res.returncode == 0
    assert res.stdout == ""


def test_source_guard_works_without_jq(fixture_dirs, tmp_path: Path):
    """A12: a broken/absent jq must not turn the guard into 'always emit'."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_jq = bin_dir / "jq"
    fake_jq.write_text("#!/usr/bin/env bash\nexit 127\n")
    fake_jq.chmod(0o755)
    env = {**_env(fixture_dirs), "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    assert _run({"source": "startup"}, env).stdout == ""
    assert _run({"source": "resume"}, env).stdout == ""
    out = _run({"hook_event_name": "SessionStart", "source": "compact"}, env).stdout
    assert "SENTINEL_MEMORY_LINE" in out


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
