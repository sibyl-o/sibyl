"""Tests for the auto-memory write-gate (H1): ``scripts/_claude_memory_write_gate.py``
+ ``scripts/memory_signature_index.py``.

Drives the hook as a subprocess with a canned PreToolUse payload, exactly as
Claude Code does, and asserts exit code + reason text. ``SIBYL_MEMORY_DIR``
points the gate at a tmp dir so the operator's real memory is never touched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
_GATE = _SCRIPTS / "_claude_memory_write_gate.py"
_INDEX_CLI = _SCRIPTS / "memory_signature_index.py"

sys.path.insert(0, str(_SCRIPTS))
import memory_signature_index as msi  # noqa: E402

LESSON_A = """---
name: feedback_verify_remote_head_after_every_push
description: "A git push piped through tail masked two hung SSH pushes; verify the remote head after every push."
metadata:
  type: feedback
---

On 2026-09-07 two pushes silently did not land: the SSH transport hung and the
pipe into tail swallowed the error, so the PR looked pushed but the remote never moved.

## Detail
More text that differs between siblings and must NOT affect the signature.
"""

# Same description + opening paragraph, different filename, different tail.
LESSON_A_SIBLING = LESSON_A.replace("More text that differs", "A totally different tail")

LESSON_B = """---
name: feedback_kalshi_fee_rounding
description: "Kalshi rounds fees to $0.000001, not a whole cent; kalshi_fee_cents over-charges at small sizes."
---

The fee schedule rounds to the micro-dollar. Our helper rounds up to a whole cent,
so a 2-cent contract at n=1 is charged 7.29x the true fee.
"""


def _run(
    payload: dict, memory_dir: Path, extra_env: dict | None = None
) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "SIBYL_MEMORY_DIR": str(memory_dir),
        "SIBYL_HOOK_BLOCKS_LOG": str(memory_dir / "hook_blocks.log"),
    }
    env.pop("SIBYL_MEMORY_GATE_DISABLE", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(_GATE)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def _write_payload(memory_dir: Path, name: str, content: str, tool: str = "Write") -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {"file_path": str(memory_dir / name), "content": content},
    }


@pytest.fixture
def memory_dir(tmp_path: Path) -> Path:
    d = tmp_path / "memory"
    d.mkdir()
    (d / "MEMORY.md").write_text("- [index](x.md)\n")
    (d / "feedback_verify_remote_head_after_every_push.md").write_text(LESSON_A)
    (d / "feedback_kalshi_fee_rounding.md").write_text(LESSON_B)
    return d


# ── signature recipe ────────────────────────────────────────────────


def test_signature_is_deterministic_and_ignores_tail():
    assert msi.signature_of_text(LESSON_A) == msi.signature_of_text(LESSON_A)
    assert msi.signature_of_text(LESSON_A) == msi.signature_of_text(LESSON_A_SIBLING)
    assert msi.signature_of_text(LESSON_A) != msi.signature_of_text(LESSON_B)


def test_signature_tokens_are_sorted_stopword_free_and_capped():
    toks = msi.signature_tokens(LESSON_A)
    assert toks == sorted(toks)
    assert len(toks) <= msi.TOP_N
    assert not (set(toks) & msi.STOPWORDS)
    assert "push" in toks or "pushes" in toks


def test_description_of_strips_quotes():
    assert msi.description_of(LESSON_A).startswith("a git push piped through tail")


# ── the gate ────────────────────────────────────────────────────────


def test_near_identical_sibling_is_blocked_and_names_existing_file(memory_dir: Path):
    payload = _write_payload(memory_dir, "feedback_push_verify_remote_again.md", LESSON_A_SIBLING)
    res = _run(payload, memory_dir)
    assert res.returncode == 2, res.stderr
    assert "feedback_verify_remote_head_after_every_push.md" in res.stderr
    assert "Edit that file instead" in res.stderr
    assert "sequel section, not a sibling" in res.stderr
    # Telemetry line landed.
    log = (memory_dir / "hook_blocks.log").read_text().strip().splitlines()
    rec = json.loads(log[-1])
    assert rec["hook"] == "memory_write_gate"
    assert rec["predicate"] == "duplicate_signature"
    # Lazily-built index exists.
    assert (memory_dir / msi.INDEX_NAME).is_file()


def test_overwrite_of_itself_is_allowed(memory_dir: Path):
    payload = _write_payload(
        memory_dir, "feedback_verify_remote_head_after_every_push.md", LESSON_A_SIBLING
    )
    res = _run(payload, memory_dir)
    assert res.returncode == 0, res.stderr


def test_new_distinct_lesson_is_allowed_and_recorded(memory_dir: Path):
    new = LESSON_B.replace("Kalshi rounds fees", "Polymarket rounds fees").replace(
        "micro-dollar", "half-cent"
    )
    payload = _write_payload(memory_dir, "feedback_polymarket_fee_rounding.md", new)
    res = _run(payload, memory_dir)
    assert res.returncode == 0, res.stderr
    index = json.loads((memory_dir / msi.INDEX_NAME).read_text())
    assert index[msi.signature_of_text(new)] == "feedback_polymarket_fee_rounding.md"


def test_class_rule_blocks_new_verify_before_sibling(memory_dir: Path):
    content = """---
name: feedback_verify_before_you_say_merged
description: "Verify before asserting that a PR merged — quote gh pr view in the same message."
---

Body text unique enough to miss the signature rule entirely, so this exercises the class rule.
"""
    payload = _write_payload(memory_dir, "feedback_verify_before_you_say_merged.md", content)
    res = _run(payload, memory_dir)
    assert res.returncode == 2, res.stderr
    assert "feedback_provenance_or_flag_no_third_state.md" in res.stderr
    assert "Edit " in res.stderr


def test_class_rule_allows_the_canonical_file_itself(memory_dir: Path):
    content = """---
name: feedback_provenance_or_flag_no_third_state
description: "Provenance or flag: verify before asserting, quote the oracle or tag UNVERIFIED."
---

The canonical lesson, being (re)written under its own name.
"""
    payload = _write_payload(memory_dir, "feedback_provenance_or_flag_no_third_state.md", content)
    res = _run(payload, memory_dir)
    assert res.returncode == 0, res.stderr


def test_memory_index_and_non_memory_paths_are_out_of_scope(memory_dir: Path, tmp_path: Path):
    res = _run(_write_payload(memory_dir, "MEMORY.md", LESSON_A_SIBLING), memory_dir)
    assert res.returncode == 0
    other = tmp_path / "elsewhere"
    other.mkdir()
    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": str(other / "feedback_x.md"), "content": LESSON_A_SIBLING},
    }
    assert _run(payload, memory_dir).returncode == 0


def test_edit_tool_is_never_gated(memory_dir: Path):
    payload = _write_payload(memory_dir, "feedback_sibling.md", LESSON_A_SIBLING, tool="Edit")
    assert _run(payload, memory_dir).returncode == 0


def test_fails_open_on_garbage_payload(memory_dir: Path):
    env = {**os.environ, "SIBYL_MEMORY_DIR": str(memory_dir)}
    res = subprocess.run(
        [sys.executable, str(_GATE)], input="{not json", capture_output=True, text=True, env=env
    )
    assert res.returncode == 0
    assert "failing OPEN" in res.stderr


def test_bypass_env(memory_dir: Path):
    payload = _write_payload(memory_dir, "feedback_sibling.md", LESSON_A_SIBLING)
    assert _run(payload, memory_dir, {"SIBYL_MEMORY_GATE_DISABLE": "1"}).returncode == 0


def test_stale_index_entry_is_dropped_not_enforced(memory_dir: Path):
    # Index claims LESSON_A's signature belongs to a file whose content has since changed.
    sig = msi.signature_of_text(LESSON_A)
    msi.save_index(memory_dir, {sig: "feedback_kalshi_fee_rounding.md"})
    payload = _write_payload(memory_dir, "feedback_brand_new.md", LESSON_A_SIBLING)
    res = _run(payload, memory_dir)
    # LESSON_A itself still exists under its own name but is NOT in the index;
    # the stale pointer to the fee file must not block, and the real twin is
    # only found once the index is rebuilt.
    assert res.returncode == 0, res.stderr


# ── operator CLI ────────────────────────────────────────────────────


def test_report_duplicates_groups_twins(memory_dir: Path):
    (memory_dir / "feedback_push_twin.md").write_text(LESSON_A_SIBLING)
    res = subprocess.run(
        [
            sys.executable,
            str(_INDEX_CLI),
            "--memory-dir",
            str(memory_dir),
            "--report-duplicates",
            "--near",
            "0.5",
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "exact-signature duplicate groups: 1" in res.stdout
    assert "feedback_push_twin.md" in res.stdout
    assert "feedback_verify_remote_head_after_every_push.md" in res.stdout
    assert "near-duplicate pairs" in res.stdout


def test_rebuild_writes_index(memory_dir: Path):
    res = subprocess.run(
        [sys.executable, str(_INDEX_CLI), "--memory-dir", str(memory_dir), "--rebuild"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    index = json.loads((memory_dir / msi.INDEX_NAME).read_text())
    assert set(index.values()) == {
        "feedback_verify_remote_head_after_every_push.md",
        "feedback_kalshi_fee_rounding.md",
    }
