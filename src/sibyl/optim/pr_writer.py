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
  branch. The worktree is removed on success *and* every failure path; the
  branch ref survives worktree removal when it is the PR head (or a pushed
  retry candidate) and is deleted when nothing was pushed.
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
    step (the token is kept for contract stability). ``head_before`` is the
    source repo's HEAD at call time — also the base commit of the PR branch.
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
    """Apply ``diff`` on a fresh ``branch`` in a throwaway worktree and open a draft PR.

    Sequence (each git call uses :func:`scrubbed_env`):

    1. snapshot HEAD (``git rev-parse HEAD`` in ``repo_dir``)
    2. ``git worktree add -B <branch> <tmp> <head>`` — throwaway worktree,
       branch reset to the snapshot commit
    3. ``git apply --3way <patch>`` *in the worktree*
    4. ``git add -A`` + ``git commit -m <commit_message>`` *in the worktree*
    5. ``git push -u <remote> <branch>`` from the worktree
    6. ``gh pr create --draft --head <branch> --title <pr_title> --body
       <pr_body>`` with cwd = the worktree (repo convention)
    7. ``git worktree remove`` (branch ref kept — it is the PR head)

    ``repo_dir`` is never mutated: no branch switch, no staged changes, and any
    pre-existing uncommitted state is left untouched (the diff is the payload —
    both callers pass an in-memory patch, not working-tree edits). The worktree
    lives under ``scratch_dir`` when given (kill-switch investigator passes its
    artifact dir — real disk, not tmpfs) else a system temp dir; either way it
    is removed on every path, with ``rm -rf`` + ``git worktree prune`` as the
    fallback if ``git worktree remove --force`` itself fails.

    Returns a :class:`PRResult`. Never raises on subprocess failure: any
    failing step is logged, the worktree is cleaned up, and the error token is
    reported on the result. The caller is responsible for pre-validating that
    ``diff`` applies (``git apply --check``) if it wants to distinguish "won't
    apply" from other failures before calling.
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

    def _remove_worktree(wt: Path) -> None:
        """Remove the throwaway worktree; never let cleanup itself raise."""
        try:
            _git("worktree", "remove", "--force", str(wt), cwd=repo_dir)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            logger.debug("pr_writer: worktree remove failed; falling back to rm+prune")
            shutil.rmtree(wt, ignore_errors=True)
            try:
                _git("worktree", "prune", cwd=repo_dir)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
                logger.debug("pr_writer: worktree prune failed", exc_info=True)

    def _delete_branch(name: str) -> None:
        """Best-effort local-branch delete (only when nothing was pushed)."""
        try:
            _git("branch", "-D", name, cwd=repo_dir)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            pass

    # 1. Snapshot HEAD — the worktree's base commit and the PR's merge base.
    try:
        head_before = _git("rev-parse", "HEAD", cwd=repo_dir).strip()
    except subprocess.CalledProcessError as exc:
        logger.warning("pr_writer: rev-parse HEAD failed (%s); aborting PR creation", exc)
        return PRResult(pr_url=None, branch=branch, head_before=None, error="rev_parse")

    scratch = Path(scratch_dir) if scratch_dir is not None else Path(tempfile.mkdtemp())
    scratch.mkdir(parents=True, exist_ok=True)
    patch_path = Path(tempfile.mkstemp(suffix=".patch", dir=str(scratch))[1])
    patch_path.write_text(diff)
    wt_path = scratch / f"wt-{uuid.uuid4().hex[:12]}"

    try:
        # 2. Throwaway worktree with the branch force-reset to the snapshot.
        # -B fails if the branch is checked out in another worktree (incl. the
        # main checkout itself) — reported under the legacy "checkout" token.
        try:
            _git("worktree", "add", "-B", branch, str(wt_path), head_before, cwd=repo_dir)
        except subprocess.CalledProcessError as exc:
            logger.warning("pr_writer: worktree add failed: %s", exc)
            return PRResult(None, branch, head_before, "checkout")

        # 3. Apply the diff in the worktree. --recount forgives wrong @@ hunk
        # line-counts (a common LLM-diff corruption) by recomputing them from
        # the body, so a patch that passed the caller's pre-validation
        # `git apply --check --recount` also applies here instead of failing
        # the parse. The worktree is pristine at the snapshot commit, so a
        # dirty source checkout can't make the apply conflict.
        try:
            _git("apply", "--recount", "--3way", str(patch_path), cwd=wt_path)
        except subprocess.CalledProcessError as exc:
            logger.warning("pr_writer: git apply failed: %s", exc)
            _remove_worktree(wt_path)
            _delete_branch(branch)
            return PRResult(None, branch, head_before, "apply")

        # 4. Stage + commit (in the worktree — the session guard allows it).
        try:
            _git("add", "-A", cwd=wt_path)
            _git("commit", "-m", commit_message, cwd=wt_path)
        except subprocess.CalledProcessError as exc:
            logger.warning("pr_writer: commit failed: %s", exc)
            _remove_worktree(wt_path)
            _delete_branch(branch)
            return PRResult(None, branch, head_before, "commit")

        # 5. Push.
        try:
            _git("push", "-u", remote, branch, cwd=wt_path)
        except subprocess.CalledProcessError as exc:
            logger.warning("pr_writer: push failed: %s", exc)
            _remove_worktree(wt_path)
            _delete_branch(branch)
            return PRResult(None, branch, head_before, "push")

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
                    branch,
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
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            logger.warning("pr_writer: gh pr create unavailable: %s", exc)
            _remove_worktree(wt_path)
            return PRResult(None, branch, head_before, "gh_unavailable")
        except subprocess.CalledProcessError as exc:
            logger.warning(
                "pr_writer: gh pr create exited %d: %s",
                exc.returncode,
                (exc.stderr or "")[:400],
            )
            _remove_worktree(wt_path)
            return PRResult(None, branch, head_before, "gh_failed")
    finally:
        patch_path.unlink(missing_ok=True)

    # 7. Drop the worktree (branch ref kept — it is the PR head).
    _remove_worktree(wt_path)

    pr_url = extract_pr_url(proc.stdout)
    if pr_url is None:
        logger.warning("pr_writer: gh pr create returned no URL: %r", (proc.stdout or "")[:400])
        return PRResult(None, branch, head_before, "no_url")
    logger.info("pr_writer: opened PR %s", pr_url)
    return PRResult(pr_url, branch, head_before, None)


__all__ = [
    "PRResult",
    "draft_pr_from_diff",
    "extract_pr_url",
    "scrubbed_env",
]
