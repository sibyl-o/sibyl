"""C11 names WHY it did not pass (v1.1.1 readiness scan, 2026-10-03).

``check_c11`` ran ``scripts/ci_green_check.sh … >/dev/null 2>&1`` and wrote one fixed
SKIP text, "(run pending or no runs)". So the nightly Release Gate board read C11 SKIP in
67 of 68 posted tables with no cause to read, while the same check passed under the
operator's gh. Now:
- the row carries the check's LAST output line;
- the check carries gh's own first error line, from EVERY gh query (round 1: a failed
  conclusion query used to read as "no run", so the other workflow's green alone passed).

The REAL ``check_c11`` and the REAL ``ci_green_check.sh`` run here. ``git`` and ``gh`` are
stand-ins on PATH BEFORE the scorecard is sourced (release tooling round 1):
- ``git`` logs every call, answers ``fetch`` and ``rev-parse FETCH_HEAD`` itself, and
  hands every other call to the real git;
- each case asserts that no fetch or other network call reached the real git, and that
  gh was only asked ``run list``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"
_SHA = "0123456789abcdef0123456789abcdef01234567"
_REAL_GIT = shutil.which("git")

# The stand-in gh. FAKE_GH picks the case:
# - denied: every query fails, the way a token without Actions:read does;
# - conclusion-denied: CI's conclusion query fails, and Test is green;
# - pending: CI has a queued run;
# - empty: no runs at all;
# - red: CI concluded failure;
# - green: both gating workflows succeeded.
_FAKE_GH = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG_DIR/gh.log"
denied() { echo "HTTP 403: Resource not accessible by integration (https://api.github.com/repos/x/actions/runs)" >&2; exit 1; }
case "$FAKE_GH" in
denied) denied ;;
conclusion-denied)
    case "$*" in *"--json status"*) echo 0 ;; *"--workflow CI"*) denied ;; *) echo success ;; esac ;;
pending)
    case "$*" in *"--json status"*) echo 1 ;; *) echo success ;; esac ;;
empty)
    case "$*" in *"--json status"*) echo 0 ;; *) echo "" ;; esac ;;
red)
    case "$*" in *"--json status"*) echo 0 ;; *"--workflow CI"*) echo failure ;; *) echo success ;; esac ;;
green)
    case "$*" in *"--json status"*) echo 0 ;; *) echo success ;; esac ;;
esac
"""

# The stand-in git: logs, answers the fetch and its FETCH_HEAD, passes the rest through.
_FAKE_GIT = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG_DIR/git.log"
case "$1" in
fetch) exit 0 ;;
rev-parse) if [ "${2:-}" = FETCH_HEAD ]; then echo "$FAKE_SHA"; exit 0; fi ;;
esac
exec "$REAL_GIT" "$@"
"""

#: git subcommands that reach a remote. None may reach the real git here.
_NETWORK = ("fetch", "pull", "push", "ls-remote", "clone", "remote update")


def _c11(tmp_path: Path, mode: str) -> tuple[str, str]:
    assert _REAL_GIT, "needs git"
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in (("gh", _FAKE_GH), ("git", _FAKE_GIT)):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    snippet = (
        'source "$0" --v11 --remote fakehost\n'
        "check_c11\n"
        'printf "ROW\\t%s\\t%s\\n" "${STATUSES[0]}" "${DETAILS[0]}"\n'
    )
    env = dict(
        os.environ,
        PATH=f"{bindir}:{os.environ['PATH']}",
        FAKE_GH=mode,
        FAKE_SHA=_SHA,
        FAKE_LOG_DIR=str(tmp_path),
        REAL_GIT=_REAL_GIT,
    )
    proc = subprocess.run(
        ["bash", "-c", snippet, str(_SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(_REPO),
        timeout=60,
    )
    rows = [ln for ln in proc.stdout.splitlines() if ln.startswith("ROW\t")]
    assert rows, (proc.stdout, proc.stderr)
    # isolation: the one fetch was the stand-in's, and nothing else went to a remote
    git_calls = (tmp_path / "git.log").read_text().splitlines()
    fetches = [c for c in git_calls if c.split()[:1] == ["fetch"]]
    assert fetches == ["fetch -q origin main"], git_calls
    assert not [c for c in git_calls if c != fetches[0] and c.startswith(_NETWORK)], git_calls
    gh_calls = (tmp_path / "gh.log").read_text().splitlines()
    assert gh_calls and all(c.startswith("run list ") for c in gh_calls), gh_calls
    _, status, detail = rows[0].split("\t", 2)
    return status, detail


@pytest.mark.parametrize(
    ("mode", "status", "named"),
    [
        ("denied", "SKIP", "HTTP 403: Resource not accessible by integration"),
        ("conclusion-denied", "SKIP", "gh query failed for CI (HTTP 403"),
        ("pending", "SKIP", "CI has an in-progress/queued run for " + _SHA),
        ("empty", "SKIP", "no gating-workflow runs found for " + _SHA),
        ("red", "FAIL", "CI concluded 'failure' for " + _SHA),
    ],
    ids=["a-token-without-actions-read", "a-failed-conclusion-query", "a-pending-run",
         "no-runs", "a-red-run"],
)  # fmt: skip
def test_a_c11_that_did_not_pass_names_why(tmp_path, mode, status, named) -> None:
    got_status, detail = _c11(tmp_path, mode)
    assert got_status == status, detail
    assert named in detail, detail
    assert _SHA[:8] in detail, detail


def test_control_a_green_c11_reads_as_before(tmp_path) -> None:
    """CONTROL: green on both gating workflows is PASS, with its text unchanged."""
    status, detail = _c11(tmp_path, "green")
    assert (status, detail) == (
        "PASS",
        f"CI gating workflows green for main tip {_SHA[:8]} (integration job included; --full "
        "for a local run)",
    )
