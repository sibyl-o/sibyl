#!/usr/bin/env python3
"""PreToolUse(Bash) hook: predicates on three irreversible actions — merge, issue, systemctl.

Sits BESIDE ``_claude_git_pretool.sh`` (registered as a second Bash hook; that
guard is untouched). Each predicate is a fact about the world that must be
TRUE before the action runs — never "did you Read file X" (the panel's
"tool-call theater" objection). A block names the failed predicate.

  1. ``gh pr merge <N>`` / ``just safe-merge <N>`` / ``safe-merge.sh <N>``
     PASS iff ``gh pr view <N> --json comments,reviews,headRefOid`` shows a
     comment containing "panel" AND the PR's CURRENT ``headRefOid`` (full or
     7-char) appears in that comment or a later one — i.e. the review is of
     the bytes that will merge. Forensics row 10: #2112 was merged against a
     recorded do-not-merge verdict three turns after that verdict was on
     screen. Reason: ``merge predicate failed: no panel record on PR #N for head <sha7>``.

  2. ``gh issue create``
     PASS iff a duplicate search (``gh issue list … --search|-S`` or
     ``gh search issues``) appears earlier in the SAME command string or in
     the last 40 tool calls of this session's transcript. The #2154/#2155
     duplicate-filing incident. Reason: ``issue predicate failed: no duplicate
     search in this session``.

  3. ``systemctl (stop|disable|start|enable) <unit>`` inside an ``ssh …gmk…``
     PASS iff the unit's state was READ first: ``systemctl status|is-active|
     is-enabled|show <unit>`` earlier in the same command string, or in the
     last 10 tool calls. Reason: ``systemctl predicate failed: unit state not
     read before mutation``.

Every block appends ``{ts, hook, predicate, command}`` to
``<project state>/hook_blocks.log``. Input: PreToolUse JSON on stdin. Exit 0
allow, 2 block (reason on stderr). Fails OPEN on any internal error, including
an unreachable ``gh`` or a missing transcript (a note goes to stderr).
Bypass: ``SIBYL_ACTION_PREDICATES_DISABLE=1``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _claude_hook_common as common  # noqa: E402

HOOK = "action_predicates"
ISSUE_LOOKBACK = 40
SYSTEMCTL_LOOKBACK = 10
GH_TIMEOUT_S = 20

_SEG = r"[^;&|\n]*"
_MERGE_GH = re.compile(r"\bgh\s+pr\s+merge\b(?P<rest>" + _SEG + ")")
_MERGE_SAFE = re.compile(r"(?:\bjust\s+safe-merge|safe-merge\.sh)(?P<rest>" + _SEG + ")")
_PR_URL = re.compile(r"/pull/(\d+)")
_ISSUE_CREATE = re.compile(r"\bgh\s+issue\s+create\b")
_ISSUE_SEARCH = re.compile(
    r"\bgh\s+issue\s+list\b" + _SEG + r"?(?:--search\b|-S\b)|\bgh\s+search\s+issues\b"
)
_SSH_GMK = re.compile(r"\bssh\s+(?:-\S+\s+)*(?:\S+@)?\S*gmk\S*")
_SYSTEMCTL_MUT = re.compile(
    r"\bsystemctl\b(?:\s+--?[\w-]+(?:=\S+)?)*\s+(?P<verb>stop|disable|start|enable)\s+"
    r"(?:--now\s+)?(?P<unit>[A-Za-z0-9@._:+-]+)"
)
_READ_VERBS = r"(?:status|is-active|is-enabled|is-failed|show|cat)"


def _unit_stem(unit: str) -> str:
    return re.sub(r"\.(service|timer|socket|path|target)\Z", "", unit)


def _read_pattern(stem: str) -> re.Pattern[str]:
    return re.compile(
        r"\bsystemctl\b" + _SEG + r"?\b" + _READ_VERBS + r"\b" + _SEG + r"?" + re.escape(stem)
    )


def _log_block(predicate: str, command: str) -> None:
    common.append_jsonl(
        common.state_file("hook_blocks.log", env_var="SIBYL_HOOK_BLOCKS_LOG"),
        {"ts": common.now_iso(), "hook": HOOK, "predicate": predicate, "command": command},
    )


def _note(msg: str) -> None:
    print(f"[{HOOK}] {msg}", file=sys.stderr)


def _recent_bash_commands(payload: dict[str, Any], n: int) -> list[str] | None:
    """Last ``n`` tool calls' Bash command strings ("" for non-Bash), or None if no transcript."""
    tp = common.transcript_path(payload)
    if tp is None:
        return None
    out: list[str] = []
    for tu in common.recent_tool_uses(tp, n):
        cmd = tu["input"].get("command") if tu["name"] == "Bash" else ""
        out.append(str(cmd or ""))
    return out


# ── predicate 1: merge ─────────────────────────────────────────────


def _pr_number_from(rest: str) -> str | None:
    for tok in rest.split():
        if tok.startswith("-"):
            continue
        if tok.isdigit():
            return tok
        m = _PR_URL.search(tok)
        if m:
            return m.group(1)
    return None


def _gh_pr_view(number: str | None, cwd: str | None) -> dict[str, Any] | None:
    gh = shutil.which("gh")
    if gh is None:
        _note("gh not on PATH — merge predicate cannot run; failing OPEN")
        return None
    argv = (
        [gh, "pr", "view"]
        + ([number] if number else [])
        + [
            "--json",
            "headRefOid,number,comments,reviews",
        ]
    )
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=GH_TIMEOUT_S, cwd=cwd or None
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _note(f"gh pr view failed ({exc}) — failing OPEN")
        return None
    if proc.returncode != 0:
        _note(f"gh pr view exited {proc.returncode}: {proc.stderr.strip()[:200]} — failing OPEN")
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        _note("gh pr view returned non-JSON — failing OPEN")
        return None
    return data if isinstance(data, dict) else None


def panel_record_covers_head(data: dict[str, Any]) -> tuple[bool, str, str]:
    """(passes, head_sha7, why). A 'panel' comment, then the head sha in it or later."""
    head = str(data.get("headRefOid") or "")
    short = head[:7]
    records: list[tuple[str, str]] = []
    for c in data.get("comments") or []:
        if isinstance(c, dict):
            records.append((str(c.get("createdAt") or ""), str(c.get("body") or "")))
    for r in data.get("reviews") or []:
        if isinstance(r, dict):
            records.append((str(r.get("submittedAt") or ""), str(r.get("body") or "")))
    records.sort(key=lambda t: t[0])
    panel_idx = next((i for i, (_, b) in enumerate(records) if "panel" in b.lower()), None)
    if not head:
        return False, short, "headRefOid missing from gh output"
    if panel_idx is None:
        return False, short, f"no comment/review mentions 'panel' ({len(records)} record(s))"
    for _, body in records[panel_idx:]:
        if head in body or (short and short in body):
            return True, short, "ok"
    return False, short, f"a panel record exists but none quotes head {short}"


def check_merge(command: str, payload: dict[str, Any]) -> int:
    m = _MERGE_GH.search(command) or _MERGE_SAFE.search(command)
    if not m:
        return 0
    number = _pr_number_from(m.group("rest"))
    data = _gh_pr_view(number, str(payload.get("cwd") or "") or None)
    if data is None:
        return 0  # fail open — the note is already on stderr
    passes, sha7, why = panel_record_covers_head(data)
    number = str(data.get("number") or number or "?")
    if passes:
        return 0
    reason = f"merge predicate failed: no panel record on PR #{number} for head {sha7}"
    _log_block("merge:panel_record_for_head", command)
    return common.block(
        f"ACTION PREDICATE BLOCK: {reason}",
        [
            f"Command:  {command}",
            f"Detail:   {why}",
            "",
            "A passing record is a PR comment containing 'panel' that quotes the",
            f"CURRENT head ({sha7}), or a later comment quoting it — the review must",
            "be of the bytes that will merge. #2112 was merged against a recorded",
            "do-not-merge verdict; this predicate makes that impossible.",
            "",
            "Bypass (deliberate): SIBYL_ACTION_PREDICATES_DISABLE=1",
        ],
    )


# ── predicate 2: issue create ──────────────────────────────────────


def check_issue(command: str, payload: dict[str, Any]) -> int:
    m = _ISSUE_CREATE.search(command)
    if not m:
        return 0
    before = command[: m.start()]
    if _ISSUE_SEARCH.search(before):
        return 0
    recent = _recent_bash_commands(payload, ISSUE_LOOKBACK)
    if recent is None:
        _note("no transcript found — issue predicate cannot run; failing OPEN")
        return 0
    if any(_ISSUE_SEARCH.search(c) for c in recent):
        return 0
    reason = "issue predicate failed: no duplicate search in this session"
    _log_block("issue:duplicate_search", command)
    return common.block(
        f"ACTION PREDICATE BLOCK: {reason}",
        [
            f"Command:  {command}",
            f"Checked:  the last {ISSUE_LOOKBACK} tool calls + this command's own prefix",
            "",
            "Search first, in the same session, then file:",
            '    gh issue list --state all --search "<key words>" --limit 20',
            "(#2154/#2155 were duplicates of an issue already open.)",
            "",
            "Bypass (deliberate): SIBYL_ACTION_PREDICATES_DISABLE=1",
        ],
    )


# ── predicate 3: systemctl over ssh gmk ────────────────────────────


def check_systemctl(command: str, payload: dict[str, Any]) -> int:
    if not _SSH_GMK.search(command):
        return 0
    mutations = list(_SYSTEMCTL_MUT.finditer(command))
    if not mutations:
        return 0
    recent: list[str] | None = None
    recent_loaded = False
    for mut in mutations:
        unit = mut.group("unit")
        stem = _unit_stem(unit)
        read_pat = _read_pattern(stem)
        if read_pat.search(command[: mut.start()]):
            continue
        if not recent_loaded:
            recent = _recent_bash_commands(payload, SYSTEMCTL_LOOKBACK)
            recent_loaded = True
        if recent is None:
            _note("no transcript found — systemctl predicate cannot run; failing OPEN")
            return 0
        if any(read_pat.search(c) for c in recent):
            continue
        reason = "systemctl predicate failed: unit state not read before mutation"
        _log_block(f"systemctl:{mut.group('verb')}:{unit}", command)
        return common.block(
            f"ACTION PREDICATE BLOCK: {reason}",
            [
                f"Command:  {command}",
                f"Unit:     {unit}  (verb: {mut.group('verb')})",
                f"Checked:  this command's prefix + the last {SYSTEMCTL_LOOKBACK} tool calls",
                "",
                "Read the live state FIRST, then mutate — in one invocation:",
                f"    ssh gmk 'systemctl is-active {unit}; systemctl {mut.group('verb')} {unit}'",
                "or run `ssh gmk systemctl status <unit>` as its own call just before.",
                "",
                "Bypass (deliberate): SIBYL_ACTION_PREDICATES_DISABLE=1",
            ],
        )
    return 0


def decide(payload: dict[str, Any]) -> int:
    if os.environ.get("SIBYL_ACTION_PREDICATES_DISABLE"):
        return 0
    if payload.get("tool_name", "Bash") != "Bash":
        return 0
    command = str((payload.get("tool_input") or {}).get("command") or "")
    if not command.strip():
        return 0
    for check in (check_merge, check_issue, check_systemctl):
        rc = check(command, payload)
        if rc:
            return rc
    return 0


def main() -> int:
    return decide(common.read_payload())


if __name__ == "__main__":
    raise SystemExit(common.run_fail_open(main, HOOK))
