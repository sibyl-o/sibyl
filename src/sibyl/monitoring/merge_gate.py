"""The gated merge to main shared by the dashboard's merge button and the ChatOps consumer.

A merge to main is a deploy: gmk pulls main and its post-merge hook restarts the stale
daemons. So :func:`gated_merge`, in order:

1. refuses inside a merge quiet window (:mod:`sibyl.monitoring.merge_windows`), or when
   the merge could still be running as one opens (``now + MERGE_WORST_CASE``), checked
   on entry AND again immediately before safe-merge is spawned, since the verdict read
   in between takes up to 20 s;
2. refuses unless the PR carries an allowlisted ``PANEL-VERDICT: MERGEABLE`` record for
   its CURRENT head, judged by the PreToolUse merge predicate's own
   ``panel_verdict_for_head`` (an unset ``SIBYL_PANEL_AUTHORS``, an unreadable PR or a
   check that cannot run refuses: fail CLOSED);
3. merges only through ``scripts/safe-merge.sh <n> -- --match-head-commit <that head>
   --delete-branch --repo sibyl-o/sibyl``: safe-merge refuses unless the PR's blocking
   checks are green, and the pin refuses if the head moved after the verdict was read.
   The explicit ``--repo`` keeps ``gh pr merge`` off the local checkout (with it, gh
   deletes only the remote branch; GH_REPO alone would let it delete a local branch or
   switch and pull the production checkout it runs in).

Its callers (PR-S): the dashboard's ``POST /api/portal/prs/{n}/merge`` and the ChatOps
consumer (``sibyl.dispatch.pr_merge_consumer``) for a confirmed ``PR`` action. Not every
merge path: the autonomous worker's safe-path automerge (``dispatch/automerge.py``,
behind ``SIBYL_AUTODEV_AUTOMERGE``) still runs its own ``gh pr merge --squash``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

GH_REPO = "sibyl-o/sibyl"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_SAFE_MERGE = _REPO_ROOT / "scripts" / "safe-merge.sh"
_ACTION_PREDICATES = _REPO_ROOT / "scripts" / "_claude_action_predicates.py"
_action_predicates_module: Any = None
_action_predicates_lock = threading.Lock()
#: The longest a merge may still be running after its spawn-time check: safe-merge's
#: own ``gh pr view`` plus ``gh pr merge`` (its 60 s timeout does not stop gh children).
MERGE_WORST_CASE = timedelta(seconds=90)
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class MergeResult:
    """What :func:`gated_merge` did.

    ``refused`` is set when a gate refused BEFORE anything ran (a quiet window, no
    verdict): nothing was spawned. Otherwise safe-merge ran, and ``merged`` says whether
    it merged; ``message`` is its outcome either way."""

    merged: bool
    message: str
    refused: str | None = None
    head: str = ""


def _masked(exc: BaseException) -> str:
    """A bounded error string for a caller-facing message; the real one is logged."""
    import uuid

    request_id = uuid.uuid4().hex[:8]
    logger.warning("merge_gate: handled exception (id=%s): %r", request_id, exc, exc_info=exc)
    return f"internal error (id={request_id})"


def quiet_window_refusal(action: str, *, lookahead: timedelta = timedelta(0)) -> str | None:
    """Why ``action`` may not run now, or None: a quiet window holds now, or opens before
    ``now + lookahead`` (the action's worst-case duration), so it cannot straddle one.

    Checking the far end alone is exact because every window is far longer than any
    lookahead: no window can open and close between ``now`` and ``now + lookahead``."""
    from sibyl.monitoring import merge_windows

    now = merge_windows.utcnow()
    window = merge_windows.quiet_window_at(now)
    if window is not None:
        return f"refused: {action} is not allowed inside {window.describe()}"
    if lookahead > timedelta(0):
        window = merge_windows.quiet_window_at(now + lookahead)
        if window is not None:
            return (
                f"refused: {action} can take up to {lookahead.total_seconds():.0f}s, so it "
                f"could still be running when {window.describe()} opens"
            )
    return None


def action_predicates() -> Any:
    """The merge predicate's own module (``scripts/_claude_action_predicates.py``), so a
    panel verdict is judged exactly as the PreToolUse hook judges it. Loaded by path
    once; its import puts ``scripts/`` on ``sys.path`` for its sibling, and that is
    undone, so the caller's import path is unchanged."""
    global _action_predicates_module
    # sys.path is process-global, so its save/restore is serialised. Restoring it is safe
    # only because the module imports its sibling (_claude_hook_common) at module top,
    # never inside a function; a test pins that (no indented import in the script).
    with _action_predicates_lock:
        if _action_predicates_module is None:
            _action_predicates_module = _load_action_predicates()
    return _action_predicates_module


def _load_action_predicates() -> Any:
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "_sibyl_merge_gate_action_predicates", _ACTION_PREDICATES
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_ACTION_PREDICATES}")
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: its dataclasses resolve their module through
    # sys.modules, and an unregistered one raises inside @dataclass.
    sys.modules[spec.name] = module
    saved = list(sys.path)
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    finally:
        sys.path[:] = saved
    return module


async def gh_json(args: list[str], *, timeout: float) -> tuple[Any, str]:
    """``gh <args>`` parsed as JSON: ``(data, "ok")``, or ``(None, why)``."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError:
        return None, "gh CLI not installed"
    except OSError as exc:
        return None, f"gh could not start ({_masked(exc)})"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return None, f"gh {' '.join(args[:2])}: timeout"
    if proc.returncode != 0:
        tail = (err or b"").decode("utf-8", errors="replace").strip()[:200]
        return None, tail or f"gh exited {proc.returncode}"
    try:
        return json.loads(out), "ok"
    except ValueError:
        return None, "gh returned non-JSON"


async def panel_verdict_refusal(pr_number: int) -> tuple[str | None, str]:
    """``(refusal, head)``: why PR ``pr_number`` may not merge on its PANEL-VERDICT
    record (None when it may), and the full head sha the verdict names."""
    try:
        predicates = action_predicates()
        authors = predicates.panel_authors()
    except Exception as exc:  # noqa: BLE001 - a check that cannot run refuses
        return f"refused: the panel-verdict check could not run ({_masked(exc)})", ""
    if not authors:
        return (
            "refused: SIBYL_PANEL_AUTHORS is unset in this process's environment, so no "
            "panel record can vouch for a merge (fail CLOSED). Both mergers read "
            "/etc/sibyl/env (the sibyl-dashboard unit's EnvironmentFile, and the ChatOps "
            "consumer's cron line sources it): set it there to the reviewer GitHub "
            "login(s), comma-separated, and restart sibyl-dashboard.",
            "",
        )
    data, why = await gh_json(
        ["pr", "view", str(pr_number), "--repo", GH_REPO,
         "--json", "headRefOid,number,comments,reviews"],
        timeout=20.0,
    )  # fmt: skip
    if not isinstance(data, dict):
        why = why if data is None else "gh pr view returned a non-object"
        return f"refused: PR #{pr_number}'s panel record cannot be read ({why})", ""
    try:
        passes, short, reason = predicates.panel_verdict_for_head(data, authors)
    except Exception as exc:  # noqa: BLE001 - a check that cannot run refuses
        return f"refused: the panel-verdict check could not run ({_masked(exc)})", ""
    if not passes:
        return (
            f"refused: PR #{pr_number} has no MERGEABLE panel verdict for head {short}: {reason}",
            "",
        )
    return None, str(data.get("headRefOid") or "")


async def gated_merge(pr_number: int) -> MergeResult:
    """Squash-merge PR ``pr_number`` behind every gate (see the module docstring)."""
    head = ""
    refusal = quiet_window_refusal("a merge to main", lookahead=MERGE_WORST_CASE)
    if refusal is None:
        refusal, head = await panel_verdict_refusal(pr_number)
    if refusal is None and not _FULL_SHA.fullmatch(head):
        # The pin is the whole TOCTOU guard: never spawn `--match-head-commit ""`.
        refusal = (
            f"refused: PR #{pr_number}'s head sha is not a full sha ({head!r}), so the "
            "merge cannot be pinned to it"
        )
    if refusal is None:
        # Again at the spawn: the verdict read above can take 20 s.
        refusal = quiet_window_refusal("a merge to main", lookahead=MERGE_WORST_CASE)
    if refusal is not None:
        return MergeResult(merged=False, message=refusal, refused=refusal)
    try:
        proc = await asyncio.create_subprocess_exec(
            str(_SAFE_MERGE),
            str(pr_number),
            "--",
            "--match-head-commit",
            head,
            "--delete-branch",
            "--repo",
            GH_REPO,
            cwd=str(_REPO_ROOT),
            env={**os.environ, "GH_REPO": GH_REPO},
            stdout=asyncio.subprocess.PIPE,
            # safe-merge prints its reasons (BLOCKING, refusing) to stderr.
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out_b, _err = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return MergeResult(merged=False, message="safe-merge: timeout", head=head)
    except FileNotFoundError:
        return MergeResult(
            merged=False, message=f"{_SAFE_MERGE.name} or the gh CLI not found", head=head
        )
    except Exception as exc:  # noqa: BLE001
        return MergeResult(merged=False, message=_masked(exc), head=head)
    if proc.returncode == 0:
        return MergeResult(
            merged=True, message=f"merged at head {head[:7]} + branch deleted", head=head
        )
    message = (out_b or b"").decode("utf-8", errors="replace").strip()[-300:]
    return MergeResult(merged=False, message=message, head=head)
