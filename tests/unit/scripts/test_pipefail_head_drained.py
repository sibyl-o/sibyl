"""#2502: `cmd | head` under `set -e` + pipefail ends a script on a large input.

head exits once it has its lines, a producer still writing takes SIGPIPE (141), and the
pipeline's status becomes 141. In `x=$(… | head -1)` under `set -e` that ends the script.
15-pipeline-audit.sh:36 picked the newest report with `ls -t reports/audit/*.json | head
-1`, and `ls -t` grows with every report (10,752 B for 192 on gmk, 2026-10-07), so past 64
KiB the routine would die before its block_deploy alert. The same line also ended the
routine when there was NO report, before its own "no report" branch.

These tests run the REAL routine: a copy with only gmk's absolute paths rewritten into a
sandbox (each asserted present, so a moved path fails loudly), the real `ls` as the
producer, and a stub sibyl so no lesson row is written. The ratchet that keeps new `|
head` sites out is test_pipefail_head_ratchet.py.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_ROUTINES = _REPO / "deploy" / "claude-routines"
#: Each gmk STATEMENT the sandbox rewrites, asserted present exactly once (#2502 panel F8),
#: and what it becomes FIRST: a placeholder. The "no gmk path left" check runs on that
#: text, and only then do the sandbox's real paths go in. On CI the runners live under
#: /home/sibyl/gh-runner-N, so the sandbox's own paths contain "/home/sibyl" (#2506 CI).
_ROUTINE_REWRITES = (
    ("LOGDIR=/home/sibyl/claude-routines/logs", "LOGDIR=@@SANDBOX_LOGS@@"),
    ("cd /home/sibyl/sibyl", "cd @@SANDBOX_REPO@@"),
    (
        "source /home/sibyl/sibyl/scripts/lib/telegram_notify.sh",
        "source @@SANDBOX_REPO@@/scripts/lib/telegram_notify.sh",
    ),
    (":/home/sibyl/.nvm/", ":@@SANDBOX_TMP@@/nvm/"),
)
#: The lessons library's default CLI is gmk's production binary, which EXISTS on the CI
#: runners. It becomes the sandbox's stub, so even with SIBYL_BIN unset no real CLI runs
#: (inert by construction, #2506 review).
_LIB_REWRITES = (
    (
        '_SIBYL_BIN="${SIBYL_BIN:-/home/sibyl/sibyl/.venv/bin/sibyl}"',
        '_SIBYL_BIN="${SIBYL_BIN:-@@SANDBOX_SIBYL@@}"',
    ),
)
#: With names this long, the routine's own RELATIVE listing (`ls -t reports/audit/*.json`
#: from the repo) is 205 B a line: 800 reports print ~164 KB, over twice the 64 KiB pipe
#: buffer (#2502 panel F2: the size is measured on that listing, not absolute paths).
_LONG_NAME = "r" * 180
_MANY = 800
#: The newest report's name sorts after every older one ("z" > "r"), and production names
#: reports by uuid (auditing/persistence.py), where name order means nothing.
_NEWEST = "zzzz-newest.json"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the routine needs jq")


def _stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body + "\n")
    path.chmod(0o755)


def _placeholder_text(text: str, rewrites: tuple[tuple[str, str], ...]) -> str:
    """Each gmk statement becomes its placeholder, and then no gmk path may be left in code.
    Comment lines are skipped: a `# shellcheck source=/home/sibyl/…` hint is not code."""
    for old, new in rewrites:
        assert text.count(old) == 1, (old, text.count(old))
        text = text.replace(old, new)
    code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    assert not [line for line in code if "/home/sibyl" in line], "an unrewritten gmk path"
    return text


def _rewrite(text: str, rewrites: tuple[tuple[str, str], ...], real: dict[str, Path]) -> str:
    """The placeholder text, then the sandbox's real paths (which may contain
    "/home/sibyl")."""
    text = _placeholder_text(text, rewrites)
    for token, path in real.items():
        text = text.replace(token, str(path))
    assert "@@SANDBOX_" not in text
    return text


def _audit_sandbox(tmp_path: Path, n_older: int, newest: bool = True) -> tuple[Path, dict]:
    """The routine and its library copied into a sandbox whose repo holds `n_older` old
    reports plus (if `newest`) one newest report with totals ok=3 warn=0 block_deploy=0."""
    repo, logs, routines = tmp_path / "repo", tmp_path / "logs", tmp_path / "routines"
    sibyl = repo / ".venv" / "bin" / "sibyl"
    real = {
        "@@SANDBOX_LOGS@@": logs,
        "@@SANDBOX_REPO@@": repo,
        "@@SANDBOX_TMP@@": tmp_path,
        "@@SANDBOX_SIBYL@@": sibyl,
    }
    routines.mkdir()
    script = routines / "15-pipeline-audit.sh"
    script.write_text(
        _rewrite((_ROUTINES / "15-pipeline-audit.sh").read_text(), _ROUTINE_REWRITES, real)
    )
    script.chmod(0o755)
    (routines / "_lib_lessons.sh").write_text(
        _rewrite((_ROUTINES / "_lib_lessons.sh").read_text(), _LIB_REWRITES, real)
    )

    # The stub records every call, so a test can show WHICH CLI the routine reached.
    calls = tmp_path / "sibyl-calls.log"
    _stub(
        sibyl,
        f'printf "%s\\n" "$*" >> "{calls}"\n'
        'case "$1 $2" in "audit pipeline") echo "audit ran" ;; esac\nexit 0',
    )
    (repo / ".venv" / "bin" / "python").symlink_to(sys.executable)
    # A trap FIRST on PATH: the lib falls back to `command -v sibyl` when its default is not
    # executable, and the Mac and the CI runner both have a real `sibyl` on PATH.
    trap_log = tmp_path / "trap.log"
    _stub(
        tmp_path / "trap" / "sibyl",
        f'echo "trap: a sibyl on PATH was reached: $*" >> "{trap_log}"\nexit 97',
    )

    audit = repo / "reports" / "audit"
    audit.mkdir(parents=True)
    now = time.time()
    for i in range(n_older):
        old = audit / f"{_LONG_NAME}-{i:04d}.json"
        old.write_text(json.dumps({"totals": {"ok": 0, "warn": 9, "block_deploy": 9}}))
        os.utime(old, (now - 3600 - i, now - 3600 - i))
    if newest:
        # Sorts LAST by name (#2502 panel R3-2): only `ls -t` can put it first, so a
        # listing that dropped `-t` reads an older report and the tests fail.
        report = audit / _NEWEST
        report.write_text(json.dumps({"totals": {"ok": 3, "warn": 0, "block_deploy": 0}}))
        os.utime(report, (now, now))

    env = {k: v for k, v in os.environ.items() if k != "SLACK_WEBHOOK_URL"}
    env["HOME"] = str(tmp_path)
    env["PATH"] = f"{tmp_path / 'trap'}{os.pathsep}{os.environ['PATH']}"
    env["SIBYL_BIN"] = str(sibyl)  # never the real CLI: no lesson row is written
    return script, env


def _run(script: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=120
    )


def _routine_listing(tmp_path: Path) -> subprocess.CompletedProcess:
    """The routine's own listing, exactly as :36 runs it: relative glob, from the repo."""
    return subprocess.run(
        ["bash", "-c", "ls -t reports/audit/*.json"],
        cwd=tmp_path / "repo",
        capture_output=True,
        text=True,
    )


def test_pipeline_audit_finds_the_newest_report_among_many(tmp_path):
    """Before: `ls -t … | head -1` took SIGPIPE on ~164 KB of names, and under `set -e`
    the routine exited 141 at :36, before reading the report or alerting."""
    script, env = _audit_sandbox(tmp_path, n_older=_MANY)
    listing = _routine_listing(tmp_path)
    assert listing.returncode == 0, listing.stderr[-300:]
    assert len(listing.stdout.encode()) > 2 * 65536, len(listing.stdout.encode())
    res = _run(script, env)
    assert res.returncode == 0, (res.returncode, res.stderr[-600:])
    assert "complete  ok=3 warn=0 block_deploy=0" in res.stdout, res.stdout[-600:]


def test_pipeline_audit_with_no_report_logs_it_and_exits_2(tmp_path):
    """Before: with no report `ls` failed, and :36 ended the routine (rc 1 on macOS, 2 on
    GNU) without its own "no report" line, so the log never said why."""
    script, env = _audit_sandbox(tmp_path, n_older=0, newest=False)
    res = _run(script, env)
    assert res.returncode == 2, (res.returncode, res.stderr[-600:])
    assert "audit produced no report" in res.stdout, res.stdout[-600:]


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can read a mode-000 directory"
)
def test_pipeline_audit_rejects_a_partial_listing_and_exits_2(tmp_path):
    """#2502 panel F1: ls can print the operands it reached and still exit non-zero. With
    `|| true` that partial output was kept, so an OLDER report could pass as this run's;
    `|| REPORT=` sends any listing failure to "no report". An unreadable directory matching
    the glob makes ls print the valid report first and then fail."""
    script, env = _audit_sandbox(tmp_path, n_older=0)
    locked = tmp_path / "repo" / "reports" / "audit" / "locked.json"
    locked.mkdir()
    locked.chmod(0)
    try:
        listing = _routine_listing(tmp_path)
        assert listing.returncode != 0, listing.returncode
        assert listing.stdout.splitlines()[0] == f"reports/audit/{_NEWEST}", listing.stdout
        res = _run(script, env)
    finally:
        locked.chmod(0o755)
    assert res.returncode == 2, (res.returncode, res.stdout[-600:], res.stderr[-600:])
    assert "audit produced no report" in res.stdout, res.stdout[-600:]


def test_control_pipeline_audit_reads_the_newest_of_a_few_reports(tmp_path):
    script, env = _audit_sandbox(tmp_path, n_older=3)
    res = _run(script, env)
    assert res.returncode == 0, (res.returncode, res.stderr[-600:])
    assert "complete  ok=3 warn=0 block_deploy=0" in res.stdout, res.stdout[-600:]


def test_the_sandbox_runs_under_a_path_that_contains_home_sibyl(tmp_path):
    """#2506 CI: the runners' temp dirs are under /home/sibyl/gh-runner-N. Checked AFTER the
    substitution, the sandbox's own paths read as an unrewritten gmk path, and all four
    tests above failed there while passing on a Mac."""
    base = tmp_path / "home" / "sibyl" / "x"
    base.mkdir(parents=True)
    script, env = _audit_sandbox(base, n_older=3)
    assert "/home/sibyl/x/" in script.read_text()
    res = _run(script, env)
    assert res.returncode == 0, (res.returncode, res.stderr[-600:])
    assert "complete  ok=3 warn=0 block_deploy=0" in res.stdout, res.stdout[-600:]


def test_an_unrewritten_gmk_path_still_fails_the_sandbox():
    """The check itself must still bite: a gmk path in CODE that no rewrite covers."""
    text = (_ROUTINES / "15-pipeline-audit.sh").read_text() + "\nmkdir -p /home/sibyl/sibyl/x\n"
    with pytest.raises(AssertionError, match="an unrewritten gmk path"):
        _placeholder_text(text, _ROUTINE_REWRITES)


def test_the_copied_lessons_lib_holds_no_gmk_path():
    """By construction (#2506 review): after its rewrite the copied lib holds no /home/sibyl
    at all, comments included, and its default CLI is the sandbox stub."""
    text = _placeholder_text((_ROUTINES / "_lib_lessons.sh").read_text(), _LIB_REWRITES)
    assert "/home/sibyl" not in text
    assert '_SIBYL_BIN="${SIBYL_BIN:-@@SANDBOX_SIBYL@@}"' in text


def test_without_sibyl_bin_the_routine_reaches_only_the_sandbox_stub(tmp_path):
    """#2506 review: SIBYL_BIN was the ONLY thing keeping the lib off gmk's production CLI,
    which exists on the CI runners. Unset, the lessons row still goes to the stub."""
    script, env = _audit_sandbox(tmp_path, n_older=3)
    del env["SIBYL_BIN"]
    res = _run(script, env)
    assert res.returncode == 0, (res.returncode, res.stderr[-600:])
    calls = (tmp_path / "sibyl-calls.log").read_text()
    assert "lessons emit" in calls, calls
    assert not (tmp_path / "trap.log").exists(), (tmp_path / "trap.log").read_text()


def test_the_path_trap_catches_a_fallback_to_a_real_cli(tmp_path):
    """With the stub not executable the lib falls back to `command -v sibyl`, and the trap
    first on PATH is what it finds: no real CLI on PATH is reached either."""
    script, env = _audit_sandbox(tmp_path, n_older=3)
    del env["SIBYL_BIN"]
    (tmp_path / "repo" / ".venv" / "bin" / "sibyl").chmod(0o644)
    _run(script, env)
    trap = tmp_path / "trap.log"
    assert trap.exists(), "the fallback reached something other than the trap"
    assert "lessons emit" in trap.read_text()
