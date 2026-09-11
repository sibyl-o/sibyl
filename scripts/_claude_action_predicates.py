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
       ``SIBYL_PANEL_AUTHORS`` env allowlist, read from THIS hook's environment
       — set it in ``.claude/settings.json`` under the top-level ``env`` key, or
       export it from the shell that launches ``claude``. It ships UNSET, and
       UNSET ⇒ every record is refused (fail CLOSED) — syntax alone is not
       identity: any collaborator, or the guarded agent itself, can post the line.
       RESIDUAL, stated plainly: if the reviewer and the agent share ONE
       GitHub account, author binding proves nothing. A separate reviewer
       account is the real fix; this allowlist only narrows who can vouch.
     * Records are ordered by ``createdAt`` — the only timestamp the oracle
       returns (``--json lastEditedAt`` is an "Unknown JSON field") — and among
       the records naming the CURRENT head the LATEST decides (a later
       HOLD/BLOCK retracts an earlier MERGEABLE — the safe direction). A record
       whose ``includesCreatedEdit`` is true was EDITED and cannot be ordered
       against a later one, so it is skipped rather than counted. A 7-char sha,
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
     bytes out from under the verdict; ``safe-merge`` takes it after ``--``),
     and a ``gh api`` WRITE to a ``pulls/<N>/merge`` path (``merge:rest_api``
     — the same irreversible action with no head to pin). EVERY merge in a
     chained command is checked (``finditer``).

     SCOPE, stated plainly: this predicate gates the CLI path. A merge made
     through an MCP server or the GitHub web UI never reaches a Bash hook and
     is NOT blocked — an accepted residual, not a closed one.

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
     ``@bar``. Units compare EXACTLY, type included (:func:`canonical_unit`
     gives a bare name systemd's own ``.service`` default) — reading
     ``foo.service`` does NOT license mutating ``foo.timer``. PASS iff the SAME
     unit's state was READ ON GMK first —
     ``systemctl status|is-active|is-enabled|is-failed|show|cat <unit>`` —
     either earlier in the same command joined to the mutation by ``&&`` and
     nothing else, or in one of the last 10 Bash calls, itself on gmk. A laptop
     ``systemctl status X`` never licenses a gmk mutation. Reason: ``systemctl
     predicate failed: unit state not read before mutation``.

MATCHING. The command is first NORMALISED (:func:`strip_heredocs`,
:func:`normalize`): heredoc BODIES are blanked because they are data, line
continuations fold to whitespace, and ``$(``/``${``/backtick become
whitespace so nothing can be glued onto a verb. It is then split into REGIONS
(:func:`scan_regions`) — the top level, plus every place quote-masking would
hide a command: the argument of ``bash|sh|zsh -c`` and of ``eval``, and the
inside of ``$( … )`` / backticks. Within each region every matcher is anchored
to COMMAND POSITION — start of line, after ``; & | (``, after ``then``/``do``,
through any number of TRANSPARENT WRAPPERS (``sudo``, ``env``, ``command``,
``xargs``, ``nohup``, ``time``, ``timeout <n>``) and ``VAR=value`` prefixes —
and runs over that region with quoted regions blanked (offsets preserved),
while VALUES (the PR target, the unit) are read from the unmasked text. So
``grep -rn "gh pr merge" scripts/``, ``printf '… ssh gmk systemctl stop …'``
and a heredoc body are not gated; ``echo x; gh pr merge 5``,
``env X=1 gh pr merge 5`` and ``bash -c "$(gh pr merge 5)"`` are. The remote
command of an ``ssh gmk`` is un-quoted ONE level and scanned on its own.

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
import shlex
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
#: A wrapper option's or an assignment's VALUE, which may be QUOTED.
#: Every anchor below runs on the quote-MASKED text, where ``FOO="a b"`` reads
#: ``FOO="   "`` — and a bare ``\S*`` stops dead at the opening quote, aborting the
#: whole ``_CMD_POS`` anchor. ``env FOO="a b" gh pr merge 2169`` was therefore
#: matched by NOTHING: no gate, no row, a silent bypass (round 3, T4). The quoted
#: alternatives come FIRST so a masked span is consumed whole.
_VALUE = r"(?:\"[^\"]*\"|'[^']*'|\S*)"
#: TRANSPARENT WRAPPERS: a command run through one of these is still that command.
#: ``env X=1 gh …``, ``command -- gh …``, ``xargs gh …``, ``nohup``, ``time``,
#: ``timeout 30 …`` all defeated a matcher anchored only to ``sudo`` (round 2, R5).
#: Each clause consumes the wrapper's own flags — and, where the flag takes one
#: (``sudo -u dro``), its value — but never a bare word, which would swallow the
#: wrapped command itself. ``env``'s assignment and ``timeout``'s duration also
#: accept a quoted value (T4).
_WRAPPERS = (
    r"(?:"
    r"\bsudo\b(?:\s+(?:--|-\S+(?:\s+[^-\s]\S*)?))*\s+"
    r"|\benv\b(?:\s+(?:--|-\S+|[A-Za-z_][A-Za-z0-9_]*=" + _VALUE + r"))*\s+"
    r"|\bcommand\b(?:\s+(?:--|-\S+))*\s+"
    r"|\bxargs\b(?:\s+(?:--|-\S+(?:\s+[^-\s]\S*)?))*\s+"
    r"|\bnohup\b\s+"
    r"|\btime\b(?:\s+(?:--|-\S+))*\s+"
    r"|\btimeout\b(?:\s+(?:--|-\S+|\d+(?:\.\d+)?[smhd]?|\"[^\"]*\"|'[^']*'))*\s+"
    r")*"
)
#: Command position: line start / after a separator / after ``then``/``do``/``else`` /
#: after a ``{`` group opener, then any number of transparent wrappers, then optional
#: ``VAR=value`` prefixes. Applied to the quote-MASKED text of a scan region (see
#: :func:`mask_quoted`, :func:`scan_regions`). ``else`` and ``{`` are round 3's T7:
#: ``if …; else ssh gmk systemctl stop x; fi`` and ``{ ssh gmk systemctl stop x; }``
#: were both ungated, while ``while``/``until`` already worked through ``\bdo\s+``.
_CMD_POS = (
    r"(?:^\s*(?:--\s+)?|[;&|(]\s*|\bthen\s+|\bdo\s+|\belse\s+|\{\s*)"
    + _WRAPPERS
    + r"(?:[A-Za-z_][A-Za-z0-9_]*="
    + _VALUE
    + r"\s+)*"
)
#: ``gh`` may be invoked by path (``/usr/bin/gh``, ``./bin/gh``) — R21, Grok.
_GH = r"(?:\S*/)?gh"
_MERGE_GH = re.compile(_CMD_POS + _GH + r"\s+pr\s+merge\b(?P<rest>" + _SEG + ")", re.MULTILINE)
_MERGE_SAFE = re.compile(
    _CMD_POS + r"(?:just\s+safe-merge|(?:\S*/)?safe-merge\.sh)\b(?P<rest>" + _SEG + ")",
    re.MULTILINE,
)
#: ``gh api … pulls/<N>/merge`` with a WRITE method — the REST surface of the same
#: action (round 3, T12/O3). Two lookaheads keep it to a WRITE: a bare
#: ``gh api repos/o/r/pulls/N/merge`` is a GET that only ASKS whether a PR is
#: merged, and blocking that would be a false block. Non-``gh`` merge paths (an MCP
#: server, the GitHub web UI) are outside this hook entirely — stated as a residual
#: in ``docs/CI_GATES.md`` rather than claimed closed.
_MERGE_API = re.compile(
    _CMD_POS + _GH + r"\s+api\b"
    r"(?=" + _SEG + r"pulls/\d+/merge)"
    r"(?=" + _SEG + r"(?:-X|--method)(?:=|\s*)(?:PUT|PATCH|POST)\b)"
    r"(?P<rest>" + _SEG + ")",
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
#: The ONE timestamp field the oracle actually returns, measured against the live
#: payload (round 3, T10): ``gh pr view <N> --json comments --jq '.comments[0]|keys'``
#: → ``author authorAssociation body createdAt id includesCreatedEdit isMinimized
#: minimizedReason reactionGroups url viewerDidAuthor``, and ``--json lastEditedAt``
#: → ``Unknown JSON field``. ``updatedAt``/``lastEditedAt``/``publishedAt`` were dead
#: keys, so the "an EDITED record cannot lose to a newer forgery" contract they were
#: there to honour never existed. Not restated — replaced: see ``_EDIT_FLAG``.
_RECORD_TS_KEYS = ("createdAt",)
#: What gh DOES return about an edit. It is a boolean, not a timestamp, so an edited
#: record can be DISTRUSTED even though it cannot be ORDERED — the safe direction, and
#: the only claim the payload supports.
_EDIT_FLAG = "includesCreatedEdit"
#: A fenced block in a record body — a marker inside one is an EXAMPLE, not a record.
_RECORD_FENCE = re.compile(r"```.*?```", re.DOTALL)
#: ``--match-head-commit`` in any form; the value is captured for the equality check.
_MATCH_HEAD = re.compile(r"--match-head-commit(?:=|\s+)(?P<sha>[^\s\"']+)")
_MATCH_HEAD_ANY = re.compile(r"--match-head-commit\b")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_ISSUE_CREATE = re.compile(_CMD_POS + _GH + r"\s+issue\s+create\b", re.MULTILINE)
_ISSUE_SEARCH = re.compile(
    _CMD_POS + _GH + r"\s+issue\s+list\b" + _SEG + r"?(?:--search\b|-S\b)|"
    r"(?:" + _CMD_POS + r")" + _GH + r"\s+search\s+issues\b",
    re.MULTILINE,
)
_SSH_CMD = re.compile(_CMD_POS + r"(?:\S*/)?ssh\b", re.MULTILINE)
#: ssh options that take a value in the NEXT token (``-p 2222``); attached forms (``-p2222``)
#: are single tokens and need no skip.
_SSH_VALUE_OPTS = frozenset("-i -p -o -l -F -J -L -R -D -W -e -c -m -b -E -I -S -Q -B -w".split())
_SEP = re.compile(r"[;&|\n]")
#: A shell that takes its script as an ARGUMENT — the argument is code, not data.
_SHELL_C = re.compile(
    _CMD_POS + r"(?:\S*/)?(?:bash|sh|zsh|dash|ksh)\b(?:\s+-[a-zA-Z]*)*\s+-[a-zA-Z]*c\b",
    re.MULTILINE,
)
_EVAL = re.compile(_CMD_POS + r"eval\b", re.MULTILINE)
#: Offset-preserving normalisation, applied BEFORE any matcher (R4).
_CONTINUATION = re.compile(r"\\\r?\n")
#: ``<<TAG`` / ``<<-TAG`` / ``<<'TAG'`` / ``<<\TAG`` — the body that follows is DATA,
#: not commands (R7). Round 3 closed two mis-parses:
#:
#: * the lookbehind/lookahead are LOAD-BEARING (T3). ``<<(?!<)`` alone still matches
#:   at index 1 of a HERESTRING ``<<<Z``, so ``: <<<Z`` blanked the rest of the
#:   command and everything after it went ungated with no row.
#: * ``<<\EOF`` (backslash-quoted tag, as ordinary as ``<<'EOF'``) matched NOTHING,
#:   so its body stayed live and false-BLOCKED — the very class R7 exists to close (T8).
#:
#: ``dash`` is captured because only ``<<-`` may have an indented terminator, and
#: bash strips TABS there only (see :func:`strip_heredocs`).
_HEREDOC = re.compile(
    r"(?<!<)<<(?P<dash>-?)(?!<)\s*"
    r"(?:(?P<q>['\"])(?P<qtag>[A-Za-z_][A-Za-z0-9_]*)(?P=q)"
    r"|\\?(?P<tag>[A-Za-z_][A-Za-z0-9_]*))"
)

_MUT_VERBS = (
    "reload-or-restart|try-restart|restart|reload|stop|start|enable|disable|unmask|mask|kill"
)
_READ_VERBS = "status|is-active|is-enabled|is-failed|show|cat"
#: The unit is matched EXACTLY, type included — the type is part of the identity.
_UNIT_TYPES = frozenset(
    "service socket device mount automount swap target path timer slice scope".split()
)
#: A ``-H``/``--host``/``-M``/``--machine`` VALUE, which may be quoted (T5).
_HOST_VALUE = r"(?:\"[^\"]*\"|'[^']*'|\S+)"
#: Matches up to the verb and its flags; the UNIT *and the OPTS* are read from the
#: unmasked text after this match (see :func:`_systemctl_calls`) because a quoted unit
#: — and a quoted HOST — are blanked in ``masked``.
_SYSTEMCTL = re.compile(
    _CMD_POS + r"(?P<cmd>systemctl)\b"
    r"(?P<opts>(?:\s+(?:-H\s*" + _HOST_VALUE + r"|--host(?:=|\s+)" + _HOST_VALUE + r"|"
    r"-M\s+" + _HOST_VALUE + r"|--machine(?:=|\s+)" + _HOST_VALUE + r"|"
    r"--?[\w-]+(?:=\S+)?))*)"
    r"\s+(?P<verb>" + _MUT_VERBS + "|" + _READ_VERBS + r")\b"
    r"(?P<vopts>(?:\s+--?[\w-]+(?:=\S+)?)*)",
    re.MULTILINE,
)
_MUT_SET = frozenset(_MUT_VERBS.split("|"))
#: The ONLY join that makes a same-string read count: ``&&``, optionally through a
#: transparent wrapper (``… && sudo systemctl stop x``). Nothing else may sit between.
_JOIN_AND = re.compile(r"\A\s*&&\s*" + _WRAPPERS + r"\Z")
#: ``-H gmk``, ``-Hgmk`` (attached — R21, Kimi), ``--host=gmk``, ``--host gmk-ts``.
_H_GMK = re.compile(r"(?:^|\s)(?:-H\s*|--host(?:=|\s+))\S*gmk")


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


def strip_heredocs(command: str) -> str:
    """Blank every heredoc BODY, offsets preserved. A heredoc body is DATA.

    ``re.MULTILINE`` ``^`` matches inside one, so ``cat <<'EOF' … gh pr merge …
    EOF`` was a false BLOCK. The terminator line itself is left in place (a bare
    word matches nothing).

    THE TERMINATOR IS BASH'S, NOT ``.strip()``'s (round 3, T8). ``line.strip()``
    accepted an INDENTED ``  EOF`` as the end of the body — bash does not, except
    after ``<<-``, and even there it strips TABS only. A ``  EOF`` line therefore
    ended the blanking early and left the real body live, false-BLOCKING.

    RESIDUAL: an UNTERMINATED heredoc blanks to end-of-string — which is what a
    shell does with it too, but it means a real command written after an
    unterminated heredoc is invisible to every predicate. A TERMINATED heredoc
    whose body is itself a program (``ssh gmk bash <<EOF … EOF``) is the same
    residual by a different route (T13) — see ``docs/CI_GATES.md``.
    """
    out = list(command)
    for m in _HEREDOC.finditer(command):
        nl = command.find("\n", m.end())
        if nl < 0:
            continue
        body_start = nl + 1
        tag = m.group("qtag") or m.group("tag")
        tabs_ok = bool(m.group("dash"))  # ONLY `<<-` may indent its terminator, and only with TABS
        end = len(command)
        pos = body_start
        while pos <= len(command):
            line_end = command.find("\n", pos)
            line = command[pos : line_end if line_end >= 0 else len(command)]
            if (line.lstrip("\t") if tabs_ok else line) == tag:
                end = pos
                break
            if line_end < 0:
                break
            pos = line_end + 1
        for i in range(body_start, min(end, len(command))):
            if out[i] != "\n":
                out[i] = " "
    return "".join(out)


def normalize(command: str) -> str:
    """Offset-preserving normalisation every matcher runs on top of (R4).

    * a backslash-newline line continuation becomes whitespace, so ``gh pr \\<LF>
      merge 2169`` is one command again (it defeated BOTH layers);
    * ``$(``, ``${`` and a backtick become whitespace — with their matching
      closer — so ``gh pr merge$(echo 2169)`` cannot glue the target onto the
      verb and hide it from ``\\b``, and the trailing ``)`` cannot glue itself
      onto the last argument (``--match-head-commit <sha>)``).
    """
    text = _CONTINUATION.sub(lambda m: " " * len(m.group(0)), command)
    out = list(text)
    stack: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "$" and i + 1 < len(text) and text[i + 1] in "({":
            out[i] = out[i + 1] = " "
            stack.append(")" if text[i + 1] == "(" else "}")
            i += 2
            continue
        if text[i] == "`":
            out[i] = " "
        elif stack and text[i] == stack[-1]:
            out[i] = " "
            stack.pop()
        i += 1
    return "".join(out)


def shell_tokens(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, value)`` per whitespace-separated token, quotes honoured.

    Positions come from a quote-aware walk (``shlex`` does not report them); the
    VALUE is ``shlex.split``'s, so ``-o "BatchMode=yes"`` is ONE token whose value
    is ``BatchMode=yes``. The old ``\\S+`` split saw a masked quoted value as
    three tokens, so the ``i += 2`` option skip landed on the closing quote and
    the whole ``ssh`` region was dropped — no gating at all (R8, Kimi).
    """
    toks: list[tuple[int, int, str]] = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        q: str | None = None
        while i < n:
            ch = text[i]
            if q is None:
                if ch.isspace():
                    break
                if ch in "'\"":
                    q = ch
                elif ch == "\\" and i + 1 < n:
                    i += 1
            elif ch == q:
                q = None
            elif q == '"' and ch == "\\" and i + 1 < n:
                i += 1
            i += 1
        raw = text[start:i]
        try:
            parts = shlex.split(raw, posix=True)
        except ValueError:  # an unbalanced quote — take it literally
            parts = [raw.strip("\"'")]
        toks.append((start, i, parts[0] if parts else ""))
    return toks


@dataclass(frozen=True)
class Region:
    """A stretch of the command that is CODE, with its absolute offset.

    ``text`` is the code as written (quotes resolved one level for a nested
    region); ``masked`` is that text with quoted CONTENT blanked, offsets
    preserved — matchers anchor on ``masked``, values are read from ``text``.
    """

    offset: int
    text: str
    masked: str


def _unquote_one_level(text: str, start: int) -> tuple[int, str]:
    """``(offset, inner)`` of the argument at ``start``: one quoted token unwrapped,
    else the run to the segment end."""
    rest = text[start:]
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
        return start + lead + 1, stripped[1:j]
    end = _segment_end(mask_quoted(text), start)
    return start + lead, text[start + lead : end]


def _substitution_regions(text: str) -> list[tuple[int, str]]:
    """``(offset, inner)`` for every ``$( … )`` and `` ` … ` `` span — the inner text
    is a command, and quote-masking hid it (R6)."""
    regions: list[tuple[int, str]] = []
    for m in re.finditer(r"\$\(", text):
        depth = 1
        i = m.end()
        while i < len(text) and depth:
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
            i += 1
        regions.append((m.end(), text[m.end() : i - 1 if depth == 0 else len(text)]))
    for m in re.finditer(r"`([^`]*)`", text):
        regions.append((m.start(1), m.group(1)))
    return regions


def scan_regions(command: str) -> list[Region]:
    """Every region of ``command`` that is CODE, outermost first.

    The top level is the command with heredoc bodies blanked and
    :func:`normalize` applied. Nested regions are the places quote-masking would
    otherwise hide a command: the argument of ``bash|sh|zsh -c`` and of ``eval``,
    and the inside of ``$( … )`` / backticks. ONE level of nesting (plus ``ssh``'s
    own, handled separately) — enough for every observed evasion, and bounded.
    """
    base = normalize(strip_heredocs(command))
    regions = [Region(0, base, mask_quoted(base))]
    nested: list[tuple[int, str]] = []
    stripped = strip_heredocs(command)
    masked_raw = mask_quoted(normalize(stripped))
    for pattern in (_SHELL_C, _EVAL):
        for m in pattern.finditer(masked_raw):
            nested.append(_unquote_one_level(stripped, m.end()))
    nested.extend(_substitution_regions(stripped))
    for offset, inner in nested:
        if not inner.strip():
            continue
        text = normalize(inner)
        regions.append(Region(offset, text, mask_quoted(text)))
    return regions


def _segment_end(masked: str, start: int) -> int:
    m = _SEP.search(masked, start)
    return m.start() if m else len(masked)


def canonical_unit(unit: str) -> str:
    """A systemd unit name with its type made explicit — the comparison key.

    ``_unit_stem`` used to STRIP the type, so reading ``foo.service`` licensed
    mutating ``foo.timer`` (R9, OpenAI). A bare name is ``.service`` (systemd's
    own default); anything already typed keeps its type and must match EXACTLY.
    """
    u = unit.strip().strip("\"'")
    if "." in u and u.rsplit(".", 1)[1] in _UNIT_TYPES:
        return u
    return f"{u}.service"


@dataclass(frozen=True)
class SystemctlCall:
    verb: str
    unit: str
    start: int  # absolute offset of the literal `systemctl` word in the ORIGINAL command
    end: int  # absolute offset just past the unit

    @property
    def mutating(self) -> bool:
        return self.verb in _MUT_SET

    @property
    def unit_id(self) -> str:
        return canonical_unit(self.unit)


def _systemctl_calls(region: Region, require_host: bool) -> list[SystemctlCall]:
    """Every ``systemctl <verb> <unit>`` in ``region``. The verb is matched on the
    MASKED text (so a quoted mention is not a call); the UNIT — and the HOST —
    are read from the unmasked text, because ``systemctl -H gmk stop 'foo.service'``
    puts the unit inside quotes (R9) and ``systemctl -H "gmk" stop foo.service``
    puts the HOST inside quotes, where masking blanks it to ``"   "`` and the
    call went entirely ungated (round 3, T5)."""
    calls: list[SystemctlCall] = []
    for m in _SYSTEMCTL.finditer(region.masked):
        if require_host and not _H_GMK.search(region.text[m.start("opts") : m.end("opts")]):
            continue
        seg_end = _segment_end(region.masked, m.end())
        unit = ""
        unit_end = m.end()
        for _, end, value in shell_tokens(region.text[m.end() : seg_end]):
            if value.startswith("-"):
                continue
            unit = value
            unit_end = m.end() + end
            break
        if not unit:
            continue
        calls.append(
            SystemctlCall(
                m.group("verb"),
                unit,
                region.offset + m.start("cmd"),
                region.offset + unit_end,
            )
        )
    return calls


def ssh_remote_regions(command: str, masked: str | None = None) -> list[tuple[int, str]]:
    """``(offset, text)`` of every ``ssh …gmk…`` remote command in ``command``.

    The host is the first non-option token after ``ssh`` (option values skipped,
    quoted values included — see :func:`shell_tokens`); only hosts containing
    ``gmk`` count. The remote command is un-quoted one level when it is a single
    quoted argument; otherwise it runs to the segment end.
    """
    text = normalize(strip_heredocs(command))
    masked = mask_quoted(text) if masked is None else masked
    regions: list[tuple[int, str]] = []
    for m in _SSH_CMD.finditer(masked):
        seg_end = _segment_end(masked, m.end())
        toks = shell_tokens(text[m.end() : seg_end])
        host_end: int | None = None
        i = 0
        while i < len(toks):
            _, end, value = toks[i]
            if value.startswith("-"):
                i += 2 if value in _SSH_VALUE_OPTS else 1
                continue
            if "gmk" in value:
                host_end = m.end() + end
            break
        if host_end is None:
            continue
        regions.append(_unquote_one_level(text, host_end))
    return regions


def gmk_systemctl_calls(command: str) -> list[SystemctlCall]:
    """Every systemctl invocation in ``command`` that executes ON GMK, in offset order."""
    calls: list[SystemctlCall] = []
    seen: set[tuple[int, str, str]] = set()
    for region in scan_regions(command):
        for offset, text in ssh_remote_regions(region.text):
            inner = Region(region.offset + offset, text, mask_quoted(text))
            calls.extend(_systemctl_calls(inner, require_host=False))
        calls.extend(_systemctl_calls(region, require_host=True))
    unique: list[SystemctlCall] = []
    for c in sorted(calls, key=lambda c: c.start):
        key = (c.start, c.verb, c.unit)
        if key in seen:
            continue
        seen.add(key)
        unique.append(c)
    return unique


# ── logging ────────────────────────────────────────────────────────


def _log(
    predicate: str,
    command: str,
    payload: dict[str, Any],
    outcome: str = common.OUTCOME_BLOCKED,
) -> None:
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
    _log(predicate, command, payload, common.OUTCOME_BLOCKED)


def _note(msg: str) -> None:
    print(f"[{HOOK}] {msg}", file=sys.stderr)


def _recent_bash_commands(payload: dict[str, Any], n: int) -> tuple[list[str] | None, str]:
    """``(commands, why)`` — the last ``n`` Bash commands of THIS session.

    ``commands`` is None when the transcript cannot be used as evidence, and
    ``why`` says which instrument failed:

    * ``no_transcript`` — none resolvable;
    * ``subagent_context`` — a sidechain transcript, so the precondition the
      parent satisfied lives in the PARENT's history and absence here is not
      evidence of absence;
    * ``empty_transcript`` — the file resolved but holds NO tool calls at all.

    All three fail OPEN with a row. The CURRENT call is excluded by
    ``tool_use_id``, so a command can never satisfy itself as its own prior.

    WHY THE THIRD ONE EXISTS (round 3, T14). ``subagent_context`` is keyed on
    ``isSidechain``, and that marker has never been observed true on this machine
    — all 20 transcripts under ``~/.claude/projects/`` carry it as ``false``, so
    the fail-open it guards has never actually fired. If a real subagent ever
    resolves a transcript WITHOUT the marker, the traced path was
    ``is_subagent_transcript`` False → ``[]`` → ``any([]) is False`` → a hard
    BLOCK. A transcript that records nothing cannot testify either way, so it is
    now an instrument failure like the other two rather than a verdict of
    "never happened". It does NOT weaken the predicate for a session that has run
    tool calls: one Bash call in the history and this reason cannot fire.
    """
    tp = common.transcript_path(payload)
    if tp is None:
        return None, "no_transcript"
    if common.is_subagent_transcript(tp):
        return None, "subagent_context"
    current = str(payload.get("tool_use_id") or "")
    uses = common.recent_tool_uses(tp, n, tool_name="Bash")
    if not uses and not common.recent_tool_uses(tp, 1):
        return None, "empty_transcript"
    return [
        str(tu["input"].get("command") or "")
        for tu in uses
        if not (current and tu.get("id") == current)
    ], "ok"


# ── predicate 1: merge ─────────────────────────────────────────────


def _pr_target_from(rest: str) -> str | None:
    """The explicit PR number in a merge's arguments, or None.

    Only a bare integer or a ``/pull/N`` URL counts. Flag VALUES are skipped
    (``--match-head-commit 1234567`` is a sha, not PR #1234567); a branch name
    or anything else is None — the caller BLOCKS, because ``gh pr merge
    <branch>`` merges a different PR than the one ``gh pr view`` (which resolves
    the CURRENT branch) would have checked.

    Tokens come from :func:`shell_tokens`, so ``gh pr merge "2169"`` resolves to
    2169 rather than reading as an unnamed target (R21) — the quoted form used
    to be masked to blanks and then rejected.
    """
    toks = [value for _, _, value in shell_tokens(rest)]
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
    """The record's order key: ``createdAt``. ISO-8601 from ``gh``, so lexical order
    is chronological order; an absent field coerces to ``""``.

    It used to be ``max(createdAt, updatedAt, submittedAt, lastEditedAt,
    publishedAt)`` and the docs sold that as "an EDITED MERGEABLE→HOLD cannot lose
    to a newer forgery". The oracle returns NONE of those extra keys (see
    :data:`_RECORD_TS_KEYS`), so the ordering was ``createdAt`` all along and the
    guarantee was fiction. Edits are handled by :data:`_EDIT_FLAG` instead.

    RESIDUAL: a review body carries ``submittedAt``, not ``createdAt``, and no PR in
    this repo has a review to measure against — so a review sorts with an EMPTY key,
    i.e. as the earliest record. Post the coordinator's record as a COMMENT.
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

    An UNMATCHED opening fence blanks to the end of the body (round 3, T9).
    ``_RECORD_FENCE`` pairs its fences, so text after an unterminated ``` was
    "outside every fence" by the regex and inside one by any reader — a marker
    there counted. LOW severity (it needs an allowlisted author, i.e. someone
    already trusted), but "outside every fence" now means what it says.
    """
    defenced = _RECORD_FENCE.sub(lambda m: " " * len(m.group(0)), body)
    unclosed = defenced.find("```")
    if unclosed >= 0:
        defenced = defenced[:unclosed] + " " * (len(defenced) - unclosed)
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
    records: list[tuple[str, str, str, bool]] = []
    for group in ("comments", "reviews"):
        for obj in data.get(group) or []:
            if isinstance(obj, dict):
                records.append(
                    (
                        _record_ts(obj),
                        _record_author(obj),
                        str(obj.get("body") or ""),
                        obj.get(_EDIT_FLAG) is True,
                    )
                )
    records.sort(key=lambda t: t[0])  # stable: equal/empty timestamps keep input order
    latest: str | None = None
    n_markers = 0
    n_foreign = 0
    n_edited = 0
    for _, login, body, edited in records:
        marker = record_verdict(body)
        if marker is None:
            continue
        n_markers += 1
        if login not in authors:
            n_foreign += 1
            continue
        if edited:
            # gh cannot tell us WHEN it was edited, only THAT it was, so this record
            # cannot be ordered against a later one — it is distrusted, not counted.
            n_edited += 1
            _note(f"record by {login} carries {_EDIT_FLAG}=true — edited, so it does not count")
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
            f"{n_foreign} from an author outside {PANEL_AUTHORS_ENV}; "
            f"{n_edited} skipped as edited)",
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
        f"${PANEL_AUTHORS_ENV} is read from THIS hook's environment. Export it",
        "from the shell that launches `claude` (a child cannot widen a parent's",
        'env), or set it in .claude/settings.local.json under the top-level "env"',
        "key (Claude Code writes each entry into the process environment of every",
        "session and its subprocesses; that file is gitignored). Do NOT commit a",
        "value to the tracked .claude/settings.json — it would vouch for whoever",
        "it named on every machine that checks the repo out, and a test pins it",
        "unset. It ships UNSET, which refuses every record — see the same doc",
        "section.",
        "#2112 was merged against a recorded do-not-merge verdict; this",
        "predicate blocks the CLI path to that (gh pr merge / safe-merge, and",
        "a gh api write to pulls/N/merge). It does NOT reach a merge made",
        "through an MCP server or the GitHub web UI — stated, not closed.",
        "Then merge pinned to that head:",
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

    The flag is COUNTED and located on the quote-MASKED arguments, and only its
    VALUE is read from the unmasked text (round 3, T6). Counting on the raw text
    let a mention of ``--match-head-commit`` inside a quoted ``-b``/``--subject``
    body count as a second flag, so a correctly-pinned merge whose PR body happens
    to describe the flag was blocked with "carries 2 --match-head-commit flags".
    """
    if not head:
        return 0  # panel_verdict_for_head reports the missing headRefOid
    masked_rest = mask_quoted(rest)
    n = len(_MATCH_HEAD_ANY.findall(masked_rest))
    values = [
        rest[m.start("sha") : m.end("sha")].lower() for m in _MATCH_HEAD.finditer(masked_rest)
    ]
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


def _merge_matches(regions: list[Region]) -> list[tuple[int, str]]:
    """``(absolute offset of the arguments, arguments as written)`` per merge, deduped.

    The arguments are read UNMASKED so a quoted target/flag value survives. One
    merge can surface in two regions (``$(gh pr merge 5)`` is both the top level
    and the substitution's inside), so the absolute start of the argument run is
    the identity — otherwise the oracle would be called twice for one merge.

    ``_MERGE_API`` is in the tuple as a BACKSTOP: :func:`check_merge` blocks the
    REST surface earlier and with a reason that fits it, so this arm is only
    reached if that check is ever removed — and then the api call still lands in
    the gated set (as a merge with no nameable PR target) instead of going silent.
    """
    out: dict[int, str] = {}
    for region in regions:
        for pattern in (_MERGE_GH, _MERGE_SAFE, _MERGE_API):
            for m in pattern.finditer(region.masked):
                start = region.offset + m.start("rest")
                out.setdefault(start, region.text[m.start("rest") : m.end("rest")])
    return sorted(out.items())


def _api_merge_offsets(regions: list[Region]) -> list[int]:
    """Absolute offsets of every ``gh api`` WRITE to a ``pulls/<N>/merge`` path."""
    return sorted({r.offset + m.start() for r in regions for m in _MERGE_API.finditer(r.masked)})


def check_merge(command: str, payload: dict[str, Any], regions: list[Region] | None = None) -> int:
    regions = scan_regions(command) if regions is None else regions
    if _api_merge_offsets(regions):
        return _merge_block(
            "merge:rest_api",
            command,
            payload,
            "merge predicate failed: the REST surface cannot be pinned to a verdict",
            [
                "`gh api -X PUT …/pulls/N/merge` performs the same irreversible",
                "action as `gh pr merge`, but carries no --match-head-commit, so",
                "the bytes it merges cannot be tied to the record that reviewed",
                "them. Merge through the checked path instead:",
                "    gh pr merge <N> --match-head-commit <full sha>",
                "(A bare `gh api …/merge` GET — no -X PUT/PATCH/POST — only ASKS",
                "whether a PR is merged and is not blocked.)",
            ],
        )
    matches = _merge_matches(regions)
    if not matches:
        return 0
    push = next(
        (r.offset + m.start() for r in regions for m in [_GIT_PUSH.search(r.masked)] if m), None
    )
    cwd = str(payload.get("cwd") or "") or None
    for start, rest in matches:
        if push is not None and push < start:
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


def _matches_any_region(command: str, pattern: re.Pattern[str]) -> bool:
    return any(pattern.search(r.masked) for r in scan_regions(command))


def check_issue(command: str, payload: dict[str, Any], regions: list[Region] | None = None) -> int:
    regions = scan_regions(command) if regions is None else regions
    if not any(_ISSUE_CREATE.search(r.masked) for r in regions):
        return 0
    recent, why = _recent_bash_commands(payload, ISSUE_LOOKBACK)
    if recent is None:
        _note(f"{why} — issue predicate cannot run on this session's history; failing OPEN")
        _log(f"issue:{why}", command, payload, common.OUTCOME_FAIL_OPEN)
        return 0
    if any(_matches_any_region(c, _ISSUE_SEARCH) for c in recent):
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
    """A gmk read of the same unit joined to the mutation by ``&&`` and NOTHING else.

    The join must be exactly ``&&``: a ``;``/``||``/newline means the mutation runs
    whatever the read said; a single ``&`` BACKGROUNDS the read (it has not
    finished, let alone been looked at); and a ``|`` makes the pipeline's exit
    status the LAST command's, so ``is-active x | tee log && stop x`` proceeds
    on ``tee``'s success (R10). Round 1's "a single ``|`` is allowed" is reversed.

    THE SLICE MUST COME FROM THE SAME STRING THE OFFSETS DID (round 3, T1). The
    offsets in ``calls`` are into ``normalize(strip_heredocs(command))``; this read
    the RAW ``command``, so the backslash-newline in the hook's OWN prescribed
    remedy —

        ssh gmk 'systemctl is-active foo.service && \\
            systemctl stop foo.service'

    — left ``' && \\\\\\n '`` in the slice, which ``_JOIN_AND`` rejects, and the
    hook false-BLOCKED the exact command its banner tells the agent to run. Reading
    the NORMALISED text also blanks a heredoc that sits between the read and the
    mutation.
    """
    text = normalize(strip_heredocs(command))
    for c in calls:
        if c.mutating or c.unit_id != mut.unit_id or c.end > mut.start:
            continue
        if _JOIN_AND.match(text[c.end : mut.start]):
            return True
    return False


def check_systemctl(command: str, payload: dict[str, Any]) -> int:
    calls = gmk_systemctl_calls(command)
    mutations = [c for c in calls if c.mutating]
    if not mutations:
        return 0
    recent: list[str] | None = None
    why = "ok"
    recent_loaded = False
    for mut in mutations:
        if _read_before_in_same_command(command, calls, mut):
            continue
        if not recent_loaded:
            recent, why = _recent_bash_commands(payload, SYSTEMCTL_LOOKBACK)
            recent_loaded = True
        if recent is None:
            _note(f"{why} — systemctl predicate cannot run on this session's history; failing OPEN")
            _log(f"systemctl:{why}", command, payload, common.OUTCOME_FAIL_OPEN)
            return 0
        if any(
            (not c.mutating and c.unit_id == mut.unit_id)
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
    if common.tool_name_of(payload, HOOK) != "Bash":
        return 0
    command = str((payload.get("tool_input") or {}).get("command") or "")
    if not command.strip():
        return 0
    regions = scan_regions(command)  # parsed ONCE, shared by all three predicates
    for check in (check_merge, check_issue):
        rc = check(command, payload, regions)
        if rc:
            return rc
    return check_systemctl(command, payload)


def main() -> int:
    return decide(common.read_payload(HOOK))


if __name__ == "__main__":
    raise SystemExit(common.run_fail_open(main, HOOK))
