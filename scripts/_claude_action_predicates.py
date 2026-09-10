#!/usr/bin/env python3
"""PreToolUse(Bash) hook: predicates on three irreversible actions — merge, issue, systemctl.

Sits BESIDE ``_claude_git_pretool.sh`` (registered as a second Bash hook; that
guard is untouched). Each predicate is a fact about the world that must be
TRUE before the action runs — never "did you Read file X" (the panel's
"tool-call theater" objection). A block names the failed predicate.

  1. ``gh pr merge <N>`` / ``just safe-merge <N>`` / ``safe-merge.sh <N>``
     PASS iff ``gh pr view <N> --json comments,reviews,headRefOid`` holds a
     PANEL-VERDICT record (contract below) written by an ALLOWLISTED author,
     whose verdict is ``MERGEABLE`` and whose FULL sha equals the PR's CURRENT
     ``headRefOid`` — i.e. the review is of the bytes that will merge — AND
     the merge command pins that same head with ``--match-head-commit``.
     Forensics row 10: #2112 was merged against a recorded do-not-merge
     verdict three turns after that verdict was on screen. Reason: ``merge
     predicate failed: no MERGEABLE panel verdict on PR #N for head <sha7>``.

     THE RECORD CONTRACT (what the coordinator posts, as a PR comment or a
     review body). Full contract + worked example: ``docs/CI_GATES.md``,
     "How a PR becomes mergeable under the action predicate". This module
     deliberately never prints a postable record line in a BLOCK banner — that
     would hand the blocked agent the forgery recipe.

     * ONE marker line per record, matched with
       ``^PANEL-VERDICT:\\s*(MERGEABLE|HOLD|BLOCK)\\s+head=([0-9a-f]{40})\\s*$``
       (multiline), and it must be the record's FINAL non-blank line, OUTSIDE
       every ``` fence. A marker inside a fenced example does not count; two
       markers in one record void that record (no "last wins").
     * The record's AUTHOR (``author.login``) must be in the comma-separated
       ``SIBYL_PANEL_AUTHORS`` env allowlist. UNSET ⇒ every record is refused
       (fail CLOSED) — syntax alone is not identity: any collaborator, or the
       guarded agent itself, can post the line.
       RESIDUAL, stated plainly: if the reviewer and the agent share ONE
       GitHub account, author binding proves nothing. A separate reviewer
       account is the real fix; this allowlist only narrows who can vouch.
     * Records are ordered by ``max(createdAt, updatedAt, submittedAt)`` so an
       EDITED ``MERGEABLE``→``HOLD`` cannot lose to a newer forgery; among the
       records naming the CURRENT head the LATEST decides (a later HOLD/BLOCK
       retracts an earlier MERGEABLE — the safe direction). A 7-char sha,
       prose that merely contains "panel", a sha quoted in a different record
       than its verdict, or a verdict for an older head never passes.

     The merge predicate is the ONE predicate that fails CLOSED when its
     oracle is unavailable: ``gh`` missing / erroring / non-JSON / no
     ``headRefOid`` ⇒ BLOCK (``merge:gh_unavailable``). The fail-open
     contract covers hook CRASHES, not "the oracle returned nothing". Also
     blocked: a merge with no explicit numeric or ``/pull/N`` target (merge by
     branch name resolves a DIFFERENT PR than the one ``gh pr view`` checks;
     ``merge:explicit_target``), ``--auto`` (merges a future head;
     ``merge:auto_flag``), ``git push … && gh pr merge …`` in one string
     (the predicate would validate the PRE-push head;
     ``merge:push_then_merge``), and a merge that does not carry EXACTLY ONE
     ``--match-head-commit <the fetched head>`` (``merge:missing_match_head``
     — without it a push landing between this check and the merge moves the
     bytes out from under the verdict; ``safe-merge`` takes it after ``--``).
     EVERY merge in a chained command is checked (``finditer``).

     RESIDUAL: ``--match-head-commit`` closes the check→merge race for the
     HEAD, not for the RECORD — a HOLD posted while ``gh pr merge`` is in
     flight cannot be seen by a check that already ran. Polling cannot close
     it either.

     ``gh pr view --json comments`` returns only the most recent ~100
     comments; a verdict older than that is invisible and the coordinator
     re-posts it.

  2. ``gh issue create``
     PASS iff a duplicate search (``gh issue list … --search|-S`` or
     ``gh search issues``) appears in one of the last 40 BASH calls of this
     session's transcript — a PRIOR tool call, never the same command string
     (``gh issue list -S x; gh issue create`` has not run the search when the
     hook fires). The #2154/#2155 duplicate-filing incident. Reason: ``issue
     predicate failed: no duplicate search in this session``.

  3. ``systemctl <mutating verb> <unit>`` ON GMK — inside an ``ssh …gmk…``
     remote command (``ssh gmk '…'``, ``ssh -i key gmk …``, ``ssh -p N gmk``,
     ``ssh -o … user@gmk-ts``) or via ``systemctl -H gmk`` / ``--host=gmk``.
     Mutating verbs: stop disable start enable restart reload try-restart
     reload-or-restart mask unmask kill. Quoted units and templated instances
     (``sibyl-strat@foo``) are parsed; a read of ``@foo`` says nothing about
     ``@bar``. PASS iff the SAME unit's state was READ ON GMK first —
     ``systemctl status|is-active|is-enabled|is-failed|show|cat <unit>`` —
     either earlier in the same command joined by ``&&`` (``is-active X &&
     systemctl stop X``; a ``;`` or ``||`` join does not count), or in one of
     the last 10 Bash calls, itself on gmk. A laptop ``systemctl status X``
     never licenses a gmk mutation. Reason: ``systemctl predicate failed:
     unit state not read before mutation``.

MATCHING. Every matcher is anchored to COMMAND POSITION — start of line,
after ``; & | (``, or after ``sudo``/``then``/``do`` (env assignments allowed
in between) — and runs over the command with quoted regions blanked
(offsets preserved). So ``grep -rn "gh pr merge" scripts/`` and
``printf '… ssh gmk systemctl stop …'`` are not gated; ``echo x; gh pr merge
5`` is. The remote command of an ``ssh gmk`` is un-quoted ONE level and
scanned on its own.

Every block appends ``{ts, hook, predicate, command, outcome}`` to
``<main checkout's project state>/hook_blocks.log``. Input: PreToolUse JSON
on stdin. Exit 0 allow, 2 block (reason on stderr). Fails OPEN on any
internal error (row ``hook_error``). The issue/systemctl predicates need THIS
session's transcript (payload ``transcript_path`` or ``<state>/<session_id>
.jsonl`` — never the newest file, which is the other session's); without one
they fail OPEN with a stderr note AND a row ``<predicate>:no_transcript``,
``outcome=fail_open`` — an empty parse is an instrument failure, not "no
search found". Bypass: ``SIBYL_ACTION_PREDICATES_DISABLE=1``.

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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _claude_hook_common as common  # noqa: E402

HOOK = "action_predicates"
ISSUE_LOOKBACK = 40
SYSTEMCTL_LOOKBACK = 10
GH_TIMEOUT_S = 20

_SEG = r"[^;&|\n]*"
#: Command position: line start / after a separator / after sudo|then|do, then optional
#: ``VAR=value`` prefixes. Applied to the quote-MASKED command (see :func:`mask_quoted`).
_CMD_POS = (
    r"(?:^\s*(?:--\s+)?|[;&|(]\s*|\bsudo\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?)*|\bthen\s+|\bdo\s+)"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
)
_MERGE_GH = re.compile(_CMD_POS + r"gh\s+pr\s+merge\b(?P<rest>" + _SEG + ")", re.MULTILINE)
_MERGE_SAFE = re.compile(
    _CMD_POS + r"(?:just\s+safe-merge|(?:\S*/)?safe-merge\.sh)\b(?P<rest>" + _SEG + ")",
    re.MULTILINE,
)
_GIT_PUSH = re.compile(_CMD_POS + r"git\s+push\b", re.MULTILINE)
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
#: Env allowlist of GitHub logins whose records count. Unset ⇒ nothing counts.
PANEL_AUTHORS_ENV = "SIBYL_PANEL_AUTHORS"
#: Timestamp fields a record may carry; the record's order key is their MAX.
_RECORD_TS_KEYS = ("createdAt", "updatedAt", "submittedAt", "lastEditedAt", "publishedAt")
#: A fenced block in a record body — a marker inside one is an EXAMPLE, not a record.
_RECORD_FENCE = re.compile(r"```.*?```", re.DOTALL)
#: ``--match-head-commit`` in any form; the value is captured for the equality check.
_MATCH_HEAD = re.compile(r"--match-head-commit(?:=|\s+)(?P<sha>[^\s\"']+)")
_MATCH_HEAD_ANY = re.compile(r"--match-head-commit\b")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_ISSUE_CREATE = re.compile(_CMD_POS + r"gh\s+issue\s+create\b", re.MULTILINE)
_ISSUE_SEARCH = re.compile(
    _CMD_POS + r"gh\s+issue\s+list\b" + _SEG + r"?(?:--search\b|-S\b)|"
    r"(?:" + _CMD_POS + r")gh\s+search\s+issues\b",
    re.MULTILINE,
)
_SSH_CMD = re.compile(_CMD_POS + r"ssh\b", re.MULTILINE)
#: ssh options that take a value in the NEXT token (``-p 2222``); attached forms (``-p2222``)
#: are single tokens and need no skip.
_SSH_VALUE_OPTS = frozenset("-i -p -o -l -F -J -L -R -D -W -e -c -m -b -E -I -S -Q -B -w".split())
_SEP = re.compile(r"[;&|\n]")

_MUT_VERBS = (
    "reload-or-restart|try-restart|restart|reload|stop|start|enable|disable|unmask|mask|kill"
)
_READ_VERBS = "status|is-active|is-enabled|is-failed|show|cat"
_SYSTEMCTL = re.compile(
    _CMD_POS + r"systemctl\b"
    r"(?P<opts>(?:\s+(?:-H\s+\S+|--host(?:=|\s+)\S+|-M\s+\S+|--machine(?:=|\s+)\S+|"
    r"--?[\w-]+(?:=\S+)?))*)"
    r"\s+(?P<verb>" + _MUT_VERBS + "|" + _READ_VERBS + r")\b"
    r"(?P<vopts>(?:\s+--?[\w-]+(?:=\S+)?)*)"
    r"\s+[\"']?(?P<unit>[A-Za-z0-9@._:+*-]+)[\"']?",
    re.MULTILINE,
)
_MUT_SET = frozenset(_MUT_VERBS.split("|"))
_H_GMK = re.compile(r"(?:^|\s)(?:-H\s+|--host(?:=|\s+))\S*gmk")


# ── shell-shape helpers ────────────────────────────────────────────


def mask_quoted(command: str) -> str:
    """The command with the CONTENT of every quoted region blanked, offsets preserved.

    Quote characters themselves stay; ``\\x`` outside quotes skips ``x``; ``\\"``
    inside double quotes does not close; an unbalanced quote blanks to the end.
    """
    out = list(command)
    n = len(command)
    i = 0
    q: str | None = None
    while i < n:
        ch = command[i]
        if q is None:
            if ch in "'\"":
                q = ch
            elif ch == "\\" and i + 1 < n:
                i += 1
        elif ch == q:
            q = None
        elif q == '"' and ch == "\\" and i + 1 < n:
            out[i] = " "
            out[i + 1] = " "
            i += 1
        else:
            out[i] = " "
        i += 1
    return "".join(out)


def _segment_end(masked: str, start: int) -> int:
    m = _SEP.search(masked, start)
    return m.start() if m else len(masked)


def _unit_stem(unit: str) -> str:
    return re.sub(r"\.(service|timer|socket|path|target)\Z", "", unit.strip("\"'"))


@dataclass(frozen=True)
class SystemctlCall:
    verb: str
    unit: str
    start: int  # absolute offset into the ORIGINAL command
    end: int

    @property
    def mutating(self) -> bool:
        return self.verb in _MUT_SET

    @property
    def stem(self) -> str:
        return _unit_stem(self.unit)


def _systemctl_calls(text: str, offset: int, require_host: bool) -> list[SystemctlCall]:
    calls: list[SystemctlCall] = []
    for m in _SYSTEMCTL.finditer(text):
        if require_host and not _H_GMK.search(m.group("opts")):
            continue
        calls.append(
            SystemctlCall(
                m.group("verb"), m.group("unit"), offset + m.start("verb"), offset + m.end()
            )
        )
    return calls


def ssh_remote_regions(command: str, masked: str | None = None) -> list[tuple[int, str]]:
    """``(offset, text)`` of every ``ssh …gmk…`` remote command in ``command``.

    The host is the first non-option token after ``ssh`` (option values skipped);
    only hosts containing ``gmk`` count. The remote command is un-quoted one level
    when it is a single quoted argument; otherwise it runs to the segment end.
    """
    masked = mask_quoted(command) if masked is None else masked
    regions: list[tuple[int, str]] = []
    for m in _SSH_CMD.finditer(masked):
        seg_end = _segment_end(masked, m.end())
        toks = [
            (t.start() + m.end(), t.group()) for t in re.finditer(r"\S+", masked[m.end() : seg_end])
        ]
        host_end: int | None = None
        i = 0
        while i < len(toks):
            pos, tok = toks[i]
            if tok.startswith("-"):
                i += 2 if tok in _SSH_VALUE_OPTS else 1
                continue
            if "gmk" in tok:
                host_end = pos + len(tok)
            break
        if host_end is None:
            continue
        rest = command[host_end:]
        stripped = rest.lstrip()
        lead = len(rest) - len(stripped)
        if stripped[:1] in ("'", '"'):
            q = stripped[0]
            j = 1
            while j < len(stripped):
                if stripped[j] == q:
                    break
                if q == '"' and stripped[j] == "\\":
                    j += 1
                j += 1
            regions.append((host_end + lead + 1, stripped[1:j]))
        else:
            end = _segment_end(masked, host_end)
            regions.append((host_end + lead, command[host_end + lead : end]))
    return regions


def gmk_systemctl_calls(command: str) -> list[SystemctlCall]:
    """Every systemctl invocation in ``command`` that executes ON GMK, in offset order."""
    masked = mask_quoted(command)
    calls: list[SystemctlCall] = []
    for offset, text in ssh_remote_regions(command, masked):
        calls.extend(_systemctl_calls(text, offset, require_host=False))
    calls.extend(_systemctl_calls(masked, 0, require_host=True))
    calls.sort(key=lambda c: c.start)
    return calls


# ── logging ────────────────────────────────────────────────────────


def _log(predicate: str, command: str, payload: dict[str, Any], outcome: str = "block") -> None:
    common.append_jsonl(
        common.state_file("hook_blocks.log", payload, env_var="SIBYL_HOOK_BLOCKS_LOG"),
        {
            "ts": common.now_iso(),
            "hook": HOOK,
            "predicate": predicate,
            "command": command,
            "outcome": outcome,
        },
    )


def _log_block(predicate: str, command: str, payload: dict[str, Any]) -> None:
    _log(predicate, command, payload, "block")


def _note(msg: str) -> None:
    print(f"[{HOOK}] {msg}", file=sys.stderr)


def _recent_bash_commands(payload: dict[str, Any], n: int) -> list[str] | None:
    """The last ``n`` Bash command strings of this session, or None if no transcript."""
    tp = common.transcript_path(payload)
    if tp is None:
        return None
    return [
        str(tu["input"].get("command") or "")
        for tu in common.recent_tool_uses(tp, n, tool_name="Bash")
    ]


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


def panel_authors() -> frozenset[str]:
    """The ``SIBYL_PANEL_AUTHORS`` allowlist, lowercased. EMPTY when unset — and an
    empty allowlist refuses every record (fail CLOSED), because a record's syntax
    is not its identity."""
    raw = os.environ.get(PANEL_AUTHORS_ENV, "")
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def _record_ts(obj: dict[str, Any]) -> str:
    """The record's order key: the MAX of whatever timestamps it carries.

    An EDITED comment moves ``updatedAt`` while ``createdAt`` stays put, so
    ordering on ``createdAt`` alone would let a newer forgery outrank a
    MERGEABLE the reviewer had since edited down to HOLD. ISO-8601 from ``gh``,
    so lexical order is chronological order; absent fields coerce to ``""``.
    """
    return max((str(obj.get(k) or "") for k in _RECORD_TS_KEYS), default="")


def _record_author(obj: dict[str, Any]) -> str:
    author = obj.get("author")
    if isinstance(author, dict):
        return str(author.get("login") or "").lower()
    return ""


def record_verdict(body: str) -> tuple[str, str] | None:
    """``(verdict, sha)`` of the record's ONE marker, or None when it has no valid one.

    The marker must be the record's FINAL non-blank line and must sit OUTSIDE
    every ``` fence. A marker quoted inside a fenced example is documentation
    (this repo's own runbooks show the line); two markers in one record void
    that record rather than letting the LAST one win.
    """
    defenced = _RECORD_FENCE.sub(lambda m: " " * len(m.group(0)), body)
    matches = list(VERDICT_LINE.finditer(defenced))
    if len(matches) != 1:
        return None
    marker = matches[0]
    tail = body.rstrip()
    if not tail:
        return None
    if tail.rsplit("\n", 1)[-1].strip() != marker.group(0).strip():
        return None
    return marker.group("verdict"), marker.group("sha")


def panel_verdict_for_head(
    data: dict[str, Any], authors: frozenset[str] | None = None
) -> tuple[bool, str, str]:
    """``(passes, head_sha7, why)`` under the PANEL-VERDICT record contract.

    Records (comments + reviews) are ordered by :func:`_record_ts`; only those
    written by an allowlisted author AND naming the CURRENT ``headRefOid``
    count, and among those the LATEST decides.
    """
    authors = panel_authors() if authors is None else authors
    head = str(data.get("headRefOid") or "")
    short = head[:7]
    if not head:
        return False, short, "headRefOid missing from gh output"
    if not authors:
        return (
            False,
            short,
            f"{PANEL_AUTHORS_ENV} is unset, so no author can vouch for a record — "
            "every record is refused (fail CLOSED). Set it to the reviewer's "
            "GitHub login(s), comma-separated.",
        )
    records: list[tuple[str, str, str]] = []
    for group in ("comments", "reviews"):
        for obj in data.get(group) or []:
            if isinstance(obj, dict):
                records.append((_record_ts(obj), _record_author(obj), str(obj.get("body") or "")))
    records.sort(key=lambda t: t[0])  # stable: equal/empty timestamps keep input order
    latest: str | None = None
    n_markers = 0
    n_foreign = 0
    for _, login, body in records:
        marker = record_verdict(body)
        if marker is None:
            continue
        n_markers += 1
        if login not in authors:
            n_foreign += 1
            continue
        if marker[1] == head:
            latest = marker[0]
    if latest == "MERGEABLE":
        return True, short, "ok"
    if latest is None:
        return (
            False,
            short,
            f"no allowlisted PANEL-VERDICT record names head {head} "
            f"({n_markers} marker(s) across {len(records)} record(s); "
            f"{n_foreign} from an author outside {PANEL_AUTHORS_ENV})",
        )
    return False, short, f"the latest PANEL-VERDICT for head {short} is {latest}"


def _merge_block(
    predicate: str, command: str, payload: dict[str, Any], reason: str, detail: list[str]
) -> int:
    _log_block(predicate, command, payload)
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
    """The remedy, WITHOUT a postable record line.

    This banner is printed to the agent that was just blocked. Printing the
    exact line it would need to post is handing over the forgery recipe, so the
    contract lives in the docs and the record must be written by an author in
    ``$SIBYL_PANEL_AUTHORS`` — which the blocked agent is not.
    """
    return [
        "A passing record is ONE PR comment (or review body) written by an",
        f"author in ${PANEL_AUTHORS_ENV}, whose marker names the CURRENT head —",
        "the review must be of the bytes that will merge. The record contract",
        "is in docs/CI_GATES.md, 'How a PR becomes mergeable under the action",
        "predicate'; it is deliberately not reproduced here.",
        "#2112 was merged against a recorded do-not-merge verdict; this",
        "predicate makes that impossible. Then merge pinned to that head:",
        f"    gh pr merge <N> --match-head-commit {sha}",
    ]


def _check_match_head(
    command: str, payload: dict[str, Any], rest: str, head: str, number: str
) -> int:
    """BLOCK unless the merge pins EXACTLY ONE ``--match-head-commit <the fetched head>``.

    The predicate reads the head at CHECK time; the merge runs later. Without the
    pin a push landing in between moves the bytes out from under the verdict, and
    ``gh`` merges them anyway. This narrows the race to the RECORD (a HOLD posted
    mid-flight is still unseeable) — the residual is stated, not closed.
    """
    if not head:
        return 0  # panel_verdict_for_head reports the missing headRefOid
    n = len(_MATCH_HEAD_ANY.findall(rest))
    values = [m.group("sha").lower() for m in _MATCH_HEAD.finditer(rest)]
    full = [v for v in values if _FULL_SHA.fullmatch(v)]
    if n == 1 and len(full) == 1 and full[0] == head.lower():
        return 0
    if n == 0:
        detail = "the merge carries no --match-head-commit"
    elif n > 1:
        detail = f"the merge carries {n} --match-head-commit flags; exactly one is required"
    elif not full:
        got = values[0] if values else "<empty>"
        detail = f"--match-head-commit {got} is not a bare 40-hex sha"
    else:
        detail = f"--match-head-commit {full[0]} is not the current head"
    return _merge_block(
        "merge:missing_match_head",
        command,
        payload,
        f"merge predicate failed: PR #{number} is not pinned to head {head[:7]}",
        [
            f"Detail:   {detail}",
            "",
            "Pin the merge to the head the record reviewed, so a push between",
            "this check and the merge cannot slip different bytes underneath:",
            f"    gh pr merge {number} --match-head-commit {head}",
            "(safe-merge takes it after --:",
            f"    just safe-merge {number} -- --match-head-commit {head})",
        ],
    )


def check_merge(command: str, payload: dict[str, Any]) -> int:
    masked = mask_quoted(command)
    matches = sorted(
        [*_MERGE_GH.finditer(masked), *_MERGE_SAFE.finditer(masked)], key=lambda m: m.start()
    )
    if not matches:
        return 0
    push = _GIT_PUSH.search(masked)
    cwd = str(payload.get("cwd") or "") or None
    for m in matches:
        rest = m.group("rest")
        if push is not None and push.start() < m.start():
            return _merge_block(
                "merge:push_then_merge",
                command,
                payload,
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
                payload,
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
                payload,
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
                payload,
                f"merge predicate failed: cannot verify PR #{number} ({why})",
                [
                    "The oracle did not answer, so the verdict record cannot be",
                    "checked. 'Cannot verify' is a BLOCK for a merge, not a pass —",
                    "fix gh (auth, network, PATH) and retry. The record contract is",
                    "in docs/CI_GATES.md.",
                ],
            )
        number = str(data.get("number") or number)
        head = str(data.get("headRefOid") or "")
        rc = _check_match_head(command, payload, rest, head, number)
        if rc:
            return rc
        passes, sha7, why = panel_verdict_for_head(data)
        if passes:
            continue
        head = head or "<full 40-char sha>"
        return _merge_block(
            "merge:panel_verdict_for_head",
            command,
            payload,
            f"merge predicate failed: no MERGEABLE panel verdict on PR #{number} for head {sha7}",
            [f"Detail:   {why}", "", *_contract_lines(head)],
        )
    return 0


# ── predicate 2: issue create ──────────────────────────────────────


def check_issue(command: str, payload: dict[str, Any]) -> int:
    if not _ISSUE_CREATE.search(mask_quoted(command)):
        return 0
    recent = _recent_bash_commands(payload, ISSUE_LOOKBACK)
    if recent is None:
        _note("no transcript for this session — issue predicate cannot run; failing OPEN")
        _log("issue:no_transcript", command, payload, "fail_open")
        return 0
    if any(_ISSUE_SEARCH.search(mask_quoted(c)) for c in recent):
        return 0
    reason = "issue predicate failed: no duplicate search in this session"
    _log_block("issue:duplicate_search", command, payload)
    return common.block(
        f"ACTION PREDICATE BLOCK: {reason}",
        [
            f"Command:  {command}",
            f"Checked:  the last {ISSUE_LOOKBACK} Bash calls (a search in THIS command",
            "          has not run yet when the hook fires, so it does not count)",
            "",
            "Search first, as its own call, read the result, then file:",
            '    gh issue list --state all --search "<key words>" --limit 20',
            "(#2154/#2155 were duplicates of an issue already open.)",
            "",
            "Bypass (deliberate): SIBYL_ACTION_PREDICATES_DISABLE=1",
        ],
    )


# ── predicate 3: systemctl on gmk ──────────────────────────────────


def _read_before_in_same_command(
    command: str, calls: list[SystemctlCall], mut: SystemctlCall
) -> bool:
    """A gmk read of the same unit earlier in ``command``, joined to the mutation by ``&&``
    only — a ``;`` / ``||`` / newline between them means the mutation runs regardless
    of what the read said."""
    for c in calls:
        if c.mutating or c.stem != mut.stem or c.end > mut.start:
            continue
        between = command[c.end : mut.start]
        if ";" in between or "||" in between or "\n" in between:
            continue
        return True
    return False


def check_systemctl(command: str, payload: dict[str, Any]) -> int:
    calls = gmk_systemctl_calls(command)
    mutations = [c for c in calls if c.mutating]
    if not mutations:
        return 0
    recent: list[str] | None = None
    recent_loaded = False
    for mut in mutations:
        if _read_before_in_same_command(command, calls, mut):
            continue
        if not recent_loaded:
            recent = _recent_bash_commands(payload, SYSTEMCTL_LOOKBACK)
            recent_loaded = True
        if recent is None:
            _note("no transcript for this session — systemctl predicate cannot run; failing OPEN")
            _log("systemctl:no_transcript", command, payload, "fail_open")
            return 0
        if any(
            (not c.mutating and c.stem == mut.stem)
            for prior in recent
            for c in gmk_systemctl_calls(prior)
        ):
            continue
        reason = "systemctl predicate failed: unit state not read before mutation"
        _log_block(f"systemctl:{mut.verb}:{mut.unit}", command, payload)
        return common.block(
            f"ACTION PREDICATE BLOCK: {reason}",
            [
                f"Command:  {command}",
                f"Unit:     {mut.unit}  (verb: {mut.verb})",
                f"Checked:  this command's prefix + the last {SYSTEMCTL_LOOKBACK} Bash calls,",
                "          gmk-side reads only (a laptop `systemctl status` is not evidence)",
                "",
                "Read the live state FIRST, then mutate — in one invocation, joined by &&:",
                f"    ssh gmk 'systemctl is-active {mut.unit} && systemctl {mut.verb} {mut.unit}'",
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
    return decide(common.read_payload(HOOK))


if __name__ == "__main__":
    raise SystemExit(common.run_fail_open(main, HOOK))
