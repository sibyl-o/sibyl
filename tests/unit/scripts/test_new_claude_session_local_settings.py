"""`new-claude-session.sh` must carry the per-machine Claude settings across.

`.claude/settings.local.json` is gitignored (`.gitignore` line 11), so
`git worktree add` cannot materialise it: until 2026-09-10 every worktree this
helper created started with the primary checkout's machine-local `env` block
missing. That is load-bearing, not cosmetic — the merge predicate
(`scripts/_claude_action_predicates.py`) reads `SIBYL_PANEL_AUTHORS` from the
harness environment and fails CLOSED when it is unset, and `docs/CI_GATES.md`
names that file as where an operator sets it. Every `gh pr merge` issued from a
worktree session was therefore refused.

These drive the REAL helper against a scratch repo under a scratch `$HOME`
(the helper writes `~/.claude/plans/active-sessions.json`), the same shape as
the other shell-script drivers in this package. Six behaviours are pinned:

  * the file is copied, byte-identically, when the primary checkout has one;
  * it is a COPY, not a symlink — a session may add worktree-specific
    permissions, and a symlink would write them back into the primary checkout;
  * an existing destination is NEVER overwritten;
  * a primary checkout without the file is not an error;
  * a DANGLING symlink at the destination is not written through (`-e` follows
    symlinks and reads one as absent; `cp` would then clobber its target);
  * the copy is REFUSED when the worktree's own `.gitignore` does not ignore the
    path — off a base predating `.gitignore` line 11 (7f01c847e, 2026-03-08) a
    plain `git add -A` would commit the operator's env block.

The last two are panel findings, each reproduced before it was fixed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
HELPER = REPO / "scripts" / "new-claude-session.sh"

# The helper shells out to these; copy the real ones so the test drives real
# behaviour rather than a stub that could not fail the way the helper does.
_SUPPORT_SCRIPTS = (
    "install-session-hook.sh",
    "_session-guard.sh",
    "_session-prepush-gate.sh",
)

_COPIED_LINE = ".claude/settings.local.json copied from"
_REFUSED_LINE = ".claude/settings.local.json NOT copied"

PRIMARY_JSON = '{"env": {"SIBYL_PANEL_AUTHORS": "primary-operator"}}\n'
WORKTREE_JSON = '{"env": {"SIBYL_PANEL_AUTHORS": "already-here"}}\n'
# Relative to `.claude/`; deliberately absent from every tree, so a symlink at
# `.claude/settings.local.json` pointing here dangles in the worktree.
SYMLINK_TARGET = "sentinel-target.json"


def _requirements() -> None:
    if not HELPER.exists():
        pytest.fail(f"helper missing: {HELPER}")
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    if shutil.which("jq") is None:
        pytest.skip("jq not installed — the helper refuses without it")


def _env(home: Path) -> dict[str, str]:
    """Real environment, but `$HOME` redirected.

    The helper appends to `$HOME/.claude/plans/active-sessions.json`; a test
    must never touch the operator's live session registry. Redirecting HOME also
    drops the global git config, so commit signing is off for free.
    """
    env = dict(os.environ)
    env["HOME"] = str(home)
    env.pop("VIRTUAL_ENV", None)
    return env


def _git(repo: Path, env: dict[str, str], *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True)


def _make_repo(tmp_path: Path, *, base: str = "ignored") -> tuple[Path, dict[str, str]]:
    """A scratch repo shaped like the primary checkout, committed on `main`.

    `base` picks what the WORKTREE's base commit carries at
    `.claude/settings.local.json`, which is what every guard in the helper keys
    off:

    ``ignored``
        Faithful to the real repo — the `.gitignore` line, nothing at the path.
    ``tracked_file``
        Ignored AND force-committed, so `git worktree add` materialises a file
        at the destination. Exercises the never-overwrite guard.
    ``unignored``
        No `.gitignore` line at all, as a base predating 7f01c847e (2026-03-08)
        would be. Exercises the check-ignore refusal.
    ``tracked_dangling_symlink``
        Ignored, with a force-committed symlink at the path whose target does
        not exist in the tree. `-e` reads that as absent; `cp` would write
        through it. Exercises the `-L` guard.
    """
    home = tmp_path / "home"
    home.mkdir()
    env = _env(home)

    repo = tmp_path / "sibyl"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(HELPER, repo / "scripts" / HELPER.name)
    for name in _SUPPORT_SCRIPTS:
        shutil.copy2(REPO / "scripts" / name, repo / "scripts" / name)
    (repo / ".claude").mkdir()
    if base != "unignored":
        (repo / ".gitignore").write_text(".claude/settings.local.json\n")

    subprocess.run(
        ["git", "init", "-b", "main", str(repo)], env=env, check=True, capture_output=True
    )
    _git(repo, env, "config", "user.name", "Test")
    _git(repo, env, "config", "user.email", "test@example.invalid")
    _git(repo, env, "add", "-A")

    # `-f`, because the path the base commit carries is also the ignored one.
    if base == "tracked_file":
        (repo / ".claude" / "settings.local.json").write_text(WORKTREE_JSON)
        _git(repo, env, "add", "-f", ".claude/settings.local.json")
    elif base == "tracked_dangling_symlink":
        (repo / ".claude" / "settings.local.json").symlink_to(SYMLINK_TARGET)
        _git(repo, env, "add", "-f", ".claude/settings.local.json")

    _git(repo, env, "commit", "-m", "base")
    # The source file is created AFTER the commit so it is never part of the
    # base tree — only the helper can put it into a worktree.
    return repo, env


def _run_helper(repo: Path, env: dict[str, str], tag: str) -> subprocess.CompletedProcess[str]:
    # Explicit base `main`: the helper defaults to origin/main and the scratch
    # repo has no remote.
    return subprocess.run(
        ["bash", str(repo / "scripts" / HELPER.name), tag, "main"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _assert_ok(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, (
        f"helper exited {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_worktree_inherits_the_primary_checkouts_settings_local(tmp_path: Path) -> None:
    """The gitignored per-machine settings land in the new worktree, byte-identical."""
    _requirements()
    repo, env = _make_repo(tmp_path)
    (repo / ".claude" / "settings.local.json").write_text(PRIMARY_JSON)

    result = _run_helper(repo, env, "inherit")
    _assert_ok(result)

    copied = tmp_path / "sibyl-inherit" / ".claude" / "settings.local.json"
    assert copied.is_file(), (
        f"worktree has no .claude/settings.local.json — SIBYL_PANEL_AUTHORS would be "
        f"unset and every merge from this session refused.\nstdout:\n{result.stdout}"
    )
    assert copied.read_bytes() == PRIMARY_JSON.encode()
    assert _COPIED_LINE in result.stdout, f"copy was silent.\nstdout:\n{result.stdout}"


def test_the_inherited_file_is_a_copy_not_a_symlink(tmp_path: Path) -> None:
    """A session may add worktree-specific permissions; they must not flow back."""
    _requirements()
    repo, env = _make_repo(tmp_path)
    source = repo / ".claude" / "settings.local.json"
    source.write_text(PRIMARY_JSON)

    _assert_ok(_run_helper(repo, env, "notlink"))

    copied = tmp_path / "sibyl-notlink" / ".claude" / "settings.local.json"
    assert copied.exists(), "nothing was carried into the worktree"
    assert not copied.is_symlink()
    copied.write_text('{"env": {"SIBYL_PANEL_AUTHORS": "worktree-only"}}\n')
    assert source.read_text() == PRIMARY_JSON, "editing the worktree copy mutated the primary"


def test_an_existing_settings_local_is_never_overwritten(tmp_path: Path) -> None:
    """A worktree that already has one has been customised — leave its bytes alone."""
    _requirements()
    repo, env = _make_repo(tmp_path, base="tracked_file")
    # Primary's on-disk copy differs from the committed one the worktree gets.
    (repo / ".claude" / "settings.local.json").write_text(PRIMARY_JSON)

    result = _run_helper(repo, env, "keepmine")
    _assert_ok(result)

    existing = tmp_path / "sibyl-keepmine" / ".claude" / "settings.local.json"
    assert existing.read_text() == WORKTREE_JSON, "helper clobbered the worktree's own settings"
    assert _COPIED_LINE not in result.stdout


def test_a_primary_checkout_without_the_file_is_not_an_error(tmp_path: Path) -> None:
    """Fresh clones have no settings.local.json; the helper must still succeed."""
    _requirements()
    repo, env = _make_repo(tmp_path)
    assert not (repo / ".claude" / "settings.local.json").exists()

    result = _run_helper(repo, env, "nosource")
    _assert_ok(result)

    assert not (tmp_path / "sibyl-nosource" / ".claude" / "settings.local.json").exists()
    assert _COPIED_LINE not in result.stdout


def test_a_dangling_symlink_at_the_destination_is_not_written_through(tmp_path: Path) -> None:
    """`-e` follows symlinks, so a dangling one reads as absent — and `cp` clobbers its target.

    Reproduced before the `-L` guard existed: `[[ -e dangling ]]` is false,
    `[[ -L dangling ]]` is true, and `cp src dangling` creates the *target* with
    the source's bytes. A base commit that tracks a symlink at this path is the
    only way one reaches a brand-new worktree.

    This pins the PROPERTY, not one token: two guards refuse it independently
    (`-L`, and `check-ignore` reporting a tracked path as not-ignored), so it
    goes red only when BOTH are removed — measured.
    """
    _requirements()
    repo, env = _make_repo(tmp_path, base="tracked_dangling_symlink")
    (repo / ".claude" / "settings.local.json").unlink()
    (repo / ".claude" / "settings.local.json").write_text(PRIMARY_JSON)

    result = _run_helper(repo, env, "dangling")
    _assert_ok(result)

    dst = tmp_path / "sibyl-dangling" / ".claude" / "settings.local.json"
    assert dst.is_symlink(), "the base's symlink was replaced"
    target = tmp_path / "sibyl-dangling" / ".claude" / SYMLINK_TARGET
    assert not target.exists(), f"cp wrote through the symlink and created {target}"
    assert _COPIED_LINE not in result.stdout


def test_the_copy_is_refused_when_the_worktree_does_not_ignore_the_path(tmp_path: Path) -> None:
    """Off a base predating `.gitignore` line 11, `git add -A` would commit the env block.

    The helper's whole "these bytes cannot be committed" argument is the
    WORKTREE's own `.gitignore`, and the base is caller-supplied. When the rule
    is absent the copy must not happen, and the reason must be printed.
    """
    _requirements()
    repo, env = _make_repo(tmp_path, base="unignored")
    (repo / ".claude" / "settings.local.json").write_text(PRIMARY_JSON)

    result = _run_helper(repo, env, "unignored")
    _assert_ok(result)

    dst = tmp_path / "sibyl-unignored" / ".claude" / "settings.local.json"
    assert not dst.exists(), (
        "copied the env block into a worktree where a plain 'git add -A' commits it"
    )
    assert _REFUSED_LINE in result.stderr, f"refusal was silent.\nstderr:\n{result.stderr}"
    assert _COPIED_LINE not in result.stdout
