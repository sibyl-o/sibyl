"""``sibyl dispatch batch-report`` — the daily batch the operator merges from.

Proposal 2026-09-09 step 6: *"No auto-merge. You merge from a daily batch:
one paragraph, the verdict."* Automerge is suspended in code
(:data:`sibyl.dispatch.automerge.AUTOMERGE_SUSPENDED`) and off in every unit
(``SIBYL_AUTODEV_AUTOMERGE=0``); with ``SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0``
(set in ``deploy/env/dispatch-pilot.env``, the pilot's flip channel) the
worker stops emitting per-PR Telegram taps too, so autodev PRs simply
accumulate on GitHub. This module is the review surface for that pile: one
row per open autodev PR, and a verdict the tool COMPUTES but never ACTS on.

Per PR: number, title, age, ``classify_diff`` over the COMPLETE changed-path
list (the deterministic path classifier — never judgment), CI state from
``gh pr checks``, whether a panel record vouches for the CURRENT head sha,
and the queue row's pilot ``class`` / ``source`` when the PR maps back to a
dispatch task.

EVERY open autodev PR is evaluated in full (panel R8). ``--since-hours``
only annotates which ones have been active recently; an older PR is not
reduced to a bare number, because "hold" on an unevaluated PR and "hold" on
an evaluated one are different facts and the operator cannot tell them
apart. The listing itself is paginated to exhaustion (R7); if it cannot be
proven exhaustive the whole report is marked ``truncated`` and EVERY verdict
becomes ``hold(list:truncated)`` — a report that silently omitted a PR would
be worse than one that says it might have.

The verdict is ``merge`` ONLY IF every leg holds — safe paths ∧ CI green ∧
a head-bound panel record from an allowlisted author — otherwise ``hold``
with every failing leg named. **This tool never merges, readies, comments
on, or closes anything.** ``--post`` sends the text rendering to the
operator's Telegram through the existing :class:`TelegramTransport`; that is
the only side effect it has.

Everything that touches GitHub goes through the injectable ``gh_runner``
(the ``automerge.GhRunner`` shape), so the whole report is unit-testable
offline; the queue lookup is a plain list the caller passes in.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.dispatch.automerge import SAFE, GhRunner, classify_diff
from sibyl.dispatch.draft_sweep import DISPATCH_HEAD_PREFIX, full_changed_files, hours_since
from sibyl.dispatch.queue import DispatchTask
from sibyl.dispatch.reconcile import Check, _gh_json, _pr_checks

logger = logging.getLogger(__name__)

# The two discriminators the worker leaves on its PRs. The branch is the
# reliable one: ``worker._execute`` tags the worktree ``dispatch-<id>`` with a
# NUMERIC dispatch id, so ``new-claude-session.sh`` names the branch
# ``claude/dispatch-<id>-<date>``. The bare ``claude/dispatch-`` prefix
# (``draft_sweep.DISPATCH_HEAD_PREFIX``) is too loose for a report that
# recommends merges — a human branch such as ``claude/dispatch-pilot-…``
# matches it — so the id digits are required here. The ``auto-dev`` label is
# what ``worker._open_pr`` passes to ``gh pr create``, but a PR the agent's
# own claude turn opened first (adopted via ``_existing_pr_url``) carries no
# label. Either marks a PR as autodev.
AUTODEV_HEAD_PREFIX = DISPATCH_HEAD_PREFIX
AUTODEV_HEAD_RE = re.compile(rf"^{re.escape(DISPATCH_HEAD_PREFIX)}\d+-")
AUTODEV_LABEL = "auto-dev"

# The attestation marker ``pr_review._severity_marker`` writes (schema v2):
# ``<!-- review: v=2 status=posted verdict=approve consistent=1 sha=<12> … -->``
REVIEW_MARKER_RE = re.compile(r"<!--\s*review:\s*(?P<fields>[^>]*?)\s*-->")

# The panel RECORD contract (#2169): a comment body line, on its own line,
# naming the FULL head sha it vouches for. Matched with EQUALITY, never a
# prefix — ``head_sha.startswith(sha)`` is True for a bare ``sha=``, so the
# old prefix test let an empty field vouch for every commit that ever exists.
PANEL_VERDICT_RE = re.compile(
    r"^PANEL-VERDICT:[ \t]*MERGEABLE[ \t]+head=([0-9a-fA-F]{40})[ \t]*$", re.M
)
# Shortest ``sha=`` the in-loop marker may carry and still bind a commit.
# ``worker._maybe_review_pr`` truncates to 12; anything shorter (or non-hex,
# or the literal ``unknown``) binds nothing and reads STALE.
MIN_MARKER_SHA_LEN = 12
_HEX_RE = re.compile(r"^[0-9a-f]+$")

# Comment authors whose panel record counts. A record is an ATTESTATION, and
# an attestation anyone can write is not one — any drive-by commenter could
# paste the contract line and flip a row to `merge`. Comma list, case
# insensitive; unset falls back to the authenticated gh account (the repo
# owner), resolved once per report. Unresolvable ⇒ EMPTY ⇒ nothing is
# trusted ⇒ every row holds. Fail-closed in the direction that never merges.
#
# ONE name for ONE allowlist: the same variable the merge predicate reads
# (``scripts/_claude_action_predicates.PANEL_AUTHORS_ENV``) and the same one
# ``docs/CI_GATES.md`` tells the operator to set. This module shipped reading
# ``SIBYL_PANEL_RECORD_AUTHORS`` (#2173) while the predicate and the contract
# document used ``SIBYL_PANEL_AUTHORS`` (#2169), so an operator following the
# contract set one name and left this reader unset — and an unset reader does
# not announce itself, it just falls through to the ``gh`` account below. The
# allowlist the operator actually configured was discarded: a record from the
# operator's OWN gh login still passed (which is why this went unnoticed),
# while a record from any OTHER login they had named — a bot, a second
# reviewer account — read ``untrusted_author`` and held forever. NOT
# ``absent``: see :func:`panel_state`, where absent means nobody posted a
# record at all. The value is parsed identically by both readers (comma
# split, strip, lowercase, empty parts dropped); only the UNSET default
# differs, deliberately: the predicate refuses every record, this report
# falls back to the authenticated gh account.
PANEL_AUTHORS_ENV = "SIBYL_PANEL_AUTHORS"

# `gh pr list --limit N` pages internally up to N. A full page cannot be
# proven exhaustive, so it is reported as truncated rather than believed.
PR_LIST_LIMIT = 1000

DEFAULT_SINCE_HOURS = 24.0
VERDICT_MERGE = "merge"
VERDICT_HOLD = "hold"
# Leg name in a hold reason when the PR listing could not be proven complete.
REASON_LIST_TRUNCATED = "list:truncated"

# CI states (``ci_state``). Only GREEN can contribute to a merge verdict.
CI_GREEN = "green"
CI_RED = "red"
CI_PENDING = "pending"
CI_NONE = "none"
CI_UNKNOWN = "unknown"
CI_INDETERMINATE = "indeterminate"

# Panel states (``panel_state``). Only POSTED can contribute to a merge verdict.
PANEL_POSTED = "posted"
PANEL_ABSENT = "absent"
PANEL_STALE = "stale"
PANEL_INCONSISTENT = "inconsistent"
PANEL_UNKNOWN = "unknown"
# A panel record exists but nobody on the allowlist wrote it.
PANEL_UNTRUSTED = "untrusted_author"

_PR_NUMBER_RE = re.compile(r"/pull/(\d+)")
_TITLE_MAX = 60


@dataclass(frozen=True)
class OpenPR:
    number: int
    title: str
    head: str
    url: str
    created_at: str
    updated_at: str
    head_sha: str
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class PRComment:
    """One PR comment, with the login that wrote it (the R11 author gate)."""

    author: str
    body: str


@dataclass(frozen=True)
class PRListing:
    """The open-autodev listing plus whether it could be proven exhaustive."""

    prs: list[OpenPR]
    truncated: bool = False


@dataclass
class ReportRow:
    number: int
    title: str
    url: str
    age_hours: float | None
    classification: str  # safe | needs_human | unknown
    ci: str
    panel: str
    dispatch_id: int | None
    task_class: str | None
    task_source: str | None
    verdict: str
    reason: str
    # Activity inside ``since_hours``. Annotation ONLY — every open PR is
    # evaluated in full regardless (panel R8).
    new_since: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "age_hours": None if self.age_hours is None else round(self.age_hours, 1),
            "classification": self.classification,
            "ci": self.ci,
            "panel": self.panel,
            "dispatch_id": self.dispatch_id,
            "task_class": self.task_class,
            "task_source": self.task_source,
            "verdict": self.verdict,
            "reason": self.reason,
            "new_since": self.new_since,
        }


@dataclass
class BatchReport:
    generated_at: datetime
    since_hours: float
    rows: list[ReportRow] = field(default_factory=list)
    # Open autodev PRs with no activity inside the window. They are FULLY
    # evaluated and appear in ``rows`` like every other PR (panel R8); this
    # list is the "not new since" annotation, nothing more.
    older: list[int] = field(default_factory=list)
    # The `gh pr list` page was full, so the listing cannot be proven
    # exhaustive: every verdict is forced to hold (panel R7).
    truncated: bool = False

    @property
    def n_merge(self) -> int:
        return sum(1 for r in self.rows if r.verdict == VERDICT_MERGE)

    @property
    def n_hold(self) -> int:
        return sum(1 for r in self.rows if r.verdict == VERDICT_HOLD)

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "since_hours": self.since_hours,
            "truncated": self.truncated,
            "n_merge": self.n_merge,
            "n_hold": self.n_hold,
            "rows": [r.as_dict() for r in self.rows],
            "older": list(self.older),
            "merges_performed": 0,  # by construction — this tool never merges
        }


# ---------------------------------------------------------------------------
# Pure pieces
# ---------------------------------------------------------------------------


def is_autodev_pr(head: str, labels: Iterable[str]) -> bool:
    """``claude/dispatch-<numeric id>-…`` head OR the worker's label."""
    return bool(AUTODEV_HEAD_RE.match(head)) or AUTODEV_LABEL in set(labels)


def ci_state(checks: list[Check] | None) -> str:
    """Collapse ``gh pr checks`` into one word, fail-closed like
    :func:`sibyl.dispatch.reconcile.decide`: only "every check pass/skipping
    AND at least one real pass" is GREEN."""
    if checks is None:
        return CI_UNKNOWN
    if not checks:
        return CI_NONE
    if any(c.is_fail for c in checks):
        return CI_RED
    if any(c.is_pending for c in checks):
        return CI_PENDING
    if all(c.is_ok for c in checks) and any(c.is_pass for c in checks):
        return CI_GREEN
    return CI_INDETERMINATE


def parse_review_marker(body: str) -> dict[str, str] | None:
    """Fields of the LAST ``<!-- review: … -->`` marker in ``body``, or None."""
    matches = REVIEW_MARKER_RE.findall(body or "")
    if not matches:
        return None
    fields: dict[str, str] = {}
    for token in matches[-1].split():
        if "=" in token:
            k, _, v = token.partition("=")
            fields[k.strip()] = v.strip()
    return fields


def parse_panel_record(body: str) -> str | None:
    """The full head sha of the LAST ``PANEL-VERDICT: MERGEABLE head=<sha>``
    line in ``body`` (lowercased), or ``None``. The regex demands exactly 40
    hex characters on their own line, so a truncated or empty sha does not
    parse at all — there is nothing left for an equality test to be lenient
    about."""
    matches = PANEL_VERDICT_RE.findall(body or "")
    return matches[-1].lower() if matches else None


def record_authors(gh_runner: GhRunner | None = None) -> frozenset[str]:
    """Logins whose panel record counts, lowercased.

    ``SIBYL_PANEL_AUTHORS`` (comma list) wins — the SAME variable the merge
    predicate reads, parsed the same way: split on ``,``, strip surrounding
    whitespace, lowercase, drop empty parts. Unset falls back to the
    authenticated gh account — on this fleet the repo owner, i.e. the person
    whose merge is the authorization anyway. If neither resolves the set is
    EMPTY, which makes every panel record untrusted and every row hold: the
    failure mode of an unreadable allowlist must never be "trust everyone".

    **The fallback assumes records are posted as the ``gh``-authenticated
    account** (panel round 2, O5). ``gh api user`` answers "who am I", not
    "who writes records", and the two coincide only because the operator
    posts records by hand and the in-loop reviewer (``pr_review.py``, off by
    default) shells the same ``gh``. If a record is ever posted under a bot
    login — a GitHub App token, ``github-actions[bot]``, a PAT belonging to a
    service account — the fallback set will not contain it and EVERY marker
    from it reads ``untrusted_author``. That is fail-closed and
    distinguishable from ``absent``, so it holds rather than merges, but the
    fix is to name the bot explicitly in ``SIBYL_PANEL_AUTHORS``, not
    to widen the fallback.
    """
    raw = os.environ.get(PANEL_AUTHORS_ENV)
    if raw is not None:
        return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
    if gh_runner is None:
        return frozenset()
    try:
        code, out, _err = gh_runner(["api", "user", "--jq", ".login"])
    except Exception:  # noqa: BLE001 — an unreachable gh must hold, not raise
        logger.warning("batch-report: gh api user failed — no trusted panel-record author")
        return frozenset()
    login = out.strip().lower()
    if code != 0 or not login:
        logger.warning("batch-report: could not resolve the gh account for the author allowlist")
        return frozenset()
    return frozenset({login})


def panel_state(comments: list[PRComment] | None, head_sha: str, *, authors: frozenset[str]) -> str:
    """Does a panel record from an ALLOWLISTED author vouch for THIS head?

    ``None`` (comments unreadable) or a full 100-comment page (the record may
    be off-page) → ``unknown``; never read as posted.

    Two accepted record shapes, both author-gated (panel R11):

    1. The ``PANEL-VERDICT: MERGEABLE head=<40-char sha>`` contract line —
       compared to the head sha by EQUALITY. This is how a human posts a
       record (the in-loop reviewer is off by default).
    2. The in-loop ``<!-- review: … -->`` marker, which passes only when
       ``status=posted``, ``consistent=1``, ``verdict=approve`` and its
       ``sha`` is a hex prefix of at least :data:`MIN_MARKER_SHA_LEN` chars
       of the current head. The old code accepted ANY prefix, and
       ``"abc".startswith("")`` is True — a marker whose sha field was empty
       or ``unknown`` vouched for every commit.

    **The NEWEST trusted comment decides, across both shapes** (panel round
    2, S3). The docstring already claimed "newest wins" and the code did not
    do it: any record line, however old, short-circuited before the marker
    was ever consulted. So once a single ``PANEL-VERDICT`` line existed on a
    PR, a later push made it ``stale`` and NOTHING — not even a fresh,
    valid, allowlisted in-loop marker on the current head — could clear that
    PR again; the operator saw a bare ``panel:stale`` with no way to act on
    it. The direction is safe (it only ever held) but it made the
    ``SIBYL_AUTODEV_PR_REVIEW=1`` path unusable on any PR a human had ever
    vouched for. Within ONE comment carrying both shapes the record wins: it
    is the explicit contract line, deliberately written.

    A record written by anyone outside the allowlist yields
    ``untrusted_author``, not ``absent``: "nobody reviewed this" and
    "somebody who is not a reviewer said it was fine" are different facts.
    """
    if comments is None or len(comments) >= 100:
        return PANEL_UNKNOWN
    head = (head_sha or "").strip().lower()
    # ("record", <sha>) | ("marker", <fields>) — whichever the newest trusted
    # comment carried. `comments` arrives in posting order from `gh pr view`.
    latest: tuple[str, Any] | None = None
    saw_untrusted = False
    for comment in comments:
        body = comment.body or ""
        parsed_record = parse_panel_record(body)
        parsed_marker = parse_review_marker(body)
        if parsed_record is None and parsed_marker is None:
            continue
        if comment.author.strip().lower() not in authors:
            saw_untrusted = True
            continue
        if parsed_record is not None:
            latest = ("record", parsed_record)
        else:
            latest = ("marker", parsed_marker)
    if latest is None:
        return PANEL_UNTRUSTED if saw_untrusted else PANEL_ABSENT
    kind, value = latest
    if kind == "record":
        record_sha: str = value
        if not head or record_sha != head:
            return PANEL_STALE
        return PANEL_POSTED
    marker: dict[str, str] = value
    status = marker.get("status")
    if status is None:
        return "degraded:legacy_marker"
    if status != "posted":
        return f"degraded:{status}"
    if marker.get("consistent") != "1":
        return PANEL_INCONSISTENT
    sha = marker.get("sha", "unknown").strip().lower()
    if (
        len(sha) < MIN_MARKER_SHA_LEN
        or not _HEX_RE.match(sha)
        or not head
        or not head.startswith(sha)
    ):
        return PANEL_STALE
    verdict = marker.get("verdict", "unparseable")
    if verdict != "approve":
        return f"not_approved:{verdict}"
    return PANEL_POSTED


def decide(
    classification: str, ci: str, panel: str, *, list_truncated: bool = False
) -> tuple[str, str]:
    """The verdict truth table. ``merge`` iff safe ∧ green ∧ posted ∧ a
    provably complete PR listing; every other combination is ``hold`` with
    EACH failing leg named."""
    reasons: list[str] = []
    if list_truncated:
        reasons.append(REASON_LIST_TRUNCATED)
    if classification != SAFE:
        reasons.append(f"paths:{classification}")
    if ci != CI_GREEN:
        reasons.append(f"ci:{ci}")
    if panel != PANEL_POSTED:
        reasons.append(f"panel:{panel}")
    if reasons:
        return VERDICT_HOLD, "; ".join(reasons)
    return VERDICT_MERGE, "safe paths; CI green; panel record on this head"


def tasks_by_pr_number(tasks: Iterable[DispatchTask]) -> dict[int, DispatchTask]:
    """Map PR number → the dispatch task that recorded that ``pr_url``.
    Keyed on the NUMBER (not the URL string) so an ssh/https/trailing-slash
    variant cannot break the join. Newest task wins on a collision."""
    out: dict[int, DispatchTask] = {}
    for t in sorted(tasks, key=lambda t: t.dispatch_id):
        m = _PR_NUMBER_RE.search(t.pr_url or "")
        if m:
            out[int(m.group(1))] = t
    return out


# ---------------------------------------------------------------------------
# gh I/O (thin)
# ---------------------------------------------------------------------------


def list_open_autodev_prs(gh_runner: GhRunner) -> PRListing | None:
    """All open PRs that :func:`is_autodev_pr`. ``None`` = gh failed.

    ``gh pr list --limit N`` walks GitHub's pages internally up to ``N``, so
    :data:`PR_LIST_LIMIT` is the exhaustion budget, not a page size. A FULL
    page is not proof of exhaustion, so it sets ``truncated`` — which forces
    every verdict to hold (panel R7). The old ``--limit 100`` plus a WARNING
    log left the module comment "nothing open is ever invisible" false in the
    one place it mattered: the report itself still read complete.
    """
    payload = _gh_json(
        gh_runner,
        [
            "pr",
            "list",
            "--state",
            "open",
            "--limit",
            str(PR_LIST_LIMIT),
            "--json",
            "number,title,headRefName,url,createdAt,updatedAt,headRefOid,labels",
        ],
    )
    if not isinstance(payload, list):
        return None
    truncated = len(payload) >= PR_LIST_LIMIT
    if truncated:
        logger.warning(
            "batch-report: pr list returned the full %d-row budget — the listing cannot be "
            "proven exhaustive; every verdict holds",
            PR_LIST_LIMIT,
        )
    prs: list[OpenPR] = []
    for item in payload:
        if not isinstance(item, dict) or not isinstance(item.get("number"), int):
            continue
        head = str(item.get("headRefName") or "")
        labels = tuple(
            str(lbl.get("name"))
            for lbl in (item.get("labels") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        )
        if not is_autodev_pr(head, labels):
            continue
        prs.append(
            OpenPR(
                number=int(item["number"]),
                title=str(item.get("title") or ""),
                head=head,
                url=str(item.get("url") or ""),
                created_at=str(item.get("createdAt") or ""),
                updated_at=str(item.get("updatedAt") or ""),
                head_sha=str(item.get("headRefOid") or ""),
                labels=labels,
            )
        )
    return PRListing(prs=prs, truncated=truncated)


def pr_comments(gh_runner: GhRunner, number: int) -> list[PRComment] | None:
    """Comment bodies WITH their author logins (the R11 allowlist needs both)."""
    payload = _gh_json(gh_runner, ["pr", "view", str(number), "--json", "comments"])
    if not isinstance(payload, dict):
        return None
    raw = payload.get("comments") or []
    out: list[PRComment] = []
    for c in raw:
        if not isinstance(c, dict):
            continue
        author = c.get("author")
        login = str(author.get("login") or "") if isinstance(author, dict) else ""
        out.append(PRComment(author=login, body=str(c.get("body") or "")))
    return out


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def build_report(
    *,
    gh_runner: GhRunner,
    tasks: Iterable[DispatchTask] | None,
    now: datetime | None = None,
    since_hours: float = DEFAULT_SINCE_HOURS,
) -> BatchReport | None:
    """Assemble the batch. ``None`` = the PR listing itself failed (the CLI
    exits non-zero; a report that silently showed zero PRs would be worse
    than no report). Per-PR gh hiccups degrade that ROW to unknown/hold."""
    now = now or datetime.now(UTC)
    listing = list_open_autodev_prs(gh_runner)
    if listing is None:
        return None
    task_map = tasks_by_pr_number(tasks) if tasks is not None else {}
    authors = record_authors(gh_runner)
    report = BatchReport(generated_at=now, since_hours=since_hours, truncated=listing.truncated)
    for pr in sorted(listing.prs, key=lambda p: p.number):
        # Every open autodev PR is evaluated in full (panel R8). The window
        # only decides whether the row is flagged "new since"; it never
        # decides whether the row was looked at.
        new_since = True
        if since_hours > 0:
            quiet = hours_since(pr.updated_at, now=now)
            # None (unparseable) counts as recent — visible, never demoted.
            if quiet is not None and quiet > since_hours:
                new_since = False
                report.older.append(pr.number)
        files = full_changed_files(gh_runner, pr.number)
        classification = "unknown" if files is None else classify_diff(files)
        ci = ci_state(_pr_checks(gh_runner, str(pr.number)))
        panel = panel_state(pr_comments(gh_runner, pr.number), pr.head_sha, authors=authors)
        verdict, reason = decide(classification, ci, panel, list_truncated=listing.truncated)
        task = task_map.get(pr.number)
        payload = (task.payload if task and isinstance(task.payload, dict) else {}) or {}
        report.rows.append(
            ReportRow(
                number=pr.number,
                title=pr.title,
                url=pr.url,
                age_hours=hours_since(pr.created_at, now=now),
                classification=classification,
                ci=ci,
                panel=panel,
                dispatch_id=task.dispatch_id if task else None,
                task_class=str(payload["class"]) if payload.get("class") else None,
                task_source=str(payload["source"]) if payload.get("source") else None,
                verdict=verdict,
                reason=reason,
                new_since=new_since,
            )
        )
    return report


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _age(hours: float | None) -> str:
    if hours is None:
        return "?"
    return f"{hours / 24:.1f}d" if hours >= 48 else f"{hours:.0f}h"


def _plain(s: str) -> str:
    s = s.replace("\n", " ").strip()
    return s if len(s) <= _TITLE_MAX else s[: _TITLE_MAX - 1] + "…"


def _cell(s: str) -> str:
    """Markdown table cell: pipes escaped so a title cannot break the row."""
    return _plain(s).replace("|", "\\|")


def _task_cell(row: ReportRow) -> str:
    if row.dispatch_id is None:
        return "—"
    bits = [f"d{row.dispatch_id}"]
    if row.task_class:
        bits.append(row.task_class)
    if row.task_source:
        bits.append(row.task_source)
    return " · ".join(bits)


def _header(report: BatchReport) -> str:
    window = f"new-since {report.since_hours:g}h" if report.since_hours > 0 else "no window"
    trunc = " · ⚠️ truncated=true (listing not provably complete — every verdict holds)"
    return (
        f"autodev batch — {report.generated_at.strftime('%Y-%m-%d %H:%M UTC')} · {window} · "
        f"{len(report.rows)} PR(s): {report.n_merge} merge / {report.n_hold} hold"
        f"{trunc if report.truncated else ''}"
    )


_FOOTER = (
    "This report never merges. Read the PR, then `gh pr merge <n> --squash` yourself; "
    "`hold` names every failing leg."
)


def render_markdown(report: BatchReport) -> str:
    lines = [f"## {_header(report)}", ""]
    if report.rows:
        lines += [
            "| PR | title | age | new | paths | CI | panel | task | verdict |",
            "|---:|---|---:|:-:|---|---|---|---|---|",
        ]
        for r in report.rows:
            lines.append(
                f"| #{r.number} | {_cell(r.title)} | {_age(r.age_hours)} "
                f"| {'·' if r.new_since else ' '} | {r.classification} "
                f"| {r.ci} | {r.panel} | {_cell(_task_cell(r))} | **{r.verdict}** |"
            )
        lines.append("")
        for r in report.rows:
            tail = "" if r.verdict == VERDICT_MERGE else f": {r.reason}"
            lines.append(f"- #{r.number} verdict: {r.verdict}{tail}")
    else:
        lines.append("_No open autodev PRs._")
    if report.older:
        lines += [
            "",
            "Evaluated above but with no activity in the last "
            f"{report.since_hours:g}h: " + ", ".join(f"#{n}" for n in report.older),
        ]
    lines += ["", _FOOTER, ""]
    return "\n".join(lines)


def render_text(report: BatchReport) -> str:
    """Plain-text rendering for Telegram (``parse_mode=None`` — no tables)."""
    lines = [_header(report), ""]
    if report.rows:
        for r in report.rows:
            tail = "" if r.verdict == VERDICT_MERGE else f" — {r.reason}"
            lines.append(
                f"#{r.number} {r.verdict.upper()}{tail}\n"
                f"   {_plain(r.title)} · {_age(r.age_hours)} · {_task_cell(r)}\n"
                f"   {r.url}"
            )
    else:
        lines.append("No open autodev PRs.")
    if report.older:
        lines += [
            "",
            f"No activity in the last {report.since_hours:g}h (still evaluated above): "
            + ", ".join(f"#{n}" for n in report.older),
        ]
    lines += ["", _FOOTER]
    return "\n".join(lines)


def default_transport() -> Any:
    """The operator's Telegram, via the verdict-shepherd transport (plain
    text, length-capped, never raises). One channel — no new one added."""
    from sibyl.monitoring.verdict_transport import TelegramTransport

    return TelegramTransport(prefix="🗂 autodev batch")


def post_report(report: BatchReport, *, transport: Any | None = None) -> bool:
    """Send the text rendering. Returns the transport's confirmed-send bool."""
    transport = transport or default_transport()
    headline = f"{len(report.rows)} PR(s): {report.n_merge} merge / {report.n_hold} hold"
    return bool(transport.send(headline, render_text(report)))


__all__ = [
    "AUTODEV_HEAD_PREFIX",
    "AUTODEV_LABEL",
    "DEFAULT_SINCE_HOURS",
    "MIN_MARKER_SHA_LEN",
    "PANEL_AUTHORS_ENV",
    "PANEL_VERDICT_RE",
    "PR_LIST_LIMIT",
    "REASON_LIST_TRUNCATED",
    "VERDICT_HOLD",
    "VERDICT_MERGE",
    "BatchReport",
    "OpenPR",
    "PRComment",
    "PRListing",
    "ReportRow",
    "build_report",
    "ci_state",
    "decide",
    "default_transport",
    "is_autodev_pr",
    "list_open_autodev_prs",
    "panel_state",
    "parse_panel_record",
    "parse_review_marker",
    "post_report",
    "pr_comments",
    "record_authors",
    "render_markdown",
    "render_text",
    "tasks_by_pr_number",
]
