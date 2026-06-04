"""PR merge consumer — applies confirmed/denied PR chat-actions via ``gh``.

Mirrors :mod:`sibyl.research.promote_consumer`. The autonomous dev loop
(``dispatch.worker``) opens a PR that needs a human decision and enqueues
a ``PR`` chat-action with ``payload={pr_url, dispatch_id, ...}``. The
operator taps ✅ Merge / ❌ Close in Telegram (→ confirm/deny). This
consumer (run every 60s via ``sibyl chatops consume``) then:

- **confirmed** → ``gh pr merge <n> --squash`` (GitHub auto-deletes remote)
- **denied**    → ``gh pr close <n> --delete-branch``

and marks the action consumed so a retry never double-acts.

Only ``PR`` actions whose diff was *not* auto-merged ever reach here —
safe-path + green PRs merge silently inside the worker (complement mode).
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable
from typing import Any

from sibyl.chat_ops.actions import ChatAction, ChatActions

logger = logging.getLogger(__name__)

# A gh runner returns (returncode, stdout, stderr).
GhRunner = Callable[[list[str]], "tuple[int, str, str]"]

_PR_NUM_RE = re.compile(r"/pull/(\d+)")


def _default_gh_runner(args: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _pr_number(payload: dict[str, Any]) -> str | None:
    """Resolve the PR number from the payload (explicit field or URL).

    Returns a digits-only string or ``None``. A non-positive / non-numeric
    ``pr_number`` is treated as absent (guards against 0 / serialization
    bugs reaching ``gh``)."""
    num = payload.get("pr_number")
    if num is not None:
        try:
            n = int(num)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            return str(n)
    url = payload.get("pr_url") or ""
    m = _PR_NUM_RE.search(url)
    return m.group(1) if m else None


def _gh_pr_state(pr: str, gh_runner: GhRunner) -> str | None:
    """Best-effort current PR state (OPEN/CLOSED/MERGED); ``None`` if
    unknown (then the caller proceeds and lets the action fail loudly)."""
    rc, out, _ = gh_runner(["pr", "view", pr, "--json", "state"])
    if rc != 0:
        return None
    try:
        return (json.loads(out) or {}).get("state")
    except (json.JSONDecodeError, ValueError):
        return None


def consume_pending_prs(
    *,
    chat_actions: ChatActions | None = None,
    gh_runner: GhRunner | None = None,
) -> dict[str, int]:
    """Process all consumable PR actions. Returns counts per outcome."""
    chat_actions = chat_actions or ChatActions()
    gh_runner = gh_runner or _default_gh_runner

    counts = {"merged": 0, "closed": 0, "errors": 0}
    for action in chat_actions.consumable(kinds=["PR"]):
        try:
            outcome = _process_pr(action, gh_runner)
            chat_actions.mark_consumed(action.action_id, outcome=outcome)
            if outcome.get("merged"):
                counts["merged"] += 1
            elif outcome.get("closed"):
                counts["closed"] += 1
            else:
                counts["errors"] += 1
        except Exception as e:  # noqa: BLE001 — one bad action must not stall the rest
            counts["errors"] += 1
            logger.exception("failed to consume PR action %d: %s", action.action_id, e)
            try:
                chat_actions.mark_consumed(
                    action.action_id, outcome={"error": f"{type(e).__name__}: {e}"}
                )
            except Exception:
                logger.exception("could not mark PR action %d consumed", action.action_id)
    return counts


def _process_pr(action: ChatAction, gh_runner: GhRunner) -> dict[str, Any]:
    """Apply one consumable PR action via gh. Raises on a missing PR number."""
    payload = action.payload or {}
    pr = _pr_number(payload)
    if not pr:
        raise ValueError(
            f"PR action {action.action_id} has no resolvable PR number "
            f"(payload pr_url={payload.get('pr_url')!r})"
        )

    # Preflight: the PR may have moved out-of-band between the Telegram
    # send and the button tap (someone merged/closed it on GitHub, or
    # main advanced into a conflict). Make both verbs idempotent against
    # the live state, and raise on a *genuine* gh failure so the outer
    # handler records an accurate error (mirrors promote/halt consumers).
    state = _gh_pr_state(pr, gh_runner)

    if action.status == "denied":
        if state in ("CLOSED", "MERGED"):
            logger.info(
                "PR action %d DENIED but PR %s already %s — ack", action.action_id, pr, state
            )
            return {"closed": True, "already": True, "pr": pr, "state": state}
        rc, out, err = gh_runner(["pr", "close", pr, "--delete-branch"])
        if rc != 0:
            raise RuntimeError(f"gh pr close {pr} failed (rc={rc}): {(err or out)[:200]}")
        logger.info("PR action %d DENIED → closed %s", action.action_id, pr)
        return {"closed": True, "pr": pr, "resolved_by": action.resolved_by}

    if action.status == "confirmed":
        if state == "MERGED":
            logger.info(
                "PR action %d CONFIRMED but PR %s already merged — ack", action.action_id, pr
            )
            return {"merged": True, "already": True, "pr": pr}
        if state == "CLOSED":
            raise RuntimeError(f"cannot merge PR {pr}: it is already CLOSED")
        # Update the PR branch onto its base before merging. A needs-human PR
        # that waited while the loop merged others drifts BEHIND main; without
        # this, `gh pr merge` fails the moment the branch is behind/conflicted.
        # update-branch resolves a clean drift (no-op if already current); a
        # genuine conflict it can't auto-resolve surfaces as a clear
        # needs-manual-rebase error rather than a bare merge failure.
        rc_u, out_u, err_u = gh_runner(["pr", "update-branch", pr])
        if rc_u != 0 and "conflict" in f"{out_u}\n{err_u}".lower():
            raise RuntimeError(
                f"PR {pr} has conflicts update-branch can't auto-resolve — needs manual rebase"
            )
        # No --delete-branch (GitHub auto-deletes the remote on merge; avoids
        # the local-branch-delete failure when run from a worktree).
        rc, out, err = gh_runner(["pr", "merge", pr, "--squash"])
        if rc != 0:
            raise RuntimeError(f"gh pr merge {pr} failed (rc={rc}): {(err or out)[:200]}")
        logger.warning(
            "PR action %d CONFIRMED by %s → merged %s",
            action.action_id,
            action.resolved_by or "unknown",
            pr,
        )
        return {"merged": True, "pr": pr, "resolved_by": action.resolved_by}

    raise RuntimeError(f"unexpected status {action.status!r} for PR action {action.action_id}")
