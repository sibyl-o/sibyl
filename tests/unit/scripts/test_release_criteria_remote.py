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


def _dying_checker_repo(tmp_path: Path, stderr_text: str) -> Path:
    """A fake deploy whose checker writes ``stderr_text`` to stderr and exits 1 with no
    report on fd 3; the probe's own ``-c`` filter runs on the real interpreter."""
    repo = tmp_path / "repo"
    python = repo / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        "#!/bin/sh\n"
        f'[ "$1" = "-c" ] && exec {shlex.quote(sys.executable)} "$@"\n'
        'echo "Traceback (most recent call last):" >&2\n'
        f"printf '%s\\n' {shlex.quote(stderr_text)} >&2\n"
        "exit 1\n"
    )
    python.chmod(0o755)
    return repo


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


def test_a_checker_that_dies_names_its_stderr_in_the_r1_fail(tmp_path):
    repo = _dying_checker_repo(tmp_path, DISKFULL)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = _env_file(tmp_path, TMPDIR=str(scratch))
    proc = _r1_through_the_real_probe(tmp_path, repo, env)
    status, detail = proc.stdout.splitlines()[-2:]
    assert status == "FAIL", (proc.stdout, proc.stderr)
    assert detail.startswith(
        "check_determination_agreement.py wrote no report for weather: no JSON report"
    ), detail
    assert "DiskFull: could not resize shared memory segment" in detail, detail
    # The stderr capture is a temp file: it is gone once the probe returns.
    assert list(scratch.iterdir()) == [], list(scratch.iterdir())


def test_the_r1_fail_detail_redacts_a_credential_the_checker_printed(tmp_path):
    """The checker prints no DSN today, but its stderr is a traceback of whatever raised:
    a password-shaped substring never reaches the scorecard."""
    leak = 'psycopg2.OperationalError: connection to "host=db password=hunter2-SECRET user=sibyl" failed'
    repo = _dying_checker_repo(tmp_path, leak + " postgresql://sibyl:pw-SECRET@db/sibyl")
    env = _env_file(tmp_path)
    proc = _r1_through_the_real_probe(tmp_path, repo, env)
    status, detail = proc.stdout.splitlines()[-2:]
    assert status == "FAIL" and "OperationalError" in detail, (proc.stdout, proc.stderr)
    assert "SECRET" not in proc.stdout + proc.stderr, detail


def test_the_r1_probe_runs_the_checker_serially(tmp_path):
    """Belt and braces with the checker's own SET LOCAL: the probe's session plans no
    parallel workers (a 2-worker hash join outgrew gmk's 64 MB /dev/shm on 2026-10-16)."""
    probe = _sourced(tmp_path, "--v11 --remote local", "r1_probe_script", ssh_rc=0).stdout
    assert (
        "PGOPTIONS='-c default_transaction_read_only=on -c max_parallel_workers_per_gather=0'"
        in probe
    ), probe


# ── fold 1: the redaction drops a WHOLE credential, before any cut ────────────────────


def _checker_repo_from_bytes(tmp_path: Path, data: bytes, *, sleep: int = 0) -> Path:
    """Like ``_dying_checker_repo``, but the stderr is ``data`` byte for byte (cat from a
    file: any length, any encoding), and the checker can ``sleep`` before it exits; it
    touches ``started-<domain>`` first, so a test can see which domains the loop reached."""
    repo = tmp_path / "repo"
    python = repo / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    blob = tmp_path / "stderr.bin"
    blob.write_bytes(data)
    python.write_text(
        "#!/bin/sh\n"
        f'[ "$1" = "-c" ] && exec {shlex.quote(sys.executable)} "$@"\n'
        f': > {shlex.quote(str(tmp_path))}/started-"$3"\n'  # argv: script --domain <d> ...
        f"cat {shlex.quote(str(blob))} >&2\n"
        f"sleep {sleep}\n"
        "exit 1\n"
    )
    python.chmod(0o755)
    return repo


def _r1_detail(tmp_path: Path, stderr: str | bytes) -> str:
    data = stderr if isinstance(stderr, bytes) else stderr.encode()
    repo = _checker_repo_from_bytes(tmp_path, data)
    proc = _r1_through_the_real_probe(tmp_path, repo, _env_file(tmp_path))
    status, detail = proc.stdout.splitlines()[-2:]
    assert status == "FAIL", (proc.stdout, proc.stderr)
    assert detail.startswith(
        "check_determination_agreement.py wrote no report for weather: no JSON report"
    ), detail
    return detail


#: (stderr line, what the redacted line must read). Every credential's value is gone
#: whole: "hunter2" and "SECRET" never survive, quoted or not, whatever the key's case.
_LEAKS = [
    ('password="hunter2 SECRET" user=sibyl', "password=*** user=sibyl"),
    ("password='hunter2 SECRET' user=sibyl", "password=*** user=sibyl"),
    ('password="hunter2 SECRET', "password=***"),  # unclosed: through the end of line
    ("password='hunter2 SECRET", "password=***"),
    ('dsn="password=hunter2-SECRET" user=sibyl', 'dsn="password=***" user=sibyl'),
    ("dsn='password=hunter2-SECRET' user=sibyl", "dsn='password=***' user=sibyl"),
    ('password="hunter2\\" SECRET" user=sibyl', "password=*** user=sibyl"),  # escaped quote
    ("PGPASSWORD=hunter2-SECRET", "PGPASSWORD=***"),
    ("SIBYL_DB_PASSWORD=hunter2-SECRET", "SIBYL_DB_PASSWORD=***"),
    ("SIBYL_DASHBOARD_ANALYST_KEY=hunter2-SECRET", "SIBYL_DASHBOARD_ANALYST_KEY=***"),
    ("SIBYL_DASHBOARD_TOKEN = hunter2-SECRET", "SIBYL_DASHBOARD_TOKEN = ***"),
    ("client_secret: hunter2-SECRET", "client_secret: ***"),
    ("password: hunter2-SECRET", "password: ***"),
    ("Password=hunter2-SECRET", "Password=***"),
    ("passwd=hunter2-SECRET pwd=hunter2-SECRET", "passwd=*** pwd=***"),
    ("secret=hunter2-SECRET", "secret=***"),
    ("api_key=hunter2-SECRET", "api_key=***"),
    ("APIKEY=hunter2-SECRET", "APIKEY=***"),
    ("access_key=hunter2-SECRET", "access_key=***"),
    ("private_key=hunter2-SECRET", "private_key=***"),
    ("token=hunter2-SECRET", "token=***"),
    ("{password=hunter2-SECRET,user=sibyl}", "{password=***,user=sibyl}"),
    ("f(token=hunter2-SECRET)", "f(token=***)"),
    ("a?token=hunter2-SECRET&user=sibyl", "a?token=***&user=sibyl"),
    ("password=hunter2-SECRET;user=sibyl", "password=***;user=sibyl"),
    ("postgresql://u:hunter2-SECRET@h/db", "postgresql://u:***@h/db"),
]


@pytest.mark.parametrize(("line", "redacted"), _LEAKS, ids=[r for _, r in _LEAKS])
def test_a_credential_in_the_checker_stderr_is_redacted_whole(tmp_path, line, redacted):
    detail = _r1_detail(tmp_path, f"psycopg2.OperationalError: {line}\n")
    assert "SECRET" not in detail and "hunter2" not in detail, detail
    assert detail.endswith(f"OperationalError: {redacted}"), detail


#: Ordinary text the redaction must leave alone, verbatim — the decision pinned here: a
#: key is a credential NAME followed by = or :, never a word that merely contains one.
_ORDINARY = [
    DISKFULL,
    "role sibyl is passwordless: peer auth",
    "tokens=5 secrets_loaded=3 keys: 4",
    "FATAL: password authentication failed for user sibyl",
    "the unit sets PGPASSWORD=",  # a key with no value: nothing to redact
]


@pytest.mark.parametrize("line", _ORDINARY)
def test_ordinary_checker_stderr_reaches_the_detail_verbatim(tmp_path, line):
    assert _r1_detail(tmp_path, f"{line}\n").endswith(f"checker stderr: ...{line}")


def test_an_unclosed_quote_ends_its_redaction_at_the_end_of_its_line(tmp_path):
    detail = _r1_detail(tmp_path, f'password="hunter2 SECRET\nDSN="x" {DISKFULL}\n')
    assert "SECRET" not in detail and "hunter2" not in detail, detail
    assert detail.endswith(f'checker stderr: ...password=*** | DSN="x" {DISKFULL}'), detail


def test_a_credential_class_name_followed_by_a_colon_is_redacted_conservatively(tmp_path):
    """Decided and pinned: psycopg2's ``InvalidPassword:`` is a credential-named key
    followed by ':', so the word after it goes. Over-redaction loses one word of a
    diagnostic; under-redaction would leak a password."""
    detail = _r1_detail(
        tmp_path, "psycopg2.errors.InvalidPassword: password authentication failed\n"
    )
    assert detail.endswith("InvalidPassword: *** authentication failed"), detail


def test_a_secret_straddling_the_300_char_cut_leaks_no_suffix(tmp_path):
    """Redact first, cut second: a value whose key falls before the 300-char tail would
    otherwise reach the detail as a bare suffix."""
    head, filler = "HEAD " * 40, "y" * 280
    detail = _r1_detail(tmp_path, f"{head}password=hunter2{'Z' * 60}TAILSECRET {filler}\n")
    assert "TAILSECRET" not in detail and "ZZZ" not in detail, detail
    # Exactly the last 300 chars of the REDACTED line: the cut is 300, and it comes after.
    tail = f"{head}password=*** {filler}".strip()[-300:]
    assert len(tail) == 300 and tail.startswith("D HEAD password=***"), tail
    assert detail.endswith(f"checker stderr: ...{tail}"), detail


def test_a_secret_straddling_the_bounded_read_leaks_no_suffix(tmp_path):
    """The probe reads at most the last 64 KiB of stderr and drops the line that read
    began inside, so a value whose key lies before the read never arrives keyless."""
    line = f"password=hunter2{'Z' * 2000}TAILSECRET\n"
    blank = "\n" * 65000  # blank lines vanish from the detail; the read starts in `line`
    detail = _r1_detail(tmp_path, line + blank + DISKFULL + "\n")
    assert "TAILSECRET" not in detail and "ZZZ" not in detail, detail
    assert detail.endswith(f"checker stderr: ...{DISKFULL}"), detail


def test_a_non_utf8_stderr_byte_still_yields_the_fail_detail(tmp_path):
    """A stray byte is replaced, never raised: a decode error would kill the filter and
    the domain would read only "probe returned no result"."""
    detail = _r1_detail(tmp_path, b"psycopg2.errors.DiskFull: \xff\xfe could not resize\n")
    assert "DiskFull: �� could not resize" in detail, detail


@pytest.mark.parametrize(("sig", "rc"), [("HUP", 129), ("INT", 130), ("TERM", 143)])
def test_a_signalled_probe_removes_its_temp_file_and_stops_failing(tmp_path, sig, rc):
    """A signal mid-domain: the probe finishes that checker, removes its stderr temp file,
    and exits non-zero WITHOUT starting the next domain (whose R1 row then reads FAIL,
    "probe returned no result", never PASS)."""
    import signal
    import time

    repo = _checker_repo_from_bytes(tmp_path, (DISKFULL + "\n").encode(), sleep=1)
    env_file = _env_file(tmp_path)
    probe = tmp_path / "probe.sh"
    probe.write_text(
        _sourced(
            tmp_path,
            "--v11 --remote local",
            f"REMOTE_ENV={shlex.quote(str(env_file))}\nr1_probe_script",
            ssh_rc=0,
        ).stdout
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    proc = subprocess.Popen(
        ["bash", str(probe), "r1-coverage", str(repo), "720", "weather", "crypto"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env={**os.environ, "TMPDIR": str(scratch)},
    )  # fmt: skip
    started = tmp_path / "started-weather"
    deadline = time.monotonic() + 20
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert started.exists(), proc.communicate(timeout=20)
    proc.send_signal(getattr(signal, f"SIG{sig}"))
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == rc, (proc.returncode, out, err)
    assert list(scratch.iterdir()) == [], list(scratch.iterdir())
    assert not (tmp_path / "started-crypto").exists(), "the loop ran on after the signal"
    classified = _sourced(
        tmp_path,
        "--v11 --remote local",
        # check_r1's own per-domain selection of the probe's output
        f"line=$(printf '%s\\n' {shlex.quote(out)} | jq -c -R --arg d crypto"
        " 'fromjson? | select(type == \"object\" and .domain == $d)' | tail -1)\n"
        'r1_classify crypto "$line"\n'
        'printf "%s\\n%s\\n" "$RSTAT_R1_crypto" "$(r_detail R1 crypto)"',
        ssh_rc=0,
    ).stdout.splitlines()[-2:]
    assert classified[0] == "FAIL" and "returned no result" in classified[1], classified
