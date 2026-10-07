"""#2492: `cmd | grep -q` under `set -o pipefail` fails OPEN on a large input.

`grep -q` exits at its first match. A producer still writing then takes SIGPIPE, exits
141, and under pipefail the whole pipeline reads FALSE: "matched" becomes "no match".
Found in restart_stale_daemons.sh (#2495); this covers the other risky sites. Each test
drives the REAL script with an input larger than a pipe buffer (64 KiB) and the match
EARLY, which must still read TRUE. A CONTROL without the match checks the sandbox.

The action-predicate hook's two sites are covered in test_action_predicates.py, and
release.sh's in test_release_sh.py. The ratchet that keeps new `| grep -q` out of pipefail
scripts is test_pipefail_grep_q_ratchet.py.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
#: Well over a 64 KiB pipe buffer.
_FILLER_LINES = 4000


def _git(*args: str, cwd: Path, env: dict | None = None) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return done.stdout


def _isolated_env(tmp_path: Path, bindir: Path | None = None) -> dict[str, str]:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = t\n\temail = t@t.invalid\n[commit]\n\tgpgsign = false\n")
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        GIT_CONFIG_GLOBAL=str(gitconfig),
        GIT_CONFIG_NOSYSTEM="1",
    )
    if bindir is not None:
        env["PATH"] = f"{bindir}:{os.environ['PATH']}"
    return env


def _stub(bindir: Path, name: str, body: str) -> None:
    bindir.mkdir(exist_ok=True)
    (bindir / name).write_text("#!/usr/bin/env bash\n" + body + "\n")
    (bindir / name).chmod(0o755)


# ── worktree-gc: a live worktree must never read as idle ────────────────────────────────


def _gc_sandbox(tmp_path: Path, lsof_first_line: str, lsof_rc: int = 0) -> tuple[Path, Path, dict]:
    """A repo with one claude/* worktree whose PR is merged (so it is reaped unless
    live), and an lsof printing ~250 KB whose FIRST data line is `lsof_first_line`,
    then exiting `lsof_rc`."""
    main, wt = tmp_path / "main", tmp_path / "wt"
    bindir = tmp_path / "bin"
    env = _isolated_env(tmp_path, bindir)
    main.mkdir()
    _git("init", "-q", "-b", "main", cwd=main, env=env)
    (main / "f").write_text("x\n")
    _git("add", "f", cwd=main, env=env)
    _git("commit", "-q", "-m", "init", cwd=main, env=env)
    _git("worktree", "add", "-q", "-b", "claude/gc-test", str(wt), cwd=main, env=env)
    real_wt = os.path.realpath(wt)
    filler = "".join(
        f"proc{i} {1000 + i} t cwd DIR 1,16 640 123 /elsewhere/process-{i:05d}\n"
        for i in range(_FILLER_LINES)
    )
    listing = tmp_path / "lsof.txt"
    listing.write_text(
        "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
        + lsof_first_line.format(wt=real_wt)
        + filler
    )
    # Like the real lsof, the stub dies of a SIGPIPE while writing (141): `cat …; exit N`
    # would swallow that, and the old `| grep -q` form would pass.
    _stub(bindir, "lsof", f'cat "{listing}" || exit $?\nexit {lsof_rc}')
    _stub(bindir, "gh", 'case "$*" in *"pr list"*) echo 1 ;; esac')
    env["SIBYL_SESSIONS_REGISTRY"] = str(tmp_path / "no-registry.json")
    env.pop("CLAUDE_PROJECT_DIR", None)
    return main, Path(real_wt), env


def _gc(main: Path, env: dict) -> str:
    done = subprocess.run(
        ["bash", str(_REPO / "scripts/worktree-gc.sh")],
        cwd=main,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done.stdout + done.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_worktree_gc_reads_a_live_worktree_early_in_a_large_lsof_as_live(tmp_path):
    """Measured 2026-10-07 on the Mac: `lsof -d cwd` printed 80,630 bytes, and the
    `| grep -qF` form read a live worktree as idle. With --apply it would be reaped."""
    main, wt, env = _gc_sandbox(tmp_path, "zsh 4242 t cwd DIR 1,16 640 123 {wt}\n")
    out = _gc(main, env)
    assert f"skip (live session): {wt} [claude/gc-test]" in out, out[-800:]
    assert "would remove" not in out, out[-800:]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_worktree_gc_reads_a_live_worktree_as_live_when_lsof_exits_nonzero(tmp_path):
    """lsof exits 1 when it reports any error, after printing what it could list. Its
    output is captured before the grep, so under pipefail that status cannot turn a
    printed match into "idle"."""
    main, wt, env = _gc_sandbox(tmp_path, "zsh 4242 t cwd DIR 1,16 640 123 {wt}\n", lsof_rc=1)
    out = _gc(main, env)
    assert f"skip (live session): {wt} [claude/gc-test]" in out, out[-800:]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_control_worktree_gc_plans_to_remove_an_idle_merged_worktree(tmp_path):
    main, wt, env = _gc_sandbox(tmp_path, "zsh 4242 t cwd DIR 1,16 640 123 /somewhere/else\n")
    out = _gc(main, env)
    assert f"would remove: {wt} [claude/gc-test]" in out, out[-800:]


# ── the branch guard: a long command must not skip the guard ────────────────────────────


def _guard(tmp_path: Path, command: str) -> subprocess.CompletedProcess:
    repo = tmp_path / "repo"
    bindir = tmp_path / "bin"
    env = _isolated_env(tmp_path, bindir)
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo, env=env)
    _stub(bindir, "gh", 'case "$*" in *"pr list"*) echo 0 ;; esac')
    real = os.path.realpath(repo)
    env["SIBYL_REPO_PATH"] = real
    env.pop("SIBYL_BRANCH_GUARD_DISABLE", None)
    payload = {"tool_name": "Bash", "tool_input": {"command": command, "cwd": real}}
    return subprocess.run(
        ["bash", str(_REPO / "scripts/sibyl-branch-guard.sh")],
        input=json.dumps(payload),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


_HEREDOC = "x" * 200_000


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_branch_guard_blocks_a_large_commit_command_on_main(tmp_path):
    """`if ! echo "$CMD" | grep -qE '…git commit…'`: a big heredoc after the commit read as
    "not a commit", and the guard exited 0 without looking."""
    res = _guard(tmp_path, f"git commit -m x -F - <<'EOF'\n{_HEREDOC}\nEOF")
    assert res.returncode == 2, (res.returncode, res.stderr[-400:])
    assert "REFUSING git commit on local branch 'main'" in res.stderr


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_branch_guard_honours_a_bypass_at_the_head_of_a_large_command(tmp_path):
    """The bypass check failed the other way: SIGPIPE read as "no bypass", and a
    deliberate SIBYL_BRANCH_GUARD_DISABLE=1 commit was refused."""
    res = _guard(
        tmp_path, f"SIBYL_BRANCH_GUARD_DISABLE=1 git commit -m x -F - <<'EOF'\n{_HEREDOC}\nEOF"
    )
    assert res.returncode == 0, (res.returncode, res.stderr[-400:])


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_control_branch_guard_blocks_a_small_commit_on_main(tmp_path):
    assert _guard(tmp_path, "git commit -m x").returncode == 2


# ── auto_commit: a secret early in a large staged diff must be refused ──────────────────


def _key() -> str:
    """A key-SHAPED string, built at runtime so no secret-shaped literal sits here."""
    return "OPENAI" + "_API_" + "KEY=" + "A" * 24


def _auto_commit(tmp_path: Path, first_line: str) -> tuple[subprocess.CompletedProcess, Path]:
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    env = _isolated_env(tmp_path)
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path, env=env)
    _git("clone", "-q", str(origin), str(repo), cwd=tmp_path, env=env)
    _git("checkout", "-q", "-b", "main", cwd=repo, env=env)
    (repo / "seed").write_text("seed\n")
    _git("add", "seed", cwd=repo, env=env)
    _git("commit", "-q", "-m", "seed", cwd=repo, env=env)
    _git("push", "-q", "-u", "origin", "main", cwd=repo, env=env)
    (repo / "big.txt").write_text(
        first_line + "\n" + "".join(f"line {i:06d} of filler\n" for i in range(10_000))
    )
    env["SIBYL_AUTO_COMMIT_REPO"] = str(repo)
    done = subprocess.run(
        ["bash", str(_REPO / "deploy/claude-routines/auto_commit.sh"), "a test", "big.txt"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return done, origin


def test_auto_commit_refuses_a_secret_early_in_a_large_staged_diff(tmp_path):
    """Before: the staged diff (230,164 bytes) with a key on its first line read as "no
    secret", and it was committed and PUSHED (run against a sandbox origin, 2026-10-07)."""
    done, origin = _auto_commit(tmp_path, _key())
    assert done.returncode == 3, (done.returncode, done.stderr[-400:])
    assert "REFUSING: staged diff contains what looks like a secret" in done.stderr
    log = _git("log", "--format=%s", "main", cwd=origin)
    assert log.splitlines() == ["seed"], log


def test_control_auto_commit_commits_a_large_diff_with_no_secret(tmp_path):
    done, origin = _auto_commit(tmp_path, "no key here")
    assert done.returncode == 0, (done.returncode, done.stderr[-400:])
    assert _git("log", "-1", "--format=%s", "main", cwd=origin).startswith("[auto] a test")
