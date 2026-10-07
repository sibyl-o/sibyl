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

Every exit before the release commit succeeds must leave everything as the preflight
found it: a clean tree, nothing staged, the same local HEAD, no tag, an untouched origin,
and no GitHub release. That covers a refusal, and (rounds 2-3) an unhandled error, SIGINT,
SIGTERM and a failed commit too. A restore that fails keeps its backups and claims nothing.
After the commit, a failed tag or push prints a one-line undo that works.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_RELEASE = _REPO / "scripts" / "release.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("uv") is None or shutil.which("ssh-keygen") is None,
    reason="needs uv and ssh-keygen",
)

_CHANGELOG = "# Changelog\n\n## [Unreleased]\n\n- a change\n\n## [1.0.0] — 2026-06-15\n\n- first\n"
#: the three files the release edits, and restores on any exit before its commit
_EDITED = ("pyproject.toml", "uv.lock", "CHANGELOG.md")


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
    ``reject_tags``: origin's ``update`` hook refuses every tag ref and accepts main."""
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
        # `update` runs once PER REF, so it refuses the tag and accepts main (round 2). A
        # pre-receive refusal fails the whole push, atomic or not, and so tells nothing.
        hook = origin / "hooks" / "update"
        hook.write_text(
            '#!/usr/bin/env bash\ncase "$1" in refs/tags/*) echo "tags refused here" >&2; exit 1 ;; esac\n'
            "exit 0\n"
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
        "changelog": (work / "CHANGELOG.md").read_text(),
    }


def _assert_untouched(tmp_path: Path, before: dict[str, str], after: dict[str, str]) -> None:
    assert after == before
    assert before["tree"] == "" and before["local_tag"] == ""
    assert not (tmp_path / "gh.log").exists()


def test_the_release_commit_relocks_and_keeps_uv_lock_check_green(tmp_path) -> None:
    origin, work, env = _sandbox(tmp_path)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode == 0, (done.stdout, done.stderr)
    # the rollback was disarmed by the commit: nothing was restored over the release
    assert _ok(["git", "status", "--porcelain"], work, env) == ""
    assert "git reset --hard" not in done.stderr, done.stderr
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
    could resolve. The script stops and RESTORES the files it edited: everything is as the
    preflight found it."""
    origin, work, env = _sandbox(tmp_path, stale=stale)
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert refused in done.stderr, done.stderr
    assert "pyproject.toml, uv.lock and CHANGELOG.md are restored" in done.stderr, done.stderr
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


def _undo(done: subprocess.CompletedProcess) -> str:
    """The one-line undo a failed tag or push prints (round 3), and that it says why."""
    assert "the release commit is LOCAL only; origin is untouched" in done.stderr, done.stderr
    assert "are restored" not in done.stderr, done.stderr
    lines = re.findall(r"^ {7}(git reset --hard .*)$", done.stderr, re.M)
    assert len(lines) == 1, done.stderr
    return lines[0]


def _local_release_commit_only(origin: Path, work: Path, env: dict[str, str], before) -> None:
    """Past the boundary nothing is restored: the release commit stays, on a clean tree,
    and origin is untouched."""
    assert _ok(["git", "status", "--porcelain"], work, env) == ""
    assert _ok(["git", "rev-parse", "HEAD~1"], work, env) == before["head"]
    assert _ok(["git", "rev-parse", "main"], origin, env) == before["origin_main"]
    assert _ok(["git", "ls-remote", "--tags", str(origin)], work, env) == before["origin_tags"]


def test_main_and_the_tag_are_published_together_or_not_at_all(tmp_path) -> None:
    """ONE atomic push (round 1). Here origin's `update` hook refuses the tag ref and
    accepts main (round 2), so a push without --atomic would land main with no tag beside
    it. Atomic: neither lands, and no GitHub release is made. The commit and the tag stay
    LOCAL, and the printed undo (round 3) takes the clone back to the preflight state."""
    origin, work, env = _sandbox(tmp_path, reject_tags=True)
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert "tags refused here" in done.stderr, done.stderr
    _local_release_commit_only(origin, work, env, before)
    undo = _undo(done)
    assert undo == "git reset --hard origin/main && git tag -d v1.1.1"
    _ok(["bash", "-c", undo], work, env)
    _assert_untouched(tmp_path, before, _state(origin, work, env))


def test_a_failed_tag_leaves_a_local_commit_and_prints_its_undo(tmp_path) -> None:
    """The tag is signed AFTER the commit (round 3). Here signing fails (the signing key
    is gone), so the commit is local only: nothing is restored over it, nothing is pushed,
    and the undo has no `git tag -d`, because no tag was made."""
    origin, work, env = _sandbox(tmp_path)
    _ok(["git", "config", "user.signingkey", str(tmp_path / "no-such-key.pub")], work, env)
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert "info: committed release bump" in done.stdout, done.stdout
    assert _ok(["git", "tag", "-l", "v1.1.1"], work, env) == ""
    _local_release_commit_only(origin, work, env, before)
    undo = _undo(done)
    assert undo == "git reset --hard origin/main"
    _ok(["bash", "-c", undo], work, env)
    _assert_untouched(tmp_path, before, _state(origin, work, env))


def test_a_failed_github_release_after_the_push_prints_no_undo(tmp_path) -> None:
    """Once main and the tag are on origin, resetting is not the recovery, and "origin is
    untouched" would be false: a failing `gh release create` prints no undo."""
    origin, work, env = _sandbox(tmp_path)
    (tmp_path / "fakebin" / "gh").write_text('#!/usr/bin/env bash\necho "gh is down" >&2\nexit 1\n')
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert "gh is down" in done.stderr, done.stderr
    assert "refs/tags/v1.1.1" in _ok(["git", "ls-remote", "--tags", str(origin)], tmp_path, env)
    assert "LOCAL only" not in done.stderr and "git reset --hard" not in done.stderr, done.stderr


def test_a_failed_commit_restores_and_unstages_the_tree(tmp_path) -> None:
    """The boundary is the commit SUCCEEDING (round 3). A commit that fails (here a
    pre-commit hook refuses it; in a real cut, a signing timeout) is rolled back like any
    early exit: unstaged AND restored, so the tree is exactly as the preflight found it."""
    origin, work, env = _sandbox(tmp_path)
    hook = work / ".git" / "hooks" / "pre-commit"
    hook.write_text('#!/usr/bin/env bash\necho "commit refused here" >&2\nexit 1\n')
    hook.chmod(0o755)
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode != 0
    assert "commit refused here" in done.stderr, done.stderr
    assert "pyproject.toml, uv.lock and CHANGELOG.md are restored" in done.stderr, done.stderr
    assert "git reset --hard" not in done.stderr, done.stderr
    assert _ok(["git", "diff", "--cached", "--name-only"], work, env) == ""
    _assert_untouched(tmp_path, before, _state(origin, work, env))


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


def _ignore_nothing() -> None:
    # A runner that ignores SIGINT passes the ignore on to its children, and bash cannot
    # trap a signal that was ignored when it started.
    signal.signal(signal.SIGINT, signal.SIG_DFL)


@pytest.mark.parametrize(
    ("sig", "status"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)], ids=["SIGTERM", "SIGINT"]
)
def test_an_interrupt_right_after_the_bump_restores_the_tree(tmp_path, sig, status) -> None:
    """ANY exit before the commit restores, not only the two handled refusals (round 2).
    A stand-in uv marks that the relock started, then sleeps. pyproject.toml is already
    bumped at that moment. The test signals the whole process group, the way Ctrl-C (or
    a supervisor's SIGTERM) reaches a foreground job. The script exits with the signal's
    own failing status and leaves everything as the preflight found it."""
    origin, work, env = _sandbox(tmp_path)
    started = tmp_path / "relock-started"
    slow = tmp_path / "slow"
    slow.mkdir()
    uv = slow / "uv"
    uv.write_text(f'#!/usr/bin/env bash\ntouch "{started}"\nexec sleep 60\n')
    uv.chmod(0o755)
    env = dict(env, PATH=f"{slow}:{env['PATH']}")
    before = _state(origin, work, env)
    proc = subprocess.Popen(
        ["bash", str(_RELEASE), "v1.1.1"],
        cwd=work,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=_ignore_nothing,
    )
    try:
        deadline = time.monotonic() + 60
        while not started.exists():
            assert proc.poll() is None, proc.communicate()
            assert time.monotonic() < deadline, "the relock never started"
            time.sleep(0.05)
        assert 'version = "1.1.1"' in (work / "pyproject.toml").read_text()
        os.killpg(proc.pid, sig)
        out, err = proc.communicate(timeout=60)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    assert proc.returncode == status, (proc.returncode, out, err)
    assert "pyproject.toml, uv.lock and CHANGELOG.md are restored" in err, err
    _assert_untouched(tmp_path, before, _state(origin, work, env))


def test_an_unhandled_failure_after_the_relock_restores_the_tree(tmp_path) -> None:
    """An error `set -e` stops on, which no refusal handles, restores too (round 2). Here
    `date` fails in step 5, after the bump and a relock the guard accepted."""
    origin, work, env = _sandbox(tmp_path)
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "date").write_text('#!/bin/sh\necho "date: broken on purpose" >&2\nexit 1\n')
    (broken / "date").chmod(0o755)
    env = dict(env, PATH=f"{broken}:{env['PATH']}")
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode == 1, (done.stdout, done.stderr)
    assert "relocked uv.lock" in done.stdout, done.stdout
    assert "date: broken on purpose" in done.stderr, done.stderr
    assert "pyproject.toml, uv.lock and CHANGELOG.md are restored" in done.stderr, done.stderr
    _assert_untouched(tmp_path, before, _state(origin, work, env))


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes through a read-only file")
@pytest.mark.parametrize("stuck", [*_EDITED, "the index"])
def test_a_restore_that_fails_keeps_the_backups_and_claims_nothing(tmp_path, stuck) -> None:
    """The unstage and the three copies are each attempted on their own (rounds 2-3). A
    stand-in uv edits all three files, then blocks ONE step and fails: a read-only file
    blocks its copy, and a held `index.lock` blocks the unstage. That step fails and the
    others still run. The script names it, KEEPS every backup and prints how to restore
    by hand, exits non-zero, and does not claim the tree is restored."""
    origin, work, env = _sandbox(tmp_path)
    original = {name: (work / name).read_bytes() for name in _EDITED}
    stub = tmp_path / "stuck"
    stub.mkdir()
    uv = stub / "uv"
    block = "touch .git/index.lock" if stuck == "the index" else f"chmod a-w {stuck}"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        f"for f in {' '.join(_EDITED)}; do printf 'edited mid-release\\n' >> \"$f\"; done\n"
        f"{block}\n"
        "exit 1\n"
    )
    uv.chmod(0o755)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, dict(env, PATH=f"{stub}:{env['PATH']}"))
    assert done.returncode == 1, (done.stdout, done.stderr)
    assert f"the RESTORE FAILED for: {stuck}\n" in done.stderr, done.stderr
    assert "are restored" not in done.stderr, done.stderr
    kept = {m[2]: Path(m[1]) for m in re.finditer(r"^ +cp '([^']+)' (\S+)$", done.stderr, re.M)}
    assert sorted(kept) == sorted(_EDITED), done.stderr
    assert re.search(
        r"^ +git restore --staged -- pyproject.toml uv.lock CHANGELOG.md$", done.stderr, re.M
    )
    try:
        for name, backup in kept.items():
            assert backup.read_bytes() == original[name], name
        for name in _EDITED:
            if name == stuck:
                assert (work / name).read_bytes() != original[name], name
            else:
                assert (work / name).read_bytes() == original[name], name
    finally:
        for backup in kept.values():
            backup.unlink(missing_ok=True)
        (work / ".git" / "index.lock").unlink(missing_ok=True)


def test_a_tag_already_on_origin_is_found_in_a_large_tag_list(tmp_path):
    """#2492: `git ls-remote --tags origin | grep -q` under pipefail. Once origin's tag list
    outgrew the pipe buffer, an EARLY match read as absent and the preflight passed."""
    origin, work, env = _sandbox(tmp_path)
    sha = _ok(["git", "rev-parse", "main"], origin, env).strip()
    refs = f"create refs/tags/v1.1.1 {sha}\n" + "".join(
        f"create refs/tags/zz-filler-{i:05d} {sha}\n" for i in range(2000)
    )
    subprocess.run(
        ["git", "update-ref", "--stdin"], cwd=origin, env=env, input=refs, text=True, check=True
    )
    listing = _ok(["git", "ls-remote", "--tags", str(origin)], tmp_path, env)
    assert listing.splitlines()[0].endswith("refs/tags/v1.1.1")
    assert len(listing.encode()) > 2 * 65536
    before = _state(origin, work, env)
    done = _run(["bash", str(_RELEASE), "v1.1.1"], work, env)
    assert done.returncode == 1, (done.stdout, done.stderr)
    assert "tag 'v1.1.1' already exists on origin" in done.stderr, done.stderr
    _assert_untouched(tmp_path, before, _state(origin, work, env))
