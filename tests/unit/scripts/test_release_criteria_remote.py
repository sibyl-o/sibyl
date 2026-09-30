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

from .test_release_criteria_r_rows import _DOMAINS, _REPO, _SCRIPT, _rows

DENIED = "sibyl@gmk: Permission denied (publickey)."


def _bin(tmp_path: Path, *, ssh_rc: int, ssh_err: str = "") -> Path:
    """A fake ssh that records argv and exits `ssh_rc` with `ssh_err` on stderr, and
    fake gh/uv that fail fast so the run is hermetic."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    (bindir / "ssh").write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{tmp_path}/ssh_calls.log"\n'
        f"printf '%s\\n' {ssh_err!r} >&2\n"
        f"exit {ssh_rc}\n"
    )
    for name in ("gh", "uv"):
        (bindir / name).write_text("#!/usr/bin/env bash\nexit 1\n")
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


def test_ssh_is_invoked_only_inside_run_remote():
    """Structural: outside run_remote the script runs ssh nowhere, so every probe, a new
    one included, honours --remote local and the preflight."""
    lines = _SCRIPT.read_text().splitlines()
    start = lines.index("run_remote() {")
    end = start + lines[start:].index("}")
    outside = [
        (i + 1, line)
        for i, line in enumerate(lines)
        if not (start <= i <= end)
        and not line.lstrip().startswith("#")
        and re.search(r"(^|[|;&]|\$\()\s*ssh\s+-", line)
    ]
    assert outside == [], outside
