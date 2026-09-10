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

#: The ``outcome`` enum every hook_blocks.log row uses. PINNED: #2170's telemetry
#: fold allowlists ``"blocked"``, and a row written as ``"block"`` is invisible to
#: it — a divergence no test on either side would have caught, because each side
#: only ever read its own spelling. Changed here and ONLY here.
OUTCOME_BLOCKED = "blocked"
OUTCOME_FAIL_OPEN = "fail_open"
OUTCOME_OK = "ok"
OUTCOMES = frozenset({OUTCOME_BLOCKED, OUTCOME_FAIL_OPEN, OUTCOME_OK})


def _parse_payload(raw: str) -> tuple[dict[str, Any] | None, str]:
    """``(payload, why)`` — ``payload`` is None when ``raw`` is not a JSON OBJECT.

    A non-object (list, bare string, number) decodes cleanly but is not a payload.
    It used to come back as ``{}``, i.e. indistinguishable from "absent", so a
    harness that started sending a different top-level shape would silently
    no-op every predicate with zero telemetry. Both failures are now reported,
    with the reason naming which one it was.
    """
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):  # ValueError covers JSONDecodeError
        return None, "unparseable payload"
    if not isinstance(data, dict):
        return None, f"non-object payload ({type(data).__name__})"
    return data, "ok"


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
    parsed, why = _parse_payload(raw)
    if parsed is not None:
        return parsed
    record_hook_error(hook, f"{why} on {source}: {raw[:PAYLOAD_EXCERPT_CHARS]!r}")
    return {}


def record_hook_error(hook: str, detail: str) -> None:
    """One ``predicate=hook_error, outcome=fail_open`` row. Never raises."""
    try:
        append_jsonl(
            state_file("hook_blocks.log", env_var="SIBYL_HOOK_BLOCKS_LOG"),
            {
                "ts": now_iso(),
                "hook": hook,
                "predicate": "hook_error",
                "command": detail[:300],
                "outcome": OUTCOME_FAIL_OPEN,
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never defeat the fail-open contract
        pass


def tool_name_of(payload: dict[str, Any], hook: str, event: str = "PreToolUse") -> str | None:
    """The payload's ``tool_name``, or None when this hook has nothing to act on.

    There is NO default. ``payload.get("tool_name", "Bash")`` meant a harness
    that renamed the field left every predicate reading a value the payload never
    contained — silently, with no row to notice it by (R15). A payload that
    carries a DIFFERENT ``hook_event_name`` (the Stop capture has no
    ``tool_name`` at all, legitimately) is simply out of scope; a payload for
    THIS event that is missing the field is a schema mismatch and says so.
    """
    if not payload:
        return None
    declared = str(payload.get("hook_event_name") or "")
    if declared and declared != event:
        return None
    name = payload.get("tool_name")
    if isinstance(name, str) and name:
        return name
    record_hook_error(
        hook,
        f"schema mismatch: no tool_name in a {declared or event} payload "
        f"(keys: {sorted(payload)[:12]})",
    )
    return None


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

    Each item: ``{"id": <tool_use_id>, "name": <tool>, "input": <dict>,
    "ts": <timestamp or "">}``. The ID is kept so a caller can EXCLUDE the call
    the hook is firing for: a transcript that already carries the current
    ``tool_use_id`` would otherwise let a command satisfy its own precondition
    (R17).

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
                        "id": str(blk.get("id", "")),
                        "name": name,
                        "input": blk.get("input") if isinstance(blk.get("input"), dict) else {},
                        "ts": str(entry.get("timestamp", "")),
                    }
                )
    return found[-n:] if n > 0 else found


def is_subagent_transcript(path: Path, max_bytes: int = 1_000_000) -> bool:
    """True when ``path`` is a SUBAGENT's (sidechain) transcript.

    Keyed on ``isSidechain``, UNVERIFIED against a real capture. What IS measured:
    every entry of every main-loop transcript on this machine carries the field,
    and carries it as ``false`` — 20 of 20 files under ``~/.claude/projects/``,
    17,979 occurrences and zero ``true`` in the largest. So the FIELD is real and
    the detector has never fired here; no sidechain transcript exists to sample,
    and the fixture beside this repo's tests is a RECONSTRUCTION, not a capture
    (round 3, T14 / O2 — a real payload is still owed).

    It matters because a subagent resolves ITS transcript, not its parent's — so a
    precondition the coordinator satisfied before delegating (the duplicate
    search, the gmk read) is simply absent, and a predicate that treats absence
    as "never happened" hard-BLOCKS a delegation workflow this repo uses. A
    subagent therefore fails OPEN with a row, never a block (R17).

    Because this detector is unverified, it is NOT the only thing standing between
    a subagent and a false block: an empty transcript fails open on its own
    (``_claude_action_predicates._recent_bash_commands``, reason
    ``empty_transcript``), so a world where the marker is absent degrades to a
    fail-open rather than to a hard block.
    """
    try:
        for line in tail_lines(path, max_bytes):
            if '"isSidechain"' not in line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("isSidechain") is True:
                return True
    except OSError:
        return False
    return False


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
        record_hook_error(hook_name, f"{type(exc).__name__}: {exc}")
        return 0
