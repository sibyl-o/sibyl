#!/usr/bin/env python3
"""Shared plumbing for the Python Claude Code hooks under ``scripts/``.

Every hook here follows the same contract as the shell guards
(``_claude_git_pretool.sh``, ``_claude_frozen_model_guard.sh``):

* the hook JSON arrives on stdin (fallback ``$CLAUDE_TOOL_INPUT``, which the
  real harness leaves UNSET); text that is not JSON is treated as ABSENT, never
  as fatal — :func:`read_payload` never raises;
* a BLOCK is exit 2 with the reason on stderr (stdout is ignored on exit 2);
* an ALLOW is exit 0 with no output;
* any failure INSIDE the hook fails OPEN — a hook that crashes must never
  wedge a session. Callers wrap ``main()`` in :func:`run_fail_open`.

Path resolution is deliberately derived, never hardcoded: Claude Code keys its
per-project state on a *slug* of the project directory (``/`` and every other
non-alphanumeric character become ``-``), so ``/Users/x/rice/sibyl`` lives under
``$CLAUDE_CONFIG_DIR/projects/-Users-x-rice-sibyl/`` (``~/.claude`` by default).
The project directory is the payload's ``cwd`` first (the harness tells us
where the session runs), ``$CLAUDE_PROJECT_DIR`` second, the process cwd last.

Two kinds of per-project file, two resolutions:

* The session TRANSCRIPT lives under the slug of the directory the session was
  launched in — a worktree's own slug when launched there — so
  :func:`transcript_path` takes the payload's ``transcript_path``, else
  ``<slug dir>/<session_id>.jsonl`` over the worktree's slug then the main
  checkout's, else NONE. It never guesses "the newest ``*.jsonl``": with two
  sessions open that is the OTHER session's transcript, and a predicate fed
  the wrong transcript is worse than one that admits it has none. Callers
  treat NONE as an instrument failure (fail open + a ``no_transcript`` row),
  not as "no evidence found".
* STATE files the hooks own (``hook_blocks.log``, ``citation_lint.log``)
  ALWAYS resolve to the MAIN checkout's slug — the one the auto-memory dir
  lives under — so every worktree session writes one shared log
  (:func:`state_file`).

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


PAYLOAD_EXCERPT_CHARS = 80


def _parse_payload(raw: str) -> dict[str, Any] | None:
    """``raw`` decoded as a JSON object, or None when it is not one. Never raises.

    A non-object (list, bare string, number) decodes cleanly but is not a payload;
    it comes back as ``{}`` — "no fields", the same as absent — while genuinely
    undecodable text comes back as None so the caller can record it.
    """
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):  # ValueError covers JSONDecodeError
        return None
    return data if isinstance(data, dict) else {}


def read_payload(hook: str = "read_payload") -> dict[str, Any]:
    """Return the hook JSON from stdin (or ``$CLAUDE_TOOL_INPUT``), ``{}`` if absent.

    NEVER raises. stdin is authoritative and is parsed FIRST; ``$CLAUDE_TOOL_INPUT``
    is consulted only when stdin is empty (the real harness leaves it unset —
    verified against a captured payload, ``tests/unit/scripts/fixtures/``). Text
    that is not JSON is treated as ABSENT rather than fatal: a hook handed junk
    must fail open quietly, so it returns ``{}`` after recording ONE
    ``hook_error`` row carrying the first :data:`PAYLOAD_EXCERPT_CHARS`
    characters — enough to identify the sender without copying a whole payload
    (which can hold an entire file's ``content``) into a log.

    Before this, ``json.loads`` raised straight out of here into
    :func:`run_fail_open`, which recorded the exception's *message* and nothing
    about the input — so a malformed payload was indistinguishable from a hook
    that had crashed on its own logic, and the offending bytes were lost.
    """
    raw = ""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
    except (OSError, ValueError):
        raw = ""
    source = "stdin"
    if not raw.strip():
        raw = os.environ.get("CLAUDE_TOOL_INPUT", "")
        source = "CLAUDE_TOOL_INPUT"
    if not raw.strip():
        return {}
    parsed = _parse_payload(raw)
    if parsed is not None:
        return parsed
    try:
        append_jsonl(
            state_file("hook_blocks.log", env_var="SIBYL_HOOK_BLOCKS_LOG"),
            {
                "ts": now_iso(),
                "hook": hook,
                "predicate": "hook_error",
                "command": (f"unparseable payload on {source}: {raw[:PAYLOAD_EXCERPT_CHARS]!r}"),
                "outcome": "fail_open",
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never defeat the fail-open contract
        pass
    return {}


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


def config_dir() -> Path:
    """``$CLAUDE_CONFIG_DIR`` else ``~/.claude``."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude"))


def project_dir(payload: dict[str, Any] | None = None) -> Path:
    """Payload ``cwd`` → ``$CLAUDE_PROJECT_DIR`` → process cwd."""
    if payload and payload.get("cwd"):
        return Path(str(payload["cwd"]))
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env)
    return Path.cwd()


def project_state_dirs(payload: dict[str, Any] | None = None) -> Iterator[Path]:
    """Candidate ``<config>/projects/<slug>`` dirs: this checkout's, then the main checkout's."""
    base = config_dir() / "projects"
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


def state_dir(payload: dict[str, Any] | None = None) -> Path:
    """The MAIN checkout's ``<config>/projects/<slug>`` dir — where the auto-memory dir
    lives and where every worktree session's hook logs converge."""
    proj = project_dir(payload)
    return config_dir() / "projects" / slug_for(main_checkout_of(proj) or proj)


def state_file(
    name: str, payload: dict[str, Any] | None = None, env_var: str | None = None
) -> Path:
    """Resolve a hook-owned state file (log). Env override wins; else ALWAYS the main
    checkout's slug dir (created on write) — never the worktree's."""
    if env_var and os.environ.get(env_var):
        return Path(os.environ[env_var])
    return state_dir(payload) / name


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


_SESSION_ID = re.compile(r"\A[A-Za-z0-9._-]{1,128}\Z")


def transcript_path(payload: dict[str, Any] | None = None) -> Path | None:
    """THIS session's transcript, or None.

    Order: payload ``transcript_path`` → ``<state dir>/<session_id>.jsonl`` over the
    project-state dirs (worktree slug first, then the main checkout's) → None.
    Never an mtime glob: the newest file is the OTHER session's when two are open.
    """
    if payload and payload.get("transcript_path"):
        p = Path(str(payload["transcript_path"]))
        if p.is_file():
            return p
    sid = str((payload or {}).get("session_id") or "")
    if not _SESSION_ID.match(sid):
        return None
    for d in project_state_dirs(payload):
        cand = d / f"{sid}.jsonl"
        if cand.is_file():
            return cand
    return None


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
    """Run ``main``; on ANY internal error log to stderr and return 0 (allow).

    The crash is also written to ``hook_blocks.log`` as ``predicate=hook_error,
    outcome=fail_open`` — an instrument failure is a row, not just a stderr line
    nobody counts.
    """
    try:
        return int(main())
    except Exception as exc:  # noqa: BLE001 — fail-OPEN is the contract: a crashed hook must never wedge a session
        print(f"[{hook_name}] hook error — failing OPEN:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        append_jsonl(
            state_file("hook_blocks.log", env_var="SIBYL_HOOK_BLOCKS_LOG"),
            {
                "ts": now_iso(),
                "hook": hook_name,
                "predicate": "hook_error",
                "command": f"{type(exc).__name__}: {exc}"[:300],
                "outcome": "fail_open",
            },
        )
        return 0
