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
    new = """---
name: feedback_ci_log_tails_hide_the_first_failure
description: "A CI log tail shows the LAST failure; the first one scrolled off the top."
---

Reading only the tail of a job log meant every diagnosis chased the final
cascade error instead of the assertion that started it.
"""
    payload = _write_payload(memory_dir, "feedback_ci_log_tails.md", new)
    res = _run(payload, memory_dir)
    assert res.returncode == 0, res.stderr
    index = json.loads((memory_dir / msi.INDEX_NAME).read_text())
    assert index[msi.signature_of_text(new)] == "feedback_ci_log_tails.md"


# R14 — Jaccard runs against ALL files, not only after an exact signature hit


def test_a_rewrite_with_a_DIFFERENT_signature_is_still_caught(memory_dir: Path):
    """The signature is the top-12 words of the description + opening paragraph.
    Reordering that paragraph changes the signature, and the old gate then never
    computed Jaccard at all — the rewrite sailed through."""
    body = LESSON_A.split("---\n\n", 1)[1]
    reordered = (
        "---\nname: feedback_push_verify_again\n"
        'description: "Verify the remote head after every push; a tail-piped push hid '
        'two hung SSH pushes."\n---\n\n' + body
    )
    assert msi.signature_of_text(reordered) != msi.signature_of_text(LESSON_A)
    res = _run(_write_payload(memory_dir, "feedback_push_verify_again.md", reordered), memory_dir)
    assert res.returncode == 2, res.stderr
    assert "feedback_verify_remote_head_after_every_push.md" in res.stderr
    assert (
        json.loads((memory_dir / "hook_blocks.log").read_text().splitlines()[-1])["predicate"]
        == "duplicate_signature"
    )


def test_class_rule_runs_on_an_OVERWRITE_not_only_a_new_file(memory_dir: Path):
    """R16: gating only NEW files left 'create an innocuous file, then overwrite it
    with the misfiled lesson' as a two-step evasion."""
    innocuous = _feedback("feedback_two_step", "A lesson about pager cadence and nothing else.")
    assert (
        _run(_write_payload(memory_dir, "feedback_two_step.md", innocuous), memory_dir).returncode
        == 0
    )
    (memory_dir / "feedback_two_step.md").write_text(innocuous)
    misfiled = _feedback("feedback_two_step", "Quote the oracle in the same message.")
    res = _run(_write_payload(memory_dir, "feedback_two_step.md", misfiled), memory_dir)
    assert res.returncode == 2, res.stderr
    assert "feedback_provenance_or_flag_no_third_state.md" in res.stderr


# A13 — a signature collision is confirmed by Jaccard over the FULL content-word sets


def test_same_signature_but_different_body_is_allowed_with_a_near_duplicate_note(
    memory_dir: Path,
):
    tail = " ".join(f"unrelatedword{i} otherterm{i}" for i in range(120))
    different = LESSON_A + "\n## Long unrelated tail\n" + tail + "\n"
    assert msi.signature_of_text(different) == msi.signature_of_text(LESSON_A)
    assert msi.jaccard(msi.content_tokens(different), msi.content_tokens(LESSON_A)) < 0.5
    res = _run(_write_payload(memory_dir, "feedback_something_else.md", different), memory_dir)
    assert res.returncode == 0, res.stderr
    assert "near-duplicate of feedback_verify_remote_head_after_every_push.md" in res.stderr
    assert "consider a section there" in res.stderr


def test_block_message_reports_the_content_overlap(memory_dir: Path):
    res = _run(_write_payload(memory_dir, "feedback_twin.md", LESSON_A_SIBLING), memory_dir)
    assert res.returncode == 2
    assert "Overlap:" in res.stderr and "J=" in res.stderr
    assert "full content-word sets" in res.stderr


# A14 — index build budget + atomic write


def test_index_build_over_budget_skips_the_signature_rule_with_a_note(memory_dir: Path):
    payload = _write_payload(memory_dir, "feedback_push_verify_remote_again.md", LESSON_A_SIBLING)
    res = _run(payload, memory_dir, {"SIBYL_MEMORY_INDEX_BUDGET_S": "0"})
    assert res.returncode == 0, res.stderr
    assert "signature index build exceeded 0s" in res.stderr
    assert "just memory-index" in res.stderr
    assert not (memory_dir / msi.INDEX_NAME).exists()  # never a partial index
    assert not list(memory_dir.glob(".signatures.*.tmp"))
    # With the budget back to normal the same write is blocked.
    assert _run(payload, memory_dir).returncode == 2


def test_build_index_returns_none_when_over_budget_and_save_is_atomic(memory_dir: Path):
    assert msi.build_index(memory_dir, budget_s=-1.0) is None
    index = msi.build_index(memory_dir)
    assert index is not None
    msi.save_index(memory_dir, index)
    assert json.loads((memory_dir / msi.INDEX_NAME).read_text()) == index
    assert not list(memory_dir.glob(".signatures.*.tmp"))


# A15 — an empty Write to a NEW memory file is the Edit-bypass


def test_empty_write_to_any_memory_file_is_blocked(memory_dir: Path):
    for content in ("", "\n", "   \n\t"):
        res = _run(_write_payload(memory_dir, "feedback_placeholder.md", content), memory_dir)
        assert res.returncode == 2, (repr(content), res.stderr)
        assert "a lesson is never empty" in res.stderr
    rec = json.loads((memory_dir / "hook_blocks.log").read_text().strip().splitlines()[-1])
    assert rec["predicate"] == "empty_write" and rec["outcome"] == "blocked"
    # R16: emptying an EXISTING file is the same bypass with one more step.
    existing = _write_payload(memory_dir, "feedback_kalshi_fee_rounding.md", "")
    res = _run(existing, memory_dir)
    assert res.returncode == 2, res.stderr
    assert "one step longer" in res.stderr


# A16 — scope derives from CLAUDE_CONFIG_DIR, not a hardcoded ~/.claude


def test_scope_follows_claude_config_dir(tmp_path: Path):
    config = tmp_path / "cfg"
    mem = config / "projects" / "-Users-x-rice-sibyl" / "memory"
    mem.mkdir(parents=True)
    content = """---
name: feedback_quote_the_oracle_again
description: "Quote the oracle in the same message or tag UNVERIFIED."
---

Body.
"""
    payload = {
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(mem / "feedback_quote_the_oracle_again.md"),
            "content": content,
        },
    }
    env = {
        **os.environ,
        "CLAUDE_CONFIG_DIR": str(config),
        "SIBYL_HOOK_BLOCKS_LOG": str(tmp_path / "b.log"),
    }
    env.pop("SIBYL_MEMORY_DIR", None)
    env.pop("SIBYL_MEMORY_GATE_DISABLE", None)
    res = subprocess.run(
        [sys.executable, str(_GATE)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode == 2, res.stderr
    assert "feedback_provenance_or_flag_no_third_state.md" in res.stderr
    # The same path under a DIFFERENT config dir is out of scope.
    env["CLAUDE_CONFIG_DIR"] = str(tmp_path / "other-cfg")
    res = subprocess.run(
        [sys.executable, str(_GATE)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode == 0, res.stderr


# A8 — class phrases are anchored to the lesson; the canonical must be THAT class's file


def _feedback(name: str, description: str) -> str:
    return f'---\nname: {name}\ndescription: "{description}"\n---\n\nBody unique to {name}.\n'


@pytest.mark.parametrize(
    "description",
    [
        "Verify before deploying: run the smoke test on gmk first.",
        "The ledger provenance stamp rides every alpha-event row.",
        "Check the artifact provenance before re-scoring a model.",
    ],
)
def test_class_rule_does_not_fire_on_bare_words(memory_dir: Path, description: str):
    payload = _write_payload(
        memory_dir, "feedback_new_thing.md", _feedback("feedback_new_thing", description)
    )
    res = _run(payload, memory_dir)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(
    "description",
    [
        "Provenance or flag — there is no third state for a claim.",
        "Quote the oracle in the same message.",
        "A claim is not a measurement; verify before asserting.",
    ],
)
def test_class_rule_fires_on_anchored_phrases(memory_dir: Path, description: str):
    payload = _write_payload(
        memory_dir, "feedback_new_thing.md", _feedback("feedback_new_thing", description)
    )
    res = _run(payload, memory_dir)
    assert res.returncode == 2, res.stderr
    assert "feedback_provenance_or_flag_no_third_state.md" in res.stderr


def test_class_rule_blocks_a_lesson_written_under_the_OTHER_canonical_name(memory_dir: Path):
    """A provenance-class lesson filed as the config-SoT canonical is still a misfile."""
    name = "feedback_config_file_is_the_sot_not_the_doc"
    content = _feedback(name, "Quote the oracle in the same message or tag UNVERIFIED.")
    res = _run(_write_payload(memory_dir, f"{name}.md", content), memory_dir)
    assert res.returncode == 2, res.stderr
    assert "Canonical file:  feedback_provenance_or_flag_no_third_state.md" in res.stderr
    # And the config-SoT phrase under its OWN canonical name is fine.
    ok = _feedback(name, "systemctl cat is not the system of record; the config file is.")
    assert _run(_write_payload(memory_dir, f"{name}.md", ok), memory_dir).returncode == 0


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


def test_fails_open_on_garbage_payload(memory_dir: Path, tmp_path: Path):
    """Garbage in ⇒ allow, quietly. The blocks log is redirected DELIBERATELY.

    Until 2026-09-10 this test passed no ``SIBYL_HOOK_BLOCKS_LOG``, so the
    ``hook_error`` row it provokes landed in the operator's live
    ``~/.claude/projects/<slug>/hook_blocks.log`` and read there as a harness
    incompatibility (#2169). ``conftest._isolate_hook_logs`` now makes that
    impossible suite-wide; this call is explicit because it reads the row back.
    """
    blocks = tmp_path / "hook_blocks.log"
    env = {
        **os.environ,
        "SIBYL_MEMORY_DIR": str(memory_dir),
        "SIBYL_HOOK_BLOCKS_LOG": str(blocks),
    }
    res = subprocess.run(
        [sys.executable, str(_GATE)], input="{not json", capture_output=True, text=True, env=env
    )
    assert res.returncode == 0
    assert "Traceback" not in res.stderr
    rec = json.loads(blocks.read_text().splitlines()[-1])
    assert rec["hook"] == "memory_write_gate" and rec["predicate"] == "hook_error"
    assert "unparseable payload on stdin" in rec["command"]


def test_bypass_env(memory_dir: Path):
    payload = _write_payload(memory_dir, "feedback_sibling.md", LESSON_A_SIBLING)
    assert _run(payload, memory_dir, {"SIBYL_MEMORY_GATE_DISABLE": "1"}).returncode == 0


def test_a_stale_index_entry_never_names_the_wrong_file(memory_dir: Path):
    """The index can be stale (Edits bypass this hook), so it must not be the thing
    that decides. Under R14 the verdict comes from the content scan: the block names
    the REAL twin, never the file a stale pointer happened to name."""
    sig = msi.signature_of_text(LESSON_A)
    msi.save_index(memory_dir, {sig: "feedback_kalshi_fee_rounding.md"})
    res = _run(_write_payload(memory_dir, "feedback_brand_new.md", LESSON_A_SIBLING), memory_dir)
    assert res.returncode == 2, res.stderr
    assert "feedback_verify_remote_head_after_every_push.md" in res.stderr
    assert "feedback_kalshi_fee_rounding.md" not in res.stderr


# R21 — the index update is read-modify-write, so it needs a LOCK, not just an
# atomic write. Two hooks that each read, add one entry and replace the file
# leave one entry GONE.


def test_contending_writes_do_not_lose_index_entries(memory_dir: Path):
    """Eight writers lined up on the SAME read-modify-write.

    The parent holds the lock while every child starts, so they all reach the
    index at once — the exact interleaving that loses updates. Serialized by the
    lock, all eight entries survive; without it they all read the same (absent)
    index, each save base+their own, and the last writer wins.
    """
    import concurrent.futures
    import time

    lessons = {
        f"feedback_concurrent_{i}.md": (
            f"---\nname: feedback_concurrent_{i}\n"
            f'description: "Distinct lesson {i} about topic{i} widget{i} lever{i}."\n---\n\n'
            f"Body about topic{i} widget{i} lever{i} and nothing else at all.\n"
        )
        for i in range(8)
    }
    # The pool must OUTLIVE the lock: its __exit__ joins every child, so shutting
    # it down inside the `with` would wait for children that are waiting for us.
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    try:
        with msi.index_lock(memory_dir) as held:
            assert held is True
            futures = [
                pool.submit(
                    _run,
                    _write_payload(memory_dir, name, content),
                    memory_dir,
                    {"SIBYL_MEMORY_INDEX_LOCK_TIMEOUT_S": "20"},
                )
                for name, content in lessons.items()
            ]
            time.sleep(1.0)  # every child is now blocked on the lock we hold
        results = [f.result(timeout=60) for f in futures]
    finally:
        pool.shutdown(wait=True)
    assert [r.returncode for r in results] == [0] * 8, [r.stderr for r in results if r.returncode]
    index = json.loads((memory_dir / msi.INDEX_NAME).read_text())
    for name, content in lessons.items():
        assert index.get(msi.signature_of_text(content)) == name, (
            f"{name} was lost from the index: {sorted(index.values())}"
        )


def test_index_lock_times_out_instead_of_blocking_the_session(memory_dir: Path):
    """A hook that WAITS on a lock is worse than an index one entry stale: the rules
    still run (they only READ), only the index UPDATE is skipped."""
    fresh = (
        "---\nname: feedback_while_locked\n"
        'description: "An unrelated lesson about lockstep cadence and pager fatigue."\n---\n\n'
        "Body about lockstep cadence, pager fatigue and nothing else whatsoever.\n"
    )
    with msi.index_lock(memory_dir) as first:
        assert first is True
        # flock is per open-file-description, so the child really contends here.
        res = _run(
            _write_payload(memory_dir, "feedback_while_locked.md", fresh),
            memory_dir,
            {"SIBYL_MEMORY_INDEX_LOCK_TIMEOUT_S": "0.2"},
        )
    assert res.returncode == 0, res.stderr
    index = json.loads((memory_dir / msi.INDEX_NAME).read_text())
    assert msi.signature_of_text(fresh) not in index  # the update was skipped, not lost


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
