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
import subprocess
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
    production = [f"R1/{d}" for d in _DOMAINS] + ["R2/weather", "R2d/weather"]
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
    """A probe that calls ssh itself would ignore --remote local: R1's and R2's reach
    run_remote, and ssh is never run."""
    log = tmp_path / "run_remote.log"
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f'run_remote() {{ printf "%s\\n" "$*" >> {log}; cat >/dev/null; return 255; }}\n'
        "check_r1; check_r2",
        ssh_rc=0,
    )
    assert proc.returncode == 0, proc.stderr
    calls = log.read_text()
    assert "r1-coverage" in calls and "sibyl-db-1" in calls, calls
    assert _calls(tmp_path) == []


_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'')
_SSH_WORD = re.compile(r"(^|[\s;&|(`])ssh(\s|$)")


def _ssh_outside_run_remote(text: str) -> list[tuple[int, str]]:
    """Lines outside run_remote that run `ssh` as a command word: quoted strings and
    comments removed first, so the prose "(ssh rc=255)" is not a call."""
    lines = text.splitlines()
    start = lines.index("run_remote() {")
    end = start + lines[start:].index("}")
    found = []
    for i, line in enumerate(lines):
        if start <= i <= end or line.lstrip().startswith("#"):
            continue
        code = re.sub(r"\s#.*$", "", _QUOTED.sub('""', line))
        if _SSH_WORD.search(code):
            found.append((i + 1, line))
    return found


def test_ssh_is_invoked_only_inside_run_remote():
    """Structural: outside run_remote the script runs ssh nowhere, so every probe, a new
    one included, honours --remote local and the preflight."""
    assert _ssh_outside_run_remote(_SCRIPT.read_text()) == []


@pytest.mark.parametrize(
    "plant",
    [
        "    ssh gmk true",
        "    out=$(sudo ssh gmk true)",
        '    printf x | ssh -o BatchMode=yes gmk "true"',
    ],
    ids=["flagless", "sudo", "piped"],
)
def test_the_ssh_pin_sees_a_planted_call(plant):
    text = _SCRIPT.read_text().replace("check_r2() {\n", "check_r2() {\n" + plant + "\n", 1)
    assert _ssh_outside_run_remote(text), plant


# ── Round 2: local mode is sshd's environment, not the job's ─────────────────────────

SECRET = "tok-SECRET-8f3a"
GH_SENTINEL = "ghp-SENTINEL-77"
CI_SENTINEL = "ci-only-SENTINEL-51"
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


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
        f"REMOTE_ENV={env_file}\n"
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


@pytest.mark.parametrize(
    ("passwd_line", "shell"),
    [("sibyl:x:1000:1000:sibyl:/home/sibyl:/bin/sh", "/bin/sh"), (None, "/bin/bash")],
    ids=["the account's login shell", "no getent: bash"],
)
def test_local_mode_runs_the_accounts_login_shell(tmp_path, passwd_line, shell):
    """sshd runs `$SHELL -c` with the account's login shell (gmk's sibyl: /usr/bin/zsh),
    so ssh mode's probes always ran under it; local mode runs the same shell."""
    _bin(tmp_path, ssh_rc=0)
    _login_shell_stub(tmp_path, passwd_line)
    proc = subprocess.run(
        ["bash", "-c", 'source "$0" --v11 --remote local\nrun_remote \'printf "%s|%s" "$0" "$SHELL"\'',
         str(_SCRIPT)],
        capture_output=True, text=True, timeout=60, cwd=str(_REPO), env=_env(tmp_path / "bin"),
    )  # fmt: skip
    assert proc.stdout == f"{shell}|{shell}", (proc.stdout, proc.stderr)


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


def test_remote_with_env_sources_the_env_file_the_preflight_checks(tmp_path):
    env = _env_file(tmp_path, R1_MARKER="from-the-env-file")
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={env}\nremote_with_env 'printf %s \"$R1_MARKER\"'",
        ssh_rc=0,
    )
    assert proc.stdout == "from-the-env-file", (proc.stdout, proc.stderr)


def test_the_r1_probe_sources_the_env_file_the_preflight_checks(tmp_path):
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
    env = _env_file(tmp_path, R1_MARKER="from-the-env-file")
    proc = _sourced(
        tmp_path,
        "--v11 --remote local",
        f"REMOTE_ENV={env}\n"
        f'r1_probe_script | run_remote "bash -s -- r1-coverage {repo} 720 weather"',
        ssh_rc=0,
    )
    assert '{"domain": "weather", "marker": "from-the-env-file"}' in proc.stdout, (
        proc.stdout,
        proc.stderr,
    )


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
