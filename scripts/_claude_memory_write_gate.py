#!/usr/bin/env python3
"""PreToolUse(Write) hook: refuse a NEW auto-memory file that duplicates an existing lesson.

WHY (transcript forensics 2026-09-09, "What this rules out"): 126 ``feedback_*``
files exist, the verify-before-asserting lesson lives under 21 names, nine
files say "this is the 2nd/3rd time", and zero of them fired on the day's
twelve wrong claims. A lesson that already exists gets a sequel SECTION in the
existing file, not a sibling file — and prose asking for that does not fire,
so this is a hook.

SCOPE: fires only when ``tool_name == "Write"`` and ``tool_input.file_path`` is
a ``.md`` inside a Claude auto-memory dir (``$CLAUDE_CONFIG_DIR/projects/<slug>/
memory/``, ``~/.claude`` by default, or ``$SIBYL_MEMORY_DIR``). ``MEMORY.md``
(the index) is exempt. Edits are never gated — Edit IS the sanctioned path.

RULES
  0. Empty rule — an empty/whitespace Write to a NEW file in a memory dir is
     BLOCKED ("a lesson is never empty"): it is the bypass that creates the
     file so the real lesson can arrive through an ungated Edit.
  1. Signature rule — compute the new content's signature (recipe in
     ``memory_signature_index.py``); if a DIFFERENT existing file carries the
     same signature AND the Jaccard overlap of the two files' FULL content-word
     sets is ≥ 0.5 → BLOCK, naming that file. Same signature below 0.5 →
     allow with a stderr "near-duplicate of X — consider a section there"
     note. Same filename → allow (an overwrite of itself). Otherwise allow
     and record the signature in ``<memory dir>/.signatures.json``. The index
     is built lazily under a 6 s budget (``SIBYL_MEMORY_INDEX_BUDGET_S``);
     over budget ⇒ this rule is skipped with a note — build it offline with
     ``just memory-index``. The CLASS rule below is the real gate; this one
     catches the re-written sibling.
  2. Class rule — a NEW ``feedback_*`` file whose ``description:`` contains one
     of the CLASS_PHRASES is blocked unless the target IS that phrase's
     canonical file (a lesson of class A written under class B's canonical
     name is still a misfile). The reason names the canonical file to Edit.

Input: PreToolUse JSON on stdin (``.tool_name``, ``.tool_input.file_path``,
``.tool_input.content``). Exit 0 allow, exit 2 block (reason on stderr).
Fails OPEN on any internal error. Bypass: ``SIBYL_MEMORY_GATE_DISABLE=1``.

Hooks registered for one event run in PARALLEL, not in settings order; this
one shares Write with ``_claude_frozen_model_guard.sh`` and depends on it
for nothing.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _claude_hook_common as common  # noqa: E402
import memory_signature_index as msi  # noqa: E402

HOOK = "memory_write_gate"
NEAR_DUPLICATE_JACCARD = 0.5
DEFAULT_INDEX_BUDGET_S = 6.0
DEFAULT_LOCK_TIMEOUT_S = 5.0

#: Phrase (lowercase substring of the description) → the ONE file that lesson class lives in.
#: Phrases are ANCHORED to the lesson, not to a word: "provenance" alone would misroute a
#: ledger-provenance-stamp lesson; "verify before" would catch "verify before deploying".
CLASS_PHRASES: dict[str, str] = {
    "provenance or flag": "feedback_provenance_or_flag_no_third_state.md",
    "no third state": "feedback_provenance_or_flag_no_third_state.md",
    "verify before assert": "feedback_provenance_or_flag_no_third_state.md",
    "quote the oracle": "feedback_provenance_or_flag_no_third_state.md",
    "a claim is not": "feedback_provenance_or_flag_no_third_state.md",
    "not the system of record": "feedback_config_file_is_the_sot_not_the_doc.md",
}


def _memory_path_pattern() -> re.Pattern[str]:
    base = re.escape(str(common.config_dir()))
    return re.compile(base + r"/projects/[^/]+/memory/[^/]+\.md\Z")


def memory_dir_for(file_path: Path) -> Path | None:
    """The memory dir containing ``file_path``, or None when the write is out of scope."""
    override = os.environ.get("SIBYL_MEMORY_DIR")
    if override:
        od = Path(override)
        if file_path.parent == od and file_path.suffix == ".md":
            return od
    if _memory_path_pattern().search(str(file_path)):
        return file_path.parent
    return None


def _log_block(predicate: str, file_path: Path, existing: str, payload: dict) -> None:
    common.append_jsonl(
        common.state_file("hook_blocks.log", payload, env_var="SIBYL_HOOK_BLOCKS_LOG"),
        {
            "ts": common.now_iso(),
            "hook": HOOK,
            "predicate": predicate,
            "command": f"Write {file_path}",
            "existing": existing,
            "outcome": common.OUTCOME_BLOCKED,
        },
    )


def _note(msg: str) -> None:
    print(f"[{HOOK}] {msg}", file=sys.stderr)


def _index_budget_s() -> float:
    try:
        return float(os.environ.get("SIBYL_MEMORY_INDEX_BUDGET_S", DEFAULT_INDEX_BUDGET_S))
    except ValueError:
        return DEFAULT_INDEX_BUDGET_S


def _lock_timeout_s() -> float:
    try:
        return float(os.environ.get("SIBYL_MEMORY_INDEX_LOCK_TIMEOUT_S", DEFAULT_LOCK_TIMEOUT_S))
    except ValueError:
        return DEFAULT_LOCK_TIMEOUT_S


def decide(payload: dict) -> int:
    if os.environ.get("SIBYL_MEMORY_GATE_DISABLE"):
        return 0
    if common.tool_name_of(payload, HOOK) != "Write":
        return 0
    tool_input = payload.get("tool_input") or {}
    raw_path = tool_input.get("file_path")
    if not raw_path:
        return 0
    file_path = Path(str(raw_path))
    memory_dir = memory_dir_for(file_path)
    if memory_dir is None or file_path.name in msi.EXEMPT_FILES:
        return 0
    content = str(tool_input.get("content") or "")
    is_new = not file_path.exists()

    # ── Rule 0: an empty NEW file is the Edit-bypass, not a lesson ──
    if not content.strip():
        if is_new:
            _log_block("empty_new_file", file_path, "", payload)
            return common.block(
                "MEMORY WRITE-GATE BLOCK: a lesson is never empty",
                [
                    f"New file:  {file_path.name}",
                    "",
                    "An empty Write creates the file so the real text can arrive by an",
                    "ungated Edit — the class and signature rules only see NEW files.",
                    "Write the lesson in one Write, or Edit the canonical file instead.",
                    "",
                    "Bypass (deliberate): SIBYL_MEMORY_GATE_DISABLE=1",
                ],
            )
        return 0

    with msi.index_lock(memory_dir, timeout_s=_lock_timeout_s()) as locked:
        return _decide_locked(payload, file_path, memory_dir, content, is_new, locked)


def _decide_locked(
    payload: dict, file_path: Path, memory_dir: Path, content: str, is_new: bool, locked: bool
) -> int:
    """Rules 1 and 2 with the index READ, MODIFIED and WRITTEN under one lock.

    ``save_index`` is atomic per write, which prevented a torn file but not a
    LOST UPDATE — two hooks each reading, adding one entry and replacing the
    file leaves one entry gone. ``locked`` is False when the lock could not be
    taken in time: the rules still run (they only READ), the index update is
    skipped rather than blocking the session.
    """
    # ── Rule 1: signature + Jaccard ─────────────────────────────────
    sig = msi.signature_of_text(content)
    index: dict[str, str] | None = {}
    if memory_dir.is_dir():
        index = msi.load_or_build_index(memory_dir, budget_s=_index_budget_s())
        if index is None:
            _note(
                f"signature index build exceeded {_index_budget_s():g}s — signature rule "
                "skipped this write; build it offline with `just memory-index`"
            )
    existing = (index or {}).get(sig)
    if index is not None and existing and existing != file_path.name:
        existing_path = memory_dir / existing
        # Re-verify against disk: Edits bypass this hook, so the index can be
        # stale. A stale entry is dropped, never enforced.
        if existing_path.is_file() and msi.signature_of_file(existing_path) == sig:
            overlap = msi.jaccard(
                msi.content_tokens(content),
                msi.content_tokens(existing_path.read_bytes().decode("utf-8", errors="replace")),
            )
            if overlap >= NEAR_DUPLICATE_JACCARD:
                _log_block("duplicate_signature", file_path, existing, payload)
                return common.block(
                    "MEMORY WRITE-GATE BLOCK: this lesson already exists",
                    [
                        f"New file:       {file_path.name}",
                        f"Existing file:  {existing}",
                        f"Signature:      {sig[:16]}…  (same top-12 content words; "
                        f"content overlap J={overlap:.2f} ≥ {NEAR_DUPLICATE_JACCARD})",
                        "",
                        f"Edit that file instead ({existing_path}); a lesson that already",
                        "exists gets a sequel section, not a sibling. 21 names for one",
                        "lesson is how zero of them fired on 2026-09-08.",
                        "",
                        "Bypass (deliberate): SIBYL_MEMORY_GATE_DISABLE=1",
                    ],
                )
            _note(
                f"near-duplicate of {existing} (same signature, content overlap "
                f"J={overlap:.2f} < {NEAR_DUPLICATE_JACCARD}) — consider a section there"
            )
        else:
            index.pop(sig, None)

    # ── Rule 2: lesson class (new feedback_* files only) ────────────
    if file_path.name.startswith("feedback_") and is_new:
        desc = msi.description_of(content)
        for phrase, canonical in CLASS_PHRASES.items():
            if phrase in desc and file_path.name != canonical:
                _log_block(f"class:{phrase}", file_path, canonical, payload)
                return common.block(
                    "MEMORY WRITE-GATE BLOCK: this lesson CLASS already has a canonical file",
                    [
                        f"New file:        {file_path.name}",
                        f"Description hit: {phrase!r}",
                        f"Canonical file:  {canonical}",
                        "",
                        f"Edit {memory_dir / canonical} — add a dated section there.",
                        "The verify-before-asserting family already has 21 siblings;",
                        "a 22nd file is not a new lesson, it is the same lesson unread.",
                        "",
                        "Bypass (deliberate): SIBYL_MEMORY_GATE_DISABLE=1",
                    ],
                )

    # ── Allow: record the signature (drop any stale entry for this filename) ──
    if locked and index is not None and memory_dir.is_dir():
        for k in [k for k, v in index.items() if v == file_path.name]:
            del index[k]
        index[sig] = file_path.name
        msi.save_index(memory_dir, index)
    return 0


def main() -> int:
    return decide(common.read_payload(HOOK))


if __name__ == "__main__":
    raise SystemExit(common.run_fail_open(main, HOOK))
