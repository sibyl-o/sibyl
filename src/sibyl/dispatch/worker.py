"""Worker loop for dispatch_tasks — claim → claude → push → open PR.

One claim per invocation by default (oneshot, systemd-driven). The
worker is opt-in via ``SIBYL_DISPATCH_WORKER=1`` so a stray
``daemon-reload`` can't burn through tasks.

Steps per claimed task:

1. ``mark_in_progress``.
2. Create isolated worktree via ``scripts/new-claude-session.sh
   dispatch-<id>`` (existing helper — already installs the per-session
   pre-commit guard).
3. Run ``claude -p "$brief"`` headless with tool use inside the
   worktree. Default 1800s timeout, overridable via
   ``SIBYL_DISPATCH_TIMEOUT_S``.
4. If ``git status --porcelain`` is empty, ``fail(retry=False)`` —
   the agent produced no changes, retrying won't help.
5. Otherwise ``git push -u origin HEAD`` + ``gh pr create`` capturing
   the PR URL.
6. ``complete(dispatch_id, pr_url=..., outcome={...})``.

Any exception → ``fail(error_message=repr(exc), retry=retry_count < 2)``.

The worker deliberately invokes ``claude`` directly rather than via
``scripts/claude_invoke.py`` — Ollama fallback can't make file edits,
so a claude-failure is a task-failure (same reasoning as the
``--no-fallback`` paths inside claude_invoke.py).
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.dispatch.queue import DispatchQueue, DispatchTask

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = int(os.environ.get("SIBYL_DISPATCH_TIMEOUT_S", "1800"))
DEFAULT_CLAUDE_BIN = os.environ.get("SIBYL_DISPATCH_CLAUDE_BIN", "claude")
DEFAULT_GH_BIN = os.environ.get("SIBYL_DISPATCH_GH_BIN", "gh")
MAX_RETRIES = 2


@dataclass
class WorkerResult:
    dispatch_id: int
    status: str  # 'completed' | 'failed' | 'retried' | 'no_changes' | 'dry_run'
    pr_url: str | None = None
    error: str | None = None


def run_once(
    *,
    dry_run: bool = False,
    repo_root: Path | None = None,
) -> WorkerResult | None:
    """Claim one task and process it. Returns ``None`` if queue is empty."""
    q = DispatchQueue()
    task = q.claim_next()
    if task is None:
        logger.info("dispatch queue empty")
        return None

    logger.info(
        "claimed dispatch_id=%d parent=%s brief=%s",
        task.dispatch_id,
        task.parent_session,
        _truncate(task.subtask_brief, 120),
    )

    if dry_run:
        # Don't run claude; requeue so the next real worker picks it up.
        q.fail(task.dispatch_id, "dry-run", retry=True)
        return WorkerResult(task.dispatch_id, "dry_run")

    repo_root = repo_root or Path.cwd()
    try:
        return _execute(q, task, repo_root=repo_root)
    except Exception as exc:  # noqa: BLE001
        # Any uncaught exception — retry if we haven't burned through MAX_RETRIES.
        retry = task.retry_count < MAX_RETRIES
        q.fail(task.dispatch_id, f"{type(exc).__name__}: {exc}", retry=retry)
        logger.exception("dispatch %d crashed", task.dispatch_id)
        return WorkerResult(
            task.dispatch_id,
            "retried" if retry else "failed",
            error=f"{type(exc).__name__}: {exc}",
        )


def _execute(
    q: DispatchQueue,
    task: DispatchTask,
    *,
    repo_root: Path,
) -> WorkerResult:
    """Inner pipeline — separated so ``run_once`` can wrap all of it in
    the global try/except. Raises on failure; caller maps to ``fail()``.
    """
    _require_binary(DEFAULT_CLAUDE_BIN, "claude CLI")
    _require_binary(DEFAULT_GH_BIN, "gh CLI")
    _require_binary("git", "git")

    q.mark_in_progress(task.dispatch_id)

    tag = f"dispatch-{task.dispatch_id}"
    worktree = _make_worktree(repo_root, tag)
    logger.info("worktree created at %s", worktree)

    # 1. Run claude headless inside the worktree.
    rc = _run_claude(task.subtask_brief, cwd=worktree)
    if rc != 0:
        raise RuntimeError(f"claude exited with status {rc}")

    # 2. Detect changes (committed or uncommitted) on the dispatch branch.
    if not _has_branch_changes(worktree):
        q.fail(
            task.dispatch_id,
            "agent produced no changes",
            retry=False,
        )
        return WorkerResult(task.dispatch_id, "no_changes")

    # 3. Stage + commit any straggler changes the agent left uncommitted.
    if _has_dirty_tree(worktree):
        _git(worktree, "add", "-A")
        _git(
            worktree,
            "commit",
            "-m",
            f"dispatch {task.dispatch_id}: agent staging commit",
        )

    # 4. Push branch + open PR.
    branch = _current_branch(worktree)
    _git(worktree, "push", "-u", "origin", branch)
    pr_url = _open_pr(worktree, task=task, branch=branch)

    # 5. Record outcome.
    sha = _git(worktree, "rev-parse", "HEAD").strip()
    n_files = _count_changed_files(worktree, branch)
    outcome: dict[str, Any] = {
        "summary": _truncate(task.subtask_brief, 200),
        "commit": sha,
        "branch": branch,
        "files_touched": n_files,
        "worktree": str(worktree),
    }
    q.complete(
        task.dispatch_id,
        outcome=outcome,
        pr_url=pr_url,
        evidence_uri=f"git:{branch}@{sha}",
    )
    logger.info(
        "dispatch %d completed: %s (%d files)", task.dispatch_id, pr_url, n_files
    )
    return WorkerResult(task.dispatch_id, "completed", pr_url=pr_url)


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------


def _require_binary(name: str, label: str) -> None:
    if shutil.which(name) is None:
        raise RuntimeError(f"{label} not on PATH (looked for: {name!r})")


def _make_worktree(repo_root: Path, tag: str) -> Path:
    helper = repo_root / "scripts" / "new-claude-session.sh"
    if not helper.is_file():
        raise RuntimeError(f"missing helper: {helper}")
    result = subprocess.run(
        ["bash", str(helper), tag],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    # The helper prints "../sibyl-<tag>" alongside its banner; derive the
    # path directly from the convention rather than parsing stdout.
    worktree = repo_root.parent / f"{repo_root.name}-{tag}"
    if not worktree.is_dir():
        raise RuntimeError(
            f"worktree not created at {worktree}; helper stdout:\n{result.stdout}"
        )
    return worktree


def _run_claude(brief: str, *, cwd: Path) -> int:
    """Run ``claude -p`` headless inside ``cwd``. Returns the exit code."""
    env = os.environ.copy()
    # Strip ANTHROPIC_API_KEY so the Max-plan subscription is used (same
    # rationale as scripts/claude_invoke.py).
    env.pop("ANTHROPIC_API_KEY", None)
    logger.info("invoking claude (timeout=%ds)", DEFAULT_TIMEOUT_S)
    proc = subprocess.run(
        [DEFAULT_CLAUDE_BIN, "-p", brief],
        cwd=cwd,
        env=env,
        timeout=DEFAULT_TIMEOUT_S,
        check=False,
    )
    return proc.returncode


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout


def _has_dirty_tree(cwd: Path) -> bool:
    out = _git(cwd, "status", "--porcelain")
    return bool(out.strip())


def _has_branch_changes(cwd: Path) -> bool:
    """True iff the dispatch branch has any commits beyond its base OR a
    dirty working tree."""
    if _has_dirty_tree(cwd):
        return True
    # Did the agent commit anything? Compare HEAD against the branch's
    # upstream (set by new-claude-session.sh off origin/main typically).
    try:
        diff = _git(cwd, "log", "--oneline", "origin/main..HEAD")
    except subprocess.CalledProcessError:
        # origin/main might not exist on a fresh devdb01 — fall back to
        # "is HEAD ahead of the parent we forked from".
        return False
    return bool(diff.strip())


def _current_branch(cwd: Path) -> str:
    return _git(cwd, "rev-parse", "--abbrev-ref", "HEAD").strip()


def _count_changed_files(cwd: Path, branch: str) -> int:
    try:
        diff = _git(cwd, "diff", "--name-only", "origin/main", branch)
    except subprocess.CalledProcessError:
        return 0
    return sum(1 for line in diff.splitlines() if line.strip())


def _open_pr(cwd: Path, *, task: DispatchTask, branch: str) -> str:
    title = f"dispatch {task.dispatch_id}: {_truncate(task.subtask_brief, 60)}"
    body = (
        f"Auto-generated PR for dispatch task {task.dispatch_id}.\n\n"
        f"**Brief**\n\n{task.subtask_brief}\n\n"
        f"**Parent session:** `{task.parent_session}`\n"
        f"**Worker:** `{task.worker_session or '?'}`\n"
        f"**Branch:** `{branch}`\n"
    )
    result = subprocess.run(
        [DEFAULT_GH_BIN, "pr", "create", "--title", title, "--body", body, "--head", branch],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    # gh prints the PR URL as the last non-empty line of stdout.
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if line.startswith("http"):
            return line
    raise RuntimeError(f"gh pr create did not emit a URL; stdout:\n{result.stdout}")


def _truncate(s: str, n: int) -> str:
    s = s.strip().replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"
