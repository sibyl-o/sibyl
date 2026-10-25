"""``scripts/session_start_state.sh`` — the paths the hook contract promises.

A SessionStart hook is only trusted if it cannot hang, cannot lie by silence,
and cannot inject something that merely LOOKS like state. So: success prints a
structurally valid brief and nothing else; a hang is cut at the timeout — even
when the child ignores TERM — and replaced by the one-line UNVERIFIED notice; a
failing probe, an unstamped brief, or 20 KB of garbage all yield that same one
line. Exit is 0 on every path. Driven end-to-end through bash with a fake
``.venv/bin/sibyl`` (and, for the remote path, a fake ``ssh``) on the paths the
script looks at first.
"""

from __future__ import annotations

import os
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "session_start_state.sh"
UNAVAILABLE = "LIVE STATE UNAVAILABLE: "
UNVERIFIED_TAIL = " — gmk facts are UNVERIFIED this session; query before asserting."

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


def _run(repo: Path, *, timeout: str = "20", env_extra: dict | None = None, wait: int = 30):
    env = {
        **os.environ,
        "CLAUDE_PROJECT_DIR": str(repo),
        "SIBYL_STATE_TIMEOUT": timeout,
        "SIBYL_STATE_HOST": "",
        **(env_extra or {}),
    }
    return subprocess.run(  # noqa: S603 - fixed argv, test fixture
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        timeout=wait,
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

    def test_a_term_ignoring_child_is_killed_not_waited_on(self, tmp_path):
        """R8. One TERM to the immediate pid left the hook blocked in `wait`.

        `trap '' TERM` is INHERITED by the stub's children, so the whole group
        ignores TERM — only the group KILL after the grace period ends it.
        """
        repo = _fake_repo(
            tmp_path,
            "trap '' TERM\nfor _ in $(seq 1 20); do sleep 0.5; done\n",
        )
        result = _run(repo, timeout="1", wait=25)
        assert result.returncode == 0
        assert result.stdout.startswith(UNAVAILABLE + "timed out after 1s")

    def test_a_non_integer_timeout_is_ignored_not_handed_to_sleep(self, tmp_path):
        """`sleep abc` fails INSTANTLY — the typo removed the wait, not extended it."""
        repo = _fake_repo(tmp_path, 'sleep 2\ncat "$BRIEF_FILE"\n')
        result = _run(repo, timeout="abc", wait=30)
        assert result.returncode == 0
        assert result.stdout == BRIEF

    @pytest.mark.parametrize("timeout", ["99999999999999999999", "0", "-5", "1e9", "0020"])
    def test_an_out_of_range_timeout_is_clamped_not_handed_to_sleep(self, tmp_path, timeout):
        """A13. `^[0-9]+$` re-admitted the same failure through the integer door:
        `sleep 99999999999999999999` is rejected exactly as `sleep abc` is, so
        the watchdog fired at once and every session got the UNAVAILABLE line
        instead of the brief. The value is bounded on both sides now."""
        repo = _fake_repo(tmp_path, 'sleep 2\ncat "$BRIEF_FILE"\n')
        result = _run(repo, timeout=timeout, wait=40)
        assert result.returncode == 0
        assert result.stdout == BRIEF, f"timeout={timeout} removed the wait"

    def test_a_fast_probe_keeps_its_output_through_the_watchdog_teardown(self, tmp_path):
        """#2707. A TERM to a just-forked watchdog ran the script's inherited EXIT
        trap there and deleted the probe's output, so a good brief became "empty
        output". It is a race: under bash 5.2 the old teardown lost 2 to 9 of 300
        runs at 8-way load, in each of 10 tries, and macOS's bash rarely loses
        one, so this test can only catch it on Linux."""
        repo = _fake_repo(tmp_path, 'cat "$BRIEF_FILE"\n')
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: _run(repo), range(300)))
        lost = [r.stdout for r in results if r.stdout != BRIEF]
        assert not lost, f"{len(lost)} of 300 lost the brief: {lost[0]!r}"

    def test_the_watchdog_is_torn_down_with_kill_which_no_trap_can_catch(self):
        """The test above is a race and misses on macOS; this one pins the fix."""
        text = SCRIPT.read_text()
        assert 'kill -KILL -"$watchdog" || kill -KILL "$watchdog"' in text
        assert 'kill -TERM -"$watchdog"' not in text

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

    def test_oversized_garbage_is_refused_not_truncated_into_shape(self, tmp_path):
        """R7, inverted. `head -c 8192` used to BLESS 20 KB of junk as live state."""
        repo = _fake_repo(tmp_path, "head -c 20000 /dev/zero | tr '\\0' 'x'\n")
        result = _run(repo)
        assert result.returncode == 0
        assert result.stdout.count("\n") == 1
        assert result.stdout.startswith(UNAVAILABLE + "unrecognised output")
        assert "xxxx" not in result.stdout

    def test_a_brief_without_the_sha_footer_is_refused(self, tmp_path):
        """A partial write keeps the header and loses the stamp; refuse it."""
        repo = _fake_repo(tmp_path, 'head -n 3 "$BRIEF_FILE"\n')
        result = _run(repo)
        assert result.stdout.count("\n") == 1
        assert result.stdout.startswith(UNAVAILABLE + "unstamped output")

    def test_a_valid_header_over_the_cap_is_refused(self, tmp_path):
        repo = _fake_repo(
            tmp_path,
            'head -n 1 "$BRIEF_FILE"\nhead -c 9000 /dev/zero | tr "\\0" "x"\necho\n'
            'tail -n 1 "$BRIEF_FILE"\n',
        )
        result = _run(repo)
        assert result.stdout.startswith(UNAVAILABLE + "oversized output")

    def test_the_crashed_probe_fallback_cannot_pass_validation(self, tmp_path):
        """The CLI's own crash line must not share the real brief's prefix."""
        repo = _fake_repo(
            tmp_path,
            "echo 'LIVE STATE UNAVAILABLE: probe crashed (RuntimeError: x) host=gmk'\n",
        )
        result = _run(repo)
        assert result.stdout.count("\n") == 1
        assert result.stdout.startswith(UNAVAILABLE + "unrecognised output")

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


def _fake_ssh(tmp_path: Path, argv_file: Path, brief_file: Path) -> Path:
    """A ``ssh`` on PATH that records its exact argv and prints the brief."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$@\" > {str(argv_file)!r}\n"
        f"cat {str(brief_file)!r}\n"
    )
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    return bin_dir


@pytest.mark.skipif(not SCRIPT.exists(), reason="script missing")
class TestRemoteInvocation:
    """R1. `ssh host -- bash -c "$cmd"` gave `bash` `set` as the command and
    `-a` as $0: the remote PRINTED its variable table and ran the probe with
    allexport OFF, so /etc/sibyl/env never reached sibyl. The remote command
    must be ONE token, parsed once, by the remote login shell."""

    def _invoke(self, tmp_path, *, remote_repo: str | None = None):
        argv_file = tmp_path / "argv.txt"
        brief_file = tmp_path / "brief.txt"
        brief_file.write_text(BRIEF)
        bin_dir = _fake_ssh(tmp_path, argv_file, brief_file)
        env = {
            **os.environ,
            "CLAUDE_PROJECT_DIR": str(tmp_path),
            "SIBYL_STATE_HOST": "gmk",
            "SIBYL_STATE_TIMEOUT": "20",
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        }
        if remote_repo is not None:
            env["SIBYL_STATE_REMOTE_REPO"] = remote_repo
        result = subprocess.run(  # noqa: S603
            ["bash", str(SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        argv = argv_file.read_text().splitlines() if argv_file.exists() else []
        return result, argv

    def test_argv_is_exactly_six_tokens_with_no_bash_dash_c(self, tmp_path):
        result, argv = self._invoke(tmp_path)
        assert result.returncode == 0
        assert result.stdout == BRIEF
        assert argv[:5] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--"]
        assert argv[5] == "gmk"
        assert len(argv) == 7, argv
        assert "bash" not in argv and "-c" not in argv

    def test_the_remote_token_sources_the_env_silently_under_allexport(self, tmp_path):
        _result, argv = self._invoke(tmp_path)
        remote = argv[6]
        assert remote.startswith("set -a; ")
        assert ". /etc/sibyl/env >/dev/null 2>&1" in remote
        assert "set +a;" in remote
        assert remote.endswith("&& exec .venv/bin/sibyl doctor state --brief")
        assert "cd /home/sibyl/sibyl " in remote

    def test_remote_repo_is_shell_quoted(self, tmp_path):
        """R17. An unquoted path with a space or a quote splits on the remote."""
        _result, argv = self._invoke(tmp_path, remote_repo="/srv/a b's")
        remote = argv[6]
        assert "cd /srv/a b's " not in remote
        # printf %q renders it so one remote `cd` sees one argument.
        check = subprocess.run(  # noqa: S603
            ["bash", "-c", f'set -- {remote.split("cd ", 1)[1].split(" &&", 1)[0]}; echo "$1"'],
            capture_output=True,
            text=True,
            check=False,
        )
        assert check.stdout.strip() == "/srv/a b's"
