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
#: Each gmk STATEMENT the sandbox rewrites, asserted present exactly once (#2502 panel F8).
_REWRITES = (
    ("LOGDIR=/home/sibyl/claude-routines/logs", "LOGDIR={logs}"),
    ("cd /home/sibyl/sibyl", "cd {repo}"),
    (
        "source /home/sibyl/sibyl/scripts/lib/telegram_notify.sh",
        "source {repo}/scripts/lib/telegram_notify.sh",
    ),
    (":/home/sibyl/.nvm/", ":{tmp}/nvm/"),
)
#: What the statements become FIRST. The "no gmk path left" check runs on this text, and
#: only then do the sandbox's real paths go in: on CI the runners live under
#: /home/sibyl/gh-runner-N, so the sandbox's own paths contain "/home/sibyl" (#2506 CI).
_PLACEHOLDERS = {"logs": "@@SANDBOX_LOGS@@", "repo": "@@SANDBOX_REPO@@", "tmp": "@@SANDBOX_TMP@@"}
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


def _rewrite(text: str, logs: Path, repo: Path, tmp: Path) -> str:
    """Each gmk statement becomes a placeholder; then no gmk path may be left in code; then
    the placeholders become the sandbox's real paths, which may themselves contain
    "/home/sibyl"."""
    for old, new in _REWRITES:
        assert text.count(old) == 1, (old, text.count(old))
        text = text.replace(old, new.format(**_PLACEHOLDERS))
    # Comment lines are skipped: a `# shellcheck source=/home/sibyl/…` hint is not code.
    code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    assert not [line for line in code if "/home/sibyl" in line], "an unrewritten gmk path"
    for key, real in (("logs", logs), ("repo", repo), ("tmp", tmp)):
        text = text.replace(_PLACEHOLDERS[key], str(real))
    assert "@@SANDBOX_" not in text
    return text


def _audit_sandbox(tmp_path: Path, n_older: int, newest: bool = True) -> tuple[Path, dict]:
    """The routine and its library copied into a sandbox whose repo holds `n_older` old
    reports plus (if `newest`) one newest report with totals ok=3 warn=0 block_deploy=0."""
    repo, logs, routines = tmp_path / "repo", tmp_path / "logs", tmp_path / "routines"
    text = _rewrite((_ROUTINES / "15-pipeline-audit.sh").read_text(), logs, repo, tmp_path)
    routines.mkdir()
    script = routines / "15-pipeline-audit.sh"
    script.write_text(text)
    script.chmod(0o755)
    shutil.copy(_ROUTINES / "_lib_lessons.sh", routines / "_lib_lessons.sh")

    sibyl = repo / ".venv" / "bin" / "sibyl"
    _stub(sibyl, 'case "$1 $2" in "audit pipeline") echo "audit ran" ;; esac\nexit 0')
    (repo / ".venv" / "bin" / "python").symlink_to(sys.executable)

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


def test_an_unrewritten_gmk_path_still_fails_the_sandbox(tmp_path):
    """The check itself must still bite: a gmk path in CODE that no rewrite covers."""
    text = (_ROUTINES / "15-pipeline-audit.sh").read_text() + "\nmkdir -p /home/sibyl/sibyl/x\n"
    with pytest.raises(AssertionError, match="an unrewritten gmk path"):
        _rewrite(text, tmp_path / "logs", tmp_path / "repo", tmp_path)
