#!/usr/bin/env python3
"""Shared plumbing for the Python Claude Code hooks under ``scripts/``.

Every hook here follows the same contract as the shell guards
(``_claude_git_pretool.sh``, ``_claude_frozen_model_guard.sh``):

* the hook JSON arrives on stdin (fallback ``$CLAUDE_TOOL_INPUT``);
* a BLOCK is exit 2 with the reason on stderr (stdout is ignored on exit 2);
* an ALLOW is exit 0 with no output;
* any failure INSIDE the hook fails OPEN — a hook that crashes must never
  wedge a session. Callers wrap ``main()`` in :func:`run_fail_open`.

Path resolution is deliberately derived, never hardcoded: Claude Code keys its
per-project state on a *slug* of the project directory (``/`` and every other
non-alphanumeric character become ``-``), so ``/Users/x/rice/sibyl`` lives under
``~/.claude/projects/-Users-x-rice-sibyl/``. A git worktree has its own slug,
but the auto-memory directory and the transcript that matter are the MAIN
checkout's, so :func:`project_state_dirs` yields the worktree's slug first and
the main checkout's slug second; callers take the first that exists.

Not a package import target — hooks do ``sys.path.insert(0, <scripts dir>)``
and ``import _claude_hook_common`` because ``scripts/`` is not a package.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import traceback
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BLOCK_EXIT = 2


def read_payload() -> dict[str, Any]:
    """Return the hook JSON from stdin (or ``$CLAUDE_TOOL_INPUT``), ``{}`` if absent."""
    raw = ""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
    except (OSError, ValueError):
        raw = ""
    if not raw.strip():
        raw = os.environ.get("CLAUDE_TOOL_INPUT", "")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def slug_for(path: Path | str) -> str:
    """Claude Code's project-directory slug: every non-alphanumeric byte → ``-``."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def main_checkout_of(path: Path) -> Path | None:
    """The primary checkout that owns ``path`` (itself, or the worktree's parent repo)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    common = Path(out)
    if not common.is_absolute():
        common = (path / common).resolve()
    return common.parent.resolve()


def project_dir(payload: dict[str, Any] | None = None) -> Path:
    """``$CLAUDE_PROJECT_DIR`` → payload ``cwd`` → process cwd."""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env)
    if payload and payload.get("cwd"):
        return Path(str(payload["cwd"]))
    return Path.cwd()


def project_state_dirs(payload: dict[str, Any] | None = None) -> Iterator[Path]:
    """Candidate ``~/.claude/projects/<slug>`` dirs: this checkout's, then the main checkout's."""
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))) / "projects"
    proj = project_dir(payload)
    seen: set[str] = set()
    for candidate in (proj, main_checkout_of(proj)):
        if candidate is None:
            continue
        s = slug_for(candidate)
        if s in seen:
            continue
        seen.add(s)
        yield base / s


def first_existing(paths: Iterable[Path]) -> Path | None:
    for p in paths:
        if p.exists():
            return p
    return None


def state_file(
    name: str, payload: dict[str, Any] | None = None, env_var: str | None = None
) -> Path:
    """Resolve a per-project state file (log, index). Env override wins; else the first
    existing project-state dir; else the first candidate (created on write)."""
    if env_var and os.environ.get(env_var):
        return Path(os.environ[env_var])
    dirs = list(project_state_dirs(payload))
    chosen = first_existing(dirs) or (dirs[0] if dirs else Path.home() / ".claude")
    return chosen / name


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    """Append one JSON line; never raises (a telemetry write must not affect the verdict)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError as exc:
        print(f"[hook] telemetry write failed ({path}): {exc}", file=sys.stderr)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def block(title: str, lines: Iterable[str]) -> int:
    """Print the guard-style banner to stderr and return the block exit code."""
    bar = "═" * 63
    print("", file=sys.stderr)
    print(bar, file=sys.stderr)
    print(f"  {title}", file=sys.stderr)
    print(bar, file=sys.stderr)
    for line in lines:
        print(f"  {line}", file=sys.stderr)
    print(bar, file=sys.stderr)
    return BLOCK_EXIT


# ── transcript access ───────────────────────────────────────────────


def transcript_path(payload: dict[str, Any] | None = None) -> Path | None:
    """The session transcript: payload ``transcript_path`` else the newest ``*.jsonl``
    under the project-state dirs (worktree slug first, then the main checkout's)."""
    if payload and payload.get("transcript_path"):
        p = Path(str(payload["transcript_path"]))
        if p.is_file():
            return p
    newest: tuple[float, Path] | None = None
    for d in project_state_dirs(payload):
        if not d.is_dir():
            continue
        for cand in d.glob("*.jsonl"):
            try:
                mtime = cand.stat().st_mtime
            except OSError:
                continue
            if newest is None or mtime > newest[0]:
                newest = (mtime, cand)
        if newest is not None:
            break
    return newest[1] if newest else None


def tail_lines(path: Path, max_bytes: int = 4_000_000) -> list[str]:
    """The last ``max_bytes`` of a file as complete lines (the first partial line dropped)."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - max_bytes)
        fh.seek(start)
        data = fh.read()
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines


def recent_tool_uses(
    path: Path, n: int, max_bytes: int = 4_000_000, tool_name: str | None = None
) -> list[dict[str, Any]]:
    """The last ``n`` ``tool_use`` blocks in transcript order (oldest first).

    Each item: ``{"name": <tool>, "input": <dict>, "ts": <timestamp or "">}``.
    With ``tool_name`` the FILTER runs first and the window second, so "the last
    10 Bash calls" means ten Bash calls — not ten tool calls of which two or
    three happen to be Bash.
    """
    found: list[dict[str, Any]] = []
    for line in tail_lines(path, max_bytes):
        if '"tool_use"' not in line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                name = str(blk.get("name", ""))
                if tool_name is not None and name != tool_name:
                    continue
                found.append(
                    {
                        "name": name,
                        "input": blk.get("input") if isinstance(blk.get("input"), dict) else {},
                        "ts": str(entry.get("timestamp", "")),
                    }
                )
    return found[-n:] if n > 0 else found


def last_assistant_text(path: Path, max_bytes: int = 2_000_000) -> str:
    """Text of the final assistant turn: every assistant text block after the last
    human (non-tool_result) user entry, concatenated in order."""
    lines = tail_lines(path, max_bytes)
    texts: list[str] = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = entry.get("type")
        if kind == "user":
            content = (entry.get("message") or {}).get("content")
            is_tool_result = (
                isinstance(content, list)
                and bool(content)
                and isinstance(content[0], dict)
                and content[0].get("type") == "tool_result"
            )
            if not is_tool_result and texts:
                break
            continue
        if kind != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    texts.append(str(blk.get("text", "")))
    texts.reverse()
    return "\n".join(t for t in texts if t)


def run_fail_open(main: Callable[[], int], hook_name: str) -> int:
    """Run ``main``; on ANY internal error log to stderr and return 0 (allow)."""
    try:
        return int(main())
    except Exception:  # noqa: BLE001 — fail-OPEN is the contract: a crashed hook must never wedge a session
        print(f"[{hook_name}] hook error — failing OPEN:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 0
