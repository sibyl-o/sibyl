"""Tests for scripts/check_worktree_drift.sh — the worktree-drift tripwire.

The tripwire flags uncommitted TRACKED-file edits on a checkout (prod diverging
from main) while treating untracked runtime artifacts as expected. These stand the
shell script up against a throwaway git repo so a refactor that breaks the
tracked-vs-untracked distinction (or the always-exit-0 observe-only contract)
fails loudly.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_worktree_drift.sh"


def _init_repo(root: Path) -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    _git("init", "-q")
    _git("config", "user.email", "t@t")
    _git("config", "user.name", "t")
    # Never inherit a developer's global commit.gpgsign — signing a throwaway commit
    # would block on the (TTY-less) signing agent and hang the test.
    _git("config", "commit.gpgsign", "false")
    _git("config", "tag.gpgsign", "false")
    (root / "tracked.txt").write_text("hello\n")
    _git("add", ".")
    _git("commit", "-qm", "init")


def _run(root: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.pop("SLACK_WEBHOOK_URL", None)  # never fire a real webhook from a test
    return subprocess.run(
        ["/bin/bash", str(_SCRIPT)],
        cwd=root,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


class TestWorktreeDrift:
    def test_clean_tree_reports_clean(self, tmp_path: Path) -> None:
        _init_repo(tmp_path)
        result = _run(tmp_path)
        assert result.returncode == 0
        assert "clean" in result.stdout
        # (the "DRIFT" of the WORKTREE_DRIFT_WATCH marker is in every line — assert on
        # the drift SIGNAL, not the substring)
        assert "WORKTREE_DRIFT_WATCH: DRIFT" not in result.stdout

    def test_untracked_file_is_not_drift(self, tmp_path: Path) -> None:
        # Untracked runtime artifacts (`??`) are expected on gmk → NOT drift.
        _init_repo(tmp_path)
        (tmp_path / "runtime_artifact.log").write_text("noise")
        result = _run(tmp_path)
        assert result.returncode == 0
        assert "clean" in result.stdout
        assert "WORKTREE_DRIFT_WATCH: DRIFT" not in result.stdout

    def test_tracked_modification_is_drift(self, tmp_path: Path) -> None:
        _init_repo(tmp_path)
        (tmp_path / "tracked.txt").write_text("modified\n")
        result = _run(tmp_path)
        # observe-only: always exit 0 — the WORKTREE_DRIFT_WATCH line is the signal.
        assert result.returncode == 0
        assert "WORKTREE_DRIFT_WATCH: DRIFT" in result.stdout
        assert "tracked.txt" in result.stdout

    def test_non_git_dir_is_failure_not_false_clean(self, tmp_path: Path) -> None:
        # A non-repo (or locked/broken git) must log a FAILURE, never falsely report
        # "clean" — a silent false-negative is the exact gap this tripwire closes.
        result = _run(tmp_path)  # tmp_path has no git repo
        assert result.returncode == 0  # observe-only
        assert "clean" not in result.stdout
        assert "git status FAILED" in result.stderr

    def test_staged_new_file_is_drift(self, tmp_path: Path) -> None:
        # A staged (tracked) addition is drift too — only literally-untracked is exempt.
        _init_repo(tmp_path)
        (tmp_path / "added.txt").write_text("x")
        subprocess.run(["git", "add", "added.txt"], cwd=tmp_path, check=True, capture_output=True)
        result = _run(tmp_path)
        assert "WORKTREE_DRIFT_WATCH: DRIFT" in result.stdout
        assert "added.txt" in result.stdout
