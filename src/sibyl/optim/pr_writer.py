"""Generic "apply a diff → open a draft PR" helper.

Extracted from ``sibyl.learning.kill_switch_investigator._open_pr`` so the
kill-switch investigator and the prompt optimizer share one tested implementation
of the worktree → apply → commit → push → ``gh pr create --draft`` → cleanup
dance — including the same API-key-scrubbed subprocess env (so a stray
``ANTHROPIC_API_KEY`` can never leak into commit metadata or a PR body).

Design notes
------------
* **Pure mechanics, no policy.** Callers build the diff, branch name, commit
  message, PR title, and body; this helper only drives git/gh. That keeps the
  caller-specific bits (kill-switch trip metadata vs optimization reward tables)
  where they belong.
* **Injection seam.** ``subprocess_runner`` defaults to :func:`subprocess.run`
  but is overridable so unit tests can drive it against a real tiny git repo with
  ``gh`` stubbed (the ``kill_switch_investigator`` test pattern).
* **The caller's checkout is never mutated.** All work happens in a THROWAWAY
  git worktree created off the repo's current HEAD: the diff is applied there,
  the commit happens there, and ``gh pr create`` runs from there. ``repo_dir``
  itself never changes branch, never gains staged/unstaged edits, and keeps any
  pre-existing dirt exactly as it was. On gmk this is load-bearing twice over:
  the prod checkout's pre-commit session guard forbids commits from the main
  checkout (so the old in-place ``checkout -B`` + apply + commit flow had its
  commit blocked and stranded the applied diff as uncommitted drift on main),
  and a long-lived daemon checkout must never be left sitting on a throwaway
  branch.
* **Cleanup is unconditional.** The worktree is removed in a ``finally`` — on
  success, on every failure token, and on unexpected subprocess exceptions
  (``TimeoutExpired`` / ``OSError`` are caught alongside
  ``CalledProcessError``, so cleanup cannot be skipped by a hung git). The
  branch is created with ``-b`` (never ``-B``, which would silently rewind a
  previously pushed PR head); if the caller's name collides with a leaked
  local branch from a prior attempt, a unique per-attempt suffix is appended —
  this helper only ever deletes a branch it created in THIS run, and only when
  nothing was pushed.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_GIT_BIN = "git"
DEFAULT_GH_BIN = "gh"
DEFAULT_REMOTE = "origin"
GIT_SUBPROC_TIMEOUT_S = 120
GH_SUBPROC_TIMEOUT_S = 180

# A subprocess runner with the ``subprocess.run`` shape. Injected for tests.
SubprocessRunner = Callable[..., "subprocess.CompletedProcess[str]"]

_API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY")

# Everything a git/gh subprocess call can raise short of a programming error:
# non-zero exit (CalledProcessError), hang (TimeoutExpired), missing binary /
# fs trouble (OSError, incl. FileNotFoundError). The never-raises contract and
# the finally-cleanup both depend on catching ALL of these, not just the first.
_SUBPROC_ERRORS = (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError)


def scrubbed_env() -> dict[str, str]:
    """Return a copy of the environment with LLM API-key vars stripped.

    Applied to ``git`` and ``gh`` (not just ``claude``) so a stray
    ``ANTHROPIC_API_KEY`` can't accidentally end up in PR bodies or commit
    metadata. Mirrors ``claude_print_invoker.claude_subprocess_env``.
    """
    env = dict(os.environ)
    for key in _API_KEY_VARS:
        env.pop(key, None)
    return env


def extract_pr_url(stdout: str) -> str | None:
    """Pull the PR URL from ``gh pr create`` stdout (last http* line)."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("http"):
            return line
    return None


@dataclass(frozen=True)
class PRResult:
    """Outcome of one :func:`draft_pr_from_diff` call.

    ``pr_url`` is non-None only on full success. ``error`` is a short token
    naming the first failing step (``rev_parse`` / ``checkout`` / ``apply`` /
    ``commit`` / ``push`` / ``gh_unavailable`` / ``gh_failed`` / ``no_url``);
    it is ``None`` on success. ``checkout`` now names the worktree-creation
    step (the token is kept for contract stability). ``branch`` is the branch
    ACTUALLY used — the caller's name, or the caller's name plus a unique
    per-attempt suffix when a leaked local branch of that name already
    existed. ``head_before`` is the source repo's HEAD at call time — also
    the base commit of the PR branch.
    """

    pr_url: str | None
    branch: str
    head_before: str | None
    error: str | None = None


def draft_pr_from_diff(
    *,
    repo_dir: Path | str,
    diff: str,
    branch: str,
    commit_message: str,
    pr_title: str,
    pr_body: str,
    subprocess_runner: SubprocessRunner = subprocess.run,
    remote: str = DEFAULT_REMOTE,
    git_bin: str = DEFAULT_GIT_BIN,
    gh_bin: str = DEFAULT_GH_BIN,
    git_timeout_s: int = GIT_SUBPROC_TIMEOUT_S,
    gh_timeout_s: int = GH_SUBPROC_TIMEOUT_S,
    scratch_dir: Path | str | None = None,
) -> PRResult:
    """Apply ``diff`` on a fresh branch in a throwaway worktree and open a draft PR.

    Sequence (each git call uses :func:`scrubbed_env`):

    1. snapshot HEAD (``git rev-parse HEAD`` in ``repo_dir``)
    2. ``git worktree add -b <branch> <tmp> <head>`` — throwaway worktree with
       a NEW branch at the snapshot commit. If ``branch`` already exists
       locally (leaked from a prior attempt), a unique per-attempt suffix is
       appended instead of force-resetting it — ``-B`` would silently rewind a
       previously pushed PR head to the snapshot and the subsequent non-ff
       push would then drop those fixes.
    3. ``git apply --3way <patch>`` *in the worktree*
    4. ``git add -A`` + ``git commit -m <commit_message>`` *in the worktree*
    5. ``git push -u <remote> <branch>`` from the worktree
    6. ``gh pr create --draft --head <branch> --title <pr_title> --body
       <pr_body>`` with cwd = the worktree (repo convention)
    7. cleanup (in a ``finally``): the worktree is removed on EVERY path; the
       branch ref survives only when something was pushed (it is the PR head
       or a retry candidate), else it is deleted — and only branches created
       in this run are ever deleted.

    ``repo_dir`` is never mutated: no branch switch, no staged changes, and any
    pre-existing uncommitted state is left untouched (the diff is the payload —
    both callers pass an in-memory patch, not working-tree edits). The worktree
    lives under ``scratch_dir`` when given (kill-switch investigator passes its
    artifact dir — real disk, not tmpfs) else a system temp dir; ``rm -rf`` +
    ``git worktree prune`` is the fallback if ``git worktree remove --force``
    itself fails.

    Returns a :class:`PRResult` whose ``branch`` is the branch actually used.
    Never raises on subprocess failure — ``CalledProcessError``,
    ``TimeoutExpired``, and ``OSError`` are all caught, logged, and reported as
    the step's error token, with the worktree still cleaned up. The caller is
    responsible for pre-validating that ``diff`` applies (``git apply
    --check``) if it wants to distinguish "won't apply" from other failures
    before calling.
    """
    repo_dir = Path(repo_dir)

    def _git(*args: str, cwd: Path) -> str:
        proc = subprocess_runner(
            [git_bin, *args],
            cwd=str(cwd),
            check=True,
            capture_output=True,
            text=True,
            timeout=git_timeout_s,
            env=scrubbed_env(),
        )
        return proc.stdout

    def _local_branch_exists(name: str) -> bool:
        try:
            proc = subprocess_runner(
                [git_bin, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
                cwd=str(repo_dir),
                check=False,
                capture_output=True,
                text=True,
                timeout=git_timeout_s,
                env=scrubbed_env(),
            )
        except _SUBPROC_ERRORS:
            return False
        return proc.returncode == 0

    def _remove_worktree(wt: Path) -> None:
        """Remove the throwaway worktree; never let cleanup itself raise."""
        try:
            _git("worktree", "remove", "--force", str(wt), cwd=repo_dir)
        except _SUBPROC_ERRORS:
            logger.debug("pr_writer: worktree remove failed; falling back to rm+prune")
            shutil.rmtree(wt, ignore_errors=True)
            try:
                _git("worktree", "prune", cwd=repo_dir)
            except _SUBPROC_ERRORS:
                logger.debug("pr_writer: worktree prune failed", exc_info=True)

    def _delete_branch(name: str) -> None:
        """Best-effort local-branch delete (only for branches created this run)."""
        try:
            _git("branch", "-D", name, cwd=repo_dir)
        except _SUBPROC_ERRORS:
            pass

    # 1. Snapshot HEAD — the worktree's base commit and the PR's merge base.
    try:
        head_before = _git("rev-parse", "HEAD", cwd=repo_dir).strip()
    except _SUBPROC_ERRORS as exc:
        logger.warning("pr_writer: rev-parse HEAD failed (%s); aborting PR creation", exc)
        return PRResult(pr_url=None, branch=branch, head_before=None, error="rev_parse")

    # A leaked local branch (crashed prior attempt) must be neither reused nor
    # rewound — take a unique per-attempt name instead. We then only ever
    # delete a branch WE created this run.
    work_branch = branch
    if _local_branch_exists(branch):
        work_branch = f"{branch}-{uuid.uuid4().hex[:6]}"
        logger.info(
            "pr_writer: branch %s already exists locally; using %s for this attempt",
            branch,
            work_branch,
        )

    scratch = Path(scratch_dir) if scratch_dir is not None else Path(tempfile.mkdtemp())
    scratch.mkdir(parents=True, exist_ok=True)
    patch_path = Path(tempfile.mkstemp(suffix=".patch", dir=str(scratch))[1])
    patch_path.write_text(diff)
    wt_path = scratch / f"wt-{uuid.uuid4().hex[:12]}"

    wt_created = False
    pushed = False
    try:
        # 2. Throwaway worktree with a fresh branch at the snapshot commit.
        try:
            _git("worktree", "add", "-b", work_branch, str(wt_path), head_before, cwd=repo_dir)
        except _SUBPROC_ERRORS as exc:
            logger.warning("pr_writer: worktree add failed: %s", exc)
            return PRResult(None, work_branch, head_before, "checkout")
        wt_created = True

        # 3. Apply the diff in the worktree. --recount forgives wrong @@ hunk
        # line-counts (a common LLM-diff corruption) by recomputing them from
        # the body, so a patch that passed the caller's pre-validation
        # `git apply --check --recount` also applies here instead of failing
        # the parse. The worktree is pristine at the snapshot commit, so a
        # dirty source checkout can't make the apply conflict.
        try:
            _git("apply", "--recount", "--3way", str(patch_path), cwd=wt_path)
        except _SUBPROC_ERRORS as exc:
            logger.warning("pr_writer: git apply failed: %s", exc)
            return PRResult(None, work_branch, head_before, "apply")

        # 4. Stage + commit (in the worktree — the session guard allows it).
        try:
            _git("add", "-A", cwd=wt_path)
            _git("commit", "-m", commit_message, cwd=wt_path)
        except _SUBPROC_ERRORS as exc:
            logger.warning("pr_writer: commit failed: %s", exc)
            return PRResult(None, work_branch, head_before, "commit")

        # 5. Push.
        try:
            _git("push", "-u", remote, work_branch, cwd=wt_path)
        except _SUBPROC_ERRORS as exc:
            logger.warning("pr_writer: push failed: %s", exc)
            return PRResult(None, work_branch, head_before, "push")
        pushed = True

        # 6. Open the draft PR — from the worktree (repo convention). The
        # branch is kept on gh failure: it is pushed, so it's a retry
        # candidate / inspectable head.
        try:
            proc = subprocess_runner(
                [
                    gh_bin,
                    "pr",
                    "create",
                    "--draft",
                    "--head",
                    work_branch,
                    "--title",
                    pr_title,
                    "--body",
                    pr_body,
                ],
                cwd=str(wt_path),
                capture_output=True,
                text=True,
                timeout=gh_timeout_s,
                check=True,
                env=scrubbed_env(),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("pr_writer: gh pr create unavailable: %s", exc)
            return PRResult(None, work_branch, head_before, "gh_unavailable")
        except subprocess.CalledProcessError as exc:
            logger.warning(
                "pr_writer: gh pr create exited %d: %s",
                exc.returncode,
                (exc.stderr or "")[:400],
            )
            return PRResult(None, work_branch, head_before, "gh_failed")
    finally:
        # 7. Unconditional cleanup — runs on success, on every error-token
        # return above, and on any unexpected exception. Worktree first (a
        # branch checked out in a worktree can't be deleted), then the branch
        # if nothing was pushed.
        patch_path.unlink(missing_ok=True)
        if wt_created:
            _remove_worktree(wt_path)
            if not pushed:
                _delete_branch(work_branch)

    pr_url = extract_pr_url(proc.stdout)
    if pr_url is None:
        logger.warning("pr_writer: gh pr create returned no URL: %r", (proc.stdout or "")[:400])
        return PRResult(None, work_branch, head_before, "no_url")
    logger.info("pr_writer: opened PR %s", pr_url)
    return PRResult(pr_url, work_branch, head_before, None)


__all__ = [
    "PRResult",
    "draft_pr_from_diff",
    "extract_pr_url",
    "scrubbed_env",
]
