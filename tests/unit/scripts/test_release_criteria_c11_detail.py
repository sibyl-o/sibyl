"""C11 names WHY it did not pass (v1.1.1 readiness scan, 2026-10-03).

``check_c11`` ran ``scripts/ci_green_check.sh … >/dev/null 2>&1`` and wrote one fixed
SKIP text, "(run pending or no runs)". So the nightly Release Gate board read C11 SKIP in
67 of 68 posted tables with no cause to read, while the same check passed under the
operator's gh. The row now carries the check's LAST output line, and the check carries
gh's own first error line ("HTTP 403 …" names a token without Actions:read).

The REAL ``check_c11`` and the REAL ``ci_green_check.sh`` run here. ``git`` is a shell
function (no fetch leaves the machine) and ``gh`` is a stand-in on PATH answering each
case.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"
_SHA = "0123456789abcdef0123456789abcdef01234567"

# The stand-in gh. FAKE_GH picks the case:
# - denied: every query fails, the way a token without Actions:read does;
# - pending: CI has a queued run;
# - empty: no runs at all;
# - red: CI concluded failure;
# - green: both gating workflows succeeded.
_FAKE_GH = r"""#!/usr/bin/env bash
case "$FAKE_GH" in
denied)
    echo "HTTP 403: Resource not accessible by integration (https://api.github.com/repos/x/actions/runs)" >&2
    exit 1 ;;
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


def _c11(tmp_path: Path, mode: str) -> tuple[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    gh = bindir / "gh"
    gh.write_text(_FAKE_GH)
    gh.chmod(0o755)
    snippet = (
        'source "$0" --v11 --remote fakehost\n'
        'git() { case "$1" in fetch) return 0 ;; rev-parse) echo ' + _SHA + " ;; "
        '*) command git "$@" ;; esac; }\n'
        "check_c11\n"
        'printf "ROW\\t%s\\t%s\\n" "${STATUSES[0]}" "${DETAILS[0]}"\n'
    )
    proc = subprocess.run(
        ["bash", "-c", snippet, str(_SCRIPT)],
        capture_output=True,
        text=True,
        env=dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_GH=mode),
        cwd=str(_REPO),
        timeout=60,
    )
    rows = [ln for ln in proc.stdout.splitlines() if ln.startswith("ROW\t")]
    assert rows, (proc.stdout, proc.stderr)
    _, status, detail = rows[0].split("\t", 2)
    return status, detail


@pytest.mark.parametrize(
    ("mode", "status", "named"),
    [
        ("denied", "SKIP", "HTTP 403: Resource not accessible by integration"),
        ("pending", "SKIP", "CI has an in-progress/queued run for " + _SHA),
        ("empty", "SKIP", "no gating-workflow runs found for " + _SHA),
        ("red", "FAIL", "CI concluded 'failure' for " + _SHA),
    ],
    ids=["a-token-without-actions-read", "a-pending-run", "no-runs", "a-red-run"],
)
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
