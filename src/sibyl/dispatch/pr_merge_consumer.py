"""PR merge consumer — applies confirmed/denied PR chat-actions via ``gh``.

Mirrors :mod:`sibyl.research.promote_consumer`. The autonomous dev loop
(``dispatch.worker``) opens a PR that needs a human decision and enqueues
a ``PR`` chat-action with ``payload={pr_url, dispatch_id, ...}``. The
operator taps ✅ Merge / ❌ Close in Telegram (→ confirm/deny). This
consumer (run every 60s via ``sibyl chatops consume``) then:

- **confirmed** → ``gh pr merge <n> --squash --delete-branch``
- **denied**    → ``gh pr close <n> --delete-branch``

and marks the action consumed so a retry never double-acts.

Only ``PR`` actions whose diff was *not* auto-merged ever reach here —
safe-path + green PRs merge silently inside the worker (complement mode).
"""

from __future__ import annotations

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
    """Resolve the PR number from the payload (explicit field or URL)."""
    num = payload.get("pr_number")
    if num is not None:
        return str(num)
    url = payload.get("pr_url") or ""
    m = _PR_NUM_RE.search(url)
    return m.group(1) if m else None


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

    if action.status == "denied":
        rc, out, err = gh_runner(["pr", "close", pr, "--delete-branch"])
        ok = rc == 0
        logger.info("PR action %d DENIED → gh pr close %s (rc=%d)", action.action_id, pr, rc)
        return {
            "closed": ok,
            "pr": pr,
            "resolved_by": action.resolved_by,
            "detail": (err or out)[:200] if not ok else "",
        }

    if action.status == "confirmed":
        rc, out, err = gh_runner(["pr", "merge", pr, "--squash", "--delete-branch"])
        ok = rc == 0
        logger.warning(
            "PR action %d CONFIRMED by %s → gh pr merge %s --squash (rc=%d)",
            action.action_id,
            action.resolved_by or "unknown",
            pr,
            rc,
        )
        return {
            "merged": ok,
            "pr": pr,
            "resolved_by": action.resolved_by,
            "detail": (err or out)[:200] if not ok else "",
        }

    raise RuntimeError(f"unexpected status {action.status!r} for PR action {action.action_id}")
