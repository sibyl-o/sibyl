"""cleanup_models skip-worktree-before-remove (ADR-011 addendum).

Archiving/deleting a *tracked* model dir used to leave a `D` in the prod
working tree (the gmk drift class — e.g. `D models/equities_v8c/*`). cleanup now
`git update-index --skip-worktree`s the tracked files first, so the removal is
hidden and a plain `git pull` on the box stays clean. The bytes still live in
`models/_archive/` + borg; only git's view of the now-deleted tracked path is
suppressed.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest


def _load_module():
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "cleanup_models", repo_root / "scripts" / "cleanup_models.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cleanup():
    return _load_module()


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"], check=True)
    # The dev machine signs commits (Secretive Touch ID); a headless test commit
    # can't, so disable signing for this scratch repo.
    subprocess.run(["git", "-C", str(tmp_path), "config", "commit.gpgsign", "false"], check=True)
    return tmp_path


def _commit_model_dir(repo: Path, name: str) -> Path:
    d = repo / "models" / name
    d.mkdir(parents=True)
    (d / "model.json").write_text("{}")
    (d / "metadata.json").write_text("{}")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    return d


def _status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True
    ).stdout


def test_skip_worktree_tracked_hides_a_subsequent_dir_removal(cleanup, git_repo):
    # Mirror prod: models/_archive/ is gitignored (that's where cleanup moves to).
    (git_repo / ".gitignore").write_text("models/_archive/\n")
    subprocess.run(["git", "-C", str(git_repo), "add", ".gitignore"], check=True)
    subprocess.run(["git", "-C", str(git_repo), "commit", "-qm", "ignore archive"], check=True)

    src = _commit_model_dir(git_repo, "old_v1")
    n = cleanup._skip_worktree_tracked(git_repo, src)
    assert n == 2  # model.json + metadata.json

    (git_repo / "models" / "_archive").mkdir(exist_ok=True)
    shutil.move(str(src), str(git_repo / "models" / "_archive" / "old_v1"))
    # Deletion of the tracked files is hidden + the gitignored archive copy is
    # invisible → a fully clean working tree (the whole point).
    status = _status(git_repo)
    assert status.strip() == "", f"expected clean tree, got:\n{status}"


def test_skip_worktree_tracked_noop_for_untracked_dir(cleanup, git_repo):
    d = git_repo / "models" / "untracked"
    d.mkdir(parents=True)
    (d / "x.json").write_text("{}")
    assert cleanup._skip_worktree_tracked(git_repo, d) == 0


def test_skip_worktree_tracked_noop_outside_git_repo(cleanup, tmp_path):
    d = tmp_path / "models" / "x"
    d.mkdir(parents=True)
    (d / "m.json").write_text("{}")
    # no git repo at tmp_path → returns 0, never raises (cleanup must not crash)
    assert cleanup._skip_worktree_tracked(tmp_path, d) == 0
