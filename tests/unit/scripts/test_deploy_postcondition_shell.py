"""Fault-injection for the deploy loop's postcondition (2026-07-31).

WHY THIS FILE EXISTS
--------------------
On 2026-07-31 `deploy-local.sh` printed "Deploy complete.", its healthcheck
passed, and every paper daemon was still running the previous day's code. Two
independent defects combined, and BOTH were silent — exit code 0, success on
stdout. The only thing that revealed it was reading `ActiveEnterTimestamp` by
hand afterwards.

Fixes without fault injection are decorative: a monitoring stack you have not
deliberately broken is a hypothesis, not a control. So each test here breaks
one thing on purpose and asserts the deploy REFUSES to claim success.

There was previously zero test coverage of either shell script
(a grep for either script name across tests/ returned 0 hits).

Shape follows `test_retrain_dl_experts_shell.py`: stub the real binaries on
PATH, drive the REAL script through subprocess against a scratch root.

Mac note: these run under whatever /bin/bash is; CI (modern bash) is
authoritative for anything bash-3.2 chokes on.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DEPLOY = REPO / "scripts" / "deploy-local.sh"
RESTART = REPO / "scripts" / "restart_stale_daemons.sh"


def _stub(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/usr/bin/env bash\n" + body + "\n")
    p.chmod(0o755)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A scratch deploy root with the pieces the script touches."""
    (tmp_path / "scripts" / "lib").mkdir(parents=True)
    (tmp_path / "data" / "deploy").mkdir(parents=True)
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / "uv.lock").write_text("lock-contents-v1\n")
    shutil.copy(REPO / "scripts" / "lib" / "systemd_targets.sh", tmp_path / "scripts" / "lib")
    return tmp_path


@pytest.fixture
def stub_bin(tmp_path: Path) -> Path:
    d = tmp_path / "stubbin"
    d.mkdir()
    _stub(d, "uv", "exit 0")
    # `sudo` DENIES by default (rc=1), like a box without the needed rule.
    # It previously always succeeded, and that stub is exactly why CI could not
    # see the two blockers a panel later found: a denied `sudo -n` made the
    # lib's final pipeline return non-zero, which `set -e` turned into a deploy
    # that died mid-verification. Tests that need sudo to work override it.
    _stub(d, "sudo", "exit 1")
    _stub(d, "curl", "exit 0")
    # macOS ships no flock(1); without this stub the script's non-blocking lock
    # always "fails" and every subprocess test aborts before doing anything.
    _stub(d, "flock", "exit 0")
    _stub(d, "git", '[ "$1" = "rev-parse" ] && echo "NEWSHA000000" || exit 0')
    return d


def _code_only(path: Path) -> str:
    """Script text with comment lines stripped.

    A naive `"is-enabled" not in text` assertion fires on the COMMENT that
    explains why is-enabled was wrong — i.e. it fails precisely because the fix
    is well documented. Strip commentary so the pin tests behaviour, not prose.
    """
    return "\n".join(ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("#"))


def _run(root: Path, stub_bin: Path, *args: str, extra_env: dict | None = None):
    env = dict(os.environ)
    env["PATH"] = f"{stub_bin}:{env['PATH']}"
    env["SIBYL_DEPLOY_ROOT"] = str(root)
    # Per-test lock: the script holds a non-blocking flock on a shared /tmp path
    # by default, so parallel (xdist) tests would starve each other and the
    # failure would look like a script bug rather than test interference.
    env["SIBYL_DEPLOY_LOCK"] = str(root / "deploy.lock")
    env["SIBYL_DEPLOY_SKIP_OCAML"] = "1"
    env["SIBYL_DEPLOY_SKIP_MIGRATE"] = "1"
    env["SIBYL_DEPLOY_SKIP_CI_CHECK"] = "1"
    # The /proc seam is gated on SIBYL_TESTING so a leaked SIBYL_PROC_DIR
    # cannot fabricate `current` in production.
    env["SIBYL_TESTING"] = "1"
    # Keep the settle loop from stretching every subprocess test.
    env["SIBYL_DEPLOY_SETTLE_SECONDS"] = "0"
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(DEPLOY), *args], capture_output=True, text=True, env=env, timeout=120
    )


class TestPostconditionCatchesStaleDaemons:
    """Injection 1 — the actual 2026-07-31 incident, in miniature."""

    def test_unit_still_on_old_build_blocks_deploy_complete(self, root, stub_bin):
        # systemctl reports one running unit whose process env carries an OLD sha.
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        # Present a real process environment via the SIBYL_PROC_DIR seam,
        # rather than stubbing `tr` globally (which would also corrupt every
        # other use of tr and make the test pass for the wrong reason).
        proc = root / "proc" / "4242"
        proc.mkdir(parents=True)
        (proc / "environ").write_bytes(b"PATH=/usr/bin\x00SIBYL_BUILD_SHA=OLDSHA111111\x00")
        _stub(root / ".venv" / "bin", "python", "exit 0")

        r = _run(root, stub_bin, extra_env={"SIBYL_PROC_DIR": str(root / "proc")})
        assert "Deploy complete." not in r.stdout, "a stale unit must not report success"
        assert "DEPLOY INCOMPLETE" in (r.stdout + r.stderr)
        assert r.returncode != 0


class TestDeferRestartIsTracked:
    """Injection 2 — a deferral must leave a durable trace, not a memory.

    The pre-fix gated paths returned early and recorded nothing at all, so
    "why is this box stale?" was unanswerable an hour later.
    """

    def test_defer_writes_pending_marker_and_says_incomplete(self, root, stub_bin):
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")

        r = _run(root, stub_bin, "--defer-restart")
        assert "DEPLOY INCOMPLETE" in r.stdout
        assert (root / "data" / "deploy" / "pending-restart.json").exists()
        assert "Deploy complete." not in r.stdout


class TestBuildStampIsWritten:
    def test_stamp_and_env_file_are_produced(self, root, stub_bin):
        _stub(stub_bin, "systemctl", "exit 0")
        _stub(root / ".venv" / "bin", "python", "exit 0")

        _run(root, stub_bin, "--defer-restart")
        env_file = root / "data" / "deploy" / "build.env"
        stamp = root / "data" / "deploy" / "build_stamp.json"
        assert env_file.exists() and "SIBYL_BUILD_SHA=NEWSHA000000" in env_file.read_text()
        assert stamp.exists() and "NEWSHA000000" in stamp.read_text()
        # The content key restart_stale_daemons.sh consumes — written by the
        # SAME step, so a successful sync clears that gate by construction.
        assert (root / ".venv" / ".sibyl-uv-lock-sha256").exists()


class TestSyncPrecedesSmokeTest:
    """Injection 3 — the bootstrap deadlock.

    The smoke test invokes pytest, which only `uv sync` installs. When the test
    ran FIRST, a venv without dev extras failed it and exited before the sync,
    so the environment could never self-heal. Assert the ordering directly from
    the script text: an ordering bug is invisible in any run where the venv
    already happens to be complete, which is exactly why it survived.
    """

    def test_uv_sync_appears_before_the_pytest_invocation(self):
        text = _code_only(DEPLOY)
        assert text.index("uv sync --extra prod") < text.index("-m pytest tests/unit/markets/")

    def test_smoke_test_uses_the_explicit_interpreter_not_uv_run(self):
        """`uv run pytest` re-resolves the environment and can strip the prod
        extras just installed — the same declarative-strip hazard the sync
        comment litigates."""
        text = _code_only(DEPLOY)
        assert ".venv/bin/python -m pytest" in text
        assert "uv run pytest" not in text


class TestPredicateRegressionPin:
    """Injection 4 — the wrong-predicate bug, pinned so it cannot come back.

    `is-enabled` answers "starts at boot", not "is running now". A
    disabled-but-running unit is precisely what must be restarted, and it was
    the branch that logged "not enabled, skipping" about a unit that was at
    that moment actively trading.
    """

    def test_deploy_no_longer_gates_restarts_on_is_enabled(self):
        text = _code_only(DEPLOY)
        assert "not enabled, skipping" not in text
        assert "systemctl is-enabled" not in text

    def test_discovery_is_shared_with_the_verifier(self):
        """A checker that enumerates targets differently from the actuator
        verifies a different set and reports green regardless — the same defect
        as the watchdog's one-scope probe."""
        text = _code_only(DEPLOY)
        assert "scripts/lib/systemd_targets.sh" in text
        assert text.count("sibyl_list_persistent_units") >= 2  # restart + verify


class TestRestartStaleDaemonsContentKey:
    """Injection 5 — the venv-staleness gate must be DERIVED, not windowed.

    The old gate grepped `git diff ORIG_HEAD..HEAD` for uv.lock. That window
    moves: the next pull advances ORIG_HEAD, the change falls out, and the pull
    after that restarts every daemon against a venv that was never synced.
    """

    def test_gate_is_content_keyed_not_diff_windowed(self):
        text = _code_only(RESTART)
        assert ".sibyl-uv-lock-sha256" in text
        assert "grep -qE '^(pyproject\\.toml|uv\\.lock)$'" not in text

    def test_mismatch_leaves_a_durable_marker(self):
        text = _code_only(RESTART)
        i = text.index(".sibyl-uv-lock-sha256")
        assert "pending-restart.json" in text[i : i + 2000]


class TestDeferMarkerJsonShape:
    """`printf '"%s",' "${a[@]}" "${b[@]}"` with BOTH arrays empty still emits
    ONE empty conversion — printf applies its format once even with no args —
    so the naive form records a phantom unit: "units": [""].

    Found by probing the construct directly rather than by reading it; a
    zero-unit deploy is exactly the case the happy path never exercises.
    """

    def test_no_running_units_records_an_empty_list_not_a_phantom(self, root, stub_bin):
        import json

        _stub(stub_bin, "systemctl", "exit 0")  # discovers nothing
        _stub(root / ".venv" / "bin", "python", "exit 0")

        _run(root, stub_bin, "--defer-restart")
        payload = json.loads((root / "data" / "deploy" / "pending-restart.json").read_text())
        assert payload["units"] == [], f"phantom unit recorded: {payload['units']!r}"


_SYSTEMCTL_PROP_STUB = r"""
STUB_LOG="${STUB_LOG:-/dev/null}"; FAKE_ENVFILES="${FAKE_ENVFILES:-}"
prop=""; want_units=0; user_scope=0
for a in "$@"; do
  case "$a" in
    --user) user_scope=1 ;;
    list-units) want_units=1 ;;
    Type|MainPID|EnvironmentFiles) prop="$a" ;;
    daemon-reload) echo "RELOADED" >> "$STUB_LOG"; exit 0 ;;
    restart) echo "RESTARTED" >> "$STUB_LOG"; exit 0 ;;
  esac
done
if [ "$want_units" = "1" ]; then
  # Only USER scope has units — mirrors the real host, where the paper daemons
  # are user-scope and system scope holds none of them. A stub that answered
  # the same for both scopes made system units appear while sudo was denied,
  # which tripped the (correct) system-reload guard for the wrong reason.
  [ "$user_scope" = "1" ] && echo "sibyl-paper-mlb.service loaded active running x"
  exit 0
fi
case "$prop" in
  Type)             echo simple ;;
  MainPID)          echo 4242 ;;
  EnvironmentFiles) echo "$FAKE_ENVFILES" ;;
esac
exit 0
"""


class TestSilentUnitIsAFailureNotAShrug:
    """Panel blocker C2, regression-pinned.

    A unit WIRED to report a build (its loaded definition carries
    EnvironmentFile=...build.env) that reports NOTHING must fail the deploy.

    An earlier revision made that bucket advisory-only, which recreated the
    original incident exactly: with no daemon-reload the EnvironmentFile line
    was never loaded, so every unit read back unverifiable and the deploy
    printed "Deploy complete." over the whole fleet — a check that cannot see a
    failure spelled the same way as a check that saw none.
    """

    def test_wired_but_silent_unit_blocks_success(self, root, stub_bin):
        log = root / "stub.log"
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        # MainPID=4242 but NO environ file -> reports nothing, while the unit
        # claims an EnvironmentFile -> SILENT.
        (root / "proc").mkdir(exist_ok=True)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "STUB_LOG": str(log),
                "FAKE_ENVFILES": "/home/sibyl/sibyl/data/deploy/build.env (ignore_errors=yes)",
                "SIBYL_PROC_DIR": str(root / "proc"),
            },
        )
        assert "Deploy complete." not in r.stdout
        assert "SILENT" in r.stdout
        assert r.returncode != 0

    def test_unwired_unit_is_a_coverage_gap_not_a_failure(self, root, stub_bin):
        """A unit with no EnvironmentFile carries no build identity at all.
        That is a KNOWN gap (this PR wires only the measurement producers), so
        it must not block — but it must also never be counted as `current`."""
        log = root / "stub.log"
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        (root / "proc").mkdir(exist_ok=True)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "STUB_LOG": str(log),
                "FAKE_ENVFILES": "",
                "SIBYL_PROC_DIR": str(root / "proc"),
            },
        )
        assert "Deploy complete." in r.stdout
        assert "carry no build stamp" in r.stdout


class TestDenyingSudoDoesNotAbortTheDeploy:
    """Panel blocker C1, regression-pinned.

    `sibyl_unit_build_sha`'s pipelines run under `set -euo pipefail` in the
    caller. A denied `sudo -n` made the final pipeline return non-zero, and
    `got="$(...)"` inherits that status — killing the deploy MID-verification,
    after the restarts, with no summary and after pending-restart.json had
    already been removed. The lib is now total: status conveys nothing.
    """

    def test_unreadable_environ_with_denied_sudo_yields_a_summary_not_a_crash(self, root, stub_bin):
        log = root / "stub.log"
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(stub_bin, "sudo", "exit 1")  # denied, as on a box without the rule
        _stub(root / ".venv" / "bin", "python", "exit 0")
        (root / "proc").mkdir(exist_ok=True)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "STUB_LOG": str(log),
                "FAKE_ENVFILES": "",
                "SIBYL_PROC_DIR": str(root / "proc"),
            },
        )
        # The summary line is the proof it did not die mid-verification.
        assert "Build verification:" in r.stdout, "deploy aborted before summarising"


class TestDaemonReloadPrecedesRestart:
    """Unit files ship in the same pull as the code, and `systemctl restart`
    uses the definition CURRENTLY IN MEMORY — so an edited unit restarts with
    its OLD definition and never sees the new EnvironmentFile."""

    def test_reload_is_called(self, root, stub_bin):
        log = root / "stub.log"
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        (root / "proc").mkdir(exist_ok=True)
        _run(
            root,
            stub_bin,
            extra_env={
                "STUB_LOG": str(log),
                "FAKE_ENVFILES": "",
                "SIBYL_PROC_DIR": str(root / "proc"),
            },
        )
        assert "RELOADED" in log.read_text()

    def test_reload_appears_before_restart_in_the_script(self):
        text = _code_only(DEPLOY)
        assert text.index("daemon-reload") < text.index("systemctl --user restart")


class TestPartialListerFailureIsFatal:
    """Round-3 HIGH-1: a PER-SCOPE discovery failure was silently swallowed.

    `mapfile -t x < <(f)` discards f's exit status, so a scope whose query
    failed was indistinguishable from a scope with no running units. The
    earlier assert caught only TOTAL failure (zero units across both scopes);
    a partial failure — user scope fine, system scope erroring — still passed.
    That is the original incident one level down: certifying a fleet it never
    fully saw.
    """

    def test_system_scope_query_failure_aborts(self, root, stub_bin):
        # User scope answers; SYSTEM scope errors (rc=7 on list-units).
        _stub(
            stub_bin,
            "systemctl",
            'us=0; for a in "$@"; do [ "$a" = "--user" ] && us=1; done\n'
            'for a in "$@"; do case "$a" in\n'
            '  list-units) if [ "$us" = "1" ]; then\n'
            '                echo "sibyl-paper-mlb.service loaded active running x"; exit 0\n'
            "              else exit 7; fi;;\n"
            "  daemon-reload) exit 0;;\n"
            "  show) echo simple; exit 0;;\n"
            "esac; done; exit 0",
        )
        _stub(root / ".venv" / "bin", "python", "exit 0")
        (root / "proc").mkdir(exist_ok=True)

        r = _run(root, stub_bin, extra_env={"FAKE_ENVFILES": "", "STUB_LOG": str(root / "s.log")})
        assert "Deploy complete." not in r.stdout
        assert "unit discovery FAILED for system scope" in (r.stdout + r.stderr)
        assert r.returncode != 0

    def test_an_empty_scope_is_not_a_failure(self):
        """The other direction matters too: the old final line
        `[ "${#out[@]}" -gt 0 ] && printf ...` returned 1 for a legitimately
        EMPTY scope, making 'empty' and 'broken' indistinguishable that way as
        well. Empty must be rc=0 with no output."""
        import subprocess as sp

        script = (
            f". {REPO}/scripts/lib/systemd_targets.sh\n"
            'systemctl() { case "$*" in *list-units*) return 0;; *) echo simple;; esac; }\n'
            'out="$(sibyl_list_persistent_units --user)"; rc=$?\n'
            'echo "rc=$rc out=[$out]"\n'
        )
        r = sp.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
        assert "rc=0" in r.stdout, r.stdout + r.stderr
        assert "out=[]" in r.stdout, r.stdout
