#!/usr/bin/env python3
"""PreToolUse(Bash) hook: predicates on three irreversible actions — merge, issue, systemctl.

Sits BESIDE ``_claude_git_pretool.sh`` (registered as a second Bash hook; that
guard is untouched). Each predicate is a fact about the world that must be
TRUE before the action runs — never "did you Read file X" (the panel's
"tool-call theater" objection). A block names the failed predicate.

  1. ``gh pr merge <N>`` / ``just safe-merge <N>`` / ``safe-merge.sh <N>``
     PASS iff ``gh pr view <N> --json comments,reviews,headRefOid`` holds a
     PANEL-VERDICT record (contract below) whose verdict is ``MERGEABLE`` and
     whose FULL sha equals the PR's CURRENT ``headRefOid`` — i.e. the review
     is of the bytes that will merge. Forensics row 10: #2112 was merged
     against a recorded do-not-merge verdict three turns after that verdict
     was on screen. Reason: ``merge predicate failed: no MERGEABLE panel
     verdict on PR #N for head <sha7>``.

     THE RECORD CONTRACT (what the coordinator posts, as a PR comment or a
     review body — one line, on its own line, full 40-hex sha)::

         PANEL-VERDICT: MERGEABLE head=<full 40-char sha>

     Verdicts: ``MERGEABLE`` | ``HOLD`` | ``BLOCK``. Matched with
     ``^PANEL-VERDICT:\\s*(MERGEABLE|HOLD|BLOCK)\\s+head=([0-9a-f]{40})\\s*$``
     (multiline). Only lines naming the CURRENT head count; among those the
     LATEST record decides (a later HOLD/BLOCK for the same head retracts an
     earlier MERGEABLE — the safe direction). A 7-char sha, prose that merely
     contains "panel", a sha quoted in a different record than its verdict,
     or a verdict for an older head never passes.

     The merge predicate is the ONE predicate that fails CLOSED when its
     oracle is unavailable: ``gh`` missing / erroring / non-JSON / no
     ``headRefOid`` ⇒ BLOCK (``merge:gh_unavailable``). The fail-open
     contract covers hook CRASHES, not "the oracle returned nothing". Also
     blocked: a merge with no explicit numeric or ``/pull/N`` target (merge by
     branch name resolves a DIFFERENT PR than the one ``gh pr view`` checks;
     ``merge:explicit_target``), ``--auto`` (merges a future head;
     ``merge:auto_flag``), and ``git push … && gh pr merge …`` in one string
     (the predicate would validate the PRE-push head; ``merge:push_then_merge``).
     EVERY merge in a chained command is checked (``finditer``).

     ``gh pr view --json comments`` returns only the most recent ~100
     comments; a verdict older than that is invisible and the coordinator
     re-posts it.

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

Every block appends ``{ts, hook, predicate, command, outcome}`` to
``<project state>/hook_blocks.log``. Input: PreToolUse JSON on stdin. Exit 0
allow, 2 block (reason on stderr). Fails OPEN on any internal error, and the
issue/systemctl predicates fail OPEN on a missing transcript (a note goes to
stderr). Bypass: ``SIBYL_ACTION_PREDICATES_DISABLE=1``.

Hooks registered for one event run in PARALLEL, not in settings order — this
hook cannot assume ``_claude_git_pretool.sh`` ran first (or at all), and vice
versa. Each must be complete on its own.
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
_GIT_PUSH = re.compile(r"\bgit\s+push\b")
_AUTO_FLAG = re.compile(r"(?:^|\s)--auto(?:\s|=|$)")
_PR_URL = re.compile(r"/pull/(\d+)")
#: ``gh pr merge`` flags that take a VALUE in the next token (the value is never a target).
_MERGE_VALUE_FLAGS = frozenset(
    {
        "--match-head-commit",
        "--subject",
        "-t",
        "--body",
        "-b",
        "--body-file",
        "-F",
        "--author-email",
        "-A",
        "--repo",
        "-R",
    }
)
#: The record contract (see the module docstring).
VERDICT_LINE = re.compile(
    r"^PANEL-VERDICT:\s*(?P<verdict>MERGEABLE|HOLD|BLOCK)\s+head=(?P<sha>[0-9a-f]{40})\s*$",
    re.MULTILINE,
)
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


def _log(predicate: str, command: str, outcome: str = "block") -> None:
    common.append_jsonl(
        common.state_file("hook_blocks.log", env_var="SIBYL_HOOK_BLOCKS_LOG"),
        {
            "ts": common.now_iso(),
            "hook": HOOK,
            "predicate": predicate,
            "command": command,
            "outcome": outcome,
        },
    )


def _log_block(predicate: str, command: str) -> None:
    _log(predicate, command, "block")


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


def _pr_target_from(rest: str) -> str | None:
    """The explicit PR number in a merge's arguments, or None.

    Only a bare integer or a ``/pull/N`` URL counts. Flag VALUES are skipped
    (``--match-head-commit 1234567`` is a sha, not PR #1234567); a branch name
    or anything else is None — the caller BLOCKS, because ``gh pr merge
    <branch>`` merges a different PR than the one ``gh pr view`` (which resolves
    the CURRENT branch) would have checked.
    """
    toks = rest.split()
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok.startswith("-"):
            i += 2 if ("=" not in tok and tok in _MERGE_VALUE_FLAGS) else 1
            continue
        if tok.isdigit():
            return tok
        m = _PR_URL.search(tok)
        if m:
            return m.group(1)
        return None
    return None


def _gh_pr_view(number: str, cwd: str | None) -> tuple[dict[str, Any] | None, str]:
    """``(data, why)`` — data is None when the oracle could not answer (why says how)."""
    gh = shutil.which("gh")
    if gh is None:
        return None, "gh not on PATH"
    argv = [gh, "pr", "view", number, "--json", "headRefOid,number,comments,reviews"]
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=GH_TIMEOUT_S, cwd=cwd or None
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"gh pr view failed ({exc})"
    if proc.returncode != 0:
        return None, f"gh pr view exited {proc.returncode}: {proc.stderr.strip()[:200]}"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "gh pr view returned non-JSON"
    if not isinstance(data, dict):
        return None, "gh pr view returned a non-object"
    return data, "ok"


def panel_verdict_for_head(data: dict[str, Any]) -> tuple[bool, str, str]:
    """``(passes, head_sha7, why)`` under the PANEL-VERDICT record contract.

    Records (comments + reviews) are ordered by timestamp (missing timestamps
    coerce to ``""`` and keep input order). Only verdict lines whose FULL sha
    equals the current ``headRefOid`` are considered; the LATEST such line
    decides. Timestamps are ISO-8601 strings from ``gh`` so lexical order is
    chronological order.
    """
    head = str(data.get("headRefOid") or "")
    short = head[:7]
    if not head:
        return False, short, "headRefOid missing from gh output"
    records: list[tuple[str, str]] = []
    for c in data.get("comments") or []:
        if isinstance(c, dict):
            records.append((str(c.get("createdAt") or ""), str(c.get("body") or "")))
    for r in data.get("reviews") or []:
        if isinstance(r, dict):
            records.append((str(r.get("submittedAt") or ""), str(r.get("body") or "")))
    records.sort(key=lambda t: t[0])  # stable: equal/empty timestamps keep input order
    latest: str | None = None
    n_lines = 0
    for _, body in records:
        for m in VERDICT_LINE.finditer(body):
            n_lines += 1
            if m.group("sha") == head:
                latest = m.group("verdict")
    if latest == "MERGEABLE":
        return True, short, "ok"
    if latest is None:
        return (
            False,
            short,
            f"no PANEL-VERDICT line names head {head} "
            f"({n_lines} verdict line(s) across {len(records)} record(s))",
        )
    return False, short, f"the latest PANEL-VERDICT for head {short} is {latest}"


def _merge_block(predicate: str, command: str, reason: str, detail: list[str]) -> int:
    _log_block(predicate, command)
    return common.block(
        f"ACTION PREDICATE BLOCK: {reason}",
        [
            f"Command:  {command}",
            *detail,
            "",
            "Bypass (deliberate): SIBYL_ACTION_PREDICATES_DISABLE=1",
        ],
    )


def _contract_lines(sha: str) -> list[str]:
    return [
        "A passing record is ONE PR comment (or review body) carrying the line",
        f"    PANEL-VERDICT: MERGEABLE head={sha}",
        "for the CURRENT head — the review must be of the bytes that will merge.",
        "#2112 was merged against a recorded do-not-merge verdict; this",
        "predicate makes that impossible. Then merge pinned to that head:",
        f"    gh pr merge <N> --match-head-commit {sha}",
    ]


def check_merge(command: str, payload: dict[str, Any]) -> int:
    matches = sorted(
        [*_MERGE_GH.finditer(command), *_MERGE_SAFE.finditer(command)], key=lambda m: m.start()
    )
    if not matches:
        return 0
    push = _GIT_PUSH.search(command)
    cwd = str(payload.get("cwd") or "") or None
    for m in matches:
        rest = m.group("rest")
        if push is not None and push.start() < m.start():
            return _merge_block(
                "merge:push_then_merge",
                command,
                "merge predicate failed: git push and merge in one command",
                [
                    "The predicate would validate the PRE-push head; the bytes that",
                    "merge would be the post-push ones. Push, get the verdict record",
                    "for the NEW head, then merge in a separate call:",
                    "    gh pr merge <N> --match-head-commit <full sha>",
                ],
            )
        if _AUTO_FLAG.search(rest):
            return _merge_block(
                "merge:auto_flag",
                command,
                "merge predicate failed: --auto merges a future head",
                [
                    "--auto enqueues a merge that fires after later pushes, which the",
                    "verdict record cannot have reviewed. Merge synchronously, pinned:",
                    "    gh pr merge <N> --match-head-commit <full sha>",
                ],
            )
        number = _pr_target_from(rest)
        if number is None:
            return _merge_block(
                "merge:explicit_target",
                command,
                "merge predicate failed: name the PR number",
                [
                    "Only an explicit numeric target (or a /pull/N URL) is accepted:",
                    "a branch name or a bare `gh pr merge` merges whatever gh resolves,",
                    "which is not necessarily the PR this predicate would check.",
                    "    gh pr merge <N> --match-head-commit <full sha>",
                ],
            )
        data, why = _gh_pr_view(number, cwd)
        if data is None:
            return _merge_block(
                "merge:gh_unavailable",
                command,
                f"merge predicate failed: cannot verify PR #{number} ({why})",
                [
                    "The oracle did not answer, so the verdict record cannot be",
                    "checked. 'Cannot verify' is a BLOCK for a merge, not a pass —",
                    "fix gh (auth, network, PATH) and retry; the record itself is:",
                    "    PANEL-VERDICT: MERGEABLE head=<full 40-char sha>",
                ],
            )
        passes, sha7, why = panel_verdict_for_head(data)
        number = str(data.get("number") or number)
        if passes:
            continue
        head = str(data.get("headRefOid") or "<full 40-char sha>")
        return _merge_block(
            "merge:panel_verdict_for_head",
            command,
            f"merge predicate failed: no MERGEABLE panel verdict on PR #{number} for head {sha7}",
            [f"Detail:   {why}", "", *_contract_lines(head)],
        )
    return 0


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
