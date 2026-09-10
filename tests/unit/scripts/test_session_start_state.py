"""``scripts/session_start_state.sh`` — the three paths the hook contract promises.

A SessionStart hook is only trusted if it cannot hang and cannot lie by
silence. So: success prints the brief and nothing else; a hang is cut at the
timeout and replaced by the one-line UNVERIFIED notice; a failing probe yields
the same one line. Exit is 0 on every path. Driven end-to-end through bash with
a fake ``.venv/bin/sibyl`` on the path the script looks at first.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "session_start_state.sh"
UNAVAILABLE = "LIVE STATE: unavailable ("
UNVERIFIED_TAIL = ") — gmk facts are UNVERIFIED this session; query before asserting."

BRIEF = (
    "LIVE STATE host=gmk measured=2026-09-10T12:00:00+00:00 sections=5 cap_bytes=8192\n"
    "## flags observed=2026-09-10T12:00:00+00:00 OK env_file=/etc/sibyl/env readable=true\n"
    "SIBYL_RISK_OVERRIDE file=set units=39/39\n"
    "sha256=" + "a" * 64 + "\n"
)


def _fake_repo(tmp_path: Path, body: str) -> Path:
    """A repo dir whose ``.venv/bin/sibyl`` is a bash stub running ``body``.

    ``$BRIEF_FILE`` inside ``body`` names a file holding the sample brief, so a
    stub can ``cat`` real newlines rather than a Python repr of them.
    """
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    brief_file = tmp_path / "brief.txt"
    brief_file.write_text(BRIEF)
    fake = bin_dir / "sibyl"
    fake.write_text(f"#!/usr/bin/env bash\nBRIEF_FILE={str(brief_file)!r}\n" + body)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return tmp_path


def _run(repo: Path, *, timeout: str = "20") -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "CLAUDE_PROJECT_DIR": str(repo),
        "SIBYL_STATE_TIMEOUT": timeout,
        "SIBYL_STATE_HOST": "",
    }
    return subprocess.run(  # noqa: S603 - fixed argv, test fixture
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


@pytest.mark.skipif(not SCRIPT.exists(), reason="script missing")
class TestSessionStartState:
    def test_success_prints_the_brief_verbatim(self, tmp_path):
        repo = _fake_repo(
            tmp_path,
            '[ "$1 $2 $3" = "doctor state --brief" ] || exit 9\ncat "$BRIEF_FILE"\n',
        )
        result = _run(repo)
        assert result.returncode == 0
        assert result.stdout == BRIEF
        assert UNAVAILABLE not in result.stdout

    def test_hang_is_cut_at_the_timeout_with_the_one_line_notice(self, tmp_path):
        repo = _fake_repo(tmp_path, "sleep 30\n")
        result = _run(repo, timeout="1")
        assert result.returncode == 0
        assert result.stdout.count("\n") == 1
        assert result.stdout.startswith(UNAVAILABLE + "timed out after 1s")
        assert result.stdout.rstrip("\n").endswith(UNVERIFIED_TAIL)

    def test_probe_failure_is_the_one_line_notice(self, tmp_path):
        repo = _fake_repo(tmp_path, "echo 'partial garbage'\nexit 3\n")
        result = _run(repo)
        assert result.returncode == 0
        assert result.stdout.count("\n") == 1
        assert result.stdout.startswith(UNAVAILABLE + "sibyl doctor state exited 3")
        assert "partial garbage" not in result.stdout

    def test_empty_output_is_the_one_line_notice(self, tmp_path):
        repo = _fake_repo(tmp_path, "exit 0\n")
        result = _run(repo)
        assert result.stdout.startswith(UNAVAILABLE + "empty output")

    def test_output_is_capped_at_8k(self, tmp_path):
        repo = _fake_repo(tmp_path, "head -c 20000 /dev/zero | tr '\\0' 'x'\n")
        result = _run(repo)
        assert result.returncode == 0
        assert len(result.stdout.encode("utf-8")) == 8192

    def test_no_runner_is_the_one_line_notice(self, tmp_path):
        env = {
            **os.environ,
            "CLAUDE_PROJECT_DIR": str(tmp_path),
            "SIBYL_STATE_HOST": "",
            "PATH": "/nonexistent",
        }
        result = subprocess.run(  # noqa: S603
            ["/bin/bash", str(SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0
        assert result.stdout.startswith(UNAVAILABLE + "no sibyl runner")
