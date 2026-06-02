"""Integration tests for the parallel-session guard ladder.

Exercises the layered guards by spinning up throwaway git repos in tmp_path
and shelling out to the actual scripts. No mocks — the scripts run end-to-end
against real `git` invocations so regressions in the bash logic surface here.

Covered:
- Layer 3 / Check 0: main checkout + claude/* branch → pre-commit rejects.
- Layer 3 / Checks 1-3: worktree happy path + branch-drift + dual-claim rejects.
- Layer 1: session_start_assert.sh aborts on main + claude/*, prints banner on
  worktree, soft-warns on stale worktree.
- Layer 2: _claude_git_pretool.sh blocks risky `git` invocations.
- new-claude-session.sh: origin-side claim probe.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
GUARD = SCRIPTS_DIR / "_session-guard.sh"
PRETOOL = SCRIPTS_DIR / "_claude_git_pretool.sh"
SESSION_START = SCRIPTS_DIR / "session_start_assert.sh"
INSTALL_HOOK = SCRIPTS_DIR / "install-session-hook.sh"


@pytest.fixture(autouse=True)
def _clear_guard_escape_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    # Hermetic: a leaked SIBYL_SESSION_GUARD_DISABLE (etc.) in the runner env
    # would disable the very guards these tests assert on → silent false-green
    # (the 2026-05-30 footgun where it was set process-wide for a whole
    # session). Clear them so the guard subprocesses always run for real.
    for var in (
        "SIBYL_SESSION_GUARD_DISABLE",
        "SIBYL_ALLOW_MAIN_GIT",
        "SIBYL_BRANCH_GUARD_DISABLE",
        "SIBYL_SESSION_ENTER_GUARD_DISABLE",
    ):
        monkeypatch.delenv(var, raising=False)


def _run(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Subprocess helper. Inherits HOME by default; tests override when needed.

    Always strips CLAUDE_CODE_REMOTE so we exercise the local-Mac path.
    The remote-bypass branch is covered separately by dedicated tests that
    set it back on explicitly.
    """
    merged_env = os.environ.copy()
    merged_env.pop("CLAUDE_CODE_REMOTE", None)
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=merged_env,
        input=stdin,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_repo(root: Path) -> None:
    """Initialise a bare-bones git repo with one commit on main."""
    _run(["git", "init", "-q", "-b", "main", str(root)], cwd=root.parent, check=True)
    _run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    _run(["git", "config", "user.name", "test"], cwd=root, check=True)
    _run(["git", "config", "commit.gpgsign", "false"], cwd=root, check=True)
    (root / "README").write_text("ok\n")
    _run(["git", "add", "README"], cwd=root, check=True)
    _run(["git", "commit", "-qm", "init"], cwd=root, check=True)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A fresh git repo with the session-guard hook installed."""
    root = tmp_path / "repo"
    root.mkdir()
    _init_repo(root)
    # Install the guard as pre-commit hook directly (don't depend on the
    # install-session-hook.sh script wiring, that's covered separately).
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    if hook.exists() or hook.is_symlink():
        hook.unlink()
    hook.symlink_to(GUARD)
    return root


# ─── Layer 3 / Check 0: main + claude/* hard-fail ──────────────────────────


def test_guard_blocks_claude_branch_commit_from_main(repo: Path) -> None:
    _run(["git", "checkout", "-qb", "claude/test-tag"], cwd=repo, check=True)
    (repo / "f.txt").write_text("hi\n")
    _run(["git", "add", "f.txt"], cwd=repo, check=True)
    r = _run(["git", "commit", "-m", "should-fail"], cwd=repo)
    assert r.returncode != 0, r.stdout + r.stderr
    # Guard is branch-agnostic now (2026-05-29/30): any non-main branch in the
    # main checkout is blocked, message no longer says "claude/*".
    assert "forbidden from the main checkout" in r.stderr


def test_guard_allows_main_branch_commit_from_main(repo: Path) -> None:
    (repo / "f.txt").write_text("hi\n")
    _run(["git", "add", "f.txt"], cwd=repo, check=True)
    r = _run(["git", "commit", "-m", "ok"], cwd=repo)
    assert r.returncode == 0, r.stdout + r.stderr


def test_guard_bypass_env_var(repo: Path) -> None:
    _run(["git", "checkout", "-qb", "claude/test-bypass"], cwd=repo, check=True)
    (repo / "f.txt").write_text("hi\n")
    _run(["git", "add", "f.txt"], cwd=repo, check=True)
    r = _run(
        ["git", "commit", "-m", "bypassed"],
        cwd=repo,
        env={"SIBYL_SESSION_GUARD_DISABLE": "1"},
    )
    assert r.returncode == 0, r.stdout + r.stderr


# ─── Layer 3 / Checks 1-3: worktree-owned branch enforcement ───────────────


@pytest.fixture()
def worktree(tmp_path: Path, repo: Path) -> tuple[Path, Path]:
    """Set up a worktree with a .claude-session.json and the guard installed."""
    wt = tmp_path / "repo-tag"
    _run(
        ["git", "worktree", "add", "-b", "claude/tag-2026-05-22", str(wt), "main"],
        cwd=repo,
        check=True,
    )
    # In a worktree git-dir != git-common-dir, so check 0 is a no-op here.
    (wt / ".claude-session.json").write_text(
        json.dumps(
            {
                "id": "tag",
                "worktree": str(wt),
                "branch": "claude/tag-2026-05-22",
                "created_at": "2026-05-22T00:00:00Z",
                "pid": 0,
            }
        )
    )
    # Hook lives under .git/worktrees/<name>/hooks/.
    hook_dir = Path(
        _run(["git", "rev-parse", "--git-path", "hooks"], cwd=wt, check=True).stdout.strip()
    )
    if not hook_dir.is_absolute():
        hook_dir = wt / hook_dir
    hook_dir.mkdir(parents=True, exist_ok=True)
    hook = hook_dir / "pre-commit"
    if hook.exists() or hook.is_symlink():
        hook.unlink()
    hook.symlink_to(GUARD)
    return repo, wt


def test_guard_allows_worktree_owned_branch_commit(worktree: tuple[Path, Path]) -> None:
    _, wt = worktree
    (wt / "f.txt").write_text("hi\n")
    _run(["git", "add", "f.txt"], cwd=wt, check=True)
    r = _run(["git", "commit", "-m", "ok"], cwd=wt)
    assert r.returncode == 0, r.stdout + r.stderr


def test_guard_blocks_drift_off_owned_branch(worktree: tuple[Path, Path]) -> None:
    repo, wt = worktree
    # Create a second branch in the worktree and switch to it. The session
    # file still claims claude/tag-2026-05-22.
    _run(["git", "checkout", "-qb", "drifted"], cwd=wt, check=True)
    (wt / "f.txt").write_text("hi\n")
    _run(["git", "add", "f.txt"], cwd=wt, check=True)
    r = _run(["git", "commit", "-m", "drifted"], cwd=wt)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "branch mismatch" in r.stderr


def test_guard_blocks_dual_claim(worktree: tuple[Path, Path], tmp_path: Path) -> None:
    _, wt = worktree
    # Create a fake $HOME with a registry that claims this worktree's branch
    # via a different session id.
    fake_home = tmp_path / "home"
    (fake_home / ".claude" / "plans").mkdir(parents=True)
    registry = fake_home / ".claude" / "plans" / "active-sessions.json"
    registry.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "id": "other-tag",
                        "worktree": "/somewhere/else",
                        "branch": "claude/tag-2026-05-22",
                        "created_at": "2026-05-22T00:00:00Z",
                    }
                ]
            }
        )
    )
    (wt / "f.txt").write_text("hi\n")
    _run(["git", "add", "f.txt"], cwd=wt, check=True)
    r = _run(["git", "commit", "-m", "should-fail"], cwd=wt, env={"HOME": str(fake_home)})
    assert r.returncode != 0, r.stdout + r.stderr
    assert "dual-session claim" in r.stderr


# ─── Layer 1: SessionStart assertion ───────────────────────────────────────


def test_session_start_aborts_main_checkout_on_claude_branch(repo: Path) -> None:
    _run(["git", "checkout", "-qb", "claude/main-precursor"], cwd=repo, check=True)
    r = _run([str(SESSION_START)], cwd=repo)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "MAIN CHECKOUT on" in r.stderr  # branch-agnostic banner (2026-05-30)


def test_session_start_clean_main(repo: Path) -> None:
    r = _run([str(SESSION_START)], cwd=repo)
    assert r.returncode == 0, r.stdout + r.stderr


def test_session_start_warns_on_stale_worktree(
    worktree: tuple[Path, Path],
) -> None:
    _, wt = worktree
    (wt / ".claude-session.json").unlink()
    r = _run([str(SESSION_START)], cwd=wt)
    assert r.returncode == 0
    assert "session warning" in r.stderr


# ─── Layer 2: PreToolUse(Bash) guard ───────────────────────────────────────


def _pretool_payload(command: str) -> str:
    return json.dumps(
        {
            "session_id": "test",
            "tool_name": "Bash",
            "tool_input": {"command": command, "description": "t"},
        }
    )


def test_pretool_blocks_claude_branch_commit_from_main(repo: Path) -> None:
    _run(["git", "checkout", "-qb", "claude/pretool-test"], cwd=repo, check=True)
    r = _run(
        [str(PRETOOL)],
        cwd=repo,
        stdin=_pretool_payload("git add ."),
    )
    assert r.returncode == 2, r.stdout + r.stderr
    assert "SESSION PRE-TOOL BLOCK" in r.stderr


def test_pretool_blocks_checkout_off_session_branch(
    worktree: tuple[Path, Path],
) -> None:
    _, wt = worktree
    r = _run(
        [str(PRETOOL)],
        cwd=wt,
        stdin=_pretool_payload("git checkout main"),
    )
    assert r.returncode == 2, r.stdout + r.stderr
    assert "checkout would leave session-owned branch" in r.stderr


def test_pretool_allows_checkout_back_to_session_branch(
    worktree: tuple[Path, Path],
) -> None:
    _, wt = worktree
    r = _run(
        [str(PRETOOL)],
        cwd=wt,
        stdin=_pretool_payload("git checkout claude/tag-2026-05-22"),
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_pretool_allows_path_restore(worktree: tuple[Path, Path]) -> None:
    _, wt = worktree
    r = _run(
        [str(PRETOOL)],
        cwd=wt,
        stdin=_pretool_payload("git checkout -- README"),
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_pretool_ignores_non_git_commands(repo: Path) -> None:
    r = _run([str(PRETOOL)], cwd=repo, stdin=_pretool_payload("ls -la"))
    assert r.returncode == 0


def test_pretool_bypass_env_var(repo: Path) -> None:
    _run(["git", "checkout", "-qb", "claude/bypass-pretool"], cwd=repo, check=True)
    r = _run(
        [str(PRETOOL)],
        cwd=repo,
        env={"SIBYL_SESSION_GUARD_DISABLE": "1"},
        stdin=_pretool_payload("git add ."),
    )
    assert r.returncode == 0, r.stdout + r.stderr


# ─── Remote-container bypass ───────────────────────────────────────────────


def test_guard_bypass_when_remote_container(repo: Path) -> None:
    """CLAUDE_CODE_REMOTE=true short-circuits all enforcement (each remote
    session has its own checkout; the bug class can't occur there)."""
    _run(["git", "checkout", "-qb", "claude/remote-test"], cwd=repo, check=True)
    (repo / "f.txt").write_text("hi\n")
    _run(["git", "add", "f.txt"], cwd=repo, check=True)
    r = _run(
        ["git", "commit", "-m", "remote ok"],
        cwd=repo,
        env={"CLAUDE_CODE_REMOTE": "true"},
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_session_start_bypass_when_remote_container(repo: Path) -> None:
    _run(["git", "checkout", "-qb", "claude/remote-start"], cwd=repo, check=True)
    r = _run(
        [str(SESSION_START)],
        cwd=repo,
        env={"CLAUDE_CODE_REMOTE": "true"},
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_pretool_bypass_when_remote_container(repo: Path) -> None:
    _run(["git", "checkout", "-qb", "claude/remote-pretool"], cwd=repo, check=True)
    r = _run(
        [str(PRETOOL)],
        cwd=repo,
        env={"CLAUDE_CODE_REMOTE": "true"},
        stdin=_pretool_payload("git add ."),
    )
    assert r.returncode == 0, r.stdout + r.stderr


# ─── install-session-hook.sh works on the main checkout ────────────────────


def test_install_hook_on_main_checkout(repo: Path) -> None:
    """install-session-hook.sh installed on a plain repo should land
    a working pre-commit. After install, a claude/* commit must fail."""
    # Remove the hook the fixture installed so we test the script end-to-end.
    hook = repo / ".git" / "hooks" / "pre-commit"
    if hook.exists() or hook.is_symlink():
        hook.unlink()
    r = _run([str(INSTALL_HOOK), str(repo)], cwd=repo)
    assert r.returncode == 0, r.stdout + r.stderr
    assert hook.is_symlink()
    # Now confirm the installed hook actually fires.
    _run(["git", "checkout", "-qb", "claude/install-test"], cwd=repo, check=True)
    (repo / "f.txt").write_text("hi\n")
    _run(["git", "add", "f.txt"], cwd=repo, check=True)
    commit = _run(["git", "commit", "-m", "should-fail"], cwd=repo)
    assert commit.returncode != 0, commit.stdout + commit.stderr
    assert "forbidden from the main checkout" in commit.stderr  # branch-agnostic
