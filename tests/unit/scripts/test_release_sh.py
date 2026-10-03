"""scripts/release.sh relocks uv.lock, so the release commit keeps CI's `uv lock --check`
green (v1.1.1 readiness scan, 2026-10-03; release tooling round 1).

uv.lock records the project's own version. v1.0.0's release commit (8e85acce1) bumped
pyproject.toml and CHANGELOG.md only; the lock kept 0.4.1.dev0 until #995 relocked it.
Since #1009, CI's required config-validate runs `uv lock --check`. So the v1.1.1 cut,
done the same way, would have turned main red.

The REAL release.sh runs here, end to end, in a sandbox:
- a local bare "origin";
- the real uv, offline, on a project whose only dependency is a local path package;
- an SSH-signed tag from a throwaway key;
- a stand-in gh;
- git config isolated from the operator's own (no Yubikey prompt, no global signing).

Every refusal must leave everything as the preflight found it: a clean tree, the same
local HEAD, no tag, an untouched origin, and no GitHub release.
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


def _pyproject(*, requires: str = ">=3.11", deps: str = '"dep"') -> str:
    return (
        f'[project]\nname = "sibyl"\nversion = "1.0.1-dev"\nrequires-python = "{requires}"\n'
        f'dependencies = [{deps}]\n\n[tool.uv.sources]\ndep = {{ path = "dep" }}\n'
    )


def _dep(version: str) -> str:
    return (
        f'[project]\nname = "dep"\nversion = "{version}"\nrequires-python = ">=3.11"\n\n'
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
    )


def _run(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


def _ok(args: list[str], cwd: Path, env: dict[str, str]) -> str:
    done = _run(args, cwd, env)
    assert done.returncode == 0, (args, done.stderr)
    return done.stdout


def _sandbox(tmp_path: Path, *, stale: str | None = None, reject_tags: bool = False):
    """A bare origin and a clone on main holding pyproject.toml, CHANGELOG.md, a local path
    dependency and a uv.lock. ``stale`` leaves the lock behind main on purpose:
    - "requires-python": requires-python moved after the lock was made;
    - "dependency": the path dependency moved 1.0.0 -> 1.1.0 (a real locked version);
    - "unresolvable": a dependency that only the network could resolve.
    ``reject_tags``: origin's pre-receive hook refuses every tag."""
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    gh = fakebin / "gh"
    gh.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{tmp_path}/gh.log"\nexit 0\n')
    gh.chmod(0o755)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.touch()
    env = dict(
        os.environ,
        PATH=f"{fakebin}:{os.environ['PATH']}",
        HOME=str(tmp_path),
        GIT_CONFIG_GLOBAL=str(gitconfig),
        GIT_CONFIG_NOSYSTEM="1",
        UV_OFFLINE="1",
    )
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _ok(["git", "init", "-q", "--bare", "-b", "main", str(origin)], tmp_path, env)
    if reject_tags:
        hook = origin / "hooks" / "pre-receive"
        hook.write_text(
            "#!/usr/bin/env bash\nwhile read -r old new ref; do\n"
            '  case "$ref" in refs/tags/*) echo "tags refused here" >&2; exit 1 ;; esac\n'
            "done\nexit 0\n"
        )
        hook.chmod(0o755)
    work.mkdir()
    for args in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.name", "release-test"],
        ["git", "config", "user.email", "release@test.invalid"],
        ["git", "config", "commit.gpgsign", "false"],
        ["git", "config", "gpg.format", "ssh"],
    ):
        _ok(args, work, env)
    key = tmp_path / "signing_key"
    _ok(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], tmp_path, env)
    _ok(["git", "config", "user.signingkey", f"{key}.pub"], work, env)
    (work / "dep" / "src" / "dep").mkdir(parents=True)
    (work / "dep" / "src" / "dep" / "__init__.py").touch()
    (work / "dep" / "pyproject.toml").write_text(_dep("1.0.0"))
    (work / "CHANGELOG.md").write_text(_CHANGELOG)
    (work / "pyproject.toml").write_text(_pyproject())
    _ok(["uv", "lock", "--offline", "--quiet"], work, env)
    if stale == "requires-python":
        (work / "pyproject.toml").write_text(_pyproject(requires=">=3.12"))
    elif stale == "dependency":
        (work / "dep" / "pyproject.toml").write_text(_dep("1.1.0"))
    elif stale == "unresolvable":
        (work / "pyproject.toml").write_text(_pyproject(deps='"dep", "no-such-package-zz9q"'))
    for args in (
        ["git", "add", "pyproject.toml", "CHANGELOG.md", "uv.lock", "dep"],
        ["git", "commit", "-q", "-m", "init"],
        ["git", "remote", "add", "origin", str(origin)],
        ["git", "push", "-q", "-u", "origin", "main"],
    ):
        _ok(args, work, env)
    return origin, work, env


def _state(origin: Path, work: Path, env: dict[str, str]) -> dict[str, str]:
    return {
        "tree": _ok(["git", "status", "--porcelain"], work, env),
        "head": _ok(["git", "rev-parse", "HEAD"], work, env),
        "local_tag": _ok(["git", "tag", "-l", "v1.1.1"], work, env),
        "origin_main": _ok(["git", "rev-parse", "main"], origin, env),
        "origin_tags": _ok(["git", "ls-remote", "--tags", str(origin)], work, env),
        "pyproject": (work / "pyproject.toml").read_text(),
        "lock": (work / "uv.lock").read_bytes().hex(),
    }


def _assert_untouched(tmp_path: Path, before: dict[str, str], after: dict[str, str]) -> None:
    assert after == before
    assert before["tree"] == "" and before["local_tag"] == ""
    assert not (tmp_path / "gh.log").exists()


def test_the_release_commit_relocks_and_keeps_uv_lock_check_green(tmp_path) -> None:
    origin, work, env = _sandbox(tmp_path)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode == 0, (done.stdout, done.stderr)
    # the release commit carries the relock with the bump, and nothing else
    files = _ok(["git", "show", "--name-only", "--format=", "main"], origin, env).split()
    assert sorted(files) == ["CHANGELOG.md", "pyproject.toml", "uv.lock"]
    lock = _ok(["git", "show", "main:uv.lock"], origin, env)
    assert 'name = "sibyl"\nversion = "1.1.1"' in lock
    assert 'name = "dep"\nversion = "1.0.0"' in lock
    # what CI's required config-validate runs, on a fresh checkout of what was pushed
    fresh = tmp_path / "fresh"
    _ok(["git", "clone", "-q", str(origin), str(fresh)], tmp_path, env)
    check = _run(["uv", "lock", "--check", "--offline"], fresh, env)
    assert check.returncode == 0, check.stderr
    # and the rest of the release still happened: the signed tag, the GitHub release
    assert "refs/tags/v1.1.1" in _ok(["git", "ls-remote", "--tags", str(origin)], tmp_path, env)
    assert "SSH SIGNATURE" in _ok(["git", "cat-file", "-p", "v1.1.1"], origin, env)
    assert (tmp_path / "gh.log").read_text().startswith("release create v1.1.1 ")


@pytest.mark.parametrize(
    ("stale", "refused"),
    [
        ("requires-python", "changed more than sibyl's own version"),
        ("dependency", "changed more than sibyl's own version"),
        ("unresolvable", "`uv lock --offline` failed"),
    ],
    ids=["a-stale-lock", "a-real-dependency-version-moves", "a-relock-that-needs-the-network"],
)
def test_a_lock_not_current_on_main_stops_the_release_and_restores_the_tree(
    tmp_path, stale, refused
) -> None:
    """The relock is OFFLINE and may change only sibyl's own version line. A lock that was
    not current folds unreviewed resolution changes into a release commit: here a
    requires-python change, a REAL dependency whose locked version moves (which a guard
    masking every `version` line would wave through), or a dependency only the network
    could resolve. The script stops and RESTORES pyproject.toml and uv.lock: everything is
    as the preflight found it."""
    origin, work, env = _sandbox(tmp_path, stale=stale)
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert refused in done.stderr, done.stderr
    assert "pyproject.toml and uv.lock are restored" in done.stderr, done.stderr
    _assert_untouched(tmp_path, before, _state(origin, work, env))


def test_a_line_ending_rewrite_is_a_change_too(tmp_path) -> None:
    """The guard compares BYTES (round 1). A relock that bumped sibyl's version and also
    rewrote every line ending to CRLF changed more than sibyl's version; read as text,
    with newlines normalised, it would look like the version alone. A stand-in uv does
    exactly that rewrite."""
    origin, work, env = _sandbox(tmp_path)
    crlf = tmp_path / "crlf"
    crlf.mkdir()
    uv = crlf / "uv"
    uv.write_text(
        "#!/usr/bin/env python3\nimport pathlib\n"
        "p = pathlib.Path('uv.lock')\n"
        "t = p.read_bytes().replace(b'version = \"1.0.1.dev0\"', b'version = \"1.1.1\"')\n"
        "p.write_bytes(t.replace(b'\\r\\n', b'\\n').replace(b'\\n', b'\\r\\n'))\n"
    )
    uv.chmod(0o755)
    env = dict(env, PATH=f"{crlf}:{env['PATH']}")
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert "changed more than sibyl's own version" in done.stderr, done.stderr
    _assert_untouched(tmp_path, before, _state(origin, work, env))


def test_main_and_the_tag_are_published_together_or_not_at_all(tmp_path) -> None:
    """ONE atomic push (round 1). Here origin refuses tags; with two pushes, main would
    already be on origin with no tag beside it. Atomic: neither lands, and no GitHub
    release is made."""
    origin, work, env = _sandbox(tmp_path, reject_tags=True)
    origin_main = _ok(["git", "rev-parse", "main"], origin, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert _ok(["git", "rev-parse", "main"], origin, env) == origin_main
    assert "v1.1.1" not in _ok(["git", "ls-remote", "--tags", str(origin)], tmp_path, env)
    assert not (tmp_path / "gh.log").exists()


def test_a_lock_the_guard_cannot_read_is_named_not_guessed(tmp_path) -> None:
    """A uv.lock whose sibyl entry is not laid out the way the guard reads it (here,
    `version` before `name`) is refused as unreadable, by name, and restored."""
    origin, work, env = _sandbox(tmp_path)
    lock = (work / "uv.lock").read_text()
    swapped = lock.replace(
        'name = "sibyl"\nversion = "1.0.1.dev0"', 'version = "1.0.1.dev0"\nname = "sibyl"'
    )
    assert swapped != lock
    (work / "uv.lock").write_text(swapped)
    _ok(["git", "commit", "-q", "-am", "an unusual lock"], work, env)
    _ok(["git", "push", "-q"], work, env)
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert "does not hold exactly one sibyl package entry" in done.stderr, done.stderr
    _assert_untouched(tmp_path, before, _state(origin, work, env))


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
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, dict(env, PATH=str(nouv)))
    assert done.returncode == 1
    assert "uv not found" in done.stderr, done.stderr
    _assert_untouched(tmp_path, before, _state(origin, work, env))


def test_the_relock_itself_asks_for_offline(tmp_path) -> None:
    """The script's own `uv lock` call is OFFLINE (round 1), whatever the caller's
    environment says: a relock that needs the network is a stale lock. A wrapper records
    the arguments, then runs the real uv; this run's env carries no UV_OFFLINE."""
    origin, work, env = _sandbox(tmp_path)
    real_uv = shutil.which("uv")
    wrap = tmp_path / "wrap"
    wrap.mkdir()
    uv = wrap / "uv"
    uv.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{tmp_path}/uv.log"\nexec "{real_uv}" "$@"\n'
    )
    uv.chmod(0o755)
    run_env = {k: v for k, v in env.items() if k != "UV_OFFLINE"}
    run_env["PATH"] = f"{wrap}:{env['PATH']}"
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, run_env)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert (tmp_path / "uv.log").read_text().splitlines() == ["lock --offline --quiet"]
