"""Worker loop for dispatch_tasks — claim → claude → iterate-to-green → PR.

One claim per invocation by default (oneshot, systemd-driven). The
worker is opt-in via ``SIBYL_DISPATCH_WORKER=1`` so a stray
``daemon-reload`` can't burn through tasks.

Steps per claimed task:

1. ``mark_in_progress``.
2. Create isolated worktree via ``scripts/new-claude-session.sh
   dispatch-<id>`` (existing helper — already installs the per-session
   pre-commit guard).
3. **Implement turn**: run claude headless via
   :func:`sibyl.dispatch.claude_resilient.run_claude_resilient`, which
   waits out Max-plan rate-limits / transient overloads instead of
   failing the task on them.
4. If no changes were produced, ``fail(retry=False)`` — retrying won't help.
5. **Iterate-to-green**: run ``just pre-push`` (the local CI mirror)
   ourselves; while it's red and we're under ``SIBYL_AUTODEV_MAX_ITERS``,
   resume claude with the failing tail and re-run the gate.
6. Push branch + open PR. If green AND the diff is auto-merge eligible
   (see :mod:`sibyl.dispatch.automerge`) AND ``SIBYL_AUTODEV_AUTOMERGE=1``,
   auto-merge on green CI; otherwise leave it for human review. If still
   red after N iters, open a ``[needs-human]`` draft PR and
   ``fail(retry=False)``.

Any exception → ``fail(error_message=repr(exc), retry=retry_count < 2)``.

The worker invokes ``claude`` directly (not via
``scripts/claude_invoke.py``) — Ollama fallback can't make file edits, so
on a rate-limit we *wait* rather than degrade.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.dispatch import automerge
from sibyl.dispatch.claude_resilient import run_claude_resilient
from sibyl.dispatch.queue import DispatchQueue, DispatchTask

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = int(os.environ.get("SIBYL_DISPATCH_TIMEOUT_S", "1800"))
DEFAULT_CLAUDE_BIN = os.environ.get("SIBYL_DISPATCH_CLAUDE_BIN", "claude")
DEFAULT_GH_BIN = os.environ.get("SIBYL_DISPATCH_GH_BIN", "gh")
MAX_RETRIES = 2

# Fallback repo slug when the worktree's `origin` URL cannot be parsed.
# The push goes over HTTPS (gh credential helper) because the systemd worker
# has no usable ssh-agent (tasks 111/112: rc=128 at push after a full
# claude turn, then cleanup destroyed the unpushed work).
GH_REPO_SLUG = os.environ.get("SIBYL_DISPATCH_REPO_SLUG", "sibyl-o/sibyl")

# Marker file written into a worktree whose push failed: the worktree holds
# the ONLY copy of completed work, so `_make_worktree`'s stale pre-clean must
# move it aside rather than delete it (panel review of #1725, finding A2 —
# a requeue, incl. the automatic reclaim_stale path, would otherwise destroy
# the preserved work exactly the way tasks 111/112 lost theirs).
PRESERVED_MARKER = ".sibyl-preserved"


class PushError(RuntimeError):
    """Pushing the dispatch branch to origin failed.

    Distinguished from generic failures because the local worktree now holds
    COMPLETED, UNPUSHED work: the handler must preserve the worktree instead
    of cleaning it, and must not retry (a retry re-runs the whole claude turn
    from scratch — it cannot fix a transport failure, but it does burn ~an
    hour and, pre-fix, destroyed the first turn's work)."""


class PostPushError(RuntimeError):
    """A step AFTER a successful push failed (e.g. PR creation).

    The work is safe on origin, so the worktree is disposable (no preserve)
    — but the task must NOT retry: a retry re-runs the whole claude turn,
    lands on a divergent HEAD, and its non-fast-forward push failure then
    OVERWRITES the queue row's actionable branch@sha error message (panel
    review of #1725, finding A1)."""


# Iterate-to-green: how many fix-up turns after the first implement turn
# before we give up and hand off a [needs-human] draft PR.
MAX_GATE_ITERS = int(os.environ.get("SIBYL_AUTODEV_MAX_ITERS", "4"))
# Auto-merge is opt-in via env (default OFF). Policy 2026-06-04: autodev is
# PR-ONLY — every dispatch unit sets SIBYL_AUTODEV_AUTOMERGE=0, so each
# autodev PR opens green-and-ready but waits for human review/merge (plus a
# Telegram tap-to-approve ping). Flip a unit's env to =1 to re-enable
# safe-path auto-merge for that driver.
AUTOMERGE_ENABLED = os.environ.get("SIBYL_AUTODEV_AUTOMERGE", "0") == "1"
# How long a Telegram PR-approval request stays actionable. A PR can wait
# for the operator's next stoplight — default 24h.
PR_APPROVAL_EXPIRY_S = int(os.environ.get("SIBYL_AUTODEV_PR_APPROVAL_EXPIRY_S", str(24 * 3600)))


def _merge_approval_requests_enabled() -> bool:
    """Whether the worker emits a merge-approval request after opening a PR.

    Read at call time (not a module constant) so an operator can flip it via
    ``/etc/sibyl/env`` without a code change, and so tests can monkeypatch it.

    Default ON (preserves the tap-to-approve flow). Set
    ``SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0`` — e.g. during a release freeze —
    to make autodev *purely* PR-opening: the PR still opens and waits on GitHub
    as the review queue, but no ``PR`` chat-action / Telegram nudge is emitted,
    so nothing prompts a one-tap ``chatops resolve --confirm`` merge. PRs then
    accumulate for batch review instead of being merged piecemeal. AUTOMERGE
    (silent safe-path merge) is a separate, independently-OFF knob.
    """
    return os.environ.get("SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL", "1") == "1"


def _pr_review_enabled() -> bool:
    """Whether the worker posts an automated expert-panel review after opening
    a PR (step 5b). Read at call time so it can be flipped via ``/etc/sibyl/env``
    and monkeypatched in tests. Default OFF — ships dark; the operator opts in
    with ``SIBYL_AUTODEV_PR_REVIEW=1`` (the PR #1738 precondition for ever
    re-expanding the automerge allowlist)."""
    return os.environ.get("SIBYL_AUTODEV_PR_REVIEW", "0") == "1"


def _pr_review_max_lines() -> int:
    """Diff-size ceiling above which the pre-review is skipped (cost cap).
    ``SIBYL_AUTODEV_PR_REVIEW_MAX_LINES`` (default 2000). A malformed value
    falls back to the default rather than crashing the (fail-soft) step."""
    raw = os.environ.get("SIBYL_AUTODEV_PR_REVIEW_MAX_LINES")
    if raw is None:
        return 2000
    try:
        return int(raw)
    except ValueError:
        logger.warning("invalid SIBYL_AUTODEV_PR_REVIEW_MAX_LINES=%r — using 2000", raw)
        return 2000


# Tail of the gate output fed back to claude / embedded in the draft PR.
_GATE_TAIL_CHARS = 4000


@dataclass
class WorkerResult:
    dispatch_id: int
    # completed | failed | retried | no_changes | needs_human | dry_run
    status: str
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
        # Idle path: nothing to build, so reconcile our own open PRs (rerun
        # unrelated-shard flakes once, merge any that went green, escalate
        # genuine failures). Kept strictly off the task hot-path — it only
        # runs when there is no task to claim — and fail-soft so a reconcile
        # hiccup can never crash the worker. See sibyl.dispatch.reconcile.
        if not dry_run:
            _maybe_reconcile()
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
    except PushError as exc:
        # Never retry a push failure: the claude work is DONE and preserved
        # in the worktree; a retry would re-run the whole turn from scratch.
        # The operator (or a future resume path) pushes the preserved branch.
        q.fail(task.dispatch_id, f"PushError: {exc}", retry=False)
        logger.error("dispatch %d push failed (work preserved): %s", task.dispatch_id, exc)
        return WorkerResult(task.dispatch_id, "failed", error=f"PushError: {exc}")
    except PostPushError as exc:
        # Work is on origin (the error names branch@sha); never retry — a
        # fresh turn cannot recreate the same HEAD and would only bury this
        # pointer under a non-fast-forward PushError.
        q.fail(task.dispatch_id, f"PostPushError: {exc}", retry=False)
        logger.error("dispatch %d failed after push (branch on origin): %s", task.dispatch_id, exc)
        return WorkerResult(task.dispatch_id, "failed", error=f"PostPushError: {exc}")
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


def _maybe_reconcile() -> None:
    """Idle-tick reconcile of the worker's own open PRs. Fully fail-soft:
    imports lazily (so a reconcile bug never breaks task processing) and
    swallows every exception (the worker's job is done — this is bonus
    housekeeping)."""
    try:
        from sibyl.dispatch.reconcile import RECONCILE_ENABLED, reconcile_open_prs

        if not RECONCILE_ENABLED:
            return
        reconcile_open_prs(automerge_enabled=AUTOMERGE_ENABLED)
    except Exception:  # noqa: BLE001 — reconcile is best-effort housekeeping
        logger.warning("idle reconcile pass raised", exc_info=True)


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

    preserve = False
    try:
        return _execute_inner(q, task, worktree=worktree)
    except PushError as exc:
        # The worktree holds completed work that never reached origin —
        # cleanup here would destroy the only copy (tasks 111/112 lost two
        # full claude turns this way). Keep it, mark it so the stale
        # pre-clean can't destroy it on a requeue, and say where it is.
        preserve = True
        try:
            (worktree / PRESERVED_MARKER).touch()
        except OSError:
            logger.debug("could not write preserve marker in %s", worktree, exc_info=True)
        raise PushError(f"{exc}; work preserved at {worktree}") from exc
    finally:
        if preserve:
            logger.warning(
                "dispatch %d: push failed — worktree kept: %s", task.dispatch_id, worktree
            )
        else:
            # Remove the worktree (+ local branch). The branch is pushed to
            # origin (PRs track origin), so the local copies are disposable.
            # Keeps an unattended box from piling up worktrees, and lets a
            # same-id retry recreate cleanly.
            _cleanup_worktree(repo_root, worktree)


def _execute_inner(
    q: DispatchQueue,
    task: DispatchTask,
    *,
    worktree: Path,
) -> WorkerResult:
    """Post-worktree pipeline. Split out so ``_execute`` guarantees worktree
    cleanup in a ``finally`` regardless of outcome or exception."""
    # 1. Implement turn (rate-limit-aware). A rate-limit gave-up is not the
    #    task's fault — requeue so a later window retries it.
    res = run_claude_resilient(_implement_brief(task.subtask_brief), cwd=worktree)
    transient = _handle_transient(q, task, res, phase="implement")
    if transient is not None:
        return transient

    # 2. No changes at all → nothing to gate or PR.
    if not _has_branch_changes(worktree):
        q.fail(task.dispatch_id, "agent produced no changes", retry=False)
        return WorkerResult(task.dispatch_id, "no_changes")

    # 3. Iterate to green against the local CI mirror (just pre-push).
    gate_rc, gate_tail = _run_gate(worktree)
    iters = 0
    while gate_rc != 0 and iters < MAX_GATE_ITERS:
        iters += 1
        logger.info("dispatch %d gate red (iter %d/%d)", task.dispatch_id, iters, MAX_GATE_ITERS)
        res = run_claude_resilient(_gate_fix_brief(gate_tail), cwd=worktree, resume=True)
        transient = _handle_transient(q, task, res, phase="iterate")
        if transient is not None:
            return transient
        if res.status == "hard_error":
            break  # claude can't proceed; hand off whatever we have
        gate_rc, gate_tail = _run_gate(worktree)
    green = gate_rc == 0

    # 4. Commit stragglers, push, open PR. First discard uncommitted
    #    lockfile churn: `uv run` during the gate auto-upgrades deps within
    #    ranges and rewrites uv.lock; without this, every PR carries lock
    #    noise (which also flips the auto-merge classifier to needs_human).
    #    A task that *deliberately* bumps a dep commits the lock in its own
    #    turn (that survives, since this only touches the working tree).
    _discard_lockfile_churn(worktree)
    if _has_dirty_tree(worktree):
        _git(worktree, "add", "-A")
        _git(worktree, "commit", "-m", f"dispatch {task.dispatch_id}: agent staging commit")
    branch = _current_branch(worktree)
    sha = _git(worktree, "rev-parse", "HEAD").strip()
    _push_branch(worktree, branch)
    try:
        pr_url = _open_pr(
            worktree,
            task=task,
            branch=branch,
            green=green,
            gate_tail="" if green else gate_tail,
        )
    except Exception as exc:
        # The push landed, so the work is safe on origin — make sure the
        # failed row says WHERE, or the branch reference dies with this
        # exception and the PR has to be reconstructed by archaeology.
        raise PostPushError(
            f"PR creation failed but branch is pushed: {branch}@{sha[:8]} — "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    # 5. Post-PR steps are NON-FATAL from here down: the work is pushed and
    #    the PR exists, so an automerge/notify hiccup must degrade to
    #    "left for human", never flip a delivered task to failed.
    #    Conditional auto-merge only engages when the operator opted in
    #    (SIBYL_AUTODEV_AUTOMERGE=1) AND the gate is green — otherwise we
    #    must NOT call maybe_automerge, because its `gh pr checks --watch`
    #    would block this worker on CI (~25 min) for a PR we won't merge.
    changed: list[str] = []
    try:
        changed = _changed_paths(worktree, branch)
        if not green:
            merge_action = "skipped_red"
        elif not AUTOMERGE_ENABLED:
            merge_action = "left_for_human"
        else:
            decision = automerge.maybe_automerge(
                branch,
                changed,
                gh_runner=_gh_runner(worktree),
                do_merge=True,
            )
            merge_action = decision.action
    except Exception:  # noqa: BLE001 — PR is open; degrade, don't fail
        logger.warning(
            "dispatch %d: post-PR automerge step raised (PR %s stands)",
            task.dispatch_id,
            pr_url,
            exc_info=True,
        )
        merge_action = "post_pr_error"

    # 5b. In-loop adversarial pre-review. Post an automatic expert-panel
    #     review as a PR comment BEFORE a human looks at it (the PR #1738
    #     precondition for re-expanding the automerge allowlist). Runs for
    #     every opened PR, gated OFF by default (SIBYL_AUTODEV_PR_REVIEW=1).
    #     NON-FATAL, same rule as every post-PR step (#1725): the PR is
    #     already open, so a review hiccup must degrade to "no review comment",
    #     never flip a delivered task to failed. Placed before the operator
    #     ping so the review is on the PR by the time the operator taps.
    try:
        _maybe_review_pr(task, pr_url, worktree=worktree, branch=branch)
    except Exception:  # noqa: BLE001 — review is advisory; PR already stands
        logger.warning(
            "dispatch %d: PR review step raised (PR %s stands)",
            task.dispatch_id,
            pr_url,
            exc_info=True,
        )

    # 5c. Complement-mode operator ping. If the PR was opened but NOT
    #     auto-merged (non-safe diff, red gate, CI red, …), request a
    #     Telegram tap-to-approve via the chat_actions substrate. Safe+green
    #     PRs that auto-merged stay silent — that's the whole point of
    #     "complement": only human-needed PRs interrupt you.
    #     (_maybe_request_pr_approval is internally fail-soft.)
    if merge_action != "merged":
        _maybe_request_pr_approval(task, pr_url, reason=merge_action, green=green)

    # 6. Record outcome.
    outcome: dict[str, Any] = {
        "summary": _truncate(task.subtask_brief, 200),
        "commit": sha,
        "branch": branch,
        "files_touched": len(changed),
        "gate_green": green,
        "gate_iters": iters,
        "merge_action": merge_action,
        "worktree": str(worktree),
    }
    if green:
        q.complete(
            task.dispatch_id,
            outcome=outcome,
            pr_url=pr_url,
            evidence_uri=f"git:{branch}@{sha}",
        )
        logger.info(
            "dispatch %d completed: %s (%d files, merge=%s)",
            task.dispatch_id,
            pr_url,
            len(changed),
            merge_action,
        )
        return WorkerResult(task.dispatch_id, "completed", pr_url=pr_url)

    # Gate still red after N iters — handed off as a [needs-human] draft PR.
    q.fail(
        task.dispatch_id,
        f"gate red after {iters} iters; opened draft PR {pr_url}",
        retry=False,
    )
    logger.warning("dispatch %d needs human: %s", task.dispatch_id, pr_url)
    return WorkerResult(task.dispatch_id, "needs_human", pr_url=pr_url, error="gate_red")


def _cleanup_worktree(repo_root: Path, worktree: Path) -> None:
    """Remove a dispatch worktree + its local branch (best-effort, never
    raises). The work is already pushed to origin, so the local worktree and
    branch are disposable; cleaning them keeps a long-running unattended box
    from accumulating checkouts and frees the ``dispatch-<id>`` tag for a
    retry."""
    branch: str | None = None
    try:
        branch = (
            subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=worktree,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            ).stdout.strip()
            or None
        )
    except (OSError, subprocess.SubprocessError):
        pass
    for args in (
        ["git", "worktree", "remove", "--force", str(worktree)],
        ["git", "worktree", "prune"],
    ):
        try:
            subprocess.run(args, cwd=repo_root, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError):
            logger.debug("cleanup %s failed", args, exc_info=True)
    if branch and branch not in ("main", "HEAD"):
        try:
            subprocess.run(
                ["git", "branch", "-D", branch],
                cwd=repo_root,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            logger.debug("local branch delete failed for %s", branch, exc_info=True)


def _handle_transient(
    q: DispatchQueue, task: DispatchTask, res, *, phase: str
) -> WorkerResult | None:
    """Map a rate-limited gave-up to a requeue. Returns a terminal
    ``WorkerResult`` when the caller should stop, else ``None`` to proceed.
    """
    if res.status == "rate_limited_gaveup":
        q.fail(
            task.dispatch_id,
            f"rate-limited during {phase} (waited {res.waited_s:.0f}s)",
            retry=True,
        )
        return WorkerResult(task.dispatch_id, "retried", error="rate_limited")
    return None


def _sibyl_cli() -> str:
    """Absolute path to the ``sibyl`` console script in the active venv.

    Alias-proof: on gmk ``sibyl`` is a shell alias (the worktree-session
    helper) that shadows the CLI binary, so a bare ``sibyl …`` emitted into
    an interactive shell (e.g. OpenClaw's agent) gets hijacked. The venv
    path bypasses that. Falls back to bare ``sibyl`` if the script isn't
    found next to the interpreter."""
    cand = Path(sys.executable).with_name("sibyl")
    return str(cand) if cand.exists() else "sibyl"


def _maybe_request_pr_approval(
    task: DispatchTask, pr_url: str, *, reason: str, green: bool
) -> None:
    """Enqueue a ``PR`` chat-action (audit) and send a one-way Telegram
    notification so the operator can approve it through OpenClaw.

    Why one-way + a command (not inline buttons): OpenClaw's gateway owns
    Telegram ``getUpdates`` on the shared bot, and Telegram permits only one
    ``getUpdates`` consumer per token — so we can't run our own callback
    poller. Instead the operator replies the printed
    ``sibyl chatops resolve <id> --confirm/--deny`` line to the bot;
    OpenClaw's Claude agent (coding profile, in this repo) runs it; the
    ``sibyl chatops consume`` minute-cron then merges/closes. ``sendMessage``
    is fine — only ``getUpdates`` conflicts.

    Fail-soft throughout: the PR is already open, so the worst case is no
    ping (it waits for a manual look) — never fail the task on a notify hiccup.

    Suppressed entirely when ``SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0`` (freeze
    mode): the PR stays open as the review queue, but no merge nudge fires.
    """
    if not _merge_approval_requests_enabled():
        logger.info(
            "dispatch %d: PR opened (%s) — merge-approval request suppressed "
            "(SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0); queued for manual review: %s",
            task.dispatch_id,
            reason,
            pr_url,
        )
        return
    try:
        from sibyl.chat_ops.actions import ChatActions

        action_id = ChatActions().request(
            "PR",
            {
                "pr_url": pr_url,
                "dispatch_id": task.dispatch_id,
                "title": _truncate(task.subtask_brief, 120),
                "reason": reason,
                "gate_green": green,
            },
            requested_by="auto-dev",
            expires_in_seconds=PR_APPROVAL_EXPIRY_S,
        )
    except Exception:  # noqa: BLE001 — never fail the task on a chat_ops hiccup
        logger.warning(
            "dispatch %d: could not enqueue PR approval", task.dispatch_id, exc_info=True
        )
        return

    try:
        from sibyl.chat_ops.telegram_sender import send_telegram_text

        gate = "✅ green" if green else "❌ RED"
        # Absolute venv path, NOT bare `sibyl`: on gmk `sibyl` is a shell
        # alias (worktree helper) that shadows the CLI, so the bare command
        # gets hijacked when OpenClaw's agent runs it.
        cli = _sibyl_cli()
        msg = (
            f"🔵 autodev PR needs review (gate {gate}, {reason})\n"
            f"dispatch {task.dispatch_id}: {_truncate(task.subtask_brief, 100)}\n"
            f"{pr_url}\n\n"
            f"Merge → reply:\n  {cli} chatops resolve {action_id} --confirm\n"
            f"Close → reply:\n  {cli} chatops resolve {action_id} --deny"
        )
        # parse_mode=None keeps the resolve command copy-pasteable (no
        # Markdown escaping of the URL / flags).
        res = send_telegram_text(msg, parse_mode=None)
        if not res.ok:
            logger.warning(
                "dispatch %d: PR approval notify failed: %s", task.dispatch_id, res.error
            )
    except Exception:  # noqa: BLE001
        logger.warning("dispatch %d: PR approval notify raised", task.dispatch_id, exc_info=True)

    logger.info(
        "dispatch %d: PR approval enqueued (action %d, reason=%s)",
        task.dispatch_id,
        action_id,
        reason,
    )


def _maybe_review_pr(task: DispatchTask, pr_url: str, *, worktree: Path, branch: str) -> None:
    """Post an automated expert-panel review comment on the just-opened PR.

    Gated OFF by default (``SIBYL_AUTODEV_PR_REVIEW=1``). Skips (with a logged
    reason) when the diff exceeds ``SIBYL_AUTODEV_PR_REVIEW_MAX_LINES`` (cost
    cap). Delegates to :func:`sibyl.dispatch.pr_review.review_pr`, injecting
    the default ``claude --print`` panel and this worktree's gh runner.

    Fail-soft: ``review_pr`` never raises, and the caller additionally wraps
    this in try/except — a review hiccup must never fail a delivered task.
    """
    if not _pr_review_enabled():
        return
    diff_text = _branch_diff(worktree, branch)
    if not diff_text.strip():
        logger.info("dispatch %d: empty branch diff — skipping PR review", task.dispatch_id)
        return

    from sibyl.dispatch import pr_review

    # Bind the attestation to the exact commit reviewed: a clean marker must
    # not keep vouching for the branch after later pushes.
    try:
        head_sha = _git(worktree, "rev-parse", "HEAD").strip()[:12] or None
    except (OSError, subprocess.SubprocessError):
        head_sha = None

    # TODO(pilot, proposal 2026-09-09 step 6): pass the doctor oracle dump as
    # `state_brief` once branch claude/doctor-state-2026-09-09 adds that argument
    # to the panel bridge — "one panel round with the oracle dump in the prompt".
    result = pr_review.review_pr(
        pr_url,
        diff_text,
        panel_fn=pr_review.default_panel_fn,
        gh_runner=_gh_runner(worktree),
        max_diff_lines=_pr_review_max_lines(),
        head_sha=head_sha,
    )
    # Log the STATUS, not just a boolean: "the reviewer died" and "the
    # reviewer found nothing" must never read the same in the journal.
    logger.info(
        "dispatch %d: PR pre-review status=%s findings=%d severities=%s "
        "verdict=%s consistent=%s (%s)",
        task.dispatch_id,
        result.status.value,
        result.finding_count,
        result.severities,
        result.verdict,
        result.consistent,
        result.detail,
    )
    if result.status is not pr_review.ReviewStatus.POSTED or not result.consistent:
        logger.warning(
            "dispatch %d: PR pre-review did NOT produce a passing attestation "
            "(status=%s consistent=%s) — %s",
            task.dispatch_id,
            result.status.value,
            result.consistent,
            pr_url,
        )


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
    # Retry robustness: a worker SIGTERM'd mid-run never ran its cleanup
    # finally, so the `dispatch-<tag>` worktree+branch can linger. The helper
    # fails if the worktree dir already exists, so pre-clean it (best-effort)
    # before recreating — otherwise a reclaimed/orphaned task can never re-run.
    stale = repo_root.parent / f"{repo_root.name}-{tag}"
    if stale.exists():
        if (stale / PRESERVED_MARKER).exists():
            # This worktree holds the ONLY copy of a previous run's unpushed
            # work (its push failed). Move it aside instead of deleting; the
            # local branch is deliberately kept too (deleting it could strand
            # the preserved commits for gc). The retry will fail loudly on
            # the existing branch — that is fail-safe, not silent loss.
            aside = stale.with_name(f"{stale.name}.preserved-{int(time.time())}")
            logger.warning(
                "stale worktree %s holds PRESERVED unpushed work — moving aside to %s",
                stale,
                aside,
            )
            os.rename(stale, aside)
        else:
            logger.info("removing stale worktree before retry: %s", stale)
            _cleanup_worktree(repo_root, stale)
    # Fork off a FRESH origin/main, not the local `main` (which can be many
    # commits stale on a long-lived checkout). A stale base balloons the
    # diff, makes pytest_changed/the PR include unrelated churn, and forces
    # the agent to fix inherited gate failures that aren't its task.
    subprocess.run(
        ["git", "fetch", "origin", "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    result = subprocess.run(
        ["bash", str(helper), tag, "origin/main"],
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
        raise RuntimeError(f"worktree not created at {worktree}; helper stdout:\n{result.stdout}")
    return worktree


def _implement_brief(subtask_brief: str) -> str:
    """The first-turn prompt: implement + self-verify against the gate."""
    return (
        f"{subtask_brief}\n\n"
        "Work only in this worktree. When you believe the change is complete, run "
        "`just pre-push` and fix anything it reports until it passes. Keep the change "
        "scoped; do not touch unrelated files. Commit your work with a clear message "
        "(NO Co-Authored-By / AI attribution, per the repo's commit style)."
    )


def _gate_fix_brief(gate_tail: str) -> str:
    """Resume prompt fed back when ``just pre-push`` is still failing."""
    return (
        "`just pre-push` is still failing. Here is the tail of its output:\n\n"
        f"```\n{gate_tail}\n```\n\n"
        "Fix the cause and re-run `just pre-push` until it passes. Commit the fix."
    )


def _run_gate(cwd: Path) -> tuple[int, str]:
    """Run the local CI mirror (``just pre-push``) and return
    ``(returncode, tail)``. If ``just`` isn't installed, skip the gate
    (returncode 0) — CI still gates on the server side.
    """
    if shutil.which("just") is None:
        logger.warning("`just` not installed — skipping local gate (server CI still gates)")
        return 0, ""
    # UV_FROZEN stops `uv run` (invoked all over the gate) from rewriting
    # uv.lock with within-range upgrades — keeps the PR diff to the task.
    gate_env = {**os.environ, "UV_FROZEN": "1"}
    try:
        proc = subprocess.run(
            ["just", "pre-push"],
            cwd=cwd,
            env=gate_env,
            capture_output=True,
            text=True,
            timeout=DEFAULT_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 1, "just pre-push timed out"
    combined = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, combined[-_GATE_TAIL_CHARS:]


def _gh_runner(cwd: Path):
    """Build a gh-runner closure for :func:`automerge.maybe_automerge`."""

    def run(args: list[str]) -> tuple[int, str, str]:
        proc = subprocess.run(
            [DEFAULT_GH_BIN, *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=1800,  # `gh pr checks --watch` blocks until CI finishes
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    return run


_LOCKFILES = ("uv.lock",)


def _discard_lockfile_churn(cwd: Path) -> None:
    """Restore working-tree lockfiles to HEAD, dropping uncommitted churn
    from `uv run` auto-resolution. Best-effort; never fails the task."""
    for lockfile in _LOCKFILES:
        try:
            subprocess.run(
                ["git", "checkout", "--", lockfile],
                cwd=cwd,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            logger.debug("could not restore %s", lockfile, exc_info=True)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout


def _repo_slug(cwd: Path) -> str:
    """``owner/repo`` derived from the worktree's own origin URL (SSH or
    HTTPS form), falling back to ``GH_REPO_SLUG``. Deriving prevents the
    split-brain where an env override pushes to a different repository than
    the origin the short-circuit checked (panel #1725, C3)."""
    try:
        url = _git(cwd, "remote", "get-url", "origin").strip()
    except (OSError, subprocess.SubprocessError):
        return GH_REPO_SLUG
    m = re.search(r"github\.com[:/](.+?)(?:\.git)?/?$", url)
    return m.group(1) if m else GH_REPO_SLUG


def _https_remote_url(cwd: Path) -> str:
    return f"https://github.com/{_repo_slug(cwd)}.git"


def _cred_helper_args() -> list[str]:
    """``git -c`` arguments that route HTTPS auth through the gh CLI's
    credential helper. The first (empty) helper clears any inherited helpers
    so gh's answer is authoritative. NO TOKEN MATERIAL appears in argv, the
    environment, or git config — the helper hands the credential to git over
    a private pipe at auth time (panel #1725, unanimous finding B1: a token
    embedded in the push URL is world-readable /proc/<pid>/cmdline state)."""
    return [
        "-c",
        "credential.helper=",
        "-c",
        f"credential.helper=!{DEFAULT_GH_BIN} auth git-credential",
    ]


def _push_env() -> dict[str, str]:
    # Never let a credential mishap stall a push until its timeout waiting
    # on an interactive prompt (panel #1725, C1).
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def _remote_branch_sha(cwd: Path, branch: str) -> str | None:
    """SHA of ``origin/<branch>`` per the remote itself, or None if unknown.

    Queried over HTTPS + gh credential helper, NOT the SSH origin — on the
    systemd host the SSH remote always fails, which would turn this
    short-circuit into dead code. None (on any failure) means "unknown":
    callers proceed to a real push, so a flake can only cost a redundant
    push, never a wrong conclusion."""
    try:
        proc = subprocess.run(
            [
                "git",
                *_cred_helper_args(),
                "ls-remote",
                _https_remote_url(cwd),
                f"refs/heads/{branch}",
            ],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
            env=_push_env(),
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        # Includes TimeoutExpired: an availability probe must never escape
        # as a generic exception — that path re-created the 111/112 work
        # loss via cleanup (panel #1725, A3).
        logger.debug("ls-remote for %s failed — remote state unknown", branch, exc_info=True)
        return None
    out = proc.stdout.strip()
    return out.split()[0] if out else None


def _set_upstream(cwd: Path, branch: str, head: str) -> None:
    """Point ``branch`` at ``origin/<branch>`` after a URL push (which,
    unlike ``push -u origin``, does not set tracking). Network-free: we just
    pushed ``head``, so writing the remote-tracking ref locally is truthful
    and cannot hang on the dead SSH remote (panel #1725, C4). Best-effort:
    nothing downstream hard-requires tracking; ``_changed_paths`` uses
    origin/main."""
    try:
        _git(cwd, "update-ref", f"refs/remotes/origin/{branch}", head)
        _git(cwd, "branch", f"--set-upstream-to=origin/{branch}", branch)
    except (OSError, subprocess.SubprocessError):
        logger.debug("could not set upstream for %s", branch, exc_info=True)


def _push_branch(cwd: Path, branch: str) -> None:
    """Push ``branch`` to origin; raise :class:`PushError` on failure.

    Any unexpected exception inside the push path also becomes
    :class:`PushError`: by this point completed work exists, so the
    preserve-the-worktree handler is the correct default for EVERY failure
    here, not only the anticipated ones (panel #1725, A3)."""
    try:
        _push_branch_inner(cwd, branch)
    except PushError:
        raise
    except Exception as exc:  # noqa: BLE001 — preserve-by-default once work exists
        raise PushError(
            f"push of {branch} failed unexpectedly ({type(exc).__name__}: {exc})"
        ) from None


def _push_branch_inner(cwd: Path, branch: str) -> None:
    """Transport order:

    1. Short-circuit: origin already has this branch at our HEAD (the agent
       pushed it itself, or a previous attempt landed) — succeed.
    2. HTTPS + gh credential helper — works under systemd where the SSH
       remote fails rc=128 with no usable agent, and keeps token material
       out of argv/env entirely.
    3. Plain ``git push -u origin`` fallback — covers interactive hosts
       where SSH works and gh is unauthenticated.
    4. Ambiguity recheck: a push can LAND and then time out on the response;
       if the remote now has our HEAD, that is success, not failure
       (panel #1725, A4).
    """
    head = _git(cwd, "rev-parse", "HEAD").strip()
    if _remote_branch_sha(cwd, branch) == head:
        logger.info("branch %s already on origin at %s — push skipped", branch, head[:8])
        return

    attempts: list[str] = []
    try:
        subprocess.run(
            [
                "git",
                *_cred_helper_args(),
                "push",
                _https_remote_url(cwd),
                f"HEAD:refs/heads/{branch}",
            ],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
            env=_push_env(),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as exc:
        attempts.append(f"https rc={exc.returncode}: {(exc.stderr or '')[-300:].strip()}")
    except (OSError, subprocess.SubprocessError) as exc:
        attempts.append(f"https {type(exc).__name__}")
    else:
        _set_upstream(cwd, branch, head)
        return

    try:
        subprocess.run(
            ["git", "push", "-u", "origin", branch],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
            env=_push_env(),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as exc:
        attempts.append(f"ssh-origin rc={exc.returncode}: {(exc.stderr or '')[-300:].strip()}")
    except (OSError, subprocess.SubprocessError) as exc:
        attempts.append(f"ssh-origin {type(exc).__name__}")
    else:
        return

    if _remote_branch_sha(cwd, branch) == head:
        logger.info(
            "push of %s reported failure but origin has %s — treating as success",
            branch,
            head[:8],
        )
        _set_upstream(cwd, branch, head)
        return
    raise PushError(f"push of {branch} failed ({'; '.join(attempts)})") from None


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


def _changed_paths(cwd: Path, branch: str) -> list[str]:
    # THREE-dot (merge-base) diff — the files the branch ACTUALLY changed,
    # exactly what the PR shows. A two-dot `origin/main <branch>` diff also
    # counts files that advanced on origin/main *after* the fork point
    # (origin/main moves when other sessions merge mid-run), which inflates
    # the count and falsely trips the auto-merge classifier to needs_human.
    try:
        diff = _git(cwd, "diff", "--name-only", f"origin/main...{branch}")
    except subprocess.CalledProcessError:
        return []
    return [line.strip() for line in diff.splitlines() if line.strip()]


def _branch_diff(cwd: Path, branch: str) -> str:
    """The full unified diff the PR shows (three-dot merge-base vs origin/main).

    Same base as :func:`_changed_paths` so what the reviewer sees matches the
    PR. Best-effort: returns "" if git fails, in which case the review is
    skipped (never fatal)."""
    try:
        return _git(cwd, "diff", f"origin/main...{branch}")
    except (OSError, subprocess.SubprocessError):
        logger.debug("could not compute branch diff for %s", branch, exc_info=True)
        return ""


def _open_pr(
    cwd: Path,
    *,
    task: DispatchTask,
    branch: str,
    green: bool = True,
    gate_tail: str = "",
) -> str:
    """Open a PR. Red gates get a ``[needs-human]`` draft with the failing
    tail in the body; green ones are normal (auto-merge handled upstream)."""
    prefix = "" if green else "[needs-human] "
    title = f"{prefix}dispatch {task.dispatch_id}: {_truncate(task.subtask_brief, 60)}"
    body = (
        f"Auto-generated PR for dispatch task {task.dispatch_id}.\n\n"
        f"**Brief**\n\n{task.subtask_brief}\n\n"
        f"**Parent session:** `{task.parent_session}`\n"
        f"**Worker:** `{task.worker_session or '?'}`\n"
        f"**Branch:** `{branch}`\n"
        f"**Local gate (`just pre-push`):** {'✅ green' if green else '❌ red — needs a human'}\n"
    )
    # Tag every autodev PR with the `auto-dev` label so they're filterable /
    # auditable (they're authored under the operator's account, otherwise
    # indistinguishable from human PRs). The label must exist in the repo.
    cmd = [
        DEFAULT_GH_BIN,
        "pr",
        "create",
        "--title",
        title,
        "--head",
        branch,
        "--label",
        "auto-dev",
    ]
    if not green:
        body += (
            f"\n<details><summary>gate output tail</summary>\n\n```\n{gate_tail}\n```\n</details>\n"
        )
        cmd.append("--draft")
    cmd += ["--body", body]

    # The briefs instruct the worker's claude session to open its own PR, so by
    # the time we get here a PR for this branch often already exists. Adopt it
    # rather than letting `gh pr create` fail and marking the whole task failed
    # despite a real PR (tasks 23/27/29 — flywheel audit bonus). Check first,
    # and also adopt on a create-time "already exists" race.
    existing = _existing_pr_url(cwd, branch)
    if existing:
        logger.info("adopting existing PR for branch %s: %s", branch, existing)
        return existing

    try:
        result = subprocess.run(
            cmd, cwd=cwd, check=True, capture_output=True, text=True, timeout=120
        )
    except subprocess.CalledProcessError as exc:
        # Race / pre-existing PR: gh exits non-zero with "already exists".
        adopted = _existing_pr_url(cwd, branch)
        if adopted:
            logger.info("gh pr create failed but a PR exists; adopting %s", adopted)
            return adopted
        raise RuntimeError(
            f"gh pr create failed and no existing PR found for {branch}: "
            f"{(exc.stderr or '')[-300:].strip()}"
        ) from exc
    # gh prints the PR URL as the last non-empty line of stdout.
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if line.startswith("http"):
            return line
    raise RuntimeError(f"gh pr create did not emit a URL; stdout:\n{result.stdout}")


def _existing_pr_url(cwd: Path, branch: str) -> str | None:
    """Return the URL of an existing open PR for ``branch``, or None.

    Uses ``gh pr list`` (not ``gh pr view``, which errors when there's no PR)
    so absence is a clean empty result, not an exception.
    """
    try:
        result = subprocess.run(
            [
                DEFAULT_GH_BIN,
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "url",
                "--jq",
                ".[0].url // empty",
            ],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    url = result.stdout.strip()
    return url or None


def _truncate(s: str, n: int) -> str:
    s = s.strip().replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"
