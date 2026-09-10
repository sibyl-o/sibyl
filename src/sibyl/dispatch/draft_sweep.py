"""Stale dispatch-draft escalation sweep (observe-and-escalate, never actuate).

The dispatch loop opens DRAFT PRs from ops tickets (``claude/dispatch-*``
branches). Drafts are invisible to both merge paths — ``automerge`` and the
idle-time ``reconcile`` act only on ready PRs — so a draft that needs a human
decision has NO aging alarm. The 2026-07-09 tidying audit found the concrete
cost: the same runaway-backtest incident was ticketed twice (OPS #2146 →
#2160) because the first fix (#1204) sat as an unmerged draft for 3 days
while the incident recurred, and the second ticket produced a second,
scope-overlapping draft (#1208).

This sweep closes that gap with two checks over the open dispatch drafts:

* **staleness** — a draft older than ``SIBYL_DRAFT_SWEEP_STALE_HOURS``
  (default 48h) is escalated: WARNING log, one webhook summary event, and
  ONE marker-deduped PR comment (never repeated on later sweeps).
* **scope overlap** — any two open dispatch drafts touching one or more of
  the same files are flagged as likely duplicates (the #1204/#1208 shape:
  the second ticket usually means the first fix never merged).

Actuation is deliberately narrow. Drafts are ``[needs-human]`` handoffs BY
CONSTRUCTION (``worker._open_pr`` adds ``--draft`` only when the local gate is
still red after the fix-iteration budget), so the sweep never blanket-readies
or merges — that would delete the loop's one deliberate human checkpoint. The
single opt-in actuation (``SIBYL_DRAFT_SWEEP_AUTOREADY=1``, default OFF,
mirroring ``SIBYL_AUTODEV_AUTOMERGE``): a STALE draft whose *remote* CI is now
fully green and whose diff classifies safe-path under the existing
default-deny ``automerge.classify_diff`` has outlived its needs-human reason
(the local-gate redness that caused the handoff didn't reproduce on CI) — it
is flipped to ready so the EXISTING reconcile/automerge machinery can merge it
under its own fail-closed gates. The sweep itself still never merges or
closes anything.

Runs as the daily oneshot ``sibyl dispatch sweep-drafts``
(``sibyl-dispatch-draft-sweep.timer``). Fail-soft throughout: any gh error
degrades to a logged skip, never a non-zero exit that flaps the unit.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.dispatch.reconcile import GhRunner, _default_gh_runner, _gh_json

logger = logging.getLogger(__name__)

# Head-branch prefix that identifies the dispatch loop's own PRs.
DISPATCH_HEAD_PREFIX = "claude/dispatch-"

# A draft younger than this is presumed actively worked; older = stale.
DEFAULT_STALE_HOURS = 48.0

# HTML marker embedded in the escalation comment so re-sweeps can detect an
# already-escalated PR and stay silent (one comment per PR, ever).
COMMENT_MARKER = "<!-- sibyl-dispatch-draft-sweep -->"

# Observe-only artifact (gitignored runtime state; see data/ rules).
DEFAULT_ARTIFACT_PATH = Path("data/dispatch_draft_sweep.json")

# ``hours_since`` and ``full_changed_files`` are PUBLIC (panel R17): they are
# imported by ``batch_report`` as part of a real cross-module contract, and a
# leading underscore told every reader — and every refactor — the opposite.
# The underscore names are kept as aliases at the bottom of this module so an
# in-flight branch importing them still works.


def hours_since(ts: str, *, now: datetime) -> float | None:
    """Hours since an ISO timestamp; ``None`` when unparseable.

    Callers choose the fail direction per use: staleness treats ``None`` as
    STALE (an unparseable draft must stay VISIBLE — silently dropping it from
    the sweep would re-create the exact invisibility this module exists to
    fix), while auto-ready treats ``None`` as disqualifying (never actuate on
    evidence you could not read).
    """
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return max(0.0, (now - parsed).total_seconds() / 3600.0)


@dataclass(frozen=True)
class DraftPR:
    """One open dispatch draft, as listed from gh."""

    number: int
    title: str
    head: str
    url: str
    created_at: str
    updated_at: str = ""
    files: tuple[str, ...] = field(default_factory=tuple)

    def age_hours(self, *, now: datetime) -> float | None:
        """Hours since the PR was OPENED (rot clock). None = unparseable."""
        return hours_since(self.created_at, now=now)

    def quiet_hours(self, *, now: datetime) -> float | None:
        """Hours since ANY activity (pushes, comments). None = unparseable.

        Gates auto-ready only: a recently-touched draft is being worked (or
        was just escalated — our own comment bumps updatedAt, which gives the
        operator a full quiet window after the escalation before any
        actuation).
        """
        return hours_since(self.updated_at, now=now)


def _stale_hours() -> float:
    raw = os.environ.get("SIBYL_DRAFT_SWEEP_STALE_HOURS", "")
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_STALE_HOURS
    return val if val > 0 else DEFAULT_STALE_HOURS


def list_dispatch_drafts(gh_runner: GhRunner) -> list[DraftPR] | None:
    """All open DRAFT PRs on dispatch-loop branches. None = gh failed."""
    payload = _gh_json(
        gh_runner,
        [
            "pr",
            "list",
            "--state",
            "open",
            "--draft",
            "--limit",
            "100",
            "--json",
            "number,title,headRefName,url,createdAt,updatedAt,files",
        ],
    )
    if not isinstance(payload, list):
        return None
    if len(payload) >= 100:
        # gh caps at --limit; a full page means older drafts may be invisible.
        logger.warning("draft-sweep: pr list returned 100 rows — results may be truncated")
    drafts: list[DraftPR] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        head = str(item.get("headRefName") or "")
        if not head.startswith(DISPATCH_HEAD_PREFIX):
            continue
        files_raw = item.get("files") or []
        files = tuple(
            sorted(str(f.get("path")) for f in files_raw if isinstance(f, dict) and f.get("path"))
        )
        raw_number = item.get("number")
        if not isinstance(raw_number, int):
            continue
        number = raw_number
        drafts.append(
            DraftPR(
                number=number,
                title=str(item.get("title") or ""),
                head=head,
                url=str(item.get("url") or ""),
                created_at=str(item.get("createdAt") or ""),
                updated_at=str(item.get("updatedAt") or ""),
                files=files,
            )
        )
    return drafts


def find_overlaps(drafts: list[DraftPR]) -> list[dict[str, Any]]:
    """Pairwise changed-file intersections among open dispatch drafts.

    Two drafts touching the same file are almost always the same incident
    re-ticketed (the #1204/#1208 shape) — the second ticket exists BECAUSE
    the first fix never merged. Test-only overlap still counts: overlapping
    test files mean overlapping scope.
    """
    overlaps: list[dict[str, Any]] = []
    for i, a in enumerate(drafts):
        for b in drafts[i + 1 :]:
            shared = sorted(set(a.files) & set(b.files))
            if shared:
                overlaps.append({"pr_a": a.number, "pr_b": b.number, "shared_files": shared})
    return overlaps


def _already_escalated(gh_runner: GhRunner, pr_number: int) -> bool:
    """True if our marker comment is already on the PR (or lookup failed).

    Fail-CLOSED for commenting: if we cannot read the comments we assume the
    marker is present rather than risk spamming a comment per sweep.
    """
    payload = _gh_json(
        gh_runner,
        [
            "pr",
            "view",
            str(pr_number),
            "--json",
            "comments",
        ],
    )
    if not isinstance(payload, dict):
        return True
    comments = payload.get("comments") or []
    if len(comments) >= 100:
        # gh's comments connection caps at ~100 without pagination; a full
        # window means the marker could be off-page. Assume escalated rather
        # than risk one duplicate comment per sweep, forever.
        return True
    for c in comments:
        if isinstance(c, dict) and COMMENT_MARKER in str(c.get("body") or ""):
            return True
    return False


def _autoready_enabled() -> bool:
    return os.environ.get("SIBYL_DRAFT_SWEEP_AUTOREADY", "0") == "1"


def _ci_fully_green(gh_runner: GhRunner, pr_number: int) -> bool:
    """Every check pass/skipping AND at least one real pass (reconcile's rule).

    Fail-closed: no check evidence — or any pending/failing check — is False.
    """
    from sibyl.dispatch.reconcile import _pr_checks

    checks = _pr_checks(gh_runner, str(pr_number))
    if not checks:
        return False
    return all(c.is_ok for c in checks) and any(c.is_pass for c in checks)


def full_changed_files(gh_runner: GhRunner, pr_number: int) -> list[str] | None:
    """COMPLETE changed-path list via the paginated REST endpoint.

    ``gh pr list --json files`` truncates the nested file connection (~100),
    so a large PR could hide an unsafe file past the window and read as
    safe-path (panel finding, 2026-07-09). Actuation classifies ONLY this
    paginated list; ``None`` on any failure (caller refuses).

    Emits the UNION of ``filename`` (the destination) and, for a rename, the
    ``previous_filename`` (the source) — panel R2, 2026-09-10. GitHub reports
    a rename as ONE entry whose ``filename`` is the new path, so classifying
    destinations alone reads ``git mv src/sibyl/risk/limits.py docs/x.md`` as
    a safe docs edit: the file that LEFT the risk tree is invisible. The
    default-deny classifier only helps if it is shown both ends of the move.
    """
    code, out, _err = gh_runner(
        [
            "api",
            f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/files",
            "--paginate",
            "--jq",
            ".[] | .filename, (.previous_filename // empty)",
        ]
    )
    if code != 0:
        return None
    seen: dict[str, None] = {}
    for line in out.splitlines():
        path = line.strip()
        if path:
            seen.setdefault(path, None)
    return list(seen)


def _maybe_autoready(
    gh_runner: GhRunner, draft: DraftPR, *, now: datetime, quiet_hours: float
) -> bool:
    """Opt-in: flip a stale, QUIET, remote-green, safe-path draft to ready.

    The draft handoff means "local gate was red"; if remote CI is fully green
    the redness didn't reproduce, and a safe-path diff (default-deny
    classifier) carries no policy weight a human must adjudicate. Readying it
    hands the merge to the EXISTING reconcile/automerge gates — this function
    never merges. Everything else stays escalate-only.

    Every gate here fails CLOSED: unparseable activity timestamp, recent
    activity (someone is working it — including our own escalation comment,
    which grants the operator a full quiet window before actuation), an
    unreadable or truncated file list, non-safe-path, non-green CI.
    """
    from sibyl.dispatch.automerge import SAFE, classify_diff

    quiet = draft.quiet_hours(now=now)
    if quiet is None or quiet < quiet_hours:
        return False
    # Classify the COMPLETE paginated file list, never the (possibly
    # truncated) one from `pr list`.
    full_files = full_changed_files(gh_runner, draft.number)
    if full_files is None:
        return False
    if classify_diff(full_files) != SAFE:
        return False
    if not _ci_fully_green(gh_runner, draft.number):
        return False
    code, _out, err = gh_runner(["pr", "ready", str(draft.number)])
    if code != 0:
        logger.warning("draft-sweep: ready #%d failed: %s", draft.number, err.strip())
        return False
    logger.warning(
        "draft-sweep: AUTO-READIED stale safe-path draft #%d (remote CI green; "
        "merge now governed by reconcile/automerge gates): %s",
        draft.number,
        draft.url,
    )
    return True


def _comment(gh_runner: GhRunner, pr_number: int, body: str) -> bool:
    code, _out, err = gh_runner(["pr", "comment", str(pr_number), "--body", body])
    if code != 0:
        logger.warning("draft-sweep: comment on #%d failed: %s", pr_number, err.strip())
        return False
    return True


def _write_artifact(path: Path, record: dict[str, Any]) -> None:
    """Atomic tmp+rename write of the sweep record. Fail-soft."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / (path.name + ".tmp")
        tmp.write_text(json.dumps(record, indent=2))
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - artifact is best-effort; sweep must not die on disk
        logger.warning("draft-sweep: artifact write failed: %s", path, exc_info=True)


def _notify(message: str, details: dict[str, Any]) -> None:
    """Best-effort webhook summary (one event per sweep, never per PR)."""
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        WebhookNotifier.from_env().notify_sync(
            "dispatch_draft_stale", message, details, severity="warning"
        )
    except Exception:  # noqa: BLE001 - webhook is best-effort; sweep must not die on it
        logger.debug("draft-sweep: webhook unavailable", exc_info=True)


def sweep_drafts(
    *,
    gh_runner: GhRunner | None = None,
    now: datetime | None = None,
    stale_hours: float | None = None,
    comment_enabled: bool | None = None,
    artifact_path: Path | None = None,
) -> dict[str, Any]:
    """One sweep pass. Returns the summary record it also persists/logs.

    Observe-and-escalate only — the operator acts. Fail-soft: a gh failure
    yields ``{"error": ...}`` and exit-0 semantics at the CLI.
    """
    gh_runner = gh_runner or _default_gh_runner()
    now = now or datetime.now(UTC)
    stale_hours = stale_hours if stale_hours is not None else _stale_hours()
    if comment_enabled is None:
        comment_enabled = os.environ.get("SIBYL_DRAFT_SWEEP_COMMENT", "1") != "0"
    artifact_path = artifact_path or DEFAULT_ARTIFACT_PATH

    drafts = list_dispatch_drafts(gh_runner)
    if drafts is None:
        logger.warning("draft-sweep: gh pr list failed — skipping this pass")
        # A persistently-broken sweep is itself rot — make the outage visible
        # instead of a silent daily no-op behind a green oneshot unit.
        _notify("dispatch draft sweep could not list PRs (gh failure)", {})
        return {"error": "gh_list_failed"}

    def _is_stale(d: DraftPR) -> bool:
        a = d.age_hours(now=now)
        # None (unparseable createdAt) fails STALE: the draft stays visible.
        return a is None or a >= stale_hours

    stale = [d for d in drafts if _is_stale(d)]
    overlaps = find_overlaps(drafts)
    overlap_prs = {o["pr_a"] for o in overlaps} | {o["pr_b"] for o in overlaps}

    commented: list[int] = []
    autoreadied: list[int] = []
    autoready_on = _autoready_enabled()
    for d in stale:
        age_h = d.age_hours(now=now)
        age_str = f"{age_h:.0f}h old" if age_h is not None else "UNPARSEABLE createdAt"
        logger.warning(
            "draft-sweep: STALE dispatch draft #%d (%s%s): %s — %s",
            d.number,
            age_str,
            ", OVERLAPS another open draft" if d.number in overlap_prs else "",
            d.title,
            d.url,
        )
        if (
            autoready_on
            and age_h is not None  # never actuate on evidence we couldn't read
            and d.number not in overlap_prs
            and _maybe_autoready(gh_runner, d, now=now, quiet_hours=stale_hours)
        ):
            # No escalation comment for a draft that just left draftdom — the
            # reconcile/automerge gates own it from here.
            autoreadied.append(d.number)
            continue
        if comment_enabled and not _already_escalated(gh_runner, d.number):
            overlap_note = ""
            if d.number in overlap_prs:
                partners = sorted(
                    o["pr_b"] if o["pr_a"] == d.number else o["pr_a"]
                    for o in overlaps
                    if d.number in (o["pr_a"], o["pr_b"])
                )
                overlap_note = (
                    "\n\n⚠️ **Shares changed files** with open dispatch draft(s) "
                    + ", ".join(f"#{p}" for p in partners)
                    + " — check whether this is the same incident re-ticketed "
                    "(it usually is when the first fix never merged)."
                )
            body = (
                f"{COMMENT_MARKER}\n"
                f"**Stale dispatch draft** — {age_str} (threshold "
                f"{stale_hours:.0f}h). Drafts are invisible to automerge and "
                "reconcile; this fix rots while its incident can recur "
                "(the OPS #2146→#2160 pattern). Please review → panel → "
                "merge, or close with a reason." + overlap_note
            )
            if _comment(gh_runner, d.number, body):
                commented.append(d.number)

    def _age_repr(d: DraftPR) -> float | None:
        a = d.age_hours(now=now)
        return round(a, 1) if a is not None else None

    record: dict[str, Any] = {
        "ts": now.isoformat(),
        "stale_hours_threshold": stale_hours,
        "open_dispatch_drafts": [
            {
                "number": d.number,
                "title": d.title,
                "age_hours": _age_repr(d),
                "url": d.url,
            }
            for d in drafts
        ],
        "stale": [d.number for d in stale],
        "overlaps": overlaps,
        "commented": commented,
        "autoreadied": autoreadied,
    }
    _write_artifact(artifact_path, record)

    if stale or overlaps:
        _notify(
            f"{len(stale)} stale dispatch draft(s), {len(overlaps)} scope overlap(s)",
            {
                "stale": [f"#{d.number} ({_age_repr(d)}h) {d.title}" for d in stale],
                "overlaps": [
                    f"#{o['pr_a']}∩#{o['pr_b']}: {len(o['shared_files'])} files" for o in overlaps
                ],
            },
        )
    else:
        logger.info("draft-sweep: %d open dispatch draft(s), none stale, no overlaps", len(drafts))
    return record


# Back-compat aliases for the pre-R17 private names (see the note by
# DEFAULT_ARTIFACT_PATH). New code should import the public names.
_hours_since = hours_since
_full_changed_files = full_changed_files


__all__ = [
    "COMMENT_MARKER",
    "DEFAULT_ARTIFACT_PATH",
    "DEFAULT_STALE_HOURS",
    "DISPATCH_HEAD_PREFIX",
    "DraftPR",
    "find_overlaps",
    "full_changed_files",
    "hours_since",
    "list_dispatch_drafts",
    "sweep_drafts",
]
