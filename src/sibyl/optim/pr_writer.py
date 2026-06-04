"""Generic "apply a diff → open a draft PR" helper.

Extracted from ``sibyl.learning.kill_switch_investigator._open_pr`` so the
kill-switch investigator and the prompt optimizer share one tested implementation
of the branch → apply → commit → push → ``gh pr create --draft`` → restore-HEAD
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
* **HEAD is always restored.** On success *and* every failure path the helper
  returns the working tree to the commit it started on, so a long-lived checkout
  (the kill-switch daemon, or an operator workstation) is never left sitting on a
  throwaway branch. The remote branch is preserved when it has already been
  pushed (it is the PR's head, or a retry candidate).
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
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
    it is ``None`` on success.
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
    """Apply ``diff`` on a fresh ``branch`` and open a draft PR.

    Sequence (each git call uses :func:`scrubbed_env`):

    1. snapshot HEAD (``git rev-parse HEAD``)
    2. ``git checkout -B <branch>``
    3. ``git apply --3way <patch>``
    4. ``git add -A`` + ``git commit -m <commit_message>``
    5. ``git push -u <remote> <branch>``
    6. ``gh pr create --draft --head <branch> --title <pr_title> --body <pr_body>``
    7. restore HEAD to the pre-run commit (branch kept — it is the PR head)

    Returns a :class:`PRResult`. Never raises: any failure is logged, HEAD is
    restored, and the error token is reported on the result. The caller is
    responsible for pre-validating that ``diff`` applies (``git apply --check``)
    if it wants to distinguish "won't apply" from other failures before calling.
    """
    repo_dir = Path(repo_dir)
    cwd = str(repo_dir)

    def _git(*args: str) -> str:
        proc = subprocess_runner(
            [git_bin, *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=git_timeout_s,
            env=scrubbed_env(),
        )
        return proc.stdout

    def _restore_head(head_before: str, delete_branch: str | None) -> None:
        try:
            _git("checkout", head_before)
        except subprocess.CalledProcessError:
            logger.debug("pr_writer: HEAD restore failed", exc_info=True)
        if delete_branch is not None:
            try:
                # Best-effort local-branch delete; the remote branch (if any)
                # is left in place.
                _git("branch", "-D", delete_branch)
            except subprocess.CalledProcessError:
                pass

    # 1. Snapshot HEAD so we can restore on any outcome.
    try:
        head_before = _git("rev-parse", "HEAD").strip()
    except subprocess.CalledProcessError as exc:
        logger.warning("pr_writer: rev-parse HEAD failed (%s); aborting PR creation", exc)
        return PRResult(pr_url=None, branch=branch, head_before=None, error="rev_parse")

    scratch = Path(scratch_dir) if scratch_dir is not None else Path(tempfile.mkdtemp())
    scratch.mkdir(parents=True, exist_ok=True)
    patch_path = Path(tempfile.mkstemp(suffix=".patch", dir=str(scratch))[1])
    patch_path.write_text(diff)

    try:
        # 2. Fresh branch off current HEAD.
        try:
            _git("checkout", "-B", branch)
        except subprocess.CalledProcessError as exc:
            logger.warning("pr_writer: checkout -B failed: %s", exc)
            _restore_head(head_before, None)
            return PRResult(None, branch, head_before, "checkout")

        # 3. Apply the diff. --recount forgives wrong @@ hunk line-counts
        # (a common LLM-diff corruption) by recomputing them from the body,
        # so a patch that passed the caller's pre-validation `git apply
        # --check --recount` also applies here instead of failing the parse.
        try:
            _git("apply", "--recount", "--3way", str(patch_path))
        except subprocess.CalledProcessError as exc:
            logger.warning("pr_writer: git apply failed: %s", exc)
            _restore_head(head_before, branch)
            return PRResult(None, branch, head_before, "apply")

        # 4. Stage + commit.
        try:
            _git("add", "-A")
            _git("commit", "-m", commit_message)
        except subprocess.CalledProcessError as exc:
            logger.warning("pr_writer: commit failed: %s", exc)
            _restore_head(head_before, branch)
            return PRResult(None, branch, head_before, "commit")

        # 5. Push.
        try:
            _git("push", "-u", remote, branch)
        except subprocess.CalledProcessError as exc:
            logger.warning("pr_writer: push failed: %s", exc)
            _restore_head(head_before, branch)
            return PRResult(None, branch, head_before, "push")

        # 6. Open the draft PR.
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
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=gh_timeout_s,
                check=True,
                env=scrubbed_env(),
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            logger.warning("pr_writer: gh pr create unavailable: %s", exc)
            _restore_head(head_before, None)
            return PRResult(None, branch, head_before, "gh_unavailable")
        except subprocess.CalledProcessError as exc:
            logger.warning(
                "pr_writer: gh pr create exited %d: %s",
                exc.returncode,
                (exc.stderr or "")[:400],
            )
            _restore_head(head_before, None)
            return PRResult(None, branch, head_before, "gh_failed")
    finally:
        patch_path.unlink(missing_ok=True)

    # 7. Restore HEAD (branch kept — it is the PR head).
    _restore_head(head_before, None)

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
