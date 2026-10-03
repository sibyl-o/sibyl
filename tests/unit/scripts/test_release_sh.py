"""scripts/release.sh relocks uv.lock, so the release commit keeps CI's `uv lock --check`
green (v1.1.1 readiness scan, 2026-10-03).

uv.lock records the project's own version. v1.0.0's release commit (8e85acce1) bumped
pyproject.toml and CHANGELOG.md only; the lock kept 0.4.1.dev0 until #995 relocked it.
Since #1009, CI's required config-validate runs `uv lock --check`. So the v1.1.1 cut,
done the same way, would have turned main red.

The REAL release.sh runs here, end to end, in a sandbox:
- a local bare "origin";
- the real uv, offline, on a dependency-free project;
- an SSH-signed tag from a throwaway key;
- a stand-in gh;
- git config isolated from the operator's own (no Yubikey prompt, no global signing).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_RELEASE = _REPO / "scripts" / "release.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("uv") is None or shutil.which("ssh-keygen") is None,
    reason="needs uv and ssh-keygen",
)

_CHANGELOG = "# Changelog\n\n## [Unreleased]\n\n- a change\n\n## [1.0.0] — 2026-06-15\n\n- first\n"


def _pyproject(requires: str = ">=3.11") -> str:
    return (
        f'[project]\nname = "sibyl"\nversion = "1.0.1-dev"\nrequires-python = "{requires}"\n'
        "dependencies = []\n"
    )


def _env(tmp_path: Path, path: str) -> dict[str, str]:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.touch()
    return dict(
        os.environ,
        PATH=path,
        HOME=str(tmp_path),
        GIT_CONFIG_GLOBAL=str(gitconfig),
        GIT_CONFIG_NOSYSTEM="1",
        UV_OFFLINE="1",
    )


def _run(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


def _sandbox(tmp_path: Path, *, stale_lock: bool = False) -> tuple[Path, Path, dict[str, str]]:
    """A bare origin and a clone on main, holding pyproject.toml, CHANGELOG.md and a uv.lock
    that is current, or STALE (locked for another requires-python and never relocked)."""
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    gh = fakebin / "gh"
    gh.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{tmp_path}/gh.log"\nexit 0\n')
    gh.chmod(0o755)
    env = _env(tmp_path, f"{fakebin}:{os.environ['PATH']}")
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    assert (
        _run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], tmp_path, env).returncode
        == 0
    )
    work.mkdir()
    for args in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.name", "release-test"],
        ["git", "config", "user.email", "release@test.invalid"],
        ["git", "config", "commit.gpgsign", "false"],
        ["git", "config", "gpg.format", "ssh"],
    ):
        assert _run(args, work, env).returncode == 0
    key = tmp_path / "signing_key"
    assert (
        _run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], tmp_path, env
        ).returncode
        == 0
    )
    assert _run(["git", "config", "user.signingkey", f"{key}.pub"], work, env).returncode == 0
    (work / "CHANGELOG.md").write_text(_CHANGELOG)
    (work / "pyproject.toml").write_text(_pyproject(">=3.10" if stale_lock else ">=3.11"))
    lock = _run(["uv", "lock", "--quiet"], work, env)
    assert lock.returncode == 0, lock.stderr
    if stale_lock:
        (work / "pyproject.toml").write_text(_pyproject(">=3.11"))  # never relocked
    for args in (
        ["git", "add", "pyproject.toml", "CHANGELOG.md", "uv.lock"],
        ["git", "commit", "-q", "-m", "init"],
        ["git", "remote", "add", "origin", str(origin)],
        ["git", "push", "-q", "-u", "origin", "main"],
    ):
        done = _run(args, work, env)
        assert done.returncode == 0, (args, done.stderr)
    return origin, work, env


def test_the_release_commit_relocks_and_keeps_uv_lock_check_green(tmp_path) -> None:
    origin, work, env = _sandbox(tmp_path)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode == 0, (done.stdout, done.stderr)
    # the release commit carries the relock with the bump
    files = _run(["git", "show", "--name-only", "--format=", "main"], origin, env).stdout.split()
    assert sorted(files) == ["CHANGELOG.md", "pyproject.toml", "uv.lock"]
    lock = _run(["git", "show", "main:uv.lock"], origin, env).stdout
    assert 'name = "sibyl"\nversion = "1.1.1"' in lock
    # what CI's required config-validate runs, on a fresh checkout of what was pushed
    fresh = tmp_path / "fresh"
    assert _run(["git", "clone", "-q", str(origin), str(fresh)], tmp_path, env).returncode == 0
    check = _run(["uv", "lock", "--check"], fresh, env)
    assert check.returncode == 0, check.stderr
    # and the rest of the release still happened: the signed tag, the GitHub release
    assert (
        "refs/tags/v1.1.1"
        in _run(["git", "ls-remote", "--tags", str(origin)], tmp_path, env).stdout
    )
    assert "SSH SIGNATURE" in _run(["git", "cat-file", "-p", "v1.1.1"], origin, env).stdout
    assert (tmp_path / "gh.log").read_text().startswith("release create v1.1.1 ")


def test_a_stale_lock_on_main_stops_the_release_before_anything_is_pushed(tmp_path) -> None:
    """The relock may change only sibyl's own version line. A lock that was not current
    (here: locked for another requires-python) would fold unreviewed resolution changes
    into a release commit. The script stops before the commit, the tag and the push."""
    origin, work, env = _sandbox(tmp_path, stale_lock=True)
    head_before = _run(["git", "rev-parse", "main"], origin, env).stdout
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert "changed more than sibyl's own version" in done.stderr, done.stderr
    assert _run(["git", "rev-parse", "main"], origin, env).stdout == head_before
    assert "v1.1.1" not in _run(["git", "ls-remote", "--tags", str(origin)], tmp_path, env).stdout
    assert not (tmp_path / "gh.log").exists()


def test_no_uv_stops_the_release_before_any_file_is_touched(tmp_path) -> None:
    origin, work, env = _sandbox(tmp_path)
    # a PATH with every tool release.sh reaches before step 4, and no uv
    nouv = tmp_path / "nouv"
    nouv.mkdir()
    for tool in (
        "bash",
        "git",
        "python3",
        "awk",
        "tr",
        "grep",
        "date",
        "mktemp",
        "cp",
        "rm",
        "cat",
    ):
        found = shutil.which(tool)
        assert found, tool
        (nouv / tool).symlink_to(found)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, dict(env, PATH=str(nouv)))
    assert done.returncode == 1
    assert "uv not found" in done.stderr, done.stderr
    assert (work / "pyproject.toml").read_text() == _pyproject()
    assert _run(["git", "status", "--porcelain"], work, env).stdout == ""


def test_a_lock_the_guard_cannot_read_is_named_not_guessed(tmp_path) -> None:
    """A uv.lock whose sibyl entry is not laid out the way the guard reads it (here,
    `version` before `name`) is refused as unreadable, by name, before anything is
    pushed. It is never compared as if the guard had found the entry."""
    origin, work, env = _sandbox(tmp_path)
    lock = (work / "uv.lock").read_text()
    swapped = lock.replace(
        'name = "sibyl"\nversion = "1.0.1.dev0"', 'version = "1.0.1.dev0"\nname = "sibyl"'
    )
    assert swapped != lock
    (work / "uv.lock").write_text(swapped)
    for args in (["git", "commit", "-q", "-am", "an unusual lock"], ["git", "push", "-q"]):
        assert _run(args, work, env).returncode == 0
    head_before = _run(["git", "rev-parse", "main"], origin, env).stdout
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert "does not hold exactly one sibyl package entry" in done.stderr, done.stderr
    assert _run(["git", "rev-parse", "main"], origin, env).stdout == head_before
