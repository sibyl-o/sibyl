"""``sibyl dispatch batch-report`` — the daily batch the operator merges from.

Proposal 2026-09-09 step 6: *"No auto-merge. You merge from a daily batch:
one paragraph, the verdict."* Automerge is suspended in code
(:data:`sibyl.dispatch.automerge.AUTOMERGE_SUSPENDED`) and off in every unit
(``SIBYL_AUTODEV_AUTOMERGE=0``); with ``SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0``
the worker stops emitting per-PR Telegram taps too, so autodev PRs simply
accumulate on GitHub. This module is the review surface for that pile: one
row per open autodev PR, and a verdict the tool COMPUTES but never ACTS on.

Per PR: number, title, age, ``classify_diff`` over the COMPLETE changed-file
list (the deterministic path classifier — never judgment), CI state from
``gh pr checks``, whether the in-loop panel review (``pr_review.py``) left a
passing attestation on the CURRENT head sha, and the queue row's pilot
``class`` / ``source`` when the PR maps back to a dispatch task.

The verdict is ``merge`` ONLY IF every leg holds — safe paths ∧ CI green ∧
a posted, consistent, head-bound, APPROVE panel attestation — otherwise
``hold`` with every failing leg named. **This tool never merges, readies,
comments on, or closes anything.** ``--post`` sends the text rendering to
the operator's Telegram through the existing :class:`TelegramTransport`;
that is the only side effect it has.

Everything that touches GitHub goes through the injectable ``gh_runner``
(the ``automerge.GhRunner`` shape), so the whole report is unit-testable
offline; the queue lookup is a plain list the caller passes in.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.dispatch.automerge import SAFE, GhRunner, classify_diff
from sibyl.dispatch.draft_sweep import DISPATCH_HEAD_PREFIX, _full_changed_files, _hours_since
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

DEFAULT_SINCE_HOURS = 24.0
VERDICT_MERGE = "merge"
VERDICT_HOLD = "hold"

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
        }


@dataclass
class BatchReport:
    generated_at: datetime
    since_hours: float
    rows: list[ReportRow] = field(default_factory=list)
    # Open autodev PRs with no activity inside the window — still listed by
    # number so nothing open is ever invisible (the draft-rot lesson).
    older: list[int] = field(default_factory=list)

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


def panel_state(comment_bodies: list[str] | None, head_sha: str) -> str:
    """Did the in-loop panel leave a PASSING attestation for THIS head?

    ``None`` (comments unreadable) or a full 100-comment page (marker may be
    off-page) → ``unknown`` — never read as posted. The newest marker wins.
    A marker is a pass only when ``status=posted``, ``consistent=1``, its
    ``sha`` is a prefix of the current head, and ``verdict=approve``.
    """
    if comment_bodies is None or len(comment_bodies) >= 100:
        return PANEL_UNKNOWN
    marker: dict[str, str] | None = None
    for body in comment_bodies:
        parsed = parse_review_marker(body)
        if parsed is not None:
            marker = parsed
    if marker is None:
        return PANEL_ABSENT
    status = marker.get("status")
    if status is None:
        return "degraded:legacy_marker"
    if status != "posted":
        return f"degraded:{status}"
    if marker.get("consistent") != "1":
        return PANEL_INCONSISTENT
    sha = marker.get("sha", "unknown")
    if sha == "unknown" or not head_sha or not head_sha.startswith(sha):
        return PANEL_STALE
    verdict = marker.get("verdict", "unparseable")
    if verdict != "approve":
        return f"not_approved:{verdict}"
    return PANEL_POSTED


def decide(classification: str, ci: str, panel: str) -> tuple[str, str]:
    """The verdict truth table. ``merge`` iff safe ∧ green ∧ posted; every
    other combination is ``hold`` with EACH failing leg named."""
    reasons: list[str] = []
    if classification != SAFE:
        reasons.append(f"paths:{classification}")
    if ci != CI_GREEN:
        reasons.append(f"ci:{ci}")
    if panel != PANEL_POSTED:
        reasons.append(f"panel:{panel}")
    if reasons:
        return VERDICT_HOLD, "; ".join(reasons)
    return VERDICT_MERGE, "safe paths; CI green; panel approved on this head"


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


def list_open_autodev_prs(gh_runner: GhRunner) -> list[OpenPR] | None:
    """All open PRs that :func:`is_autodev_pr`. ``None`` = gh failed."""
    payload = _gh_json(
        gh_runner,
        [
            "pr",
            "list",
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,title,headRefName,url,createdAt,updatedAt,headRefOid,labels",
        ],
    )
    if not isinstance(payload, list):
        return None
    if len(payload) >= 100:
        logger.warning("batch-report: pr list returned 100 rows — results may be truncated")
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
    return prs


def _comment_bodies(gh_runner: GhRunner, number: int) -> list[str] | None:
    payload = _gh_json(gh_runner, ["pr", "view", str(number), "--json", "comments"])
    if not isinstance(payload, dict):
        return None
    comments = payload.get("comments") or []
    return [str(c.get("body") or "") for c in comments if isinstance(c, dict)]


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
    prs = list_open_autodev_prs(gh_runner)
    if prs is None:
        return None
    task_map = tasks_by_pr_number(tasks) if tasks is not None else {}
    report = BatchReport(generated_at=now, since_hours=since_hours)
    for pr in sorted(prs, key=lambda p: p.number):
        if since_hours > 0:
            quiet = _hours_since(pr.updated_at, now=now)
            # None (unparseable) stays IN the window — visible, not dropped.
            if quiet is not None and quiet > since_hours:
                report.older.append(pr.number)
                continue
        files = _full_changed_files(gh_runner, pr.number)
        classification = "unknown" if files is None else classify_diff(files)
        ci = ci_state(_pr_checks(gh_runner, str(pr.number)))
        panel = panel_state(_comment_bodies(gh_runner, pr.number), pr.head_sha)
        verdict, reason = decide(classification, ci, panel)
        task = task_map.get(pr.number)
        payload = (task.payload if task and isinstance(task.payload, dict) else {}) or {}
        report.rows.append(
            ReportRow(
                number=pr.number,
                title=pr.title,
                url=pr.url,
                age_hours=_hours_since(pr.created_at, now=now),
                classification=classification,
                ci=ci,
                panel=panel,
                dispatch_id=task.dispatch_id if task else None,
                task_class=str(payload["class"]) if payload.get("class") else None,
                task_source=str(payload["source"]) if payload.get("source") else None,
                verdict=verdict,
                reason=reason,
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
    window = f"window {report.since_hours:g}h" if report.since_hours > 0 else "all open"
    return (
        f"autodev batch — {report.generated_at.strftime('%Y-%m-%d %H:%M UTC')} · {window} · "
        f"{len(report.rows)} PR(s): {report.n_merge} merge / {report.n_hold} hold"
    )


_FOOTER = (
    "This report never merges. Read the PR, then `gh pr merge <n> --squash` yourself; "
    "`hold` names every failing leg."
)


def render_markdown(report: BatchReport) -> str:
    lines = [f"## {_header(report)}", ""]
    if report.rows:
        lines += [
            "| PR | title | age | paths | CI | panel | task | verdict |",
            "|---:|---|---:|---|---|---|---|---|",
        ]
        for r in report.rows:
            lines.append(
                f"| #{r.number} | {_cell(r.title)} | {_age(r.age_hours)} | {r.classification} "
                f"| {r.ci} | {r.panel} | {_cell(_task_cell(r))} | **{r.verdict}** |"
            )
        lines.append("")
        for r in report.rows:
            tail = "" if r.verdict == VERDICT_MERGE else f": {r.reason}"
            lines.append(f"- #{r.number} verdict: {r.verdict}{tail}")
    else:
        lines.append("_No open autodev PRs in the window._")
    if report.older:
        lines += [
            "",
            "Older open autodev PR(s) with no activity in the window — still yours to decide: "
            + ", ".join(f"#{n}" for n in report.older),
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
        lines.append("No open autodev PRs in the window.")
    if report.older:
        lines += ["", "Older, no activity in window: " + ", ".join(f"#{n}" for n in report.older)]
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
    "VERDICT_HOLD",
    "VERDICT_MERGE",
    "BatchReport",
    "OpenPR",
    "ReportRow",
    "build_report",
    "ci_state",
    "decide",
    "default_transport",
    "is_autodev_pr",
    "list_open_autodev_prs",
    "panel_state",
    "parse_review_marker",
    "post_report",
    "render_markdown",
    "render_text",
    "tasks_by_pr_number",
]
