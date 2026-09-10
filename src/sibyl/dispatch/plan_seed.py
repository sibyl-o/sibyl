"""``sibyl dispatch seed`` — committed plan file → pilot-classed queue rows.

The proposal (2026-09-09, step 6) requires that autodev input come from
**committed artifacts, not chat**: the master plan as a PR-reviewed file.
This module is that channel. It turns the unchecked ``- [ ]`` task lines of
a plan under ``docs/superpowers/plans/*.md`` or
``.claude/handoff/*/master_plan.md`` into ``dispatch_tasks`` rows, each
stamped with the pilot ``class`` the operator chose on the command line.

Contract
--------
* **Committed only.** The file must be tracked AND identical to ``HEAD``
  (``git diff --quiet HEAD -- <path>``); a dirty or untracked plan is refused
  (exit 2 at the CLI). The queue row records the plan's git BLOB sha at HEAD
  (``source_sha``), so a row is traceable to the exact bytes it came from.
* **Idempotent on** ``(source, source_sha, task_index)``. Re-running seeds
  nothing new. Editing the plan changes its blob sha, so the next run seeds
  fresh rows for the new bytes and CANCELS the still-QUEUED rows of the old
  sha with reason ``plan_superseded`` — a worker never claims a task line
  the reviewed plan no longer contains. Rows already ``claimed``/
  ``in_progress`` are LEFT ALONE and reported as ``in_flight``: a running
  worker has no cancellation channel, so cancelling one only guarantees its
  eventual ``complete()`` raises and orphans the PR it opened.
* **One row per task line.** ``subtask_brief`` = a pointer to the plan +
  the task line + the plan's ``## Global Constraints`` block (if present).
  The worker's claude turn is told where the plan is; the brief does not try
  to inline the whole plan.
* **Pure parse, injected queue.** :func:`parse_plan` and :func:`seed_plan`
  take no global state; git is read through small helpers that tests point
  at a throwaway repository.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from sibyl.dispatch.queue import TERMINAL_STATUSES

logger = logging.getLogger(__name__)

# The pilot's class vocabulary (the values ``SIBYL_AUTODEV_PILOT_CLASSES`` is
# compared against). ``ops`` is stamped by the ops-ticket producer and is
# deliberately NOT seedable here.
PILOT_CLASS_CHOICES = ("docs", "tests", "lint", "code")

# Where a seedable plan may live. Anything else is refused — the seed command
# is the "committed plan" channel, not a general enqueue-from-markdown tool.
PLAN_ROOTS = ("docs/superpowers/plans/",)
PLAN_MASTER_RE = re.compile(r"^\.claude/handoff/[^/]+/master_plan\.md$")

SUPERSEDED_REASON = "plan_superseded"

_TASK_RE = re.compile(r"^\s*[-*]\s+\[ \]\s+(?P<text>.*\S)\s*$")
_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<title>.*\S)\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
GLOBAL_CONSTRAINTS_TITLE = "global constraints"


@dataclass(frozen=True)
class PlanTask:
    """One unchecked task line: its ordinal among unchecked lines, its 1-based
    line number in the file, and the line's text after the checkbox."""

    index: int
    line_no: int
    text: str


@dataclass(frozen=True)
class PlanParse:
    tasks: tuple[PlanTask, ...]
    global_constraints: str | None


def is_plan_path(rel_path: str) -> bool:
    """Is ``rel_path`` (repo-relative, POSIX) an allowed plan location?"""
    p = PurePosixPath(rel_path).as_posix()
    if ".." in PurePosixPath(p).parts:
        return False
    if p.endswith(".md") and any(p.startswith(root) for root in PLAN_ROOTS):
        return True
    return bool(PLAN_MASTER_RE.match(p))


def parse_plan(text: str) -> PlanParse:
    """Extract unchecked task lines + the Global Constraints block.

    Lines inside fenced code blocks are ignored (a plan may quote a
    checklist as an example). A checked ``- [x]`` line is not a task.
    The Global Constraints block runs from its heading to the next heading.
    """
    tasks: list[PlanTask] = []
    constraints: list[str] = []
    saw_constraints = False
    in_fence = False
    in_constraints = False
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if _FENCE_RE.match(raw):
            in_fence = not in_fence
            if in_constraints:
                constraints.append(raw)
            continue
        if in_fence:
            if in_constraints:
                constraints.append(raw)
            continue
        heading = _HEADING_RE.match(raw)
        if heading:
            if in_constraints:
                in_constraints = False
            elif heading.group("title").strip().lower() == GLOBAL_CONSTRAINTS_TITLE:
                in_constraints = True
                saw_constraints = True
                continue
        if in_constraints:
            constraints.append(raw)
        m = _TASK_RE.match(raw)
        if m:
            tasks.append(PlanTask(index=len(tasks), line_no=line_no, text=m.group("text")))
    block = "\n".join(constraints).strip() if saw_constraints else ""
    return PlanParse(tasks=tuple(tasks), global_constraints=block or None)


def build_brief(source: str, task: PlanTask, global_constraints: str | None) -> str:
    """The self-contained ``subtask_brief`` for one task line."""
    parts = [
        f"Plan task {task.index} from the committed plan `{source}` (line {task.line_no}). "
        "Read that file for the surrounding context before starting; implement ONLY this task.",
        "",
        f"Task: {task.text}",
    ]
    if global_constraints:
        parts += ["", "Global Constraints (from the plan):", "", global_constraints]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# git helpers (thin; tests point them at a tmp repo)
# ---------------------------------------------------------------------------


class NotCommittedError(RuntimeError):
    """The plan file is untracked or differs from HEAD — refuse to seed."""


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def repo_root_of(path: Path) -> Path:
    """The git toplevel that contains ``path``."""
    proc = _git(path.parent if path.is_file() else path, "rev-parse", "--show-toplevel")
    if proc.returncode != 0:
        raise NotCommittedError(f"{path} is not inside a git repository")
    return Path(proc.stdout.strip())


def require_committed(repo_root: Path, rel_path: str) -> str:
    """Return the blob sha of ``rel_path`` at HEAD, or raise
    :class:`NotCommittedError` if it is untracked / dirty (staged or not)."""
    tracked = _git(repo_root, "ls-files", "--error-unmatch", "--", rel_path)
    if tracked.returncode != 0:
        raise NotCommittedError(f"{rel_path} is not tracked by git")
    # `diff --quiet HEAD` covers BOTH the index and the working tree: a staged
    # but uncommitted edit is still not a committed artifact.
    dirty = _git(repo_root, "diff", "--quiet", "HEAD", "--", rel_path)
    if dirty.returncode != 0:
        raise NotCommittedError(f"{rel_path} has uncommitted changes (git diff HEAD)")
    blob = _git(repo_root, "rev-parse", f"HEAD:{rel_path}")
    if blob.returncode != 0 or not blob.stdout.strip():
        raise NotCommittedError(f"{rel_path} is not in HEAD")
    return blob.stdout.strip()


# ---------------------------------------------------------------------------
# seeding
# ---------------------------------------------------------------------------


@dataclass
class SeedResult:
    source: str
    source_sha: str
    task_class: str
    n_tasks: int
    enqueued: list[int] = field(default_factory=list)
    skipped_existing: list[int] = field(default_factory=list)  # task indexes
    superseded: list[int] = field(default_factory=list)  # dispatch ids cancelled
    # Rows a worker is running RIGHT NOW under a superseded plan: not cancelled
    # (a worker never learns), reported so the operator can see them.
    in_flight: list[int] = field(default_factory=list)
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "source_sha": self.source_sha,
            "class": self.task_class,
            "n_tasks": self.n_tasks,
            "enqueued": list(self.enqueued),
            "skipped_existing": list(self.skipped_existing),
            "superseded": list(self.superseded),
            "in_flight": list(self.in_flight),
            "dry_run": self.dry_run,
        }


def seed_plan(
    *,
    source: str,
    source_sha: str,
    parsed: PlanParse,
    task_class: str,
    queue: Any,
    priority: int = 5,
    dry_run: bool = False,
    now: datetime | None = None,
) -> SeedResult:
    """Enqueue the plan's task lines; cancel open rows of a prior sha.

    ``queue`` needs ``list_by_source``, ``enqueue`` and ``cancel(reason=)``
    (the :class:`sibyl.dispatch.queue.DispatchQueue` surface). Pure w.r.t.
    git — the caller has already established ``source_sha``.
    """
    if task_class not in PILOT_CLASS_CHOICES:
        raise ValueError(f"class must be one of {PILOT_CLASS_CHOICES}, got {task_class!r}")
    stamp = (now or datetime.now(UTC)).isoformat()
    result = SeedResult(
        source=source,
        source_sha=source_sha,
        task_class=task_class,
        n_tasks=len(parsed.tasks),
        dry_run=dry_run,
    )

    existing = queue.list_by_source(source)
    same_sha_indexes: set[int] = set()
    for row in existing:
        payload = row.payload if isinstance(row.payload, dict) else {}
        if payload.get("source_sha") == source_sha:
            idx = payload.get("task_index")
            if isinstance(idx, int):
                same_sha_indexes.add(idx)
        elif row.status == "queued":
            # An UNCLAIMED row from an older version of this plan: the
            # reviewed plan no longer contains those bytes → cancel, with
            # the reason on the row.
            if not dry_run:
                queue.cancel(row.dispatch_id, reason=SUPERSEDED_REASON)
            result.superseded.append(row.dispatch_id)
        elif row.status not in TERMINAL_STATUSES:
            # claimed / in_progress: a worker is running this task RIGHT NOW.
            # Cancelling it (panel R1) does nothing the worker can observe —
            # it has no cancellation channel — so the run continues, opens its
            # PR, and then `complete()` finds a cancelled row and RAISES,
            # orphaning the PR. Leave the row alone and SAY so instead; the
            # operator decides whether that in-flight work still matters.
            result.in_flight.append(row.dispatch_id)

    for task in parsed.tasks:
        if task.index in same_sha_indexes:
            result.skipped_existing.append(task.index)
            continue
        payload = {
            "source": source,
            "source_sha": source_sha,
            "task_index": task.index,
            "line_no": task.line_no,
            "class": task_class,
            "seeded_at": stamp,
            # Seeding IS the acknowledgement — the operator just chose this
            # plan and class. The 14-day re-ack clock starts now.
            "acked_at": stamp,
        }
        if dry_run:
            result.enqueued.append(-1)
            continue
        dispatch_id = int(
            queue.enqueue(
                parent_session=f"seed:{source}",
                subtask_brief=build_brief(source, task, parsed.global_constraints),
                payload=payload,
                priority=priority,
            )
        )
        result.enqueued.append(dispatch_id)
    logger.info(
        "seed %s@%s class=%s: %d task(s), %d enqueued, %d existing, %d superseded, "
        "%d in flight under a superseded plan%s",
        source,
        source_sha[:12],
        task_class,
        result.n_tasks,
        len(result.enqueued),
        len(result.skipped_existing),
        len(result.superseded),
        len(result.in_flight),
        " (dry-run)" if dry_run else "",
    )
    if result.in_flight:
        logger.warning(
            "seed %s: dispatch %s in flight under a superseded plan — NOT cancelled "
            "(a running worker has no cancellation channel); decide their PRs by hand",
            source,
            result.in_flight,
        )
    return result


def seed_plan_file(
    path: Path,
    *,
    task_class: str,
    queue: Any,
    priority: int = 5,
    dry_run: bool = False,
    now: datetime | None = None,
) -> SeedResult:
    """Resolve ``path`` against its repo, enforce the committed-plan contract,
    parse, and seed. Raises :class:`NotCommittedError` / ``ValueError`` on
    refusal — the CLI maps those to exit 2."""
    path = path.resolve()
    if not path.is_file():
        raise ValueError(f"{path} is not a file")
    root = repo_root_of(path)
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError as exc:
        raise ValueError(f"{path} is outside its repository {root}") from exc
    if not is_plan_path(rel):
        raise ValueError(
            f"{rel} is not a seedable plan path (allowed: {PLAN_ROOTS[0]}*.md, "
            ".claude/handoff/<date>/master_plan.md)"
        )
    source_sha = require_committed(root, rel)
    parsed = parse_plan(path.read_text(encoding="utf-8"))
    return seed_plan(
        source=rel,
        source_sha=source_sha,
        parsed=parsed,
        task_class=task_class,
        queue=queue,
        priority=priority,
        dry_run=dry_run,
        now=now,
    )


__all__ = [
    "GLOBAL_CONSTRAINTS_TITLE",
    "PILOT_CLASS_CHOICES",
    "PLAN_ROOTS",
    "SUPERSEDED_REASON",
    "NotCommittedError",
    "PlanParse",
    "PlanTask",
    "SeedResult",
    "build_brief",
    "is_plan_path",
    "parse_plan",
    "repo_root_of",
    "require_committed",
    "seed_plan",
    "seed_plan_file",
]
