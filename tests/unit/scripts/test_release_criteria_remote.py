"""#1627 (b): the scorecard's production-side rows on an unreachable host, and --remote local.

The nightly release-gate sync runs on gmk's own self-hosted runners (user sibyl, group
sibyl), where `ssh gmk` failed with rc 255 ("Permission denied (publickey)"), so every
gmk-backed row read SKIP. run_remote's `2>/dev/null` hid the cause. Now:

- `--remote local` runs those probes on this host with no ssh, and the workflow passes it;
- one preflight asks the host first; if it cannot be reached, every production-side row is
  SKIP with the preflight's own stderr as the cause (never FAIL), and no probe runs;
- run_remote keeps stderr.

Local mode is only ever exercised here on sourced snippets with the env file and repo
pointed at tmp paths: CI itself runs on gmk's runners, where a real local-mode scorecard
would read production.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from .test_release_criteria_r_rows import _DOMAINS, _REPO, _SCRIPT, _rows

DENIED = "sibyl@gmk: Permission denied (publickey)."


def _bin(tmp_path: Path, *, ssh_rc: int, ssh_err: str = "", open_issues: str = "") -> Path:
    """A fake ssh that records argv and exits `ssh_rc` with `ssh_err` on stderr, and
    fake gh/uv that fail fast so the run is hermetic (gh answers `issue list` with
    `open_issues` when it is given)."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    (bindir / "ssh").write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{tmp_path}/ssh_calls.log"\n'
        f"printf '%s\\n' {ssh_err!r} >&2\n"
        f"exit {ssh_rc}\n"
    )
    issue_list = f'  *"issue list"*) echo {open_issues}; exit 0 ;;\n' if open_issues else ""
    (bindir / "gh").write_text(f'#!/usr/bin/env bash\ncase "$*" in\n{issue_list}esac\nexit 1\n')
    (bindir / "uv").write_text("#!/usr/bin/env bash\nexit 1\n")
    for f in bindir.iterdir():
        f.chmod(0o755)
    return bindir


def _env(bindir: Path) -> dict[str, str]:
    return {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}


def _scorecard(tmp_path: Path, *args: str, **stub) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(_SCRIPT), *args],
        capture_output=True, text=True, timeout=300, cwd=str(_REPO),
        env=_env(_bin(tmp_path, **stub)), stdin=subprocess.DEVNULL,
    )  # fmt: skip


def _sourced(tmp_path: Path, args: str, snippet: str, **stub) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f'source "$0" {args}\n' + snippet, str(_SCRIPT)],
        capture_output=True, text=True, timeout=60, cwd=str(_REPO),
        env=_env(_bin(tmp_path, **stub)),
    )  # fmt: skip


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "ssh_calls.log"
    return log.read_text().splitlines() if log.exists() else []


# ── An unreachable host: every production-side row SKIP, naming the cause ────────────


def test_an_unreachable_host_is_skip_on_every_production_row_naming_the_cause(tmp_path):
    proc = _scorecard(tmp_path, "--v11", "--remote", "fakehost", ssh_rc=255, ssh_err=DENIED)
    rows = _rows(proc.stdout)
    production = [f"R1/{d}" for d in _DOMAINS] + ["R2/weather", "R2d/weather", "R3/weather"]
    for row in production:
        status, detail = rows[row]
        assert status == "SKIP" and "Permission denied (publickey)" in detail, (row, status, detail)
    # M1–M3 and M5 are VOID while weather is unanchored; their diagnostic names the cause.
    for m in ("M1", "M2", "M3", "M5"):
        assert "Permission denied (publickey)" in rows[m][1], (m, rows[m])
    assert not [r for r in production if rows[r][0] == "FAIL"]
    # One question to the host, then nothing: no probe is attempted on a host that failed it.
    assert _calls(tmp_path) == ["-o BatchMode=yes -o ConnectTimeout=5 fakehost true"]


def test_the_v10_production_rows_name_the_cause_too(tmp_path):
    proc = _scorecard(tmp_path, "--remote", "fakehost", ssh_rc=255, ssh_err=DENIED)
    status, detail = _rows(proc.stdout)["C12"]
    assert status == "SKIP" and "Permission denied (publickey)" in detail, (status, detail)


def test_control_no_remote_still_says_so_and_asks_nothing(tmp_path):
    proc = _scorecard(tmp_path, "--v11", "--no-remote", ssh_rc=255, ssh_err=DENIED)
    rows = _rows(proc.stdout)
    assert rows["R2/weather"] == ("SKIP", "R2 query skipped (--no-remote)")
    assert rows["R3/weather"][1].startswith("R3 probe skipped (--no-remote); "), rows["R3/weather"]
    assert _calls(tmp_path) == []


def test_a_reachable_host_passes_the_preflight_and_runs_its_probes(tmp_path):
    """The preflight passes on rc 0, and the probes still go to the host."""
    _scorecard(tmp_path, "--v11", "--remote", "fakehost", ssh_rc=0)
    calls = _calls(tmp_path)
    assert calls[0] == "-o BatchMode=yes -o ConnectTimeout=5 fakehost true"
    assert any("r1-coverage" in c for c in calls) and any("sibyl-db-1" in c for c in calls), calls


# ── --remote local ─────────────────────────────────────────────────────────────────────


def test_local_mode_runs_the_command_here_with_its_stdin_and_never_ssh(tmp_path):
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        "printf 'echo \"from stdin, in $PWD\"\\n' | run_remote 'bash -s'",
        ssh_rc=255,
        ssh_err=DENIED,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"from stdin, in {Path.home()}", proc.stdout
    assert _calls(tmp_path) == []


def test_run_remote_keeps_stderr(tmp_path):
    proc = _sourced(tmp_path, "--v11 --remote local", "run_remote 'echo to-stderr >&2'", ssh_rc=0)
    assert "to-stderr" in proc.stderr, (proc.stdout, proc.stderr)


def test_local_preflight_names_an_unreadable_env_file(tmp_path):
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={tmp_path}/missing.env; REMOTE_REPO={tmp_path}\n"
        'remote_preflight; printf "%s|%s\\n" "$USE_REMOTE" "${NO_REMOTE_WHY-}"',
        ssh_rc=0,
    )
    use, why = proc.stdout.strip().split("|", 1)
    assert use == "0" and f"{tmp_path}/missing.env" in why and "not readable" in why, proc.stdout


def test_local_preflight_passes_with_its_env_and_repo(tmp_path):
    env = tmp_path / "env"
    env.write_text("")
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={env}; REMOTE_REPO={tmp_path}\n"
        'remote_preflight; printf "%s|%s\\n" "$USE_REMOTE" "${NO_REMOTE_WHY-}"',
        ssh_rc=255,
    )
    assert proc.stdout.strip() == "1|--no-remote", proc.stdout
    assert _calls(tmp_path) == []


def test_the_release_gate_workflow_runs_the_scorecard_locally():
    """The sync job runs on gmk's own runners (runs-on: self-hosted; all 8 are gmk-nucbox,
    user sibyl): it asks this host, never ssh to itself."""
    wf = (_REPO / ".github" / "workflows" / "release-gate-sync.yml").read_text()
    runs = [line for line in wf.splitlines() if "scripts/verify_release_criteria.sh" in line
            and not line.strip().startswith("#") and "- \"" not in line]  # fmt: skip
    assert len(runs) == 1 and "--remote local" in runs[0], runs


def test_every_probe_goes_through_run_remote_in_local_mode(tmp_path):
    """A probe that calls ssh itself would ignore --remote local: R1's, R2's and R3's
    reach run_remote, and ssh is never run."""
    log = tmp_path / "run_remote.log"
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f'run_remote() {{ printf "%s\\n" "$*" >> {log}; cat >/dev/null; return 255; }}\n'
        "check_r1; check_r2; check_r3",
        ssh_rc=0,
    )
    assert proc.returncode == 0, proc.stderr
    calls = log.read_text()
    assert "r1-coverage" in calls and "sibyl-db-1" in calls and "r3-weather" in calls, calls
    assert _calls(tmp_path) == []


_HEREDOC_LITERAL = re.compile(r"<<-?\s*(?:'(\w+)'|\"(\w+)\"|\\(\w+))")
_HEREDOC_PLAIN = re.compile(r"<<-?\s*(\w+)")
_SUBST = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")
_SEPARATORS = re.compile(r"[;&|(){}`]|\$\(")
_PREFIX = re.compile(
    r"^(?:\w+=\S*|sudo|exec|command|env|nohup|time|then|do|else|if|while|until|!)$"
)


def _substitutions(text: str) -> str:
    found = [a or b for a, b in _SUBST.findall(text)]
    return " ; " + " ; ".join(found) + " ; " if found else ""


def _executable_text(line: str) -> str:
    """What bash would run from `line`: single-quoted text and comments dropped, and of
    a double-quoted string only the command substitutions inside it."""
    line = re.sub(r"'[^']*'", "''", line)
    line = re.sub(r'"(?:[^"\\]|\\.)*"', lambda m: _substitutions(m.group(0)[1:-1]), line)
    return re.sub(r"(^|\s)#.*$", "", line)


def _runs_ssh(code: str) -> bool:
    """Whether any simple command in `code` has ssh in COMMAND position (after the
    assignments and wrapper words that may precede it), not merely as an argument."""
    for segment in _SEPARATORS.split(code):
        words = segment.split()
        while words and _PREFIX.match(words[0]):
            words.pop(0)
        if words and (words[0] == "ssh" or words[0].endswith("/ssh")):
            return True
    return False


def _ssh_outside_run_remote(text: str) -> list[tuple[int, str]]:
    """Lines outside run_remote that run `ssh` as a command word, in a double-quoted
    `$(…)` or backtick too. Literal (quoted-delimiter) heredoc bodies are data sent to
    the remote shell, so they are skipped; an unquoted heredoc body is scanned as a
    double-quoted string. A backslash continuation splitting the word is a named
    residual (deliberate obfuscation)."""
    lines = text.splitlines()
    start = lines.index("run_remote() {")
    end = start + lines[start:].index("}")
    found, heredoc, literal = [], None, False
    for i, line in enumerate(lines):
        if heredoc is not None:
            if line.strip() == heredoc:
                heredoc = None
            elif not literal and _runs_ssh(_substitutions(line)):
                found.append((i + 1, line))
            continue
        if start <= i <= end or line.lstrip().startswith("#"):
            continue
        if _runs_ssh(_executable_text(line)):
            found.append((i + 1, line))
        if m := _HEREDOC_LITERAL.search(line):
            heredoc, literal = next(g for g in m.groups() if g), True
        elif m := _HEREDOC_PLAIN.search(line):
            heredoc, literal = m.group(1), False
    return found


def test_ssh_is_invoked_only_inside_run_remote():
    """Structural: outside run_remote the script runs ssh nowhere, so every probe, a new
    one included, honours --remote local and the preflight."""
    assert _ssh_outside_run_remote(_SCRIPT.read_text()) == []


def _plant(line: str) -> str:
    return _SCRIPT.read_text().replace("check_r2() {\n", "check_r2() {\n" + line + "\n", 1)


@pytest.mark.parametrize(
    "plant",
    [
        "    ssh gmk true",
        "    out=$(sudo ssh gmk true)",
        '    printf x | ssh -o BatchMode=yes gmk "true"',
        '    out="$(ssh gmk true)"',
        '    out="`ssh gmk true`"',
    ],
    ids=["flagless", "sudo", "piped", "double-quoted $()", "double-quoted backticks"],
)
def test_the_ssh_pin_sees_a_planted_call(plant):
    assert _ssh_outside_run_remote(_plant(plant)), plant


@pytest.mark.parametrize(
    "plant",
    ['    printf "%s" ssh', "    # ssh gmk true", "    echo 'ssh gmk true'"],
    ids=["a word in a string", "a comment", "single-quoted"],
)
def test_control_the_ssh_pin_passes_text_that_runs_no_ssh(plant):
    assert _ssh_outside_run_remote(_plant(plant)) == [], plant


# ── Round 2: local mode is sshd's environment, not the job's ─────────────────────────

SECRET = "tok-SECRET-8f3a"
GH_SENTINEL = "ghp-SENTINEL-77"
CI_SENTINEL = "ci-only-SENTINEL-51"
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
#: Nothing listens here: a test must never reach a live service (on gmk's runners,
#: localhost:8271 IS the live ops portal).
CLOSED_PORT = "127.0.0.1:1"


def _env_file(tmp_path: Path, **values: str) -> Path:
    path = tmp_path / "sibyl.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return path


@pytest.mark.parametrize("tracer", ["SHELLOPTS", "BASH_ENV"])
def test_local_mode_runs_in_a_login_environment_not_the_jobs(tmp_path, tracer):
    """sshd gives the remote command a fresh login environment; local mode must too. A
    tracing SHELLOPTS or BASH_ENV in the CI step must not reach a probe (it would print
    the dashboard token the env file supplies into the job log), and neither must the
    step's GH_TOKEN or any CI-only variable."""
    env_file = _env_file(
        tmp_path,
        SIBYL_DASHBOARD_TOKEN=SECRET,
        SIBYL_DASHBOARD_ANALYST_KEY=SECRET,
        KALSHI_API_KEY="present",
    )
    trace = tmp_path / "trace.sh"
    trace.write_text("set -x\n")
    job = {"GH_TOKEN": GH_SENTINEL, "CI_ONLY_VAR": CI_SENTINEL}
    job.update({"SHELLOPTS": "xtrace"} if tracer == "SHELLOPTS" else {"BASH_ENV": str(trace)})
    snippet = (
        f"REMOTE_ENV={env_file}; REMOTE_PORTAL={CLOSED_PORT}\n"
        "remote_portal_get /api/portal/v1_release_clock 1 >/dev/null\n"
        "remote_with_env 'printf \"GH=%s CI=%s KALSHI=%s LOGNAME=%s LANG=%s HOME=%s USER=%s "
        'PATH=%s\\n" "${GH_TOKEN-unset}" "${CI_ONLY_VAR-unset}" "${KALSHI_API_KEY-unset}" '
        '"${LOGNAME-unset}" "${LANG-unset}" "$HOME" "$USER" "$PATH"\''
    )
    proc = subprocess.run(
        ["bash", "-c", 'source "$0" --v11 --remote local\n' + snippet, str(_SCRIPT)],
        capture_output=True, text=True, timeout=60, cwd=str(_REPO),
        env={**_env(_bin(tmp_path, ssh_rc=0)), **job},
    )  # fmt: skip
    assert SECRET not in proc.stdout + proc.stderr
    (seen,) = [line for line in proc.stdout.splitlines() if line.startswith("GH=")]
    user = subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()
    assert seen == (
        f"GH=unset CI=unset KALSHI=present LOGNAME={user} LANG=C.UTF-8 HOME={Path.home()} "
        f"USER={user} PATH={SYSTEM_PATH}"
    ), seen


def _login_shell_stub(tmp_path: Path, passwd_line: str | None) -> None:
    """A fake getent: the account's passwd line, or none (as where getent is absent)."""
    body = f"printf '%s\\n' {passwd_line!r}; exit 0" if passwd_line else "exit 2"
    getent = tmp_path / "bin" / "getent"
    getent.write_text(f"#!/usr/bin/env bash\n{body}\n")
    getent.chmod(0o755)


def _run_local(tmp_path: Path, snippet: str) -> subprocess.CompletedProcess:
    """A sourced snippet in local mode, with the stub bin dir (a fake getent there wins)."""
    return subprocess.run(
        ["bash", "-c", 'source "$0" --v11 --remote local\n' + snippet, str(_SCRIPT)],
        capture_output=True, text=True, timeout=60, cwd=str(_REPO), env=_env(tmp_path / "bin"),
    )  # fmt: skip


@pytest.mark.parametrize(
    ("gecos", "shell"),
    [("sibyl", "/bin/sh"), ("Sibyl: Ops", "/bin/sh"), (None, "/bin/bash")],
    ids=["the account's login shell", "a colon in gecos", "no getent: bash"],
)
def test_local_mode_runs_the_accounts_login_shell_from_its_home(tmp_path, gecos, shell):
    """sshd runs `$SHELL -c` with the account's login shell (gmk's sibyl: /usr/bin/zsh)
    from its passwd home, so ssh mode's probes always ran there; local mode does the
    same. The line is read from the END, so a ':' in gecos cannot shift the fields."""
    _bin(tmp_path, ssh_rc=0)
    home = tmp_path / "home"
    home.mkdir()
    line = f"sibyl:x:1000:1000:{gecos}:{home}:/bin/sh" if gecos is not None else None
    _login_shell_stub(tmp_path, line)
    proc = _run_local(
        tmp_path, 'run_remote \'printf "%s|%s|%s|%s" "$0" "$SHELL" "$HOME" "$(pwd -P)"\''
    )
    want_home = str(home) if gecos is not None else str(Path.home())
    assert proc.stdout == f"{shell}|{shell}|{want_home}|{os.path.realpath(want_home)}", (
        proc.stdout,
        proc.stderr,
    )


@pytest.mark.parametrize("kind", ["not executable", "missing"])
def test_a_login_shell_that_cannot_run_is_skip_naming_it(tmp_path, kind):
    """The local preflight EXERCISES the real path (`run_remote true`): a shell that
    cannot run skips every production row, naming it, as ssh mode's preflight would.
    Before, every probe then failed rc 126/127, and R2 read FAIL."""
    _bin(tmp_path, ssh_rc=0)
    bad = tmp_path / "not-a-shell"
    if kind == "not executable":
        bad.write_text("#!/bin/sh\nexit 0\n")
        bad.chmod(0o644)
    _login_shell_stub(tmp_path, f"sibyl:x:1000:1000::{tmp_path}:{bad}")
    env = _env_file(tmp_path, X="1")
    proc = _run_local(
        tmp_path,
        f"REMOTE_ENV={env}; REMOTE_REPO={tmp_path}\n"
        'remote_preflight; printf "%s|%s\\n" "$USE_REMOTE" "${NO_REMOTE_WHY-}"',
    )
    use, why = proc.stdout.strip().split("|", 1)
    assert use == "0" and "local shell" in why and str(bad) in why, (proc.stdout, proc.stderr)


def _full_local_run(
    tmp_path: Path, *, passwd_line: str | None = None
) -> subprocess.CompletedProcess:
    """`main` in local mode with every live endpoint pointed away: a tmp repo and env file,
    a closed portal port, and an R2 command that reads its SQL and exits unreachable. On
    gmk's runners the defaults ARE production (the repo, sibyl-db-1, the portal)."""
    _bin(tmp_path, ssh_rc=0)
    if passwd_line:
        _login_shell_stub(tmp_path, passwd_line)
    repo = tmp_path / "repo"
    repo.mkdir()
    env = _env_file(tmp_path, X="1")
    snippet = (
        f"REMOTE_ENV={env}; REMOTE_REPO={repo}; REMOTE_PORTAL={CLOSED_PORT}\n"
        "R2_PSQL='cat >/dev/null; exit 255'\n"
        "main"
    )
    return subprocess.run(
        ["bash", "-c", 'source "$0" --v11 --remote local\n' + snippet, str(_SCRIPT)],
        capture_output=True, text=True, timeout=300, cwd=str(_REPO), env=_env(tmp_path / "bin"),
        stdin=subprocess.DEVNULL,
    )  # fmt: skip


def test_a_full_local_run_never_invokes_ssh(tmp_path):
    """The runtime pin: whatever spelling a probe uses, a local run on every exercised
    path must never reach ssh (the static pin cannot see every spelling)."""
    proc = _full_local_run(tmp_path)
    assert "VERDICT" in proc.stdout, proc.stderr[-2000:]
    assert _calls(tmp_path) == []


def test_a_full_local_run_with_a_bad_shell_is_skip_never_fail(tmp_path):
    proc = _full_local_run(
        tmp_path, passwd_line=f"sibyl:x:1000:1000::{tmp_path}:{tmp_path}/no-shell"
    )
    rows = _rows(proc.stdout)
    production = [f"R1/{d}" for d in _DOMAINS] + ["R2/weather", "R2d/weather", "R3/weather"]
    assert [(r, rows[r][0]) for r in production if rows[r][0] != "SKIP"] == []
    assert all(f"{tmp_path}/no-shell" in rows[r][1] for r in production), [
        rows[r] for r in production
    ]


@pytest.mark.parametrize("shell", ["/bin/bash", "/bin/zsh"])
def test_an_env_file_that_turns_tracing_on_leaks_no_token(tmp_path, shell):
    """The env file is trusted config, but one ending in `set -x` must not trace the
    Bearer token, the R1 probe or the R3 probe: tracing is switched off right after
    sourcing."""
    if not Path(shell).exists():
        pytest.skip(f"{shell} is not installed")
    _bin(tmp_path, ssh_rc=0)
    home = tmp_path / "home"
    home.mkdir()
    _login_shell_stub(tmp_path, f"sibyl:x:1000:1000::{home}:{shell}")
    env = tmp_path / "sibyl.env"
    env.write_text(
        f"SIBYL_DASHBOARD_TOKEN={SECRET}\nSIBYL_DASHBOARD_ANALYST_KEY={SECRET}\nset -x\n"
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    proc = _run_local(
        tmp_path,
        f"REMOTE_ENV={env}; REMOTE_PORTAL={CLOSED_PORT}\n"
        "remote_portal_get /api/portal/v1_release_clock 1 >/dev/null\n"
        f'r1_probe_script | run_remote "bash -s -- r1-coverage {repo} 720 weather" >/dev/null\n'
        f'r3_probe_script | run_remote "bash -s -- r3-weather {repo}" >/dev/null',
    )
    assert SECRET not in proc.stdout + proc.stderr, proc.stderr[-1500:]
    assert f"cd {repo}" not in proc.stderr, proc.stderr[-1500:]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_local_preflight_refuses_an_env_file_it_cannot_read(tmp_path):
    """The likely real gmk failure: the runner's user outside group sibyl. The file
    EXISTS, so an existence check would pass it and the probes would run blind."""
    env = _env_file(tmp_path, X="1")
    env.chmod(0)
    try:
        proc = _sourced(
            tmp_path,
            "--v11 --remote local",
            f"REMOTE_ENV={env}; REMOTE_REPO={tmp_path}\n"
            'remote_preflight; printf "%s|%s\\n" "$USE_REMOTE" "${NO_REMOTE_WHY-}"',
            ssh_rc=0,
        )
    finally:
        env.chmod(0o600)
    use, why = proc.stdout.strip().split("|", 1)
    assert use == "0" and str(env) in why, proc.stdout


def test_local_preflight_refuses_a_directory_as_the_env_file(tmp_path):
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={tmp_path}; REMOTE_REPO={tmp_path}\n"
        'remote_preflight; printf "%s|%s\\n" "$USE_REMOTE" "${NO_REMOTE_WHY-}"',
        ssh_rc=0,
    )
    use, why = proc.stdout.strip().split("|", 1)
    assert use == "0" and str(tmp_path) in why, proc.stdout


def test_local_preflight_refuses_a_missing_repo(tmp_path):
    env = _env_file(tmp_path, X="1")
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={env}; REMOTE_REPO={tmp_path}/no-repo\n"
        'remote_preflight; printf "%s|%s\\n" "$USE_REMOTE" "${NO_REMOTE_WHY-}"',
        ssh_rc=0,
    )
    use, why = proc.stdout.strip().split("|", 1)
    assert use == "0" and f"{tmp_path}/no-repo" in why and "not a directory" in why, proc.stdout


def test_c4_names_the_cause_once_its_issue_half_passes(tmp_path):
    """C4's remote half is reached only with 0 open P1-C issues."""
    proc = _scorecard(tmp_path, "--remote", "fakehost", ssh_rc=255, ssh_err=DENIED, open_issues="0")
    status, detail = _rows(proc.stdout)["C4"]
    assert status == "SKIP" and "Permission denied (publickey)" in detail, (status, detail)


@pytest.mark.parametrize("folder", ["plain", "with space"])
def test_remote_with_env_sources_the_env_file_the_preflight_checks(tmp_path, folder):
    (tmp_path / folder).mkdir()
    env = _env_file(tmp_path / folder, R1_MARKER="from-the-env-file")
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={shlex.quote(str(env))}\nremote_with_env 'printf %s \"$R1_MARKER\"'",
        ssh_rc=0,
    )
    assert proc.stdout == "from-the-env-file", (proc.stdout, proc.stderr)


@pytest.mark.parametrize("folder", ["plain", "with space"])
def test_the_r1_probe_sources_the_env_file_the_preflight_checks(tmp_path, folder):
    """Run the real R1 probe locally against a fake repo whose python reports a variable
    only the env file sets."""
    repo = tmp_path / "repo"
    python = repo / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "-c" ] && printf \'{"domain": "%s", "marker": "%s"}\\n\' "$3" "${R1_MARKER-unset}"\n'
        "exit 0\n"
    )
    python.chmod(0o755)
    (tmp_path / folder).mkdir()
    env = _env_file(tmp_path / folder, R1_MARKER="from-the-env-file")
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={shlex.quote(str(env))}\n"
        f'r1_probe_script | run_remote "bash -s -- r1-coverage {repo} 720 weather"',
        ssh_rc=0,
    )
    assert '{"domain": "weather", "marker": "from-the-env-file"}' in proc.stdout, (
        proc.stdout,
        proc.stderr,
    )


@pytest.mark.parametrize("folder", ["plain", "with space"])
def test_the_r3_probe_sources_the_env_file_the_preflight_checks(tmp_path, folder):
    """Run the real R3 probe locally against a fake deploy (scripts/check_r3.py present)
    whose python writes, as the report on fd 3, a variable only the env file sets."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "check_r3.py").write_text("")
    python = repo / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "-c" ] && exec cat\n'
        'printf \'{"marker": "%s"}\\n\' "${R3_MARKER-unset}" >&3\n'
    )
    python.chmod(0o755)
    (tmp_path / folder).mkdir()
    env = _env_file(tmp_path / folder, R3_MARKER="from-the-env-file")
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={shlex.quote(str(env))}\n"
        f'r3_probe_script | run_remote "bash -s -- r3-weather {repo}"',
        ssh_rc=0,
    )
    assert '{"marker": "from-the-env-file"}' in proc.stdout, (proc.stdout, proc.stderr)


def test_local_mode_names_its_transport_in_a_failure(tmp_path):
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        "run_remote() { cat >/dev/null; return 255; }\n"
        "check_r2\n"
        'printf "%s\\n" "$(r_detail R2 weather)"',
        ssh_rc=0,
    )
    assert "local shell rc=255" in proc.stdout and "ssh rc" not in proc.stdout, proc.stdout


@pytest.mark.parametrize("rc", [255, 7, 0], ids=["unreachable", "a failed pipeline", "no output"])
def test_in_local_mode_no_row_says_ssh(tmp_path, rc):
    """Every failure label in local mode names its transport: R1, R2/R2d, R3, the v1.1.1
    probe's three (M1-M3) and M5's fetch."""
    snippet = (
        f"REMOTE_PORTAL={CLOSED_PORT}\n"
        "remote_preflight() { :; }\n"
        f"run_remote() {{ cat >/dev/null; return {rc}; }}\n"
        "main"
    )
    proc = subprocess.run(
        ["bash", "-c", 'source "$0" --v11 --remote local\n' + snippet, str(_SCRIPT)],
        capture_output=True, text=True, timeout=300, cwd=str(_REPO),
        env=_env(_bin(tmp_path, ssh_rc=0)), stdin=subprocess.DEVNULL,
    )  # fmt: skip
    rows = _rows(proc.stdout)
    assert [(k, v) for k, v in rows.items() if "ssh" in v[1]] == []
    if rc == 255:
        assert "(local shell rc=255)" in rows["R2/weather"][1], rows["R2/weather"]
        assert "(local shell rc=255)" in rows["R3/weather"][1], rows["R3/weather"]
        assert "local shell rc 255" in rows["M1"][1] and "local shell rc 255" in rows["M5"][1], (
            rows["M1"],
            rows["M5"],
        )


def test_the_portal_probe_asks_the_configured_portal(tmp_path):
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_PORTAL={CLOSED_PORT}\n"
        'run_remote() { printf "%s\\n" "$*"; }\n'
        "remote_portal_get /api/portal/halts/active",
        ssh_rc=0,
    )
    assert f'"{CLOSED_PORT}/api/portal/halts/active"' in proc.stdout, proc.stdout
    assert "8271" not in proc.stdout, proc.stdout


# ── #R1-shm: a checker that dies before writing its report must name its cause ─────────

#: The 2026-10-16 gmk failure, verbatim in shape: the agreement check's R1 orphan query ran a
#: 2-worker parallel hash join that outgrew the db container's 64 MB /dev/shm. The probe sent
#: the checker's stderr to /dev/null, so R1 printed only "no JSON report (Expecting value…)".
DISKFULL = (
    "psycopg2.errors.DiskFull: could not resize shared memory segment "
    '"/PostgreSQL.2649450936" to 16777216 bytes: No space left on device'
)


# Wall clock, and well inside the tests' own timeouts (communicate 30/60 s, pytest 60 s),
# so a broken trap fails on its rows, never on a timeout.
_HOLD_CAP_S = 20


def _checker_repo_from_bytes(
    tmp_path: Path,
    data: bytes | dict[str, bytes],
    *,
    rc: int | dict[str, int] = 1,
    report: str | None = None,
    hold: bool = False,
) -> Path:
    """A fake deploy whose checker writes ``data`` (or ``data[<domain>]``) to stderr byte
    for byte, writes ``report`` (when given) to fd 3 and exits ``rc`` (or
    ``rc[<domain>]``). It first writes its parent's pid to ``started-<domain>``
    (atomically), so a test can see which domains the loop reached and find the probe's
    shell. The probe's own ``-c`` filter runs on the real interpreter.

    With ``hold``, the checker first waits for ``release-<domain>``, so a test decides when
    the domain in flight returns (#2617: the fixed ``sleep 1`` this replaced raced the test's
    own latency under load). The ``_HOLD_CAP_S`` (20 s wall-clock) cap is a hang guard only;
    a test releases every domain, on failure via ``finally``."""
    repo = tmp_path / "repo"
    python = repo / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    for d, blob in (data if isinstance(data, dict) else {"_": data}).items():
        (tmp_path / f"stderr-{d}.bin").write_bytes(blob)
    for d, r in (rc if isinstance(rc, dict) else {}).items():
        (tmp_path / f"rc-{d}").write_text(str(r))
    t = shlex.quote(str(tmp_path))
    wait = (
        f"end=$(($(date +%s) + {_HOLD_CAP_S})); "
        f'while [ ! -e {t}/release-"$3" ] && [ "$(date +%s)" -lt "$end" ]; '
        "do sleep 0.05; done\n"
    )
    python.write_text(
        "#!/bin/sh\n"
        f'[ "$1" = "-c" ] && exec {shlex.quote(sys.executable)} "$@"\n'
        # argv: script --domain <d> ...
        f'echo "$PPID" > {t}/.started-"$3" && mv {t}/.started-"$3" {t}/started-"$3"\n'
        f'f={t}/stderr-"$3".bin; [ -f "$f" ] || f={t}/stderr-_.bin\n'
        'cat "$f" >&2 2>/dev/null\n'
        + (f"printf '%s' {shlex.quote(report)} >&3\n" if report is not None else "")
        + (wait if hold else "")
        + f'r=$(cat {t}/rc-"$3" 2>/dev/null) || r={rc if isinstance(rc, int) else 1}\n'
        'exit "$r"\n'
    )
    python.chmod(0o755)
    return repo


def _tb(*final: str) -> str:
    """One Python traceback block whose unindented closing line(s) are ``final``."""
    return (
        "Traceback (most recent call last):\n"
        '  File "scripts/check_determination_agreement.py", line 1, in <module>\n'
        "    main()\n" + "".join(f"{line}\n" for line in final)
    )


def _r1_through_the_real_probe(tmp_path: Path, repo: Path, env: Path):
    return _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={shlex.quote(str(env))}\n"
        f'out=$(r1_probe_script | run_remote "bash -s -- r1-coverage {repo} 720 weather")\n'
        'r1_classify weather "$out"\n'
        'printf "%s\\n%s\\n" "$RSTAT_R1_weather" "$(r_detail R1 weather)"',
        ssh_rc=0,
    )


_R1_PREFIX = "check_determination_agreement.py wrote no report for weather: "


def test_a_checker_that_dies_names_only_its_exit_code_and_exception_class(tmp_path):
    repo = _checker_repo_from_bytes(tmp_path, _tb(DISKFULL).encode())
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = _env_file(tmp_path, TMPDIR=str(scratch))
    proc = _r1_through_the_real_probe(tmp_path, repo, env)
    status, detail = proc.stdout.splitlines()[-2:]
    assert status == "FAIL", (proc.stdout, proc.stderr)
    assert detail == _R1_PREFIX + "rc=1 psycopg2.errors.DiskFull (stderr withheld)", detail
    # The exception MESSAGE is never emitted: only the class is allowlisted.
    for fragment in ("could not resize", "PostgreSQL.2649450936", "No space left"):
        assert fragment not in proc.stdout + proc.stderr, fragment
    # The stderr capture is a temp file: it is gone once the probe returns.
    assert list(scratch.iterdir()) == [], list(scratch.iterdir())


def test_the_r1_probe_runs_the_checker_serially(tmp_path):
    """Belt and braces with the checker's own SET LOCAL: the probe's session plans no
    parallel workers (a 2-worker hash join outgrew gmk's 64 MB /dev/shm on 2026-10-16)."""
    probe = _sourced(tmp_path, "--v11 --remote local", "r1_probe_script", ssh_rc=0).stdout
    assert (
        "PGOPTIONS='-c default_transaction_read_only=on -c max_parallel_workers_per_gather=0'"
        in probe
    ), probe


# ── fold 2: an ALLOWLIST by construction: the rc and one class name, nothing else ──────
#
# Fold 1 redacted credential shapes out of a stderr tail (a denylist), and every review
# round found a shape it missed. Now the FAIL detail is built ONLY from the checker's exit
# code and the class name that closes its LAST traceback, checked against a fixed charset
# and an exception-name rule. No other stderr byte can reach it, whatever the stderr holds.

#: Every possible detail suffix: the rc and one validated class name, or the fixed fallback.
_SUFFIX = re.compile(
    r"^(rc=[0-9]+ [A-Za-z0-9_.]{1,120}|checker exited rc=[0-9]+ with no report)"
    r" \(stderr withheld\)$"
)
_NO_CLASS = "checker exited rc=1 with no report (stderr withheld)"
_DISKFULL_CLASS = "rc=1 psycopg2.errors.DiskFull (stderr withheld)"


def _r1_detail(tmp_path: Path, stderr: str | bytes, **checker) -> str:
    """R1/weather's FAIL detail through the real probe, minus its fixed prefix."""
    data = stderr if isinstance(stderr, bytes) else stderr.encode()
    repo = _checker_repo_from_bytes(tmp_path, data, **checker)
    proc = _r1_through_the_real_probe(tmp_path, repo, _env_file(tmp_path))
    status, detail = proc.stdout.splitlines()[-2:]
    assert status == "FAIL", (proc.stdout, proc.stderr)
    assert detail.startswith(_R1_PREFIX), detail
    return detail[len(_R1_PREFIX) :]


def _check_r1_snippet(repo: Path, env: Path, domains: list[str]) -> str:
    return (
        f"REMOTE_ENV={shlex.quote(str(env))}; REMOTE_REPO={shlex.quote(str(repo))}\n"
        f"R_DOMAINS=({' '.join(domains)})\n"
        "check_r1\n"
        'for d in "${R_DOMAINS[@]}"; do v=RSTAT_R1_$d\n'
        '    printf "%s\\t%s\\t%s\\n" "$d" "${!v}" "$(r_detail R1 "$d")"\n'
        "done"
    )


def _check_r1_rows(stdout: str, stderr: str, domains: list[str]) -> dict:
    rows = {}
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] in domains:
            rows[parts[0]] = (parts[1], parts[2])
    assert sorted(rows) == sorted(domains), (stdout, stderr)
    return rows


def _check_r1(tmp_path: Path, repo: Path, env: Path, domains: list[str]) -> dict:
    """check_r1 itself, over ``domains``: {domain: (status, detail)}."""
    snippet = _check_r1_snippet(repo, env, domains)
    proc = _sourced(tmp_path, "--v11 --remote local", snippet, ssh_rc=0)
    return _check_r1_rows(proc.stdout, proc.stderr, domains)


def test_the_rc_in_the_detail_is_the_checkers_own(tmp_path):
    assert _r1_detail(tmp_path / "a", _tb(DISKFULL), rc=7) == (
        "rc=7 psycopg2.errors.DiskFull (stderr withheld)"
    )
    assert _r1_detail(tmp_path / "b", "plain noise\n", rc=4) == (
        "checker exited rc=4 with no report (stderr withheld)"
    )


_CHAINED = "\nDuring handling of the above exception, another exception occurred:\n\n"


@pytest.mark.parametrize(
    ("stderr", "suffix"),
    [
        # the LAST traceback names the class, not the first
        (_tb(DISKFULL) + _CHAINED + _tb("psycopg2.OperationalError: closed"),
         "rc=1 psycopg2.OperationalError (stderr withheld)"),
        # the last traceback's class is unacceptable: the earlier one is withheld too
        (_tb(DISKFULL) + _CHAINED + _tb("hunter2SECRET: x"), _NO_CLASS),
        # the last traceback never closed (stderr cut short): nothing is named
        (_tb(DISKFULL) + _CHAINED + _tb(), _NO_CLASS),
        # only the line that CLOSES a traceback is read; later lines never are
        (_tb(DISKFULL) + "sibyl.db.pool: closed 3\nValueError: unrelated\n", _DISKFULL_CLASS),
        # a class-shaped line outside any traceback is never read
        (DISKFULL + "\n", _NO_CLASS),
        # a stray byte is replaced, never raised (a decode error would kill the filter)
        (_tb().encode() + b"psycopg2.errors.DiskFull: \xff\xfe could not\n", _DISKFULL_CLASS),
    ],
    ids=["last-wins", "last-unacceptable", "last-unclosed", "closing-line-only",
         "no-traceback", "non-utf8"],
)  # fmt: skip
def test_the_class_is_the_one_closing_the_last_traceback(tmp_path, stderr, suffix):
    assert _r1_detail(tmp_path, stderr) == suffix


#: (the line that closes a traceback, the class the detail names, or None for the fallback).
#: Decided and pinned: a name is accepted only if it contains a "." (Python prints every
#: non-builtin class module-qualified, psycopg2.errors.* included) or ends in Error,
#: Exception, Warning, Interrupt or Exit, or is StopIteration / StopAsyncIteration; it
#: must also be 1-120 characters from [A-Za-z0-9_.] and be followed by ": " or end the line.
_CLASS_RULE: list[tuple[str | bytes, str | None]] = [
    ("psycopg2.errors.DiskFull: x", "psycopg2.errors.DiskFull"),
    ("__main__.Boom: x", "__main__.Boom"),
    ("ValueError: x", "ValueError"),
    ("BaseException: x", "BaseException"),
    ("UserWarning: x", "UserWarning"),
    ("KeyboardInterrupt", "KeyboardInterrupt"),
    ("GeneratorExit", "GeneratorExit"),
    ("StopIteration", "StopIteration"),
    ("StopAsyncIteration", "StopAsyncIteration"),
    ("1psycopg2.errors.DiskFull: x", None),  # the name must START the line (match, not search)
    (b"hu\xffnter2.SECRET: x", None),  # a bad byte is REPLACED, never dropped to join a name
    ("psycopg2." + "A" * 106 + "Error: x", "psycopg2." + "A" * 106 + "Error"),  # 120 chars
    ("psycopg2." + "A" * 107 + "Error: x", None),  # 121 chars: over the cap
    ("hunter2SECRET: x", None),  # no dot and no exception suffix
    ("hunter2-SECRET: x", None),  # outside the charset
    ("ValueError:x", None),  # not followed by ": "
    ("ValueError hunter2", None),
    ("  ValueError: x", None),  # indented: still inside the traceback, not its close
]


@pytest.mark.parametrize(("line", "cls"), _CLASS_RULE)
def test_the_exception_name_rule(tmp_path, line, cls):
    want = _NO_CLASS if cls is None else f"rc=1 {cls} (stderr withheld)"
    data = _tb().encode() + line + b"\n" if isinstance(line, bytes) else _tb(line)
    assert _r1_detail(tmp_path, data) == want


def test_a_tab_indented_frame_is_still_inside_the_traceback(tmp_path):
    tb = 'Traceback (most recent call last):\n\tFile "x.py", line 1\n' + DISKFULL + "\n"
    assert _r1_detail(tmp_path, tb) == _DISKFULL_CLASS


@pytest.mark.parametrize(
    ("stderr", "cls"),
    [
        (_tb("hunter2.SECRET: x"), "hunter2.SECRET"),  # dotted
        (_tb("hunter2SECRETError: x"), "hunter2SECRETError"),  # undotted, exception suffix
        # a traceback printed INSIDE an ordinary exception's message closes the LAST one
        (_tb("ValueError: see\nTraceback (most recent call last):\nhunter2.SECRET: x"),
         "hunter2.SECRET"),
    ],
    ids=["dotted", "undotted-suffix", "traceback-in-a-message"],
)  # fmt: skip
def test_residual_an_exception_shaped_closing_line_is_named(tmp_path, stderr, cls):
    """The residual, decided and pinned: a closing traceback line that IS exception-shaped
    is named, whatever it spells: dotted, undotted with an exception suffix, or one a
    message embeds as its own traceback. Only our own checker writes this stderr, so it
    needs the checker to raise or print an exception whose class name is the secret."""
    assert _r1_detail(tmp_path, stderr) == f"rc=1 {cls} (stderr withheld)"


#: Every credential shape fold 1's denylist pinned, as the checker might print it.
_FOLD1_LEAKS = [
    'password="hunter2 SECRET" user=sibyl',
    "password='hunter2 SECRET' user=sibyl",
    'password="hunter2 SECRET',
    "password='hunter2 SECRET",
    'dsn="password=hunter2-SECRET" user=sibyl',
    "dsn='password=hunter2-SECRET' user=sibyl",
    'password="hunter2\\" SECRET" user=sibyl',
    "PGPASSWORD=hunter2-SECRET",
    "SIBYL_DB_PASSWORD=hunter2-SECRET",
    "SIBYL_DASHBOARD_ANALYST_KEY=hunter2-SECRET",
    "SIBYL_DASHBOARD_TOKEN = hunter2-SECRET",
    "client_secret: hunter2-SECRET",
    "password: hunter2-SECRET",
    "Password=hunter2-SECRET",
    "passwd=hunter2-SECRET pwd=hunter2-SECRET",
    "secret=hunter2-SECRET",
    "api_key=hunter2-SECRET",
    "APIKEY=hunter2-SECRET",
    "access_key=hunter2-SECRET",
    "private_key=hunter2-SECRET",
    "token=hunter2-SECRET",
    "{password=hunter2-SECRET,user=sibyl}",
    "f(token=hunter2-SECRET)",
    "a?token=hunter2-SECRET&user=sibyl",
    "password=hunter2-SECRET;user=sibyl",
    "postgresql://u:hunter2-SECRET@h/db",
]

#: Hostile stderr: every fold-1 leak plus the shapes its reviews found, and forgeries.
_HOSTILE: list[str | bytes] = [
    *_FOLD1_LEAKS,
    "{'password': 'hunter2-SECRET', 'user': 'sibyl'}",
    '{"PGPASSWORD": "hunter2-SECRET"}',
    "environ({'SIBYL_DB_PASSWORD': 'hunter2-SECRET'})",
    '{\n  "password": "hunter2-SECRET"\n}',
    "postgresql://:hunter2-SECRET@127.0.0.1/sibyl",
    "postgresql://sibyl:p@ssw0rd-SECRET@db/sibyl",
    "https://user:hunter2-SECRET@example.com/x?token=hunter2",
    "://u:p" * 11000 + "SECRET",
    "Authorization: Bearer hunter2-SECRET",
    "-----BEGIN PRIVATE KEY-----\nMIIhunter2SECRET\n-----END PRIVATE KEY-----",
    "\x1b[31mpsycopg2.errors.DiskFull\x1b[0m: hunter2-SECRET",
    "\x1b]0;hunter2-SECRET\x07",
    "A" * 100_000 + " hunter2-SECRET",
    b"\xff\xfe hunter2-SECRET \xc3\x28",
    "R1/weather PASS 7434/7434 settled rows carry a usable venue determination hunter2-SECRET",
    '{"domain": "weather", "expected_rows": 1, "state_counts": {"agree": 1}} hunter2-SECRET',
    "hunter2-SECRET: x",
    "hunter2SECRET: x",
    "SECRET" * 30 + "Error: x",
    "psycopg2.errors.DiskFull\x00hunter2-SECRET: x",
    "Foo hunter2SECRETError: x",
    "Foo\rhunter2SECRETError: y",
    "Traceback (most recent call last):\nhunter2-SECRET: x",
]


def _shaped(shape: str, hostile: str | bytes) -> bytes:
    h = hostile if isinstance(hostile, bytes) else hostile.encode()
    if shape == "bare":
        return h + b"\n"
    if shape == "closing-line":
        return _tb().encode() + h + b"\n"
    return _tb().encode() + b"psycopg2.errors.DiskFull: " + h + b"\n"  # "message"


@pytest.mark.parametrize("shape", ["bare", "closing-line", "message"])
@pytest.mark.parametrize("hostile", _HOSTILE, ids=[f"h{i:02d}" for i in range(len(_HOSTILE))])
def test_no_hostile_stderr_reaches_the_detail(tmp_path, hostile, shape):
    data = _shaped(shape, hostile)
    suffix = _r1_detail(tmp_path, data)
    assert _SUFFIX.fullmatch(suffix), suffix
    assert "SECRET" not in suffix and "hunter2" not in suffix, suffix
    if shape == "message":  # the class names itself; its message never appears
        # ... unless the class line itself began before the 64 KiB read: then it is a
        # fragment, dropped, and nothing is named.
        assert suffix == (_DISKFULL_CLASS if len(data) <= 65536 else _NO_CLASS), suffix


def test_the_read_is_the_last_64_kib_of_stderr(tmp_path):
    filler = ("y" * 99 + "\n") * 700  # 70,000 bytes
    assert _r1_detail(tmp_path / "a", _tb("psycopg2.OperationalError: x") + filler) == _NO_CLASS
    assert _r1_detail(tmp_path / "b", filler + _tb(DISKFULL)) == _DISKFULL_CLASS


def test_the_line_the_read_began_inside_is_dropped(tmp_path):
    """A fragment is not a line: a read that begins at "Traceback" inside a longer line
    must not take the fragment for a traceback header."""
    head = "Q" * 1000 + "Traceback (most recent call last):\n" + "psycopg2.errors.DiskFull: x\n"
    data = head + ("y" * 99 + "\n") * 654 + "y" * 72 + "\n"
    assert len(data) - 65536 == 1000  # the read begins exactly at "Traceback"
    assert _r1_detail(tmp_path, data) == _NO_CLASS


@pytest.mark.parametrize("report", ["[]", "null", '"x"', "{", "   "])
def test_a_report_that_is_not_a_json_object_is_no_report(tmp_path, report):
    assert _r1_detail(tmp_path, "", report=report) == _NO_CLASS


def test_a_report_passes_through_with_only_its_kept_keys(tmp_path):
    """A non-zero rc WITH a report (the verdict exit) is the report path, never the fallback."""
    import json

    kept = {"expected_rows": 5, "state_counts": {"agree": 5}, "capture_age_hours": 1.5,
            "capture_age_unmeasurable": False}  # fmt: skip
    repo = _checker_repo_from_bytes(
        tmp_path, _tb(DISKFULL).encode(), rc=3, report=json.dumps({**kept, "extra": "x"})
    )
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={shlex.quote(str(_env_file(tmp_path)))}\n"
        f'r1_probe_script | run_remote "bash -s -- r1-coverage {repo} 720 weather"',
        ssh_rc=0,
    )
    lines = [json.loads(x) for x in proc.stdout.splitlines() if x.startswith("{")]
    assert lines == [{**kept, "domain": "weather"}], (proc.stdout, proc.stderr)


def test_a_failed_mktemp_fails_every_domain_through_check_r1_never_skip(tmp_path):
    repo = _checker_repo_from_bytes(tmp_path, _tb(DISKFULL).encode())
    env = _env_file(tmp_path, TMPDIR=str(tmp_path / "no-such-dir"))
    rows = _check_r1(tmp_path, repo, env, ["weather", "crypto"])
    for d in ("weather", "crypto"):
        # the checker RAN (its stderr went to /dev/null), and still had no report
        assert (tmp_path / f"started-{d}").exists(), d
        want = f"check_determination_agreement.py wrote no report for {d}: {_NO_CLASS}"
        assert rows[d] == ("FAIL", want), rows


#: A report that R1 passes: every kept key, full coverage, a fresh capture.
_GOOD_REPORT = {"expected_rows": 5, "state_counts": {"agree": 5}, "capture_age_hours": 1.5,
                "capture_age_unmeasurable": False}  # fmt: skip
_R1_PASS = (
    "PASS",
    "5/5 settled rows (720h window, quarantined included) carry a usable venue determination"
    " (threshold 100% of settled rows — ADR-026 R1, operator decision 2026-09-24);"
    " newest usable capture 1.5h old (≤48h)",
)


def test_a_failed_mktemp_still_lets_a_good_report_pass(tmp_path):
    """mktemp failing loses only the class name: the checker still runs, and its report
    still decides the row."""
    import json

    repo = _checker_repo_from_bytes(tmp_path, b"", rc=0, report=json.dumps(_GOOD_REPORT))
    env = _env_file(tmp_path, TMPDIR=str(tmp_path / "no-such-dir"))
    assert _check_r1(tmp_path, repo, env, ["weather"]) == {"weather": _R1_PASS}
    assert (tmp_path / "started-weather").exists()


def test_control_a_good_report_passes_through_check_r1(tmp_path):
    import json

    repo = _checker_repo_from_bytes(tmp_path, b"", rc=0, report=json.dumps(_GOOD_REPORT))
    assert _check_r1(tmp_path, repo, _env_file(tmp_path), ["weather"]) == {"weather": _R1_PASS}


@pytest.mark.parametrize("missing", sorted(_GOOD_REPORT))
def test_a_report_missing_a_kept_key_fails_through_check_r1(tmp_path, missing):
    """The checker always writes all four kept keys; a report without one is not its report,
    and is FAIL (never SKIP, and never a PASS on the keys that remain)."""
    import json

    report = {k: v for k, v in _GOOD_REPORT.items() if k != missing}
    repo = _checker_repo_from_bytes(tmp_path, b"", rc=0, report=json.dumps(report))
    rows = _check_r1(tmp_path, repo, _env_file(tmp_path), ["weather", "crypto"])
    for d in ("weather", "crypto"):
        want = (
            f"check_determination_agreement.py wrote no report for {d}: "
            f"a report without key(s) {missing} is no report"
        )
        assert rows[d] == ("FAIL", want), rows


@pytest.mark.parametrize(
    ("crypto_stderr", "crypto_rc", "crypto_suffix"),
    [
        ("no traceback at all\n", 2, "checker exited rc=2 with no report (stderr withheld)"),
        ("", 3, "checker exited rc=3 with no report (stderr withheld)"),
        (
            _tb("psycopg2.OperationalError: x"),
            5,
            "rc=5 psycopg2.OperationalError (stderr withheld)",
        ),
    ],
    ids=["noise", "empty", "own-class"],
)
def test_each_domain_carries_only_its_own_stderr(tmp_path, crypto_stderr, crypto_rc, crypto_suffix):
    """Two domains run to completion: the second never inherits the first's traceback."""
    repo = _checker_repo_from_bytes(
        tmp_path,
        {"weather": _tb(DISKFULL).encode(), "crypto": crypto_stderr.encode()},
        rc={"weather": 1, "crypto": crypto_rc},
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    rows = _check_r1(
        tmp_path, repo, _env_file(tmp_path, TMPDIR=str(scratch)), ["weather", "crypto"]
    )
    assert (tmp_path / "started-weather").exists() and (tmp_path / "started-crypto").exists()
    assert rows["weather"] == ("FAIL", _R1_PREFIX + _DISKFULL_CLASS), rows
    want = f"check_determination_agreement.py wrote no report for crypto: {crypto_suffix}"
    assert rows["crypto"] == ("FAIL", want), rows
    assert list(scratch.iterdir()) == [], list(scratch.iterdir())


_SIGNALS = [("HUP", 129), ("INT", 130), ("TERM", 143)]


def _wait_for(path: Path, proc: subprocess.Popen) -> int:
    """Wait for the stub's ``started-<domain>`` marker; return the pid it recorded."""
    import time

    deadline = time.monotonic() + 20
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert path.exists(), sorted(p.name for p in path.parent.glob("started-*"))
    return int(path.read_text())


def _release_all(tmp_path: Path, domains: list[str], proc: subprocess.Popen) -> None:
    """Free every held stub, then SIGKILL ``proc``'s whole process group (it is started
    with ``start_new_session``) and reap it, so a failing test leaves no process tree."""
    import signal

    for d in domains:
        (tmp_path / f"release-{d}").touch()
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)


def _probe_shell(pid: int) -> int:
    """The probe's own shell: the OUTERMOST ancestor of the stub (from ``pid``, its parent)
    whose argv is ``bash -s -- r1-coverage ...``. A command-substitution subshell is a fork
    with the same argv, so the outermost one is the shell that runs the loop and traps."""
    found = None
    while pid > 1:
        ps = subprocess.run(["ps", "-o", "ppid=,command=", "-p", str(pid)],
                            capture_output=True, text=True)  # fmt: skip
        if not ps.stdout.strip():
            break
        ppid, _, command = ps.stdout.strip().partition(" ")
        if re.match(r"^\S*bash -s -- r1-coverage ", command.strip()):
            found = pid
        pid = int(ppid)
    assert found is not None, "no probe shell among the stub's ancestors"
    return found


@pytest.mark.parametrize(("sig", "rc"), _SIGNALS)
@pytest.mark.parametrize("during", ["weather", "crypto"])
def test_a_signalled_probe_fails_every_unreported_domain_through_check_r1(
    tmp_path, sig, rc, during
):
    """A signal to the probe's shell mid-domain, through check_r1 itself: the domain in
    flight and every domain not yet reported read FAIL naming the signal (never SKIP, never
    PASS), a domain reported before the signal keeps its own row, the next domain never
    starts, and the stderr temp file is removed.

    The window is event-gated, not timed (#2617): the earlier domains are released up front,
    ``during`` only after the kill (bash runs the trap once that checker returns), and the
    later domains never, so the signal lands in flight however long the ``ps`` walk takes."""
    import json
    import signal

    repo = _checker_repo_from_bytes(tmp_path, b"", rc=0, report=json.dumps(_GOOD_REPORT), hold=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    domains = ["weather", "crypto", "mlb"]
    cut = domains.index(during)
    for d in domains[:cut]:
        (tmp_path / f"release-{d}").touch()
    snippet = _check_r1_snippet(repo, _env_file(tmp_path, TMPDIR=str(scratch)), domains)
    proc = subprocess.Popen(
        ["bash", "-c", 'source "$0" --v11 --remote local\n' + snippet, str(_SCRIPT)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, cwd=str(_REPO), env=_env(_bin(tmp_path, ssh_rc=0)), start_new_session=True,
    )  # fmt: skip
    try:
        shell = _probe_shell(_wait_for(tmp_path / f"started-{during}", proc))
        os.kill(shell, getattr(signal, f"SIG{sig}"))
        (tmp_path / f"release-{during}").touch()
        out, err = proc.communicate(timeout=60)
    finally:
        _release_all(tmp_path, domains, proc)
    rows = _check_r1_rows(out, err, domains)
    for d in domains[:cut]:
        assert rows[d] == _R1_PASS, rows
    for d in domains[cut:]:
        want = (
            f"check_determination_agreement.py wrote no report for {d}: "
            f"probe interrupted by signal {sig} (stderr withheld)"
        )
        assert rows[d] == ("FAIL", want), rows
    assert not (tmp_path / f"started-{domains[cut + 1]}").exists(), "the loop ran on"
    assert list(scratch.iterdir()) == [], list(scratch.iterdir())


@pytest.mark.parametrize(("sig", "rc"), _SIGNALS)
def test_a_signalled_probe_prints_its_fail_lines_and_exits_with_the_signals_code(tmp_path, sig, rc):
    """The probe alone: after the checker in flight returns, the trap prints one fixed
    FAIL line per unreported domain, removes the temp file, and exits 128+signal. Weather
    is released only after the signal and crypto never (#2617), so no timing is assumed."""
    import json
    import signal

    repo = _checker_repo_from_bytes(tmp_path, (DISKFULL + "\n").encode(), hold=True)
    probe = tmp_path / "probe.sh"
    probe.write_text(
        _sourced(
            tmp_path,
            "--v11 --remote local",
            f"REMOTE_ENV={shlex.quote(str(_env_file(tmp_path)))}\nr1_probe_script",
            ssh_rc=0,
        ).stdout
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    proc = subprocess.Popen(
        ["bash", str(probe), "r1-coverage", str(repo), "720", "weather", "crypto"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env={**os.environ, "TMPDIR": str(scratch)}, start_new_session=True,
    )  # fmt: skip
    try:
        _wait_for(tmp_path / "started-weather", proc)
        proc.send_signal(getattr(signal, f"SIG{sig}"))
        (tmp_path / "release-weather").touch()
        out, err = proc.communicate(timeout=30)
    finally:
        _release_all(tmp_path, ["weather", "crypto"], proc)
    assert proc.returncode == rc, (proc.returncode, out, err)
    why = f"probe interrupted by signal {sig} (stderr withheld)"
    assert [json.loads(x) for x in out.splitlines()] == [
        {"domain": "weather", "error": why},
        {"domain": "crypto", "error": why},
    ], (out, err)
    assert not (tmp_path / "started-crypto").exists(), "the loop ran on after the signal"
    assert list(scratch.iterdir()) == [], list(scratch.iterdir())
