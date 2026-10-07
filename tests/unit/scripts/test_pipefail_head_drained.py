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
_GMK_LOGDIR = "/home/sibyl/claude-routines/logs"
_GMK_REPO = "/home/sibyl/sibyl"
#: Report filenames this long make `ls -t` print ~120 KB for 600 reports, well over the
#: 64 KiB pipe buffer.
_LONG_NAME = "r" * 180
_MANY = 600

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the routine needs jq")


def _stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body + "\n")
    path.chmod(0o755)


def _audit_sandbox(tmp_path: Path, n_older: int, newest: bool = True) -> tuple[Path, dict]:
    """The routine and its library copied into a sandbox whose repo holds `n_older` old
    reports plus (if `newest`) one newest report with totals ok=3 warn=0 block_deploy=0."""
    repo, logs, routines = tmp_path / "repo", tmp_path / "logs", tmp_path / "routines"
    text = (_ROUTINES / "15-pipeline-audit.sh").read_text()
    for old, new in ((_GMK_LOGDIR, str(logs)), (_GMK_REPO, str(repo))):
        assert old in text, old
        text = text.replace(old, new)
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
        report = audit / "newest.json"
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


def test_pipeline_audit_finds_the_newest_report_among_many(tmp_path):
    """Before: `ls -t … | head -1` took SIGPIPE on ~120 KB of names, and under `set -e`
    the routine exited 141 at :36, before reading the report or alerting."""
    script, env = _audit_sandbox(tmp_path, n_older=_MANY)
    listing = subprocess.run(
        ["ls", "-t", *sorted(str(p) for p in (tmp_path / "repo/reports/audit").iterdir())],
        capture_output=True,
        text=True,
    ).stdout
    assert len(listing.encode()) > 2 * 65536, len(listing)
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


def test_control_pipeline_audit_reads_the_newest_of_a_few_reports(tmp_path):
    script, env = _audit_sandbox(tmp_path, n_older=3)
    res = _run(script, env)
    assert res.returncode == 0, (res.returncode, res.stderr[-600:])
    assert "complete  ok=3 warn=0 block_deploy=0" in res.stdout, res.stdout[-600:]
