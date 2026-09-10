#!/usr/bin/env python3
"""PreToolUse(Write) hook: refuse a NEW auto-memory file that duplicates an existing lesson.

WHY (transcript forensics 2026-09-09, "What this rules out"): 126 ``feedback_*``
files exist, the verify-before-asserting lesson lives under 21 names, nine
files say "this is the 2nd/3rd time", and zero of them fired on the day's
twelve wrong claims. A lesson that already exists gets a sequel SECTION in the
existing file, not a sibling file — and prose asking for that does not fire,
so this is a hook.

SCOPE: fires only when ``tool_name == "Write"`` and ``tool_input.file_path`` is
a ``.md`` inside a Claude auto-memory dir (``~/.claude/projects/<slug>/memory/``
or ``$SIBYL_MEMORY_DIR``). ``MEMORY.md`` (the index) is exempt. Edits are never
gated — Edit IS the sanctioned path.

RULES
  1. Signature rule — compute the new content's signature (recipe in
     ``memory_signature_index.py``); if a DIFFERENT existing file carries the
     same signature → BLOCK, naming that file. Same filename → allow (an
     overwrite of itself). Otherwise allow and record the signature in
     ``<memory dir>/.signatures.json`` (built lazily on first run).
  2. Class rule — a NEW ``feedback_*`` file whose ``description:`` contains one
     of the CLASS_PHRASES is blocked unless the target IS that class's
     canonical file. The reason names the canonical file to Edit.

Input: PreToolUse JSON on stdin (``.tool_name``, ``.tool_input.file_path``,
``.tool_input.content``). Exit 0 allow, exit 2 block (reason on stderr).
Fails OPEN on any internal error. Bypass: ``SIBYL_MEMORY_GATE_DISABLE=1``.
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

#: Phrase (lowercase substring of the description) → the ONE file that lesson class lives in.
CLASS_PHRASES: dict[str, str] = {
    "verify before": "feedback_provenance_or_flag_no_third_state.md",
    "check before asserting": "feedback_provenance_or_flag_no_third_state.md",
    "a claim is not": "feedback_provenance_or_flag_no_third_state.md",
    "provenance": "feedback_provenance_or_flag_no_third_state.md",
    "not the system of record": "feedback_config_file_is_the_sot_not_the_doc.md",
}
#: Every canonical target (writes TO these are exempt from the class rule).
CANONICAL_FILES = frozenset(CLASS_PHRASES.values())

_MEMORY_PATH = re.compile(r"/\.claude/projects/[^/]+/memory/[^/]+\.md\Z")


def memory_dir_for(file_path: Path) -> Path | None:
    """The memory dir containing ``file_path``, or None when the write is out of scope."""
    override = os.environ.get("SIBYL_MEMORY_DIR")
    if override:
        od = Path(override)
        if file_path.parent == od and file_path.suffix == ".md":
            return od
    if _MEMORY_PATH.search(str(file_path)):
        return file_path.parent
    return None


def _log_block(predicate: str, file_path: Path, existing: str) -> None:
    common.append_jsonl(
        common.state_file("hook_blocks.log", env_var="SIBYL_HOOK_BLOCKS_LOG"),
        {
            "ts": common.now_iso(),
            "hook": HOOK,
            "predicate": predicate,
            "command": f"Write {file_path}",
            "existing": existing,
        },
    )


def decide(payload: dict) -> int:
    if os.environ.get("SIBYL_MEMORY_GATE_DISABLE"):
        return 0
    if payload.get("tool_name", "Write") != "Write":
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
    if not content.strip():
        return 0

    # ── Rule 1: signature ───────────────────────────────────────────
    sig = msi.signature_of_text(content)
    index = msi.load_or_build_index(memory_dir) if memory_dir.is_dir() else {}
    existing = index.get(sig)
    if existing and existing != file_path.name:
        existing_path = memory_dir / existing
        # Re-verify against disk: Edits bypass this hook, so the index can be
        # stale. A stale entry is dropped, never enforced.
        if existing_path.is_file() and msi.signature_of_file(existing_path) == sig:
            _log_block("duplicate_signature", file_path, existing)
            return common.block(
                "MEMORY WRITE-GATE BLOCK: this lesson already exists",
                [
                    f"New file:       {file_path.name}",
                    f"Existing file:  {existing}",
                    f"Signature:      {sig[:16]}…  (same top-12 content words)",
                    "",
                    f"Edit that file instead ({existing_path}); a lesson that already",
                    "exists gets a sequel section, not a sibling. 21 names for one",
                    "lesson is how zero of them fired on 2026-09-08.",
                    "",
                    "Bypass (deliberate): SIBYL_MEMORY_GATE_DISABLE=1",
                ],
            )
        index.pop(sig, None)

    # ── Rule 2: lesson class (new feedback_* files only) ────────────
    if file_path.name.startswith("feedback_") and not file_path.exists():
        desc = msi.description_of(content)
        for phrase, canonical in CLASS_PHRASES.items():
            if phrase in desc and file_path.name not in CANONICAL_FILES:
                _log_block(f"class:{phrase}", file_path, canonical)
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
    if memory_dir.is_dir():
        for k in [k for k, v in index.items() if v == file_path.name]:
            del index[k]
        index[sig] = file_path.name
        msi.save_index(memory_dir, index)
    return 0


def main() -> int:
    return decide(common.read_payload())


if __name__ == "__main__":
    raise SystemExit(common.run_fail_open(main, HOOK))
