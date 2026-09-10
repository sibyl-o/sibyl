#!/usr/bin/env python3
"""Weekly context-telemetry harvester — Step 5 of the 2026-09-09 proposal.

WHY. Every number in ``transcript_forensics_12_claims.md`` came from ONE
artisanal forensic pass over one transcript. Steps 1-4 of the proposal
(CLAUDE.md cut + memory write-gate, compaction re-inject + ``sibyl doctor
state``, citation lint on Stop, action predicates) each name a one-week
signal; without a harvester none of them is observable and the next
regression announces itself as another 485→66. This script is that harvester:
grep-class, read-only, one markdown table, weeks as rows.

INPUTS (all read-only — this script never writes to any of them):

* ``<state>/*.jsonl`` — Claude Code session transcripts (``<state>`` is
  ``~/.claude/projects/<slug-of-main-checkout>``). Plus, by default,
  ``<state>/<session>/subagents/agent-*.jsonl`` — the subagent transcripts,
  because "five parallel agents each dispatching seven-leg panels" is the exact
  cost pattern the proposal names and those calls are NOT in the parent file.
  Sidechain records never count toward ``active_transcripts``/``op_min``
  (their "user" turns are the parent's prompts, not the operator's).
  ``--no-subagents`` gives the spec-literal top-level-only numbers.
* ``<state>/citation_lint.log`` — one JSON line ``{ts, n_flagged, samples,…}``
  per Stop-hook FIRE (PR #2169 H3 writes a row only when ``n_flagged > 0``).
* ``<state>/hook_blocks.log`` — ``{ts, hook, predicate, command}`` per block
  (PR #2169 H4). Blocks only — an override is not logged there, so
  ``overrides`` is harvested from the transcripts instead: Bash commands whose
  LEADING env assignment is ``SIBYL_ACTION_PREDICATES_DISABLE=…``. Those are two
  populations with NO join key, so no rate between them is published (O2):
  ``overrides`` and ``hook_blocks`` stand as separate counts, and a reader is
  told in CAVEATS why they are not a ratio. The same file also receives
  ``run_fail_open``'s crash rows (``predicate: hook_error``, ``outcome:
  fail_open``); those are ``hook_errors`` (``--json``), never blocks.
* ``<state>/memory/`` — the auto-memory directory (file count and ``feedback_*``
  count NOW — stamped on the current week's row only — and ``memory_new`` =
  files FIRST SEEN in the week, per the ``<state>/context_telemetry_seen.json``
  sidecar; see ``memory_stats`` for why no filesystem stamp can measure it, and
  why the cohort already present when that sidecar was created is NEVER new).
  A week ENDING at or before the sidecar's ``seeded_at`` day renders ``mem_new``
  as ``n/a`` (O4): before the sidecar existed this script observed nothing, and
  an unobservable quantity is not a 0.
* ``gh pr list --state merged`` — one call, cached to a file; ``--no-gh`` skips.

The only files this script writes are its own, next to the output: the
``--append`` ledger, the gh cache and the first-seen sidecar. Never an input.

``active_transcripts`` = top-level transcripts with ≥1 operator message in
the week (a multi-day file is active in every week it spans);
``session_starts`` = transcripts whose FIRST operator message falls in the
week — "how many times did I start Claude" (A7).

``n/a`` IS NOT ``0``. A missing input renders ``n/a`` (JSON ``null``), never
``0`` — absence must not read as "clean" (the ``Severity.ERROR``-above-
``CRITICAL`` principle in ``src/sibyl/doctor/probe.py``: a broken thermometer
is worse than a confirmed fire because you cannot rule the fire out). This
also applies INSIDE a present log: the hook logs record fires only, so a week
that ends before a log's first row is indistinguishable from "hook not yet
installed" and renders ``n/a``; a week at or after the first row with no rows
is a measured ``0``.

``operator_prompt_gap_minutes`` (table header ``op_min``) IS NOT ATTENTION and
is not a span. It is a LOWER-BOUND INTERACTION PROXY: the week's operator
messages are sorted and the consecutive gaps summed, each gap capped at
``IDLE_CAP_MIN`` (30) minutes and attributed to the local day of the earlier
stamp — a 09:00 message followed by one at 23:00 contributes 30, not 840; a
one-prompt day reads 0. The name says what is measured (the gaps between
prompts), because "operator minutes per day" is a claim the arithmetic cannot
support — and so does the basis string (``prompt-gap-30``, N1). The basis is
stamped into every row as ``op_min_basis`` and the
per-day figures ride the ``--json`` rows as
``operator_prompt_gap_minutes_by_day`` (sorted). Days and ISO weeks are
bucketed in ``--tz`` (default ``America/New_York`` — the operator's day, not
the transcripts' UTC; ADR-029 "today is three different days").

PANEL BYTES (A3). ``panel_calls`` counts ``panel_review`` + ``panel_consult``
``tool_use`` blocks exactly (``panel_status`` is a config probe). ``panel_input_kb``
is the input the model wrote; ``panel_out_kb`` is the RESULT, joined by
``tool_use.id`` → ``tool_result`` and, when the call was backgrounded, on to the
``<task-notification>`` that delivered the body — keyed ``(session_id,
task_id)``, because a task id is short and per-session (see ``_BG_TASK`` for the
three delivery shapes), falling back to the task id ALONE only when exactly one
notification in the tree carries it (O1); spilled bodies are ``stat``-ed on disk,
and a spill file that is NAMED but missing is unresolved, never the
~100-336-byte stub's own bytes. A call whose bytes cannot be found is counted in
``panel_out_unresolved`` (``--json``) and makes ``panel_out_kb``/``kb/pr`` render
n/a for that week — never a silent 0, never a lower bound published as a number.
The partial sum is available as ``panel_out_kb_resolved`` in ``--json`` rows
only (O3), never in the table. ``panel_kb_per_merged_pr`` = (in + out) / merged.

WHICH ``type: user`` RECORDS ARE THE OPERATOR. Claude Code writes harness
turns as ``type: user`` too. ``_is_operator_message`` excludes them by the
flags (``isMeta``/``isCompactSummary``/``isSidechain``), by structure (a
``tool_result`` block, empty text) and by the prefixes of the shapes READ FROM
THE LIVE TRANSCRIPTS on 2026-09-10 (``_HARNESS_PREFIXES``); structure decides,
never a substring — there is no pre-filter. That prefix list is a DENYLIST, so
every counted turn that opens like markup is also reported on stderr
(``_SUSPECT_PREFIXES``) and the excluded turns are counted
(``harness_turns_excluded``): the next harness shape announces itself instead
of quietly inflating the operator's week, which is how the ``⏺`` family got in.

OUTPUT. A markdown table on stdout (``--json`` for the raw rows). ``--append``
also writes one JSON line per week to ``<state>/context_telemetry.jsonl``,
idempotently: a row for the same ``(week, tz, subagents, computed_through)``
is REPLACED (latest wins), not duplicated, so re-running on the same day is
safe, a later day adds a new observation of the same week, and a different
``--tz`` or ``--no-subagents`` never overwrites the other (A8).

RECORD IDENTITY. Every counted record is deduplicated by its ``uuid`` across
ALL files (A14): a ``--fork-session`` / ``/branch`` copy of pre-fork history,
or a sidechain embedded in the parent file AND in ``agent-*.jsonl``, counts
once. Live check 2026-09-10: ``grep -c '"isSidechain":true'`` = 0 in all four
top-level transcripts and 0 duplicate uuids across 521 files — the guard is
for the day that changes.

No daemon, no timer, no cron — the operator runs ``just telemetry`` or wires it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_TZ = "America/New_York"
DEFAULT_REPO = "sibyl-o/sibyl"
DEFAULT_WEEKS = 4
OUTPUT_NAME = "context_telemetry.jsonl"
GH_CACHE_NAME = "context_telemetry_gh_cache.json"
SEEN_NAME = "context_telemetry_seen.json"
GH_CACHE_MAX_AGE_HOURS = 24.0
GH_LIMIT = 500
LINT_LOG_NAME = "citation_lint.log"
HOOK_LOG_NAME = "hook_blocks.log"
MEMORY_DIR_NAME = "memory"
TOOL_RESULTS_DIR = "tool-results"
#: EXACT allowlist (A3): ``panel_status`` is a config probe, not a round.
PANEL_TOOLS = frozenset({"mcp__expert-panel__panel_review", "mcp__expert-panel__panel_consult"})
AGENT_TOOL_NAME = "Agent"

#: The three ways a panel result reaches the transcript (all read from live
#: records, 2026-09-10: 195 panel calls = 157 backgrounded / 32 inline / 6
#: spilled). (1) The ``tool_result`` for the ``tool_use.id`` carries the body
#: inline. (2) The body was too large: the ``tool_result`` is a
#: ``<persisted-output>`` stub naming ``<session>/tool-results/<toolu_id>.txt``.
#: (3) The call outlived the 120-s foreground budget: the ``tool_result`` is
#: the stub "moved to the background as task <id>" and the body arrives LATER
#: as a ``<task-notification>`` — either a ``type: user`` turn (79 live) or a
#: ``type: attachment`` / ``queued_command`` whose ``prompt`` is that
#: notification (78 live), itself spilled when large ("Output has been saved
#: to <path>", ``tool-results/mcp-expert-panel-panel_*-<ms>.txt``).
_BG_TASK = re.compile(r"moved to the background as task ([A-Za-z0-9_-]+)")
_SPILL = re.compile(r"saved to:?\s+(\S+?\.txt)")
_TASK_ID = re.compile(r"<task-id>([^<]+)</task-id>")
_RESULT_BODY = re.compile(r"<result>\n?(.*?)\n?</result>", re.DOTALL)
_TASK_NOTIFICATION = "<task-notification>"

_UUID_STEM = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
#: ``ssh … gmk`` at COMMAND POSITION (A11 — the shape PR #2169's fix takes):
#: quoted regions are blanked first, the command is split into simple-command
#: segments, leading ``VAR=val`` assignments and wrappers (``sudo``, ``time``,
#: ``nohup``, ``env``, ``timeout N``) are stripped, and the segment must START
#: with ``ssh`` and name ``gmk`` before the next separator. So ``ssh -i key
#: gmk``, ``ssh -p 2222 dro@gmk``, ``ssh -o X=Y gmk-ts``, ``ssh -J bastion gmk``
#: all match; ``echo ssh gmk …`` and ``rg "ssh gmk"`` do not.
#: ``(?=\s)`` rather than ``\b`` after ``ssh``: a word boundary accepts the
#: hyphen in ``ssh-keygen -R gmk`` / ``ssh-copy-id gmk``, which are not sessions.
_SSH_GMK = re.compile(r"^ssh(?=\s)[^;&|\n]*\bgmk")
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_SEGMENT = re.compile(r";|&&|\|\||\||\n|\$\(|`|\(")
#: One leading run of ``VAR=val`` assignments, shell keywords and wrappers in
#: front of the real command. Assignments are INSIDE the loop, not only in front
#: of it: ``env FOO=bar ssh gmk`` puts one after a wrapper, and a front-only pass
#: then stopped at ``FOO=`` and never saw the ``ssh``.
#: ``do``/``then``/``else``, ``uv run`` and a path-qualified, flag-carrying
#: ``time`` are wrappers because the live transcripts say so (2026-09-10): of
#: the 8 real ``sibyl doctor state`` invocations on this machine, 5 sit behind
#: one — ``&& time .venv/bin/sibyl …``, ``; do /usr/bin/time -p .venv/bin/sibyl
#: …``, ``timeout 60 uv run --quiet sibyl …`` — so without them the
#: command-position anchor below would be an UNDER-count on exactly the calls it
#: exists to see. Widening the wrapper set can only make a matcher match MORE,
#: never drop a command it already recognised.
_LEADING_BODY = (
    r"(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*"
    r"|sudo(?:\s+(?:-u\s+\S+|-\S+))*"
    r"|(?:\S*/)?time(?:\s+-\S+)*"
    r"|uv\s+run(?:\s+--\S+)*"
    r"|timeout\s+\S+"
    r"|nohup|env|command|exec|do|then|else)\s+)*"
)
_LEADING = re.compile(rf"^\s*{_LEADING_BODY}")
#: The gmk-resident fact classes the proposal's Step 2 gives a home to.
_GMK_FACT = re.compile(r"systemctl|/etc/sibyl/env|count_dl_experts|alpha_event_ledger")
#: The oracle those probes migrate to (A12): counted SEPARATELY so the probes'
#: fall to 0 stays a migration signal, not a false success. Counts the
#: assistant's own Bash invocations only — a hook-launched ssh is not a
#: ``tool_use`` and is invisible here.
#: AT COMMAND POSITION (N3), the same discipline A11 gave ssh: a bare
#: ``re.search`` over the quote-blanked text counts every unquoted MENTION — a
#: heredoc body, a ``cat >> file`` payload, a PR comment being composed.
#: MEASURED, so the claim is not overstated: on the live corpus (2026-09-10,
#: 538 transcripts) the anchor changes NOTHING — all 8 matches are genuine
#: command-position calls before and after. It closes a REACHABLE class, it does
#: not correct a live number, and the tests are where the class is demonstrated.
#: The command token may be path-qualified (``.venv/bin/sibyl``) and sit behind
#: ``time``/``uv run``, which is how every real call on this machine is written
#: — an anchor missing those would trade a false positive for a false negative.
_ORACLE = re.compile(r"^(?:\S*/)?sibyl\s+doctor\s+state\b")
_UNVERIFIED = re.compile(r"\bUNVERIFIED\b")
#: An override only disables anything as a LEADING ENV ASSIGNMENT of a simple
#: command, so that is the only position counted (N3) — ``echo
#: SIBYL_ACTION_PREDICATES_DISABLE=1`` is a mention, not an override.
_OVERRIDE = re.compile(rf"^\s*{_LEADING_BODY}SIBYL_ACTION_PREDICATES_DISABLE=")


def _simple_commands(command: str) -> list[str]:
    """The quote-blanked simple-command segments of a shell command line.

    Quoted regions are blanked FIRST (so a mention inside quotes is not a call)
    and the line is split on the shell's command separators; each segment is one
    place a command can start.
    """
    return _SEGMENT.split(_QUOTED.sub(" ", command))


def ssh_gmk_command(command: str) -> bool:
    """True when some simple command in ``command`` is ``ssh … gmk`` itself."""
    return any(_SSH_GMK.search(_LEADING.sub("", seg)) for seg in _simple_commands(command))


def oracle_call(command: str) -> bool:
    """True when some simple command in ``command`` IS ``sibyl doctor state``."""
    return any(_ORACLE.search(_LEADING.sub("", seg)) for seg in _simple_commands(command))


def override_command(command: str) -> bool:
    """True when ``SIBYL_ACTION_PREDICATES_DISABLE=`` leads a simple command.

    The assignment is matched in the LEADING run itself (not after it, which is
    what ``_LEADING`` strips), because that is the only position in which it
    reaches the hook's environment.
    """
    return any(_OVERRIDE.search(seg) for seg in _simple_commands(command))


#: A gap between two operator messages longer than this is idle, and counts
#: exactly this much (the 4-leg majority on 30; OpenAI's formula verbatim:
#: ``sum(min(next_ts - ts, timedelta(minutes=30)) …)``).
IDLE_CAP_MIN = 30
#: The machine-readable basis stamped into every row. It says PROMPT-GAP, not
#: "engaged" (N1): R14 retired the word "engaged" from the column name, the
#: by-day key and the prose, and left the retired claim in the one field a
#: future reader parses.
OP_MIN_BASIS = f"prompt-gap-{IDLE_CAP_MIN}"
#: Harness-generated ``type: user`` records that are NOT the operator typing.
#: Every prefix was read from a REAL record in the live state dir
#: (``~/.claude/projects/-Users-dro-rice-sibyl``, 4 top-level transcripts,
#: 2026-09-10 — the M1 measurement in PR #2170's panel fold):
#:
#: * ``<task-notification>``   533 rows, carries NO ``isMeta`` flag — a
#:   background task's result delivered as a user turn (the biggest contaminant)
#: * ``<local-command-stdout>``  13 rows, no flag — a slash command's echo
#: * ``<local-command-caveat>``  14 rows, ``isMeta`` — the flag catches it; kept
#: * ``<system-reminder>``        1 row,  ``isMeta`` — same
#: * ``<local-command-stderr>``   0 rows live; an INFERRED sibling of
#:   ``-stdout`` (never read from a record — listing a shape that never appears
#:   costs nothing, missing one costs a false operator turn)
#: * ``⏺ ``                       8 rows, no flag — Claude Code's own notices
#:   rendered as a user turn: ``⏺ API Error: Connection lost mid-response`` (6),
#:   ``⏺ Background command "…" finished`` (1), ``⏺ Agent "…" finished ·
#:   28m 8s`` (1). Found on the live re-run of this fold: the only "operator"
#:   message of 2026-09-10 was the Agent-finished notice.
#:
#: NOT excluded by prefix: ``<command-name>``/``<command-message>`` (20 rows) are
#: the operator's own slash commands (``/model``, ``/sync``) and count as
#: activity — the harness-loaded skill that shares those tags carries
#: ``isMeta`` and is excluded by the flag. ``[Request interrupted`` (10 rows) is
#: the operator PRESSING ESC — the harness writes the row, but the timestamped
#: act is the operator's, and during a long tool turn it is often the only
#: evidence of a person at the keyboard, so it COUNTS (R13). Empty content
#: (Grok's case), "The user hasn't heard from you" and
#: ``<user-prompt-submit-hook>`` were NOT found live; empty text is still
#: refused by structure.
_HARNESS_PREFIXES = (
    "<task-notification>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
    "<system-reminder>",
    "⏺ ",
)
#: THE TRIPWIRE (R4). ``_HARNESS_PREFIXES`` is a DENYLIST read off today's live
#: records, so the next harness shape counts as the operator until a human
#: notices — which is exactly how the ``⏺`` family got in. Every COUNTED
#: operator turn that opens like markup is reported on stderr (one line, first
#: 60 chars); the two shapes below open that way and are deliberately counted,
#: so they are the only exemptions. Anything else bracketed is news.
_SUSPECT_PREFIXES = ("<", "[", "⏺")
_KNOWN_OPERATOR_PREFIXES = ("<command-name>", "<command-message>", "[Request interrupted")
#: …but ONE LINE PER DISTINCT PREFIX, capped (N5). Uncapped, a new harness shape
#: at 500 rows pages 500 times and the tripwire becomes the noise it exists to
#: prevent; the counts and the remainder still say how big it is.
SUSPECT_REPORT_MAX = 5

#: Metric keys in table order, with their short table headers.
COLUMNS: tuple[tuple[str, str], ...] = (
    ("active_transcripts", "active"),
    ("session_starts", "starts"),
    ("operator_prompt_gap_minutes", "op_min"),
    ("compactions", "compact"),
    ("unverified_tags", "unverif"),
    ("unverified_msgs", "unverif_msgs"),
    ("lint_fires", "lint_fires"),
    ("lint_flagged", "lint_flag"),
    ("hook_blocks", "blocks"),
    ("hook_blocks_by_predicate", "by_pred"),
    ("overrides", "overrides"),
    # NO ``override_rate`` (O2): the numerator is harvested from the transcripts
    # and the denominator's ``hook_blocks`` from the hook log, two populations
    # with NO join key — neither term can be said to be about the same events as
    # the other, and either can be rotated away independently. ``overrides`` and
    # ``hook_blocks`` stand as separate counts.
    ("gmk_fact_probes", "gmk_probes"),
    ("oracle_calls", "oracle"),
    ("panel_calls", "panel"),
    ("panel_input_kb", "panel_in_kb"),
    ("panel_out_kb", "panel_out_kb"),
    ("merged_prs", "merged"),
    ("panel_kb_per_merged_pr", "kb/pr"),
    ("memory_files", "mem_files"),
    ("memory_feedback", "mem_fb"),
    ("memory_new", "mem_new"),
    ("agents_spawned", "agents"),
)
METRIC_KEYS: tuple[str, ...] = tuple(k for k, _ in COLUMNS)


# ── time helpers ────────────────────────────────────────────────────


def parse_ts(raw: Any) -> datetime | None:
    """ISO-8601 with an offset → aware UTC datetime; ``None`` for anything else.

    A NAIVE stamp is a parse error, not "probably UTC" (A18): Claude Code and
    the #2169 hooks emit ``Z`` by construction, and silently assuming UTC would
    shift a local-time stamp by 4-5 h into the wrong day and week.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def week_start(d: date) -> date:
    """The ISO week's Monday."""
    return d - timedelta(days=d.weekday())


def local_date(ts: datetime, tz: tzinfo) -> date:
    return ts.astimezone(tz).date()


def _note(msg: str) -> None:
    print(f"[context_telemetry] {msg}", file=sys.stderr)


# ── transcripts ─────────────────────────────────────────────────────


@dataclass
class ResultRef:
    """Where one tool result's bytes live: inline text, a spilled file, or a
    background task whose notification carries them."""

    text_bytes: int
    spill: str | None = None  # path named in the text ("saved to …")
    bg_task: str | None = None  # "moved to the background as task <id>"
    session_id: str | None = None  # for resolving a relocated spill path


@dataclass
class PanelCall:
    ts: datetime
    tool_use_id: str
    in_bytes: int
    out_bytes: int | None = None  # resolved in ``resolve_panel_results``


@dataclass
class TranscriptStats:
    """Everything the harvester needs from one transcript file, as timestamps."""

    path: Path
    sidechain: bool
    user_ts: list[datetime] = field(default_factory=list)
    compactions: list[datetime] = field(default_factory=list)
    unverified: list[datetime] = field(default_factory=list)  # one per TAG
    unverified_msgs: list[datetime] = field(default_factory=list)  # one per MESSAGE with ≥1 tag
    gmk_probes: list[datetime] = field(default_factory=list)
    oracle: list[datetime] = field(default_factory=list)
    overrides: list[datetime] = field(default_factory=list)
    panel: list[PanelCall] = field(default_factory=list)
    agents: list[datetime] = field(default_factory=list)
    #: ``tool_use_id`` → its ``tool_result`` (every tool, joined for panel calls)
    tool_results: dict[str, ResultRef] = field(default_factory=dict)
    #: ``(session_id, task-id)`` → the notification that delivered its body. The
    #: session is part of the key because ``task-id`` is short and per-session:
    #: two transcripts can each hold a task ``k6k02myd2`` and joining on the id
    #: alone attaches ANOTHER session's output to this call's bytes.
    notifications: dict[tuple[str | None, str], ResultRef] = field(default_factory=dict)
    parse_errors: int = 0
    #: records of a counted type whose ``timestamp`` did not parse (naive or
    #: malformed). Skipped — but COUNTED, because partial contamination lowers
    #: every metric silently while A17's ``classified == 0`` still passes (R10)
    ts_errors: int = 0
    #: same ``uuid``, DIFFERENT payload: the dedupe keeps whichever came first,
    #: so this is the number of times that choice was not a free one (R11)
    uuid_conflicts: int = 0
    #: ``type: user`` records with real text that the flags/prefixes rejected —
    #: the denominator that makes a new harness shape visible (R4)
    harness_turns: int = 0
    #: first 60 chars of each COUNTED operator turn opening like markup (R4)
    suspect_turns: list[str] = field(default_factory=list)
    #: records of a counted type with a valid timestamp — 0 ⇒ the file is
    #: unclassifiable and its columns must not read 0 (A17)
    classified: int = 0
    #: records counted in ANOTHER file — same ``uuid`` (a fork, or a sidechain
    #: embedded in the parent, A14), or a ``sessionId`` naming the transcript
    #: that owns them (R7)
    duplicates: int = 0
    #: the R7 subset of ``duplicates``: skipped because another top-level
    #: transcript is named by their ``sessionId``. Surfaced on its own so a
    #: mis-attribution is countable instead of invisible.
    foreign_session: int = 0
    #: ``(uuid, owner_session_id)`` per R7 drop, so the drop can be VERIFIED
    #: against the owner instead of asserted (N6)
    foreign_dropped: list[tuple[str | None, str]] = field(default_factory=list)
    #: every uuid this TOP-LEVEL file carries (drops included) — the oracle the
    #: N6 orphan pass checks a drop against. Not collected for sidechains: R7
    #: never fires on them and 500+ subagent files would be a needless heap.
    record_uuids: set[str] = field(default_factory=set)


def _block_text(content: Any) -> str:
    """Text of a ``tool_result`` block's ``content`` (str or list of text blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _result_ref(text: str, session_id: str | None) -> ResultRef:
    bg = _BG_TASK.search(text)
    spill = _SPILL.search(text)
    return ResultRef(
        text_bytes=len(text.encode("utf-8")),
        spill=spill.group(1) if spill else None,
        bg_task=bg.group(1) if bg else None,
        session_id=session_id,
    )


def _notification_ref(
    text: str, session_id: str | None
) -> tuple[tuple[str | None, str], ResultRef] | None:
    """``((session_id, task_id), ref)`` for a ``<task-notification>`` body; the
    bytes are the ``<result>`` body's (or the whole text's when there is no
    result tag)."""
    m = _TASK_ID.search(text)
    if m is None:
        return None
    body = _RESULT_BODY.search(text)
    return (session_id, m.group(1)), _result_ref(body.group(1) if body else text, session_id)


def _content(rec: dict[str, Any]) -> Any:
    msg = rec.get("message")
    return msg.get("content") if isinstance(msg, dict) else None


def _text_of(content: Any) -> str | None:
    """The text of a message body; ``None`` when it is (or carries) a tool_result."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        return "".join(
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return None


def _has_text(rec: dict[str, Any]) -> bool:
    """The record carries real text — so being excluded is a FLAG/PREFIX
    decision, not the structural refusal of a tool_result or an empty turn."""
    text = _text_of(_content(rec))
    return bool(text and text.strip())


def _is_operator_message(rec: dict[str, Any]) -> bool:
    """A ``type: user`` record the OPERATOR typed — flags, then structure, then
    the live harness prefixes (``_HARNESS_PREFIXES``). Non-empty text required."""
    if rec.get("isMeta") or rec.get("isCompactSummary") or rec.get("isSidechain"):
        return False
    text = _text_of(_content(rec))
    if text is None:
        return False
    stripped = text.strip()
    if not stripped:
        return False
    return not stripped.startswith(_HARNESS_PREFIXES)


def gap_minutes_by_day(
    stamps: list[datetime], tz: tzinfo, cap_min: float = IDLE_CAP_MIN
) -> dict[date, float]:
    """Consecutive-gap minutes over the WHOLE sorted list, each gap capped at
    ``cap_min`` and attributed to the local day of the EARLIER stamp.

    Bucketing by day FIRST and gapping inside each bucket silently dropped every
    gap that crossed local midnight — up to ``cap_min`` per active midnight —
    while ``op_min_basis`` went on claiming the full formula. A day with stamps
    but no outgoing gap is present with 0 (a one-prompt day reads 0).

    One stamp → 0. Two stamps 40 min apart → 30. 09:00 / 09:10 / 23:00 → 40
    (10 + the 830-minute gap capped to 30).
    """
    ordered = sorted(stamps)
    by_day: dict[date, float] = {local_date(t, tz): 0.0 for t in ordered}
    for a, b in zip(ordered, ordered[1:], strict=False):
        by_day[local_date(a, tz)] += min((b - a).total_seconds() / 60, cap_min)
    return dict(sorted(by_day.items()))


def parse_transcript(
    path: Path,
    sidechain: bool,
    seen_uuids: dict[str, str] | None = None,
    known_sessions: frozenset[str] = frozenset(),
) -> TranscriptStats:
    """One pass over one file. ``seen_uuids`` is shared across files: a record
    whose ``uuid`` was already seen is counted once (a ``--fork-session`` /
    ``/branch`` copy repeats pre-fork history verbatim, ``sessionId`` included).

    ``known_sessions`` is the set of top-level session ids in the tree. A
    top-level record whose ``sessionId`` names a DIFFERENT file that exists here
    belongs to that file, so ownership no longer depends on which name sorted
    first — the copy's own post-fork records (their ``sessionId`` is the fork's)
    still count, in the fork.
    """
    stats = TranscriptStats(path=path, sidechain=sidechain)
    seen = seen_uuids if seen_uuids is not None else {}
    with path.open("rb") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                stats.parse_errors += 1
                continue
            if not isinstance(rec, dict):
                continue
            kind = rec.get("type")
            if kind not in ("system", "user", "assistant", "attachment"):
                continue
            ts = parse_ts(rec.get("timestamp"))
            if ts is None:
                stats.ts_errors += 1
                continue
            # CLASSIFIED FIRST, then deduped: a record this file carried IS a
            # classifiable record even when another file counted it. Counting it
            # after the dedupe left a fork's parent at ``classified == 0`` when
            # the copy happened to sort first, and A17 then blanked the week.
            stats.classified += 1
            raw_uid = rec.get("uuid")
            uid = raw_uid if isinstance(raw_uid, str) and raw_uid else None
            if not sidechain and uid:
                stats.record_uuids.add(uid)
            sid = _session_id(rec)
            if not sidechain and sid is not None and sid != path.stem and sid in known_sessions:
                # its own transcript is in the tree (R7). Counted SEPARATELY as
                # well: if this rule ever fires on a record no other file
                # carries, the record is dropped, and a silent drop in a metric
                # is the failure mode this script exists to refuse. That "no
                # other file carries it" is CHECKED, not assumed — see
                # ``audit_foreign_drops`` (N6).
                stats.duplicates += 1
                stats.foreign_session += 1
                stats.foreign_dropped.append((uid, sid))
                continue
            if uid:
                digest = _record_digest(rec)
                prior = seen.get(uid)
                if prior is not None:
                    stats.duplicates += 1
                    if prior != digest:
                        stats.uuid_conflicts += 1
                    continue
                seen[uid] = digest
            if kind == "system":
                if rec.get("subtype") == "compact_boundary":
                    stats.compactions.append(ts)
            elif kind == "user":
                _harvest_user(rec, ts, stats, sidechain)
            elif kind == "assistant":
                _harvest_assistant(rec, ts, stats)
            else:
                _harvest_attachment(rec, stats)
    return stats


@dataclass
class ForeignDropAudit:
    """Did the R7 rule's named owner actually carry the record it dropped? (N6)

    The rule skips a record whose ``sessionId`` names a DIFFERENT transcript in
    the tree, on the theory that the named file counts it instead. That theory
    was asserted in a footnote and never checked; if it is wrong the record is
    dropped from every column, which is precisely the silent loss this script
    exists to refuse. So each drop is looked up in the named owner's own uuid
    set: ``verified`` found it there, ``orphans`` did not, ``unverifiable`` had
    no uuid to look up.
    """

    checked: int = 0
    verified: int = 0
    orphans: int = 0
    unverifiable: int = 0
    by_path: dict[str, int] = field(default_factory=dict)
    orphan_owners: dict[str, int] = field(default_factory=dict)


def audit_foreign_drops(parsed: list[TranscriptStats]) -> ForeignDropAudit:
    """Verify every R7 drop against the transcript its ``sessionId`` named."""
    owned = {t.path.stem: t.record_uuids for t in parsed if not t.sidechain}
    audit = ForeignDropAudit()
    for t in parsed:
        if not t.foreign_dropped:
            continue
        audit.by_path[str(t.path)] = len(t.foreign_dropped)
        for uid, owner in t.foreign_dropped:
            if uid is None:
                audit.unverifiable += 1
                continue
            audit.checked += 1
            if uid in owned.get(owner, frozenset()):
                audit.verified += 1
            else:
                audit.orphans += 1
                audit.orphan_owners[owner] = audit.orphan_owners.get(owner, 0) + 1
    return audit


def _record_digest(rec: dict[str, Any]) -> str:
    """Content hash of a record, so "already seen this uuid" can tell a verbatim
    copy from a COLLISION. Without it, two records sharing a uuid but not a
    payload were silently resolved by file order — the surviving one decided by
    a filename. The digest changes nothing about which one wins; it makes the
    fact that a choice happened countable (``uuid_conflicts``)."""
    return hashlib.sha256(json.dumps(rec, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _session_id(rec: dict[str, Any]) -> str | None:
    sid = rec.get("sessionId")
    return sid if isinstance(sid, str) and sid else None


def _harvest_user(
    rec: dict[str, Any], ts: datetime, stats: TranscriptStats, sidechain: bool
) -> None:
    content = _content(rec)
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                tid = blk.get("tool_use_id")
                if isinstance(tid, str) and tid not in stats.tool_results:
                    stats.tool_results[tid] = _result_ref(
                        _block_text(blk.get("content")), _session_id(rec)
                    )
    elif isinstance(content, str) and content.lstrip().startswith(_TASK_NOTIFICATION):
        found = _notification_ref(content, _session_id(rec))
        if found and found[0] not in stats.notifications:
            stats.notifications[found[0]] = found[1]
    if sidechain:
        return
    if _is_operator_message(rec):
        stats.user_ts.append(ts)
        stripped = (_text_of(_content(rec)) or "").strip()
        if stripped.startswith(_SUSPECT_PREFIXES) and not stripped.startswith(
            _KNOWN_OPERATOR_PREFIXES
        ):
            stats.suspect_turns.append(stripped[:60])
    elif _has_text(rec):
        stats.harness_turns += 1


def _harvest_attachment(rec: dict[str, Any], stats: TranscriptStats) -> None:
    """A backgrounded result queued while the model was mid-turn is recorded as
    ``attachment.type == "queued_command"`` with the notification as ``prompt``."""
    att = rec.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return
    prompt = att.get("prompt")
    if not isinstance(prompt, str) or not prompt.lstrip().startswith(_TASK_NOTIFICATION):
        return
    found = _notification_ref(prompt, _session_id(rec))
    if found and found[0] not in stats.notifications:
        stats.notifications[found[0]] = found[1]


def _spill_size(ref: ResultRef, state_dir: Path) -> int | None:
    """Bytes of a spilled result file — the path as written, else the same
    basename under ``<state>/<session>/tool-results/`` (a relocated state dir)."""
    if ref.spill is None:
        return None
    candidates = [Path(ref.spill)]
    if ref.session_id:
        candidates.append(state_dir / ref.session_id / TOOL_RESULTS_DIR / Path(ref.spill).name)
    for p in candidates:
        try:
            return p.stat().st_size
        except OSError:
            continue
    return None


def resolve_panel_results(transcripts: list[TranscriptStats], state_dir: Path) -> dict[str, int]:
    """Fill ``PanelCall.out_bytes`` by joining ``tool_use.id`` → ``tool_result``
    → (when backgrounded) the ``<task-notification>`` for its task, across ALL
    transcripts. A call whose bytes cannot be found stays ``None`` and is
    counted as ``panel_out_unresolved`` — never silently 0.

    The exact key is ``(session_id, task_id)`` — both sides take the RECORD's
    own session, so a call recorded in session A whose notification landed in
    session B misses (O1). It then falls back to the task id ALONE, but only
    when exactly one notification in the whole tree carries that id: a short,
    per-session id shared by two sessions is ambiguous, and attaching another
    session's bytes to this call is worse than an n/a. Both branches are
    counted (``panel_out_cross_session`` / ``panel_out_task_id_ambiguous``).
    """
    results: dict[str, ResultRef] = {}
    notifs: dict[tuple[str | None, str], ResultRef] = {}
    for t in transcripts:
        for k, v in t.tool_results.items():
            results.setdefault(k, v)
        for key, v in t.notifications.items():
            notifs.setdefault(key, v)
    by_task: dict[str, list[ResultRef]] = {}
    for (_sid, task), v in notifs.items():
        by_task.setdefault(task, []).append(v)
    joins = {"panel_out_cross_session": 0, "panel_out_task_id_ambiguous": 0}

    def _bytes(ref: ResultRef) -> int | None:
        if ref.bg_task is not None:
            n = notifs.get((ref.session_id, ref.bg_task))
            if n is None:
                candidates = by_task.get(ref.bg_task, [])
                if len(candidates) != 1:
                    if len(candidates) > 1:
                        joins["panel_out_task_id_ambiguous"] += 1
                    return None
                joins["panel_out_cross_session"] += 1
                n = candidates[0]
            return _bytes_of(n)
        return _bytes_of(ref)

    def _bytes_of(ref: ResultRef) -> int | None:
        """A spill file that is NAMED but missing is unresolved, never the stub's
        own bytes: the ``<persisted-output>`` stub is ~100-336 bytes, so falling
        back to it publishes a false LOW that drifts further down as the session's
        ``tool-results/`` directory ages out."""
        if ref.spill is not None:
            spilled = _spill_size(ref, state_dir)
            return None if spilled is None else spilled
        return ref.text_bytes

    for t in transcripts:
        for call in t.panel:
            ref = results.get(call.tool_use_id)
            call.out_bytes = None if ref is None else _bytes(ref)
    return joins


def _harvest_assistant(rec: dict[str, Any], ts: datetime, stats: TranscriptStats) -> None:
    content = _content(rec)
    if isinstance(content, str):
        n_tags = len(_UNVERIFIED.findall(content))
        stats.unverified.extend([ts] * n_tags)
        if n_tags:
            stats.unverified_msgs.append(ts)
        return
    if not isinstance(content, list):
        return
    n_tags = 0
    for blk in content:
        if not isinstance(blk, dict):
            continue
        btype = blk.get("type")
        if btype == "text":
            n_tags += len(_UNVERIFIED.findall(str(blk.get("text", ""))))
        elif btype == "tool_use":
            name = str(blk.get("name", ""))
            raw_input = blk.get("input")
            inp: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
            if name == AGENT_TOOL_NAME:
                stats.agents.append(ts)
            elif name in PANEL_TOOLS:
                stats.panel.append(
                    PanelCall(
                        ts=ts, tool_use_id=str(blk.get("id") or ""), in_bytes=len(json.dumps(inp))
                    )
                )
            elif name == "Bash":
                cmd = str(inp.get("command") or "")
                # All three predicates identify the command BEING RUN: quoted
                # regions blanked, split into simple commands, matched AT
                # COMMAND POSITION — the discipline A11 gave ssh, extended to
                # the oracle and the override by N3. `echo "sibyl doctor state"`
                # and `echo SIBYL_ACTION_PREDICATES_DISABLE=1` are mentions, not
                # acts. The residual is two-sided and disclosed in CAVEATS.
                # ``_GMK_FACT`` is deliberately NOT blanked: the fact class is
                # the PAYLOAD of `ssh gmk '…'`, and blanking it would zero the
                # very column the migration is measured by.
                if ssh_gmk_command(cmd) and _GMK_FACT.search(cmd):
                    stats.gmk_probes.append(ts)
                if oracle_call(cmd):
                    stats.oracle.append(ts)
                if override_command(cmd):
                    stats.overrides.append(ts)
    stats.unverified.extend([ts] * n_tags)
    if n_tags:
        stats.unverified_msgs.append(ts)


def find_transcripts(state_dir: Path, include_subagents: bool) -> list[tuple[Path, bool]]:
    """``(path, is_sidechain)`` for every transcript under the state dir.

    Top-level transcripts are ``<uuid>.jsonl`` — the UUID test is what keeps this
    script's own ``context_telemetry.jsonl`` output out of its inputs. Subagent
    transcripts are ``agent-*.jsonl`` ANYWHERE under a ``subagents/`` directory
    (A15): the live tree holds both ``<session>/subagents/agent-*.jsonl`` and
    ``<session>/subagents/workflows/<run>/agent-*.jsonl`` (226 + 291 files on
    2026-09-10; the one-level glob saw only the first kind).
    """
    if not state_dir.is_dir():
        return []
    found: list[tuple[Path, bool]] = []
    for p in sorted(state_dir.glob("*.jsonl")):
        if _UUID_STEM.match(p.stem):
            found.append((p, False))
    if include_subagents:
        for p in sorted(state_dir.rglob("agent-*.jsonl")):
            if "subagents" in p.parts and p.is_file():
                found.append((p, True))
    return found


# ── hook logs ───────────────────────────────────────────────────────


@dataclass
class JsonlLog:
    path: Path
    rows: list[dict[str, Any]]
    first_ts: datetime | None
    parse_errors: int = 0


def read_jsonl_log(path: Path) -> JsonlLog | None:
    """Rows of a hook log with a parsed ``ts``; ``None`` when the file is absent."""
    if not path.is_file():
        return None
    rows: list[dict[str, Any]] = []
    errors = 0
    with path.open("rb") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                errors += 1
                continue
            if not isinstance(rec, dict):
                errors += 1
                continue
            ts = parse_ts(rec.get("ts"))
            if ts is None:
                errors += 1
                continue
            rec["_ts"] = ts
            rows.append(rec)
    first = min((r["_ts"] for r in rows), default=None)
    return JsonlLog(path=path, rows=rows, first_ts=first, parse_errors=errors)


def _predicate_family(predicate: Any) -> str:
    """``merge:panel_record_for_head`` → ``merge``; ``systemctl:stop:<unit>`` → ``systemctl``."""
    return str(predicate or "?").split(":", 1)[0] or "?"


def _hook_row_kind(row: dict[str, Any]) -> str:
    """``block`` | ``error`` | ``unknown`` — an ALLOWLIST on ``outcome``.

    ``hook_blocks.log`` is a shared file: ``_log_block`` writes enforcement rows
    (``outcome: "blocked"``), ``run_fail_open`` writes crash rows (``predicate:
    "hook_error", outcome: "fail_open"``) — 12 of those on 2026-09-10 read as
    ``blocks=12`` with zero enforcement having happened — and #2169 was asked for
    a ``loaded`` heartbeat row as well. Counting "everything that is not an
    error" as a block makes every FUTURE row type a false block, so a row is a
    block only if it says so. Unknown kinds are counted, not guessed at.
    """
    outcome = row.get("outcome")
    if outcome == "blocked":
        return "block"
    if outcome == "fail_open" or _predicate_family(row.get("predicate")) == "hook_error":
        return "error"
    return "unknown"


# ── memory dir ──────────────────────────────────────────────────────


class MemoryTimeUnavailable(OSError):
    """``--memory-time birthtime`` on a platform/filesystem without ``st_birthtime``."""


@dataclass
class MemoryStats:
    files: int  # present NOW
    feedback: int  # ``feedback_*`` present NOW
    #: names first OBSERVED after the sidecar existed → when. The ONLY source of
    #: ``memory_new``.
    first_seen: dict[str, datetime]
    #: the cohort that was already there when the sidecar was created, with the
    #: creation stamp it was seeded from kept for provenance. NEVER counted as
    #: new: a name this script has never NOT seen was not written this week.
    seed: dict[str, datetime]
    seed_basis: str  # "birthtime" | "mtime" | "mixed" — the stamp the seed carries
    seeded_at: str  # written ONCE, at the seed run; preserved by every rewrite
    seeded_this_run: bool
    first_seen_this_run: list[str]
    sidecar: Path
    sidecar_written: bool


def _creation_stamp(p: Path, time_basis: str) -> tuple[datetime, str] | None:
    """``(stamp, basis)`` — ``st_birthtime`` where the platform has it (unless
    ``mtime`` is forced), else mtime. ``birthtime`` forced but absent → raises."""
    try:
        st = p.stat()
    except OSError:
        return None
    birth = None if time_basis == "mtime" else getattr(st, "st_birthtime", None)
    if time_basis == "birthtime" and birth is None:
        raise MemoryTimeUnavailable(
            f"{p}: platform has no st_birthtime; use --memory-time auto|mtime"
        )
    if birth:
        return datetime.fromtimestamp(birth, tz=UTC), "birthtime"
    return datetime.fromtimestamp(st.st_mtime, tz=UTC), "mtime"


def _load_seen(sidecar: Path) -> dict[str, Any] | None:
    """The sidecar's ``{seeded_at, seed_basis, seed: {…}, files: {…}}``; ``None``
    when absent or unreadable (the caller re-seeds and says so).

    A version-1 sidecar has no ``seed`` map and put the seed cohort straight into
    ``files``. Reading one, the WHOLE of ``files`` is the seed cohort — those
    names were dated from a filesystem stamp, never observed, and re-counting
    them as new is exactly the bug this migration exists to end.
    """
    if not sidecar.is_file():
        return None
    try:
        data = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return None

    def _stamps(raw: Any) -> dict[str, datetime]:
        out: dict[str, datetime] = {}
        if isinstance(raw, dict):
            for name, value in raw.items():
                ts = parse_ts(value)
                if ts is not None:
                    out[str(name)] = ts
        return out

    legacy = not isinstance(data.get("seed"), dict)
    return {
        "seed_basis": str(data.get("seed_basis") or "?"),
        "seeded_at": str(data.get("seeded_at") or ""),
        "seed": _stamps(data["files"] if legacy else data["seed"]),
        "files": {} if legacy else _stamps(data["files"]),
    }


def _write_seen(
    sidecar: Path,
    seed_basis: str,
    seeded_at: str,
    seed: dict[str, datetime],
    files: dict[str, datetime],
) -> bool:
    def _iso(stamps: dict[str, datetime]) -> dict[str, str]:
        return {k: v.isoformat().replace("+00:00", "Z") for k, v in sorted(stamps.items())}

    payload = {
        "version": 2,
        "seeded_at": seeded_at,
        "seed_basis": seed_basis,
        "seed": _iso(seed),
        "files": _iso(files),
    }
    try:
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        tmp = sidecar.with_suffix(sidecar.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, sidecar)
    except OSError as exc:
        _note(f"could not write {sidecar}: {exc} — first-seen state not persisted this run")
        return False
    return True


def memory_stats(
    mem_dir: Path, sidecar: Path, time_basis: str = "auto", now: datetime | None = None
) -> MemoryStats | None:
    """Counts NOW plus the FIRST-SEEN map (A5).

    ``memory_new`` wants CREATION (the write-gate signal is "no new sibling
    lesson"). No filesystem stamp measures that: on this Mac (M2, 2026-09-10)
    a Claude Code Edit, ``cp``, temp+rename, ``git checkout`` and BSD ``sed -i``
    all mint a NEW inode and a new ``st_birthtime``; only an in-place write and
    ``git mv`` keep it. So creation is what THIS SCRIPT first saw: after the
    sidecar ``<state>/context_telemetry_seen.json`` exists, every name never
    seen before is stamped ``now()``. A name never seen is new by construction;
    an edit, rename-in-place or re-save of a known name is not. Names that
    vanish stay in the map — a lesson written then offloaded was still written.

    THE SEED COHORT IS NEVER NEW (R3). The files already present on the seed run
    were never observed being written; dating them from a filesystem stamp and
    week-bucketing that is the OLD metric under a new name, and on a fresh clone
    it reads ``mem_new = <the whole memory dir>`` in one week. They go in their
    own ``seed`` map — kept, with the stamp they were seeded from, for
    provenance and for ``memory_seeded``/``memory_seed_basis`` — and are excluded
    from ``memory_new`` for every week. So a seed run reports ``mem_new = 0``
    everywhere, and the metric starts measuring on the run after it.
    """
    if not mem_dir.is_dir():
        return None
    now = now or datetime.now(UTC)
    stamp_now = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    names = sorted(p.name for p in mem_dir.iterdir() if p.is_file())
    saved = _load_seen(sidecar)
    seeded = saved is None
    first_seen: dict[str, datetime] = {}
    seed: dict[str, datetime] = {}
    new_this_run: list[str] = []
    if saved is None:
        bases: set[str] = set()
        for name in names:
            stamp = _creation_stamp(mem_dir / name, time_basis)
            if stamp is None:  # unreadable: still the seed cohort, still not new
                seed[name] = now
                continue
            seed[name], basis = stamp
            bases.add(basis)
        seed_basis = bases.pop() if len(bases) == 1 else ("mixed" if bases else "mtime")
        seeded_at = stamp_now
    else:
        seed = saved["seed"]
        first_seen = dict(saved["files"])
        seed_basis = saved["seed_basis"]
        seeded_at = saved["seeded_at"] or stamp_now  # written once, preserved (R15)
        new_this_run = [n for n in names if n not in first_seen and n not in seed]
        for name in new_this_run:
            first_seen[name] = now
    written = False
    if seeded or new_this_run:
        written = _write_seen(sidecar, seed_basis, seeded_at, seed, first_seen)
    return MemoryStats(
        files=len(names),
        feedback=sum(1 for n in names if n.startswith("feedback_")),
        first_seen=first_seen,
        seed=seed,
        seed_basis=seed_basis,
        seeded_at=seeded_at,
        seeded_this_run=seeded,
        first_seen_this_run=new_this_run,
        sidecar=sidecar,
        sidecar_written=written,
    )


# ── merged PRs via gh (one call, cached) ────────────────────────────


@dataclass
class MergedPrs:
    merged_at: list[datetime]
    mode: str  # "cache" | "live"
    fetched_at: str
    #: the list hit ``--limit``: a short count, so ``merged_prs`` renders n/a (A10)
    truncated: bool = False


def _load_gh_cache(
    cache_path: Path, repo: str, since: date, max_age_hours: float
) -> MergedPrs | None:
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("repo") != repo:
        return None
    fetched = parse_ts(data.get("fetched_at"))
    try:
        cached_since = date.fromisoformat(str(data.get("since")))
    except ValueError:
        return None
    if fetched is None or cached_since > since:
        return None
    if datetime.now(UTC) - fetched > timedelta(hours=max_age_hours):
        return None
    prs = data.get("prs") or []
    merged = [t for t in (parse_ts(p.get("mergedAt")) for p in prs) if t]
    truncated = bool(data.get("truncated")) or len(prs) >= GH_LIMIT
    return MergedPrs(
        merged_at=merged, mode="cache", fetched_at=str(data.get("fetched_at")), truncated=truncated
    )


def merged_prs(repo: str, since: date, cache_path: Path, max_age_hours: float) -> MergedPrs | None:
    """Merged-PR timestamps since ``since`` — from a fresh cache, else ONE ``gh`` call.

    ``None`` means the instrument failed (no ``gh``, non-zero exit, bad JSON);
    the caller renders ``n/a``. The query is padded by ONE DAY before ``since``
    (A10): GitHub's ``merged:`` qualifier is a UTC date, and a ``--tz`` east of
    UTC starts its Monday on Sunday UTC. The cache is written next to the
    output, never into any input.
    """
    since = since - timedelta(days=1)
    cached = _load_gh_cache(cache_path, repo, since, max_age_hours)
    if cached is not None:
        return cached
    argv = [
        "gh",
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "merged",
        "--search",
        f"merged:>={since.isoformat()}",
        "--json",
        "number,mergedAt",
        "--limit",
        str(GH_LIMIT),
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _note(f"gh unavailable ({exc}) — merged_prs renders n/a")
        return None
    if proc.returncode != 0:
        _note(f"gh pr list exited {proc.returncode}: {proc.stderr.strip()[:200]} — n/a")
        return None
    try:
        prs = json.loads(proc.stdout)
    except json.JSONDecodeError:
        _note("gh pr list returned non-JSON — merged_prs renders n/a")
        return None
    if not isinstance(prs, list):
        return None
    truncated = len(prs) >= GH_LIMIT
    if truncated:
        _note(
            f"gh returned {len(prs)} PRs (== --limit {GH_LIMIT}): the list is truncated, so "
            "merged_prs and kb/pr render n/a — narrow --since or raise GH_LIMIT"
        )
    fetched_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(
                {
                    "repo": repo,
                    "since": since.isoformat(),
                    "fetched_at": fetched_at,
                    "truncated": truncated,
                    "prs": prs,
                },
                indent=1,
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        _note(f"could not write gh cache {cache_path}: {exc}")
    merged = [t for t in (parse_ts(p.get("mergedAt")) for p in prs if isinstance(p, dict)) if t]
    return MergedPrs(merged_at=merged, mode="live", fetched_at=fetched_at, truncated=truncated)


# ── aggregation ─────────────────────────────────────────────────────


@dataclass
class Inputs:
    transcripts: list[TranscriptStats]
    lint_log: JsonlLog | None
    hook_log: JsonlLog | None
    memory: MemoryStats | None
    prs: MergedPrs | None
    gh_mode: str  # "off" | "failed" | "cache" | "live"
    include_subagents: bool
    #: transcript files with zero classifiable records — excluded from every
    #: column, reported (with their parse errors) in ``sources`` (A17)
    unclassified: list[TranscriptStats] = field(default_factory=list)
    #: the N6 orphan pass over the R7 drops
    foreign_drops: ForeignDropAudit = field(default_factory=ForeignDropAudit)
    #: the O1 panel-join fallback counters
    panel_joins: dict[str, int] = field(default_factory=dict)
    #: distinct COUNTED operator turns that open like harness markup (R4/N5)
    suspect_prefixes: Counter[str] = field(default_factory=Counter)


#: Read-only footnotes every row carries (A19): what this instrument cannot see.
CAVEATS: tuple[str, ...] = (
    "tool names (Agent, mcp__expert-panel__panel_*) and record shapes are Claude Code "
    "version-coupled: a rename reads as a fall to 0, not as n/a",
    "the hook logs are append-only files: a rotation rewrites history, and rotated-away weeks "
    "fall back to n/a (pre-first-row), not to 0",
    "oracle_calls counts the assistant's own Bash invocations only; a hook-launched ssh is not "
    "a tool_use and is invisible here. Quoted regions are blanked and the match is anchored at "
    "COMMAND POSITION, which is two-sided: a call written inside quotes (ssh gmk 'sibyl doctor "
    "state') is an UNDER-count, and an unquoted heredoc/file-body line that OPENS with the "
    "command is still an OVER-count",
    "overrides has the same two-sided residual: SIBYL_ACTION_PREDICATES_DISABLE= counts only as "
    "a LEADING env assignment of an unquoted simple command, so one written inside a quoted "
    "remote command is missed and an unquoted heredoc line opening with the assignment is "
    "counted. overrides and hook_blocks come from DIFFERENT sources (transcripts vs the H4 log) "
    "with no join key: neither is the denominator of the other, and either can be rotated or "
    "renamed away on its own",
)


def _in_week(d: date, monday: date, through: date) -> bool:
    """In the ISO week starting ``monday`` AND not after ``computed_through``."""
    return monday <= d <= min(monday + timedelta(days=6), through)


def _count_in_week(stamps: list[datetime], monday: date, tz: tzinfo, through: date) -> int:
    return sum(1 for t in stamps if _in_week(local_date(t, tz), monday, through))


def _seed_date(memory: MemoryStats, tz: tzinfo) -> date | None:
    """The local day the first-seen sidecar was created; ``None`` if unreadable."""
    ts = parse_ts(memory.seeded_at)
    return None if ts is None else local_date(ts, tz)


def _log_week_rows(
    log: JsonlLog | None, monday: date, tz: tzinfo, through: date
) -> list[dict[str, Any]] | None:
    """Rows of a hook log in the week — ``None`` when the log is absent OR the
    whole week predates its first row (a fires-only log cannot distinguish
    "installed, quiet" from "not installed" before its first fire)."""
    if log is None:
        return None
    week_end = min(monday + timedelta(days=6), through)
    if log.first_ts is None or week_end < local_date(log.first_ts, tz):
        return None
    return [r for r in log.rows if _in_week(local_date(r["_ts"], tz), monday, through)]


def compute_week(inputs: Inputs, monday: date, tz: tzinfo, through: date) -> dict[str, Any]:
    row: dict[str, Any] = {key: None for key in METRIC_KEYS}
    row["week"] = monday.isoformat()
    row["week_end"] = (monday + timedelta(days=6)).isoformat()
    row["op_min_basis"] = OP_MIN_BASIS
    row["operator_prompt_gap_minutes_by_day"] = None
    row["panel_out_unresolved"] = None
    #: O3: the sum over the calls that DID resolve — a lower bound, published in
    #: ``--json`` only and never in the table, so the n/a rule that R2 put on
    #: ``panel_out_kb`` still stands where a reader would take a number at face
    #: value, while the partial sum stays available to anyone reading the rows.
    row["panel_out_kb_resolved"] = None
    row["hook_errors"] = None
    row["hook_rows_unknown"] = None

    have_transcripts = bool(inputs.transcripts)
    if have_transcripts:
        active = starts = 0
        week_stamps: list[datetime] = []
        compactions = unverified = unverified_msgs = gmk = oracle = overrides = 0
        agents = panel_calls = panel_in = panel_out = panel_unresolved = 0
        for t in inputs.transcripts:
            week_user = [u for u in t.user_ts if _in_week(local_date(u, tz), monday, through)]
            if week_user and not t.sidechain:
                active += 1
            if t.user_ts and _in_week(local_date(min(t.user_ts), tz), monday, through):
                starts += 1
            week_stamps.extend(week_user)
            compactions += _count_in_week(t.compactions, monday, tz, through)
            unverified += _count_in_week(t.unverified, monday, tz, through)
            unverified_msgs += _count_in_week(t.unverified_msgs, monday, tz, through)
            gmk += _count_in_week(t.gmk_probes, monday, tz, through)
            oracle += _count_in_week(t.oracle, monday, tz, through)
            overrides += _count_in_week(t.overrides, monday, tz, through)
            agents += _count_in_week(t.agents, monday, tz, through)
            for call in t.panel:
                if _in_week(local_date(call.ts, tz), monday, through):
                    panel_calls += 1
                    panel_in += call.in_bytes
                    if call.out_bytes is None:
                        panel_unresolved += 1
                    else:
                        panel_out += call.out_bytes
        by_day_minutes = gap_minutes_by_day(week_stamps, tz)
        row.update(
            active_transcripts=active,
            session_starts=starts,
            operator_prompt_gap_minutes=round(sum(by_day_minutes.values())),
            operator_prompt_gap_minutes_by_day={
                d.isoformat(): round(m) for d, m in by_day_minutes.items()
            },
            compactions=compactions,
            unverified_tags=unverified,
            unverified_msgs=unverified_msgs,
            overrides=overrides,
            gmk_fact_probes=gmk,
            oracle_calls=oracle,
            panel_calls=panel_calls,
            panel_input_kb=round(panel_in / 1024, 2),
            # A published number is a MEASUREMENT: with even one call's result
            # bytes unfound, the sum is a lower bound of unknown depth, so it
            # renders n/a (and takes kb/pr with it) rather than a low number
            # nobody re-checks. panel_out_unresolved says how many.
            panel_out_kb=round(panel_out / 1024, 2) if panel_unresolved == 0 else None,
            panel_out_kb_resolved=round(panel_out / 1024, 2),
            panel_out_unresolved=panel_unresolved,
            agents_spawned=agents,
        )

    lint_rows = _log_week_rows(inputs.lint_log, monday, tz, through)
    if lint_rows is not None:
        row["lint_fires"] = len(lint_rows)
        row["lint_flagged"] = sum(int(r.get("n_flagged") or 0) for r in lint_rows)

    hook_rows = _log_week_rows(inputs.hook_log, monday, tz, through)
    if hook_rows is not None:
        kinds = [_hook_row_kind(r) for r in hook_rows]
        blocks = [r for r, k in zip(hook_rows, kinds, strict=True) if k == "block"]
        row["hook_blocks"] = len(blocks)
        row["hook_errors"] = sum(1 for k in kinds if k == "error")
        row["hook_rows_unknown"] = sum(1 for k in kinds if k == "unknown")
        fam = Counter(_predicate_family(r.get("predicate")) for r in blocks)
        row["hook_blocks_by_predicate"] = dict(sorted(fam.items()))

    if inputs.memory is not None:
        if week_start(through) == monday:  # counts NOW belong to the current week only (A6)
            row["memory_files"] = inputs.memory.files
            row["memory_feedback"] = inputs.memory.feedback
        # O4: before the sidecar existed this script observed nothing, so a week
        # that ENDS at or before the seed date has an UNOBSERVABLE memory_new —
        # the same sin R2 fixed for panel_out_kb. It renders n/a, never a 0 that
        # reads as "no lesson was written that week". An unparseable seed stamp
        # cannot rule the week in, so it renders n/a too.
        seeded_on = _seed_date(inputs.memory, tz)
        week_end = min(monday + timedelta(days=6), through)
        if seeded_on is not None and week_end > seeded_on:
            row["memory_new"] = _count_in_week(
                list(inputs.memory.first_seen.values()), monday, tz, through
            )

    if inputs.prs is not None and not inputs.prs.truncated:
        merged = _count_in_week(inputs.prs.merged_at, monday, tz, through)
        row["merged_prs"] = merged
        if merged > 0 and row["panel_input_kb"] is not None and row["panel_out_kb"] is not None:
            total_kb = float(row["panel_input_kb"]) + float(row["panel_out_kb"])
            row["panel_kb_per_merged_pr"] = round(total_kb / merged, 2)
    return row


def sources_summary(inputs: Inputs, state_dir: Path) -> dict[str, Any]:
    def _log(log: JsonlLog | None, name: str) -> dict[str, Any]:
        if log is None:
            return {"present": False, "path": str(state_dir / name)}
        return {
            "present": True,
            "path": str(log.path),
            "rows": len(log.rows),
            "first_ts": log.first_ts.isoformat() if log.first_ts else None,
            "parse_errors": log.parse_errors,
        }

    top = [t for t in inputs.transcripts if not t.sidechain]
    sub = [t for t in inputs.transcripts if t.sidechain]
    return {
        "state_dir": str(state_dir),
        "transcripts": len(top),
        "subagent_transcripts": len(sub) if inputs.include_subagents else None,
        "transcript_parse_errors": sum(
            t.parse_errors for t in (*inputs.transcripts, *inputs.unclassified)
        ),
        #: the ``ts_errors`` counter (R10) — records of a counted type dropped
        #: for an unparseable timestamp, kept separate from JSON decode errors
        "transcript_ts_errors": sum(
            t.ts_errors for t in (*inputs.transcripts, *inputs.unclassified)
        ),
        "uuid_conflicts": sum(t.uuid_conflicts for t in inputs.transcripts),
        "harness_turns_excluded": sum(t.harness_turns for t in inputs.transcripts),
        #: COUNTED operator turns opening like harness markup (R4), deduped to
        #: distinct prefixes (N5) so the tripwire is a signal, not a flood
        "suspect_operator_turns": sum(inputs.suspect_prefixes.values()),
        "suspect_operator_prefixes": dict(inputs.suspect_prefixes.most_common(SUSPECT_REPORT_MAX)),
        #: WHOLE-LOG, deliberately named so (N4): the per-week ``hook_rows_unknown``
        #: on each row is week-scoped, and the two carried the same name while
        #: counting different things — the footnote printed this one for the week.
        "hook_rows_unknown_all_time": (
            sum(1 for r in inputs.hook_log.rows if _hook_row_kind(r) == "unknown")
            if inputs.hook_log
            else None
        ),
        "unclassified_transcripts": [str(t.path) for t in inputs.unclassified],
        "duplicate_records": sum(t.duplicates for t in inputs.transcripts),
        "foreign_session_records": sum(t.foreign_session for t in inputs.transcripts),
        #: the N6 orphan pass: the R7 drop is now VERIFIED against the owner it
        #: named, and where it fired is published per path
        "foreign_session_by_path": dict(sorted(inputs.foreign_drops.by_path.items())),
        "foreign_session_verified": inputs.foreign_drops.verified,
        "foreign_session_orphans": inputs.foreign_drops.orphans,
        "foreign_session_unverifiable": inputs.foreign_drops.unverifiable,
        "foreign_session_orphan_owners": dict(sorted(inputs.foreign_drops.orphan_owners.items())),
        #: O1: panel results joined by task id alone (the exact
        #: ``(session, task)`` key missed and exactly one candidate existed), and
        #: the ones left unresolved because two sessions shared a task id
        "panel_out_cross_session": inputs.panel_joins.get("panel_out_cross_session"),
        "panel_out_task_id_ambiguous": inputs.panel_joins.get("panel_out_task_id_ambiguous"),
        "caveats": list(CAVEATS),
        "lint_log": _log(inputs.lint_log, LINT_LOG_NAME),
        "hook_log": _log(inputs.hook_log, HOOK_LOG_NAME),
        "memory_dir": inputs.memory is not None,
        #: the stamp the SEED cohort carries — it dates nothing that is counted
        "memory_seed_basis": inputs.memory.seed_basis if inputs.memory else None,
        #: how many names were already there when the sidecar was created; those
        #: are excluded from memory_new forever (R3)
        "memory_seeded": len(inputs.memory.seed) if inputs.memory else None,
        "memory_seen": (
            {
                "sidecar": str(inputs.memory.sidecar),
                "seeded_at": inputs.memory.seeded_at,
                "seeded_this_run": inputs.memory.seeded_this_run,
                "sidecar_written": inputs.memory.sidecar_written,
                "names_tracked": len(inputs.memory.seed) + len(inputs.memory.first_seen),
                "first_seen_this_run": inputs.memory.first_seen_this_run,
            }
            if inputs.memory
            else None
        ),
        "gh": {
            "mode": inputs.gh_mode,
            "fetched_at": inputs.prs.fetched_at if inputs.prs else None,
            "truncated": inputs.prs.truncated if inputs.prs else None,
        },
    }


def compute_rows(
    inputs: Inputs, since: date, through: date, tz: tzinfo, state_dir: Path
) -> list[dict[str, Any]]:
    computed_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    sources = sources_summary(inputs, state_dir)
    rows: list[dict[str, Any]] = []
    monday = week_start(since)
    last = week_start(through)
    while monday <= last:
        row = compute_week(inputs, monday, tz, through)
        row["computed_through"] = through.isoformat()
        row["computed_at"] = computed_at
        row["tz"] = str(tz)
        row["subagents"] = inputs.include_subagents
        row["sources"] = sources
        rows.append(row)
        monday += timedelta(days=7)
    return rows


# ── rendering ───────────────────────────────────────────────────────


def _cell(key: str, value: Any) -> str:
    if value is None:
        return "n/a"
    if key == "hook_blocks_by_predicate":
        return " ".join(f"{k}={v}" for k, v in value.items()) if value else "0"
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def render_table(rows: list[dict[str, Any]]) -> str:
    headers = ["week", *[h for _, h in COLUMNS]]
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        cells = [row["week"], *[_cell(k, row.get(k)) for k, _ in COLUMNS]]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render_footnotes(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    src = rows[0]["sources"]
    absent = []
    if src["transcripts"] == 0:
        absent.append("transcripts")
    if not src["lint_log"]["present"]:
        absent.append(LINT_LOG_NAME)
    if not src["hook_log"]["present"]:
        absent.append(HOOK_LOG_NAME)
    if not src["memory_dir"]:
        absent.append("memory/")
    if src["gh"]["mode"] in ("off", "failed"):
        absent.append(f"gh ({src['gh']['mode']})")
    elif src["gh"].get("truncated"):
        absent.append(f"gh (list hit --limit {GH_LIMIT}: merged/kb-per-pr withheld)")
    lines = [
        "",
        f"computed_through={rows[0]['computed_through']}  tz={rows[0]['tz']}  "
        f"state_dir={src['state_dir']}  transcripts={src['transcripts']}"
        + (
            f" (+{src['subagent_transcripts']} subagent)"
            if src["subagent_transcripts"] is not None
            else " (subagents excluded)"
        ),
        "n/a = input absent (or the week predates a fires-only log's first row) — never a 0.",
        "active = transcripts with an operator message in the week; starts = transcripts whose "
        "FIRST operator message is in the week. "
        f"op_min = operator_prompt_gap_minutes ({OP_MIN_BASIS}), a LOWER-BOUND INTERACTION PROXY, "
        f"not attention: consecutive prompt gaps, each capped at {IDLE_CAP_MIN} min and charged to "
        "the day of the earlier prompt; a one-prompt day reads 0; harness turns excluded, Esc "
        "(a [Request interrupted row) counted. "
        "mem_files/mem_fb = counts NOW (current week's row only); mem_new = memory files FIRST "
        f"SEEN in the week, EXCLUDING the {src['memory_seeded'] or 0}-name seed cohort that was "
        f"already there when the sidecar was created (seed stamp basis "
        f"{src['memory_seed_basis'] or 'n/a'}, dates nothing counted); a week ENDING on or before "
        "that seed date reads n/a, not 0 — before the sidecar existed this script observed "
        "nothing, so the quantity is unobservable, not zero. "
        "overrides = Bash commands whose LEADING env assignment is "
        "SIBYL_ACTION_PREDICATES_DISABLE=; blocks come from the H4 log, which records blocks "
        "only — the two have NO join key and neither is the other's denominator (no rate is "
        "published). "
        "unverif = UNVERIFIED tokens in assistant text; unverif_msgs = assistant messages "
        "carrying ≥1. gmk_probes = ssh…gmk at command position ∧ a gmk-resident fact class "
        "(should fall to 0 as oracle = `sibyl doctor state` calls, also at command position, "
        "rises).",
    ]
    seen = src.get("memory_seen")
    if seen and seen["seeded_this_run"]:
        lines.append(
            f"memory first-seen sidecar SEEDED this run ({seen['sidecar']}): its "
            f"{src['memory_seeded']} name(s) are the seed cohort and are never counted as new, and "
            "every week here ends on or before the seed, so mem_new reads n/a throughout — the "
            "metric starts on the next run."
        )
    lines.append(
        "panel = panel_review + panel_consult tool_use (panel_status excluded); panel_in_kb = the "
        "tool_use input; panel_out_kb = the result bytes joined by tool_use id (inline, spilled "
        "tool-results file, or the task-notification of a backgrounded call); "
        "kb/pr = (in+out)/merged."
    )
    unresolved = sum(int(r.get("panel_out_unresolved") or 0) for r in rows)
    if unresolved:
        lines.append(
            f"panel calls whose result bytes could not be found: {unresolved} — panel_out_kb and "
            "kb/pr render n/a for those weeks (a sum missing an unknown number of results is a "
            "lower bound, not a measurement); see panel_out_unresolved and the partial sum "
            "panel_out_kb_resolved in --json"
        )
    if src.get("panel_out_cross_session"):
        lines.append(
            f"panel results joined on the task id alone: {src['panel_out_cross_session']} — the "
            "(session, task) key missed and exactly one notification in the tree carried that id"
        )
    if src.get("panel_out_task_id_ambiguous"):
        lines.append(
            f"panel results left UNRESOLVED because two sessions share a task id: "
            f"{src['panel_out_task_id_ambiguous']} — a short per-session id is not an identity"
        )
    hook_errors = sum(int(r.get("hook_errors") or 0) for r in rows)
    if hook_errors:
        lines.append(
            f"hook_blocks.log rows that are hook FAILURES (predicate hook_error / outcome "
            f"fail_open), excluded from blocks: {hook_errors} — the #2169 hooks are installed and "
            "crashing; see hook_errors in --json"
        )
    # N4: SUMMED OVER THE REPORTED WEEKS, like hook_errors above. It used to
    # print ``sources.hook_rows_unknown``, which counts the WHOLE log — a
    # different basis under the same name, in a footnote to a week-scoped table.
    unknown_hook_rows = sum(int(r.get("hook_rows_unknown") or 0) for r in rows)
    if unknown_hook_rows:
        all_time = src.get("hook_rows_unknown_all_time")
        lines.append(
            f"hook_blocks.log rows in the weeks above that are neither `outcome: blocked` nor a "
            f"hook failure: {unknown_hook_rows} — NOT counted as blocks (a new row type must opt "
            f"in); {all_time} in the whole log. See hook_rows_unknown (per week) and "
            "hook_rows_unknown_all_time in --json"
        )
    if absent:
        lines.append("absent inputs: " + ", ".join(absent))
    if src["transcript_parse_errors"]:
        lines.append(f"transcript lines that failed to parse: {src['transcript_parse_errors']}")
    if src.get("transcript_ts_errors"):
        lines.append(
            f"records of a counted type dropped for an unparseable timestamp: "
            f"{src['transcript_ts_errors']} — every column above is short by that much"
        )
    if src.get("uuid_conflicts"):
        lines.append(
            f"records sharing a uuid with a DIFFERENT payload: {src['uuid_conflicts']} — the "
            "first one seen was kept; the choice was not free"
        )
    if src.get("unclassified_transcripts"):
        lines.append(
            "transcripts with NO classifiable record (excluded; their columns are not 0): "
            + ", ".join(src["unclassified_transcripts"])
        )
    if src.get("duplicate_records"):
        line = (
            f"records counted once across files (same uuid — forks/sidechains): "
            f"{src['duplicate_records']}"
        )
        foreign = int(src.get("foreign_session_records") or 0)
        if foreign:
            # N6: the old text ASSERTED that these were "attributed by sessionId
            # to the transcript that owns them" without ever checking. It is
            # checked now, and the claim is only made for the drops that passed.
            orphans = int(src.get("foreign_session_orphans") or 0)
            unverifiable = int(src.get("foreign_session_unverifiable") or 0)
            line += (
                f", of which {foreign} were skipped because their sessionId names ANOTHER "
                f"transcript here — {src.get('foreign_session_verified') or 0} VERIFIED present "
                "in that named owner"
            )
            if orphans:
                line += (
                    f", {orphans} ORPHANED: the named owner does NOT carry them, so those "
                    "records were dropped from every column above"
                )
            if unverifiable:
                line += f", {unverifiable} unverifiable (no uuid to look up)"
            line += " (per-path counts in foreign_session_by_path, --json)"
        lines.append(line)
    for log_name, key in ((LINT_LOG_NAME, "lint_log"), (HOOK_LOG_NAME, "hook_log")):
        log = src[key]
        if log["present"] and not log.get("rows") and log.get("parse_errors"):
            lines.append(
                f"{log_name} is present but none of its {log['parse_errors']} row(s) parsed "
                "(naive timestamps are a parse error) — its columns read n/a"
            )
    lines.append("caveats: " + "; ".join(src.get("caveats", ())) + ".")
    return "\n".join(lines)


# ── append (idempotent) ─────────────────────────────────────────────


def _append_key(row: dict[str, Any]) -> tuple[Any, Any, Any, Any]:
    return (row.get("week"), row.get("tz"), row.get("subagents"), row.get("computed_through"))


def append_rows(out_path: Path, rows: list[dict[str, Any]]) -> tuple[int, int]:
    """Replace rows sharing ``(week, tz, subagents, computed_through)`` (A8);
    keep everything else.

    A different ``--tz`` or ``--no-subagents`` is a different observation and
    must not overwrite. Same-key re-runs replace: LATEST WINS, which is right
    for the counts-now columns (memory_files/feedback) and harmless for the
    per-week ones. Returns ``(replaced, total_after)``. Atomic: temp file +
    ``os.replace``.
    """
    new_keys = {_append_key(r) for r in rows}
    kept: list[str] = []
    replaced = 0
    if out_path.is_file():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                old = json.loads(line)
            except json.JSONDecodeError:
                kept.append(line)
                continue
            if isinstance(old, dict) and _append_key(old) in new_keys:
                replaced += 1
                continue
            kept.append(line)
    kept.extend(json.dumps(r, sort_keys=True) for r in rows)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
    os.replace(tmp, out_path)
    return replaced, len(kept)


# ── CLI ─────────────────────────────────────────────────────────────


def _slug(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def default_state_dir() -> Path:
    """``$SIBYL_CLAUDE_STATE_DIR`` → ``~/.claude/projects/<slug of the MAIN checkout>``.

    The main checkout (not this worktree) owns the transcripts and the memory
    dir, so resolve through ``git rev-parse --git-common-dir`` first.
    """
    env = os.environ.get("SIBYL_CLAUDE_STATE_DIR")
    if env:
        return Path(env)
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))) / "projects"
    repo = Path(__file__).resolve().parent.parent
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        common = Path(out)
        if not common.is_absolute():
            common = (repo / common).resolve()
        repo = common.parent.resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return base / _slug(repo)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="context_telemetry",
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add = ap.add_argument
    add(
        "--state-dir",
        type=Path,
        default=None,
        help="Claude project-state dir (default: derived from the main checkout)",
    )
    add(
        "--since",
        type=date.fromisoformat,
        default=None,
        help="first week to report (snapped to its Monday); default --weeks back",
    )
    add(
        "--through",
        type=date.fromisoformat,
        default=None,
        help="last date to count (default: today in --tz); stamps computed_through",
    )
    add(
        "--weeks",
        type=int,
        default=DEFAULT_WEEKS,
        help=f"weeks to report when --since is absent (default {DEFAULT_WEEKS})",
    )
    add("--tz", default=DEFAULT_TZ, help=f"day/week bucketing zone (default {DEFAULT_TZ})")
    add("--json", action="store_true", help="print the raw rows as JSON instead of the table")
    add(
        "--append",
        action="store_true",
        help=f"append/replace rows in <state>/{OUTPUT_NAME} (or --out)",
    )
    add("--out", type=Path, default=None, help="override the --append target")
    add("--no-gh", action="store_true", help="skip the merged-PR lookup (renders n/a)")
    add("--repo", default=DEFAULT_REPO, help=f"GitHub repo for merged PRs (default {DEFAULT_REPO})")
    add(
        "--gh-cache",
        type=Path,
        default=None,
        help=f"merged-PR cache file (default <state>/{GH_CACHE_NAME})",
    )
    add(
        "--gh-cache-hours",
        type=float,
        default=GH_CACHE_MAX_AGE_HOURS,
        help=f"reuse the cache if younger than this (default {GH_CACHE_MAX_AGE_HOURS:g})",
    )
    add(
        "--no-subagents",
        action="store_true",
        help="top-level transcripts only (spec-literal; undercounts panel calls)",
    )
    add(
        "--memory-time",
        choices=("auto", "birthtime", "mtime"),
        default="auto",
        help=(
            "stamp recorded for the seed cohort (first run only; provenance, never counted): "
            "auto = birthtime where available, else mtime"
        ),
    )
    return ap


def load_inputs(args: argparse.Namespace, state_dir: Path, since: date) -> Inputs:
    seen_uuids: dict[str, str] = {}
    found = find_transcripts(state_dir, not args.no_subagents)
    known_sessions = frozenset(p.stem for p, side in found if not side)
    parsed = [parse_transcript(p, side, seen_uuids, known_sessions) for p, side in found]
    # The R4 tripwire: a new harness shape says so, loudly — but ONCE PER
    # DISTINCT PREFIX and capped (N5). One line per suspect TURN meant a new
    # shape at 500 rows paged 500 times, i.e. the tripwire became the noise it
    # exists to prevent; the ×N counts and the remainder keep the size visible.
    suspects: Counter[str] = Counter(text for t in parsed for text in t.suspect_turns)
    shown = suspects.most_common(SUSPECT_REPORT_MAX)
    for text, n in shown:
        _note(f"counted as an OPERATOR turn but opens like harness markup (×{n}): {text!r}")
    if len(suspects) > SUSPECT_REPORT_MAX:
        hidden_kinds = len(suspects) - SUSPECT_REPORT_MAX
        hidden_turns = sum(suspects.values()) - sum(n for _, n in shown)
        _note(
            f"…and {hidden_kinds} more distinct suspect prefix(es) ({hidden_turns} turn(s)) — "
            "see suspect_operator_turns/_prefixes in --json"
        )
    unclassified = [t for t in parsed if t.classified == 0]
    transcripts = [t for t in parsed if t.classified > 0]
    panel_joins = resolve_panel_results(transcripts, state_dir)
    foreign_drops = audit_foreign_drops(parsed)
    if foreign_drops.orphans or foreign_drops.unverifiable:
        _note(
            f"R7 dropped {foreign_drops.orphans} record(s) the named owner does NOT carry "
            f"(+{foreign_drops.unverifiable} with no uuid to check) — those are SILENT DROPS; "
            "see foreign_session_orphans in --json"
        )
    lint_log = read_jsonl_log(state_dir / LINT_LOG_NAME)
    hook_log = read_jsonl_log(state_dir / HOOK_LOG_NAME)
    memory = memory_stats(state_dir / MEMORY_DIR_NAME, state_dir / SEEN_NAME, args.memory_time)
    prs: MergedPrs | None = None
    gh_mode = "off"
    if not args.no_gh:
        cache = args.gh_cache or (state_dir / GH_CACHE_NAME)
        prs = merged_prs(args.repo, week_start(since), cache, args.gh_cache_hours)
        gh_mode = prs.mode if prs else "failed"
    return Inputs(
        transcripts=transcripts,
        lint_log=lint_log,
        hook_log=hook_log,
        memory=memory,
        prs=prs,
        gh_mode=gh_mode,
        include_subagents=not args.no_subagents,
        unclassified=unclassified,
        foreign_drops=foreign_drops,
        panel_joins=panel_joins,
        suspect_prefixes=suspects,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        tz = ZoneInfo(args.tz)
    except (KeyError, ValueError, OSError) as exc:
        print(f"unknown --tz {args.tz!r}: {exc}", file=sys.stderr)
        return 2
    state_dir = args.state_dir or default_state_dir()
    through: date = args.through or datetime.now(tz).date()
    since: date = args.since or (week_start(through) - timedelta(weeks=args.weeks - 1))
    if since > through:
        print(f"--since {since} is after --through {through}", file=sys.stderr)
        return 2
    if not state_dir.is_dir():
        _note(f"state dir {state_dir} does not exist — every column renders n/a")

    try:
        inputs = load_inputs(args, state_dir, since)
    except MemoryTimeUnavailable as exc:
        print(f"--memory-time birthtime is not available here: {exc}", file=sys.stderr)
        return 2
    rows = compute_rows(inputs, since, through, tz, state_dir)

    if args.append:
        out = args.out or (state_dir / OUTPUT_NAME)
        replaced, total = append_rows(out, rows)
        _note(f"appended {len(rows)} row(s) to {out} (replaced {replaced}; {total} total)")

    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
    else:
        print(render_table(rows))
        print(render_footnotes(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
