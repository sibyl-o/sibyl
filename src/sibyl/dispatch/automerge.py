"""Path-classifier + conditional auto-merge for the autonomous dev loop.

The operator opted into "auto-merge only when full CI is green AND the
diff touches *safe* paths; everything else stays a draft PR for human
review." This module is that gate.

Safety rationale: Sibyl trades real (if small) capital under an
ADR/gate culture, and the repo has **no GitHub-side branch protection**
on the free tier (TODOS.md §C8 waiver). So this classifier + the
CI-green check *is* the merge gate — it must be conservative and
default-deny.

``classify_diff`` is pure (unit-tested per path); ``maybe_automerge``
wraps the ``gh`` CLI behind an injectable runner so the decision logic
is testable without GitHub.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

logger = logging.getLogger(__name__)

SAFE = "safe"
NEEDS_HUMAN = "needs_human"

# Prefixes/suffixes that are auto-merge eligible. Deliberately narrow:
# nothing here can alter trading/runtime behavior.
#   - tests/**         test code only
#   - docs/**          documentation
#   - **/*.md          any markdown (READMEs, TODOS, ADR prose)
#   - scripts/check_*  the lint/drift guards (additive, CI-enforced)
_SAFE_DIR_PREFIXES = ("tests/", "docs/")

# Paths that must NEVER auto-merge — listed explicitly for documentation
# even though the default-deny logic already covers them. A change that
# touches any of these → the whole PR is needs_human.
_DANGER_PREFIXES = (
    "src/sibyl/trading/",
    "src/sibyl/risk/",
    "src/sibyl/execution/",
    "src/sibyl/markets/",
    "src/sibyl/exchanges/",
    "configs/",
    "deploy/",
    "alembic/",
    "ocaml/",
)


@dataclass
class MergeDecision:
    action: str  # merged | left_as_draft | ci_failed | would_merge | error
    classification: str
    detail: str


def _path_is_safe(path: str) -> bool:
    p = PurePosixPath(path.strip().lstrip("./"))
    s = p.as_posix()
    if not s:
        return False
    if s.endswith(".md"):
        return True
    if any(s.startswith(prefix) for prefix in _SAFE_DIR_PREFIXES):
        return True
    # scripts/check_*.py — the additive lint guards only (NOT arbitrary
    # scripts, which can touch deploy/data/live state).
    if s.startswith("scripts/") and p.name.startswith("check_") and p.suffix == ".py":
        return True
    return False


def classify_diff(changed_paths: Iterable[str]) -> str:
    """Return ``"safe"`` iff *every* changed path is auto-merge eligible.

    Empty input → ``"needs_human"`` (a PR with no detectable changed
    files is suspicious; never auto-merge it).
    """
    paths = [p for p in changed_paths if p and p.strip()]
    if not paths:
        return NEEDS_HUMAN
    return SAFE if all(_path_is_safe(p) for p in paths) else NEEDS_HUMAN


# A gh runner returns (returncode, stdout, stderr).
GhRunner = Callable[[list[str]], "tuple[int, str, str]"]


def _wait_for_ci(
    pr_ref: str,
    gh_runner: GhRunner,
    *,
    sleep_fn: Callable[[float], None],
    register_attempts: int = 12,
    register_sleep_s: float = 20.0,
) -> tuple[bool, str]:
    """Block on full CI, tolerating the registration race.

    ``gh pr checks --watch`` blocks until checks complete — BUT on a
    just-opened PR the checks often aren't registered yet, in which case
    gh prints "no checks reported" and returns immediately (non-zero).
    Taking that at face value falsely marks every fresh PR ``ci_failed``.
    So: if we see the no-checks signal, wait and retry until checks appear
    (bounded), then let ``--watch`` do its real blocking. Returns
    ``(green, detail)``.
    """
    for _ in range(register_attempts):
        rc, out, err = gh_runner(["pr", "checks", pr_ref, "--watch"])
        text = f"{out}\n{err}".lower()
        if "no check" in text:  # checks not registered yet → wait + retry
            sleep_fn(register_sleep_s)
            continue
        return rc == 0, f"gh pr checks rc={rc}"
    return False, "checks never registered within budget"


def maybe_automerge(
    pr_ref: str,
    changed_paths: Iterable[str],
    *,
    gh_runner: GhRunner,
    do_merge: bool = True,
    sleep_fn: Callable[[float], None] | None = None,
) -> MergeDecision:
    """Decide and (optionally) execute an auto-merge.

    Steps: classify → (if not safe, leave as draft) → block on full CI
    via :func:`_wait_for_ci` (``gh pr checks --watch`` + registration-race
    tolerance) → (if green) ``gh pr merge --squash``.

    ``do_merge=False`` stops after the CI check and reports
    ``"would_merge"`` (used for dry-run verification).
    """
    sleep_fn = sleep_fn or time.sleep
    classification = classify_diff(changed_paths)
    if classification != SAFE:
        logger.info("pr %s classified needs_human — leaving as draft", pr_ref)
        return MergeDecision("left_as_draft", classification, "diff touches non-allowlisted paths")

    green, detail = _wait_for_ci(pr_ref, gh_runner, sleep_fn=sleep_fn)
    if not green:
        logger.warning("pr %s CI not green: %s", pr_ref, detail)
        return MergeDecision("ci_failed", classification, detail)

    if not do_merge:
        return MergeDecision("would_merge", classification, "CI green; merge suppressed (dry-run)")

    # No --delete-branch: GitHub auto-deletes the remote branch on merge
    # (delete_branch_on_merge is enabled), and from inside the PR's own
    # worktree the local-branch-delete step fails (the branch is checked
    # out there) → gh exits non-zero even though the merge succeeded →
    # false "error" + false ping. The worker cleans up the local
    # worktree/branch separately.
    rc, out, err = gh_runner(["pr", "merge", pr_ref, "--squash"])
    if rc != 0:
        return MergeDecision("error", classification, f"gh pr merge rc={rc}: {(err or out)[:200]}")
    logger.info("pr %s auto-merged (squash)", pr_ref)
    return MergeDecision("merged", classification, "squash-merged after green CI")
