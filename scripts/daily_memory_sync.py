#!/usr/bin/env python3
"""Daily memory sync — bridge Sibyl's institutional learning into Claude Code's auto-memory.

Sibyl already has a rich learning loop on its own side (anomalies →
recurring-detector → weekly synthesis → hypothesis tickets → tournament).
That loop is closed and self-contained.

What's NOT closed: the operator's Claude Code assistant has its own
auto-memory at ``~/.claude/projects/-home-sibyl-sibyl/memory/`` that
informs every future conversation. Without a sync, that memory only
captures what the operator explicitly tells Claude — it has no view of
what Sibyl learned overnight.

This script reads the last 24-48h of high-signal lessons (synthesis,
recurring-detector escalations, operator-authored manual lessons), and
asks ``claude --print`` to propose memory edits. It then applies those
edits and writes a ``kind=manual source=auto:daily-memory-sync`` lesson
recording what changed (so the loop is observable from Sibyl's side too).

Idempotent: checks the last sync's timestamp and skips if <12h ago.

Usage:
    daily-memory-sync                # do the sync
    daily-memory-sync --dry-run      # show proposed edits, write nothing
    daily-memory-sync --force        # skip the 12h cooldown check
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger("daily_memory_sync")

MEMORY_DIR = Path("/home/sibyl/.claude/projects/-home-sibyl-sibyl/memory")
MEMORY_INDEX = MEMORY_DIR / "MEMORY.md"
SYNC_SOURCE = "auto:daily-memory-sync"
COOLDOWN_HOURS = 12

# How far back to look for inputs.
SYNTHESIS_WINDOW_DAYS = 2
RECURRING_WINDOW_DAYS = 14
MANUAL_WINDOW_DAYS = 2

# Memory-edit hard caps — bound the blast radius of a hallucination.
MAX_ADDS_PER_RUN = 3
MAX_UPDATES_PER_RUN = 3
MAX_REMOVES_PER_RUN = 1

VALID_TYPES = {"user", "feedback", "project", "reference"}
SAFE_FILENAME_RE = re.compile(r"^[a-z0-9_]+\.md$")


# ─── Input gathering ─────────────────────────────────────────────────


def _gather_recent_lessons(*, force: bool) -> tuple[list[dict[str, Any]], datetime | None]:
    """Pull the input lessons + return the last-sync timestamp.

    Returns ``(lessons, last_sync_ts)``. ``last_sync_ts`` is None if no
    prior sync exists.
    """
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()

    # Last sync row — for cooldown + window-clamping.
    prior_syncs = store.list_recent(sources=[SYNC_SOURCE], days=30, limit=1)
    last_sync_ts: datetime | None = None
    if prior_syncs:
        last_sync_ts = prior_syncs[0].created_at
        if not force:
            age = datetime.now(UTC) - last_sync_ts
            if age < timedelta(hours=COOLDOWN_HOURS):
                logger.info(
                    "last sync was %.1fh ago (<%dh cooldown); skipping",
                    age.total_seconds() / 3600,
                    COOLDOWN_HOURS,
                )
                return [], last_sync_ts

    # Three input streams, all distinct kinds/sources.
    syntheses = store.list_recent(kinds=["synthesis"], days=SYNTHESIS_WINDOW_DAYS, limit=20)
    recurring = store.list_recent(
        sources=["auto:recurring-detector"], days=RECURRING_WINDOW_DAYS, limit=20
    )
    manual = store.list_recent(kinds=["manual"], days=MANUAL_WINDOW_DAYS, limit=30)

    # Dedup by id (recurring-detector lessons are also kind=manual).
    seen_ids: set[int] = set()
    rows: list[dict[str, Any]] = []
    for batch in (syntheses, recurring, manual):
        for r in batch:
            d = r.to_dict()
            if d["id"] in seen_ids:
                continue
            seen_ids.add(d["id"])
            rows.append(d)

    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows, last_sync_ts


def _read_existing_memory() -> dict[str, str]:
    """Return ``{filename: full_file_contents}`` for every memory file.

    The MEMORY.md index is included — Claude needs to see both the
    granular files and the index to update them coherently.
    """
    out: dict[str, str] = {}
    if not MEMORY_DIR.is_dir():
        return out
    for p in sorted(MEMORY_DIR.iterdir()):
        if p.is_file() and p.suffix == ".md":
            try:
                out[p.name] = p.read_text()
            except OSError as exc:
                logger.warning("could not read memory file %s: %s", p, exc)
    return out


# ─── Prompt + LLM call ───────────────────────────────────────────────


def _build_prompt(
    lessons: list[dict[str, Any]],
    memory: dict[str, str],
    *,
    last_sync_ts: datetime | None,
) -> str:
    """Assemble the memory-sync prompt for claude --print."""
    last_sync_str = last_sync_ts.isoformat() if last_sync_ts else "(no prior sync)"
    return f"""You are syncing Sibyl's institutional learning into the operator's
Claude Code auto-memory.

Sibyl is a personal trading system. The operator (Rich) runs Claude Code
sessions in the /home/sibyl/sibyl repo. Claude's auto-memory at
~/.claude/projects/-home-sibyl-sibyl/memory/ persists across conversations
and shapes Claude's behavior in every future session.

Below are recent high-signal lessons from Sibyl's own learning loop, and
the current state of Claude's auto-memory. Your job: propose memory
edits that would make future Claude sessions smarter about Sibyl.

GOOD memory entries to add:
- Stable facts about ongoing initiatives that Claude should know
  (project memory)
- Operator-preference patterns the synthesizer surfaced
  (feedback memory)
- Pointers to where to look for things — dashboards, channels, queues
  (reference memory)
- Stable facts about the operator's role/skills/responsibilities
  (user memory)

DO NOT add:
- Information that's already documented in CLAUDE.md or already in an
  existing memory file (check before adding)
- Information derivable by reading the current code or git log
- Ephemeral state (today's PnL, current open positions)
- A debugging story or fix recipe — the commit history has those
- Anything reactive to a single lesson without a recurring pattern

OUTPUT FORMAT (return EXACTLY this JSON shape, no prose, no markdown fences):

{{
  "add": [
    {{
      "filename": "snake_case.md",
      "name": "Short title",
      "description": "one-line — used to decide relevance in future conversations",
      "type": "user|feedback|project|reference",
      "content": "Body. feedback/project: rule, then **Why:** + **How to apply:** lines.",
      "index_line": "- [Short title](snake_case.md) — one-line hook (≤150 chars)"
    }}
  ],
  "update": [
    {{
      "filename": "existing_file.md",
      "content": "FULL replacement content including frontmatter",
      "index_line": "- [...] — updated hook (or null to leave index unchanged)"
    }}
  ],
  "remove": [
    {{
      "filename": "obsolete_file.md",
      "reason": "why this is no longer accurate or relevant"
    }}
  ],
  "notes": "1-2 sentences on judgment — what stood out, what was skipped, or 'no edits'"
}}

HARD LIMITS:
- Max {MAX_ADDS_PER_RUN} adds, {MAX_UPDATES_PER_RUN} updates, {MAX_REMOVES_PER_RUN} removes per run
- filenames must match ^[a-z0-9_]+\\.md$ (e.g. project_options_chain_rebuild.md)
- type must be one of: user, feedback, project, reference
- Be conservative — empty arrays are a fine answer if nothing's worth syncing
- For "update", include the FULL file body (frontmatter + content); we replace verbatim
- Never edit MEMORY.md directly — the script manages the index from add/update entries

LAST SYNC: {last_sync_str}

CURRENT MEMORY STATE:
```
{json.dumps(memory, indent=2)[:15000]}
```

RECENT SIBYL LEARNINGS ({len(lessons)} rows):
```json
{json.dumps(lessons, default=str, indent=2)[:25000]}
```

Return ONLY the JSON object. No markdown fences. No commentary."""


def _resolve_claude_bin() -> str:
    override = os.environ.get("SIBYL_CLAUDE_CLI_BIN")
    if override and Path(override).is_file():
        return override
    pinned = "/home/sibyl/.local/bin/claude"
    if Path(pinned).is_file():
        return pinned
    import shutil

    found = shutil.which("claude")
    return found or "claude"


def _claude_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY"):
        env.pop(k, None)
    return env


def _call_claude(prompt: str, *, timeout_s: int = 300) -> str | None:
    """Invoke claude --print. Pass cwd=/tmp to skip CLAUDE.md auto-load."""
    bin_path = _resolve_claude_bin()
    try:
        result = subprocess.run(
            [bin_path, "--print"],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            cwd="/tmp",
            env=_claude_env(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("claude --print unavailable: %s", exc)
        return None
    if result.returncode != 0:
        logger.warning("claude --print exit %d: %s", result.returncode, (result.stderr or "")[:200])
        return None
    return result.stdout


def _parse(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    for fence in ("```json", "```"):
        if text.startswith(fence):
            text = text[len(fence) :].lstrip()
            if text.endswith("```"):
                text = text[:-3].rstrip()
            break
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("memory-sync JSON parse failed: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    return data


# ─── Apply edits ─────────────────────────────────────────────────────


def _validate_filename(name: str) -> bool:
    return bool(SAFE_FILENAME_RE.match(name)) and name != "MEMORY.md"


def _normalize_index_line(
    raw: str | None, *, fallback_filename: str, fallback_name: str | None
) -> str | None:
    """Coerce assorted LLM outputs into a canonical ``- [Title](file.md) — hook`` line.

    Returns None if we can't recover a usable line.
    """
    line = (raw or "").strip()
    if not line:
        if not fallback_name:
            return None
        return f"- [{fallback_name}]({fallback_filename}) — (no hook supplied)"
    # Strip leading bullet variants the model sometimes emits.
    for prefix in ("- ", "* ", "• "):
        if line.startswith(prefix):
            line = line[len(prefix) :]
            break
    if line.startswith("["):
        return f"- {line}"
    # Last-resort: wrap whatever the model gave us in a synthetic link.
    if fallback_name:
        return f"- [{fallback_name}]({fallback_filename}) — {line[:140]}"
    return None


def _strip_leading_frontmatter(text: str) -> str:
    """Drop a leading ``---\\n...\\n---\\n`` block if the LLM included one in content."""
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---\n", 4)
    if end == -1:
        return text
    return text[end + len("\n---\n") :].lstrip("\n")


def _build_file_body(entry: dict[str, Any]) -> str | None:
    """Compose the full file body (frontmatter + content) for an add entry."""
    name = (entry.get("name") or "").strip()
    desc = (entry.get("description") or "").strip()
    typ = (entry.get("type") or "").strip()
    content = _strip_leading_frontmatter((entry.get("content") or "").strip()).strip()
    if not (name and desc and typ and content):
        return None
    if typ not in VALID_TYPES:
        return None
    return f"---\nname: {name}\ndescription: {desc}\ntype: {typ}\n---\n\n{content}\n"


def _update_index(
    *,
    added: list[tuple[str, str]],  # (filename, index_line)
    removed: list[str],  # filenames
) -> None:
    """Rewrite MEMORY.md with new lines added and removed-file lines stripped."""
    existing = MEMORY_INDEX.read_text() if MEMORY_INDEX.is_file() else ""
    lines = [ln for ln in existing.splitlines() if ln.strip()]

    # Remove lines pointing at removed files.
    if removed:
        kept = []
        for ln in lines:
            if any(f"({fn})" in ln for fn in removed):
                continue
            kept.append(ln)
        lines = kept

    # Append new index lines (skip duplicates by filename).
    for fn, idx in added:
        if any(f"({fn})" in ln for ln in lines):
            continue
        lines.append(idx.strip())

    MEMORY_INDEX.write_text("\n".join(lines) + "\n")


def _apply(parsed: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    """Apply add/update/remove edits to the memory directory.

    Returns a structured outcome ``{added, updated, removed, skipped, notes}``.
    """
    adds = (parsed.get("add") or [])[:MAX_ADDS_PER_RUN]
    updates = (parsed.get("update") or [])[:MAX_UPDATES_PER_RUN]
    removes = (parsed.get("remove") or [])[:MAX_REMOVES_PER_RUN]
    notes = parsed.get("notes") or ""

    added: list[str] = []
    updated: list[str] = []
    removed: list[str] = []
    skipped: list[dict[str, str]] = []

    # ADDs
    new_index_lines: list[tuple[str, str]] = []
    for entry in adds:
        fn = (entry.get("filename") or "").strip()
        if not _validate_filename(fn):
            skipped.append({"op": "add", "filename": fn, "reason": "invalid filename"})
            continue
        path = MEMORY_DIR / fn
        if path.exists():
            skipped.append({"op": "add", "filename": fn, "reason": "file already exists"})
            continue
        body = _build_file_body(entry)
        if body is None:
            skipped.append({"op": "add", "filename": fn, "reason": "missing required fields"})
            continue
        idx = _normalize_index_line(
            entry.get("index_line"), fallback_filename=fn, fallback_name=entry.get("name")
        )
        if idx is None:
            skipped.append({"op": "add", "filename": fn, "reason": "bad index_line"})
            continue
        if dry_run:
            print(f"[dry-run] ADD {fn}: {idx}")
            added.append(fn)
            continue
        path.write_text(body)
        new_index_lines.append((fn, idx))
        added.append(fn)

    # UPDATEs
    for entry in updates:
        fn = (entry.get("filename") or "").strip()
        if not _validate_filename(fn):
            skipped.append({"op": "update", "filename": fn, "reason": "invalid filename"})
            continue
        path = MEMORY_DIR / fn
        if not path.is_file():
            skipped.append({"op": "update", "filename": fn, "reason": "file missing"})
            continue
        new_content = entry.get("content") or ""
        if not new_content.startswith("---\n"):
            skipped.append({"op": "update", "filename": fn, "reason": "missing frontmatter"})
            continue
        if dry_run:
            print(f"[dry-run] UPDATE {fn} ({len(new_content)} chars)")
            updated.append(fn)
            continue
        path.write_text(new_content if new_content.endswith("\n") else new_content + "\n")
        updated.append(fn)
        idx = _normalize_index_line(
            entry.get("index_line"), fallback_filename=fn, fallback_name=None
        )
        if idx:
            # Replace any existing line for this file with the new one.
            new_index_lines.append((fn, idx))

    # REMOVEs
    for entry in removes:
        fn = (entry.get("filename") or "").strip()
        if not _validate_filename(fn):
            skipped.append({"op": "remove", "filename": fn, "reason": "invalid filename"})
            continue
        path = MEMORY_DIR / fn
        if not path.is_file():
            skipped.append({"op": "remove", "filename": fn, "reason": "already absent"})
            continue
        if dry_run:
            print(f"[dry-run] REMOVE {fn}")
            removed.append(fn)
            continue
        path.unlink()
        removed.append(fn)

    if not dry_run and (new_index_lines or removed):
        # For updated files with a new index_line, drop the old line first.
        files_with_new_index = {fn for fn, _ in new_index_lines}
        if MEMORY_INDEX.is_file():
            existing_lines = [
                ln
                for ln in MEMORY_INDEX.read_text().splitlines()
                if not any(f"({fn})" in ln for fn in files_with_new_index)
            ]
            MEMORY_INDEX.write_text("\n".join(existing_lines) + "\n")
        _update_index(added=new_index_lines, removed=removed)

    return {
        "added": added,
        "updated": updated,
        "removed": removed,
        "skipped": skipped,
        "notes": notes,
    }


# ─── Lesson write ────────────────────────────────────────────────────


def _write_outcome_lesson(outcome: dict[str, Any], *, n_inputs: int) -> int | None:
    from sibyl.learning.lessons import LessonsStore

    n_changes = len(outcome["added"]) + len(outcome["updated"]) + len(outcome["removed"])
    if n_changes == 0:
        summary = f"daily-memory-sync: 0 changes ({n_inputs} input lessons reviewed)"
    else:
        parts = []
        if outcome["added"]:
            parts.append(f"+{len(outcome['added'])}")
        if outcome["updated"]:
            parts.append(f"~{len(outcome['updated'])}")
        if outcome["removed"]:
            parts.append(f"-{len(outcome['removed'])}")
        summary = f"daily-memory-sync: {' '.join(parts)} memory edits ({n_inputs} inputs)"

    try:
        return int(
            LessonsStore().write(
                source=SYNC_SOURCE,
                kind="manual",
                domain="meta",
                summary=summary[:120],
                detail={
                    "n_input_lessons": n_inputs,
                    "added": outcome["added"],
                    "updated": outcome["updated"],
                    "removed": outcome["removed"],
                    "skipped": outcome["skipped"],
                    "notes": outcome["notes"][:500],
                    "synced_at": datetime.now(UTC).isoformat(),
                },
                confidence=0.6,
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("outcome lesson write failed: %s", exc)
        return None


# ─── Main ────────────────────────────────────────────────────────────


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="propose edits, write nothing")
    p.add_argument("--force", action="store_true", help="bypass the 12h cooldown")
    p.add_argument(
        "--inject-llm-json",
        type=str,
        default=None,
        help="path to a pre-built JSON file; skips claude call (tests)",
    )
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    sys.path.insert(0, "/home/sibyl/sibyl/src")

    lessons, last_sync = _gather_recent_lessons(force=args.force)
    if not lessons and not args.inject_llm_json:
        print("[memory-sync] no new inputs (or in cooldown); nothing to do")
        print(json.dumps({"skipped": True, "reason": "no_inputs_or_cooldown"}))
        return 0

    memory = _read_existing_memory()
    print(f"[memory-sync] {len(lessons)} input lessons, {len(memory)} existing memory files")

    parsed: dict[str, Any] | None = None
    if args.inject_llm_json:
        try:
            parsed = json.loads(Path(args.inject_llm_json).read_text())
        except Exception as exc:  # noqa: BLE001
            print(f"[memory-sync] inject path read failed: {exc}", file=sys.stderr)
            return 1
    else:
        prompt = _build_prompt(lessons, memory, last_sync_ts=last_sync)
        print(f"[memory-sync] calling claude --print ({len(prompt)} chars)...")
        raw = _call_claude(prompt)
        if raw is None:
            print("[memory-sync] claude unavailable; aborting", file=sys.stderr)
            print(json.dumps({"error": "claude_unavailable"}))
            return 1
        parsed = _parse(raw)
        if parsed is None:
            print("[memory-sync] LLM output not valid JSON; aborting", file=sys.stderr)
            print(json.dumps({"error": "json_parse_failed"}))
            return 1

    print(
        f"[memory-sync] LLM proposed: "
        f"{len(parsed.get('add') or [])} add, "
        f"{len(parsed.get('update') or [])} update, "
        f"{len(parsed.get('remove') or [])} remove"
    )

    outcome = _apply(parsed, dry_run=args.dry_run)
    print(
        f"[memory-sync] applied: +{len(outcome['added'])} "
        f"~{len(outcome['updated'])} -{len(outcome['removed'])} "
        f"({len(outcome['skipped'])} skipped)"
    )
    if outcome["notes"]:
        print(f"[memory-sync] notes: {outcome['notes']}")

    if args.dry_run:
        print(json.dumps({"dry_run": True, **outcome}))
        return 0

    lesson_id = _write_outcome_lesson(outcome, n_inputs=len(lessons))
    print(json.dumps({"lesson_id": lesson_id, **outcome}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
