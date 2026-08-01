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
    # The build stamp now has ONE writer, shared with restart_stale_daemons.sh.
    # deploy-local.sh sources it, so it must exist in the scratch root.
    shutil.copy(REPO / "scripts" / "lib" / "build_stamp.sh", tmp_path / "scripts" / "lib")
    # The deploy now INSTALLS unit files before reloading them, so the real
    # script has to be reachable for that step to be exercised at all.
    shutil.copy(REPO / "scripts" / "sync_user_units.sh", tmp_path / "scripts")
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
    # Match on the WHOLE arg list, not $1. The shared stamp writer calls
    # `git -C <root> rev-parse HEAD`, where $1 is `-C` — the old `$1 = rev-parse`
    # form silently answered nothing, so the deploy stamped an EMPTY sha and
    # every unit then compared against "" and read stale.
    _stub(d, "git", 'case "$*" in *rev-parse*) echo "NEWSHA000000" ;; *) exit 0 ;; esac')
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
    # HARD REQUIREMENT, not tidiness. sync_user_units.sh resolves its
    # destination as ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user, so an
    # unset value would point the install step at the DEVELOPER'S OWN systemd
    # configuration and let a unit test overwrite real units. Sandbox it.
    env["XDG_CONFIG_HOME"] = str(root / "xdg")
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


# A TWO-unit fleet: one wired and current, one carrying no stamp at all.
# The single-unit stub above cannot express "a coverage gap alongside real
# evidence" — with one unwired unit the fleet proves NOTHING, which is now a
# failure in its own right (the floor). Keeping the coverage-gap case honest
# therefore needs a second unit that actually verifies.
_SYSTEMCTL_MIXED_STUB = r"""
STUB_LOG="${STUB_LOG:-/dev/null}"
LIST_COUNT_FILE="${LIST_COUNT_FILE:-/dev/null}"
LIST_EMPTY_FROM="${LIST_EMPTY_FROM:-0}"
LIST_FAIL_FROM="${LIST_FAIL_FROM:-0}"
LIST_DROP_NFL_FROM="${LIST_DROP_NFL_FROM:-0}"
# `-` not `:-`: an explicitly EMPTY answer is a distinct case the script must
# handle (a query that failed), and `:-` would silently replace it with the
# default — the stub would then test the opposite of what the test says.
IS_ACTIVE_ANSWER="${IS_ACTIVE_ANSWER-active}"
RESULT_ANSWER="${RESULT_ANSWER-success}"
RESTART_ANSWER="${RESTART_ANSWER-no}"
prop=""; want_units=0; user_scope=0; unit=""; isactive=0
for a in "$@"; do
  case "$a" in
    --user) user_scope=1 ;;
    list-units) want_units=1 ;;
    is-active) isactive=1 ;;
    Type|MainPID|EnvironmentFiles|Result|Restart) prop="$a" ;;
    daemon-reload) echo "RELOADED" >> "$STUB_LOG"; exit 0 ;;
    restart) echo "RESTARTED" >> "$STUB_LOG"; exit 0 ;;
    *.service) unit="$a" ;;
  esac
done
if [ "$isactive" = "1" ]; then echo "$IS_ACTIVE_ANSWER"; exit 0; fi
if [ "$prop" = "Result" ]; then echo "$RESULT_ANSWER"; exit 0; fi
if [ "$prop" = "Restart" ]; then echo "$RESTART_ANSWER"; exit 0; fi
if [ "$want_units" = "1" ]; then
  n=1
  if [ "$LIST_COUNT_FILE" != "/dev/null" ]; then
    n=$(( $(cat "$LIST_COUNT_FILE" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$LIST_COUNT_FILE"
  fi
  # Fail / empty only from the Nth call onward, so DISCOVERY can succeed and
  # VERIFICATION can then break — the partial-failure window that a
  # process-substitution call site cannot see.
  if [ "$LIST_FAIL_FROM" != "0" ] && [ "$n" -ge "$LIST_FAIL_FROM" ]; then exit 7; fi
  if [ "$LIST_EMPTY_FROM" != "0" ] && [ "$n" -ge "$LIST_EMPTY_FROM" ]; then exit 0; fi
  if [ "$user_scope" = "1" ]; then
    echo "sibyl-paper-mlb.service loaded active running x"
    # nfl can be dropped from the Nth listing onward: restarted, then died.
    # mlb keeps verifying, so `current` stays non-zero and the vacuity floor
    # cannot be what fails the deploy.
    if [ "$LIST_DROP_NFL_FROM" = "0" ] || [ "$n" -lt "$LIST_DROP_NFL_FROM" ]; then
      echo "sibyl-paper-nfl.service loaded active running x"
    fi
  fi
  exit 0
fi
case "$prop" in
  Type)    echo simple ;;
  MainPID) case "$unit" in *mlb*) echo 4242 ;; *) echo 4243 ;; esac ;;
  # mlb is WIRED (its loaded definition carries build.env); nfl is not.
  EnvironmentFiles)
    case "$unit" in
      *mlb*) echo "/home/sibyl/sibyl/data/deploy/build.env (ignore_errors=no)" ;;
      *)     echo "" ;;
    esac ;;
esac
exit 0
"""


def _wire_current_unit(root: Path) -> None:
    """Give pid 4242 a process environment carrying THIS build's sha.

    NEWSHA000000 is what the `git rev-parse` stub reports, so the unit reads
    back as `current` rather than `stale`.
    """
    proc = root / "proc" / "4242"
    proc.mkdir(parents=True, exist_ok=True)
    (proc / "environ").write_bytes(b"PATH=/usr/bin\x00SIBYL_BUILD_SHA=NEWSHA000000\x00")


# A fleet with one ordinary daemon and one SHARED-ACCOUNT OPTIONS ENGINE.
# The engine is identified the way the script identifies it — by its ExecStart
# running the `paper-alpaca` subcommand — not by name, because `sibyl-strat@`
# is a template and a name roster would silently miss the next instance.
_SYSTEMCTL_DX_STUB = r"""
STUB_LOG="${STUB_LOG:-/dev/null}"
DX_KILL_SIGNAL="${DX_KILL_SIGNAL-SIGTERM}"
EXECSTART_RC="${EXECSTART_RC:-0}"
prop=""; want_units=0; user_scope=0; unit=""; isactive=0
for a in "$@"; do
  case "$a" in
    --user) user_scope=1 ;;
    list-units) want_units=1 ;;
    is-active) isactive=1 ;;
    Type|MainPID|EnvironmentFiles|Result|Restart|ExecStart|KillSignal) prop="$a" ;;
    daemon-reload) echo "RELOADED" >> "$STUB_LOG"; exit 0 ;;
    restart) shift; echo "RESTARTED $*" >> "$STUB_LOG"; exit 0 ;;
    *.service) unit="$a" ;;
  esac
done
if [ "$isactive" = "1" ]; then echo active; exit 0; fi
if [ "$want_units" = "1" ]; then
  if [ "$user_scope" = "1" ]; then
    echo "sibyl-paper-mlb.service loaded active running x"
    echo "sibyl-strat@vol_arb.service loaded active running x"
  fi
  exit 0
fi
case "$prop" in
  Type)    echo simple ;;
  MainPID) case "$unit" in *mlb*) echo 4242 ;; *) echo 4243 ;; esac ;;
  EnvironmentFiles) echo "/home/sibyl/sibyl/data/deploy/build.env (ignore_errors=no)" ;;
  ExecStart)
    # A failed ExecStart query must not read as "safe".
    [ "$EXECSTART_RC" != "0" ] && exit "$EXECSTART_RC"
    case "$unit" in
      *strat@*) echo "{ path=/x/main.exe ; argv[]=/x/main.exe paper-alpaca -config c.toml ; ignore_errors=no }" ;;
      *)        echo "{ path=/x/py ; argv[]=/x/py -m sibyl paper ; ignore_errors=no }" ;;
    esac ;;
  KillSignal) case "$unit" in *strat@*) echo "$DX_KILL_SIGNAL" ;; *) echo SIGTERM ;; esac ;;
esac
exit 0
"""


class TestSharedAccountEnginesAreNotRestartedByDefault:
    """PR-review P1, and the only failure in this script's blast radius that
    money can leak through.

    The OCaml `paper-alpaca` engines all trade ONE Alpaca account, and
    `graceful_shutdown` -> `flatten_positions` closes every us_option position
    the ACCOUNT reports rather than the ones that engine owns (per-engine
    ownership is unimplemented). Reproduced live 2026-07-30: an engine halted at
    pre-flight, owning nothing, still placed two buy-to-close orders against a
    sibling's short puts.

    This same change made convergence the DEFAULT, which turned a nine-engine
    SIGTERM into the ordinary deploy path.
    """

    def test_a_paper_alpaca_engine_is_never_restarted(self, root, stub_bin):
        log = root / "stub.log"
        _stub(stub_bin, "systemctl", _SYSTEMCTL_DX_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        _run(root, stub_bin, extra_env={"STUB_LOG": str(log), "SIBYL_PROC_DIR": str(root / "proc")})
        restarts = [ln for ln in log.read_text().splitlines() if ln.startswith("RESTARTED")]
        joined = "\n".join(restarts)
        assert "sibyl-strat@vol_arb.service" not in joined, (
            f"a shared-account engine was restarted — it would flatten its "
            f"siblings' positions. Restart lines:\n{joined}"
        )
        # ...and the ordinary daemon still converges: this must not become
        # "restart nothing", which would silently reinstate the original
        # stale-fleet incident.
        assert "sibyl-paper-mlb.service" in joined

    def test_the_holdback_is_reported_not_silent(self, root, stub_bin):
        _stub(stub_bin, "systemctl", _SYSTEMCTL_DX_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        r = _run(root, stub_bin, extra_env={"SIBYL_PROC_DIR": str(root / "proc")})
        assert "HOLDING BACK" in r.stdout
        assert "sibyl-strat@vol_arb.service" in r.stdout
        # Held back == not converged == not evidence. It must not be counted
        # `current`, and must not be reported `stale` either (it is on the old
        # build BY DESIGN, and failing the deploy for that would punish safety).
        assert "excluded=1" in r.stdout
        assert "stale=0" in r.stdout

    def test_a_sigkill_protected_engine_rejoins_convergence(self, root, stub_bin):
        """KillSignal=SIGKILL skips graceful_shutdown entirely, so the flatten
        cannot happen — which is exactly what 95-no-graceful-flatten.conf does.
        Protecting a unit is therefore the operator's path back into
        convergence, and the predicate has to notice it."""
        log = root / "stub.log"
        _stub(stub_bin, "systemctl", _SYSTEMCTL_DX_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        _run(
            root,
            stub_bin,
            extra_env={
                "STUB_LOG": str(log),
                "SIBYL_PROC_DIR": str(root / "proc"),
                "DX_KILL_SIGNAL": "SIGKILL",
            },
        )
        joined = "\n".join(ln for ln in log.read_text().splitlines() if ln.startswith("RESTARTED"))
        assert "sibyl-strat@vol_arb.service" in joined

    def test_an_unanswerable_safety_query_holds_the_unit_back(self, root, stub_bin):
        """The actuator's safe default is INACTION: skipping leaves a unit on
        old code, which the postcondition reports honestly, whereas restarting
        on a guess can move money. (The verifier resolves the same uncertainty
        the opposite way — fatal — because its safe default is refusal.)"""
        log = root / "stub.log"
        _stub(stub_bin, "systemctl", _SYSTEMCTL_DX_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "STUB_LOG": str(log),
                "SIBYL_PROC_DIR": str(root / "proc"),
                "EXECSTART_RC": "7",
            },
        )
        joined = "\n".join(ln for ln in log.read_text().splitlines() if ln.startswith("RESTARTED"))
        assert "sibyl-strat@vol_arb.service" not in joined
        assert "safety-unknown" in r.stdout
        # The verifier must NOT quietly excuse it: unknown is fatal there.
        assert "Deploy complete." not in r.stdout


class TestUnitDefinitionsAreInstalledNotJustReloaded:
    """PR-review P1 #4.

    `daemon-reload` re-reads what is INSTALLED. On the real host the installed
    units are plain COPIES under ~/.config/systemd/user (verified: regular
    files, not symlinks into the checkout), so a pull that changes a unit file
    changes only the checkout and reload re-reads the same old copy. The
    `EnvironmentFile=` wiring this whole postcondition depends on ships in
    exactly those files — so without an install step the stamped units read
    back "not wired" and the failure surfaces three steps from its cause.
    """

    def _seed_unit(self, root: Path, body: str = "[Service]\nExecStart=/bin/true\n") -> Path:
        d = root / "deploy" / "systemd-user"
        d.mkdir(parents=True, exist_ok=True)
        p = d / "sibyl-fixture.service"
        p.write_text(body)
        return p

    def test_a_changed_unit_file_is_installed_before_reload(self, root, stub_bin):
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        self._seed_unit(root)

        _run(root, stub_bin, "--defer-restart", extra_env={"FAKE_ENVFILES": ""})
        installed = root / "xdg" / "systemd" / "user" / "sibyl-fixture.service"
        assert installed.exists(), "the deploy reloaded without installing the changed unit"

    def test_install_runs_before_the_reload_not_after(self):
        """Ordering is the whole point: reloading first would re-read the old
        copy and the new definition would not take effect until the NEXT
        deploy — staleness that looks exactly like success."""
        text = _code_only(DEPLOY)
        install_at = text.find("sync_user_units.sh")
        reload_at = text.find("systemctl --user daemon-reload")
        assert install_at != -1 and reload_at != -1
        assert install_at < reload_at, "unit install must precede daemon-reload"

    def test_a_failed_install_aborts_the_deploy(self, root, stub_bin):
        """--strict, because a swallowed copy failure is indistinguishable from
        a unit that was never meant to be wired. The destination is made
        unwritable so the copy genuinely fails."""
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        self._seed_unit(root)
        dst = root / "xdg" / "systemd" / "user"
        dst.mkdir(parents=True)
        dst.chmod(0o500)  # readable/traversable, NOT writable
        try:
            r = _run(root, stub_bin, "--defer-restart", extra_env={"FAKE_ENVFILES": ""})
            assert "unit installation FAILED" in (r.stdout + r.stderr)
            assert r.returncode != 0
        finally:
            dst.chmod(0o700)

    def test_the_abort_happens_before_anything_is_restarted(self, root, stub_bin):
        """A failed install must leave the box untouched — no reload, no
        restart — so the operator can fix it and re-run from a known state."""
        log = root / "stub.log"
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        self._seed_unit(root)
        dst = root / "xdg" / "systemd" / "user"
        dst.mkdir(parents=True)
        dst.chmod(0o500)
        try:
            _run(root, stub_bin, extra_env={"STUB_LOG": str(log), "FAKE_ENVFILES": ""})
            recorded = log.read_text() if log.exists() else ""
            assert "RESTARTED" not in recorded, f"restarted despite a failed install:\n{recorded}"
        finally:
            dst.chmod(0o700)


class TestStampedEnginesStayProtected:
    """A repo-level invariant, checked against the unit files themselves.

    The deploy holds back any `paper-alpaca` engine that is not SIGKILL-
    protected, so an unprotected one silently drops out of convergence and
    stops being evidence — quietly, and only visible as a smaller `current`.
    Pin the pairing: if a unit carries the build stamp AND runs the shared-
    account engine, it must also carry the drop-in that makes restarting it
    safe.
    """

    def test_every_stamped_paper_alpaca_unit_has_a_sigkill_dropin(self):
        unit_dir = REPO / "deploy" / "systemd-user"
        offenders = []
        checked = 0
        for unit in sorted(unit_dir.glob("*.service")):
            text = unit.read_text()
            if "build.env" not in text or "paper-alpaca" not in text:
                continue
            checked += 1
            dropin = unit_dir / f"{unit.name}.d" / "95-no-graceful-flatten.conf"
            if not dropin.exists() or "KillSignal=SIGKILL" not in dropin.read_text():
                offenders.append(unit.name)
        # Guard against the invariant silently covering nothing — if the units
        # are renamed or the markers change, this test must fail loudly rather
        # than pass over an empty set.
        assert checked >= 2, f"expected the stamped paper-alpaca engines, found {checked}"
        assert not offenders, (
            f"stamped shared-account engines without a SIGKILL drop-in: {offenders}. "
            f"The deploy will hold them back, so they stop being evidence."
        )

    def test_at_least_one_stamped_unit_is_not_a_shared_account_engine(self):
        """Evidence must not depend solely on the risky units staying
        protected. If every stamped unit were a paper-alpaca engine, then any
        future need to hold them back would leave the deploy able to prove
        nothing at all — current=0 on a healthy box."""
        unit_dir = REPO / "deploy" / "systemd-user"
        safe = [
            u.name
            for u in sorted(unit_dir.glob("*.service"))
            if "build.env" in (t := u.read_text()) and "paper-alpaca" not in t
        ]
        assert safe, (
            "no stamped unit outside the shared-account engines — the "
            "postcondition would have no evidence the moment they are held back"
        )


class TestVerdictNeedsEvidenceNotJustAbsenceOfProblems:
    """Round-5 panel finding (Gemini + Kimi, independently).

    Every check through round 4 bounded what went WRONG. None bounded how much
    was PROVEN. With `unstamped` a passing bucket, the tuple

        current=0 stale=0 silent=0 down=0 unstamped=51

    satisfies all of them — and it is byte-identical to the measurement taken
    on the live host while NOTHING was wired. A wiring regression lands the
    fleet in precisely the state the gate reads as perfect health.
    """

    def test_a_fleet_that_proves_nothing_is_not_a_pass(self, root, stub_bin):
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        (root / "proc").mkdir(exist_ok=True)

        r = _run(
            root,
            stub_bin,
            extra_env={"FAKE_ENVFILES": "", "SIBYL_PROC_DIR": str(root / "proc")},
        )
        assert "Deploy complete." not in r.stdout
        assert "DEPLOY UNVERIFIED" in (r.stdout + r.stderr)
        assert r.returncode != 0

    def test_the_bypass_is_named_and_leaves_a_trace(self, root, stub_bin):
        """A box with genuinely nothing wired needs a way through — but it must
        SAY so, and the log must show that the deploy proved nothing."""
        _stub(stub_bin, "systemctl", _SYSTEMCTL_PROP_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        (root / "proc").mkdir(exist_ok=True)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "FAKE_ENVFILES": "",
                "SIBYL_PROC_DIR": str(root / "proc"),
                "SIBYL_DEPLOY_ALLOW_UNVERIFIED": "1",
            },
        )
        assert "Deploy complete." in r.stdout
        assert "verified NOTHING" in r.stdout


class TestVerifierIsTotalOverIntentNotJustObservation:
    """Round-5 panel finding (Kimi HIGH-1).

    Enumerating only `--state=running` at verify time defines "the fleet" as
    "whatever is up", which is circular for a postcondition claiming "what I
    deployed is up". A unit restarted by this deploy that then crash-loops
    leaves the listing and lands in NO bucket at all.
    """

    def test_a_restarted_unit_that_vanishes_fails_the_deploy(self, root, stub_bin):
        _stub(stub_bin, "systemctl", _SYSTEMCTL_MIXED_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        # Discovery (calls 1-2) sees both units; from call 3 (verification) nfl
        # is gone while mlb keeps verifying. mlb's `current=1` is load-bearing:
        # with an all-down fleet this test passed on the vacuity floor instead,
        # and stayed green when the `down` bucket was deleted from the verdict —
        # caught by mutating the fix, not by reading the test.
        r = _run(
            root,
            stub_bin,
            extra_env={
                "SIBYL_PROC_DIR": str(root / "proc"),
                "LIST_COUNT_FILE": str(root / "listcount"),
                "LIST_DROP_NFL_FROM": "3",
                "IS_ACTIVE_ANSWER": "failed",
                # A CRASH, not a clean finish — otherwise the unit is correctly
                # classified `finished` and the deploy correctly passes.
                "RESULT_ANSWER": "exit-code",
            },
        )
        assert "Deploy complete." not in r.stdout
        assert "DOWN (restarted by this deploy, not running afterwards)" in r.stdout
        assert "sibyl-paper-nfl.service(failed/exit-code)" in r.stdout
        # Proves the DOWN bucket is what failed it, not the vacuity floor.
        assert "current=1" in r.stdout
        assert "DEPLOY UNVERIFIED" not in (r.stdout + r.stderr)
        assert r.returncode != 0

    def test_a_unit_that_ran_to_completion_is_not_a_failure(self, root, stub_bin):
        """Round-5 panel, unanimous HIGH — and it needed a measurement to size.

        A crash and a clean finish both leave `--state=running` and both answer
        `inactive`. Only the first is a deploy failure. Measured on gmk
        2026-07-31: all 39 non-oneshot units carry Restart=always (38) or
        on-failure (1), so this is NOT live on today's fleet — the panel's
        "14 non-Restart=always units" was inferred from the prompt, not
        measured. Handled because the trap is LATENT: the next
        `Type=simple, Restart=no` worker would false-fail every deploy with no
        override available, and an un-overridable false-fail is how an operator
        learns to disable a gate.
        """
        _stub(stub_bin, "systemctl", _SYSTEMCTL_MIXED_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "SIBYL_PROC_DIR": str(root / "proc"),
                "LIST_COUNT_FILE": str(root / "listcount"),
                "LIST_DROP_NFL_FROM": "3",
                "IS_ACTIVE_ANSWER": "inactive",
                "RESULT_ANSWER": "success",
                # The DECLARATION is what makes this a completed worker rather
                # than a dead daemon. Nothing systemd reports can tell them
                # apart, so the operator states it.
                "SIBYL_DEPLOY_FINITE_UNITS": "sibyl-paper-nfl.service",
            },
        )
        assert "Deploy complete." in r.stdout
        assert "FINISHED (ran to completion" in r.stdout
        assert "DEPLOY INCOMPLETE" not in (r.stdout + r.stderr)
        # It ran to completion — that is not evidence about the build, so it
        # must NOT be laundered into the count that satisfies the floor.
        assert "current=1" in r.stdout and "finished=1" in r.stdout

    def test_an_undeclared_unit_that_exited_cleanly_still_fails(self, root, stub_bin):
        """Round-6 panel blocker, and the sharpest finding of the whole arc.

        `Result=success` does not prove "a worker finished". Measured on gmk: a
        cleanly-stopped unit reports ActiveState=inactive, Result=success — and
        so does a Restart=always daemon between the stop and start phases of its
        own restart, and so does a daemon that exited 0 and is never coming
        back. `Type` cannot separate them either (the lister already filters
        oneshot, so a Type test makes the bucket dead code), and neither can
        `Restart`: `on-failure` does NOT restart after a clean exit, so a DEAD
        on-failure daemon looks exactly like a completed worker — and that
        policy is live on this fleet.

        So a pass requires a DECLARATION. This is the case that must not pass.
        """
        _stub(stub_bin, "systemctl", _SYSTEMCTL_MIXED_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "SIBYL_PROC_DIR": str(root / "proc"),
                "LIST_COUNT_FILE": str(root / "listcount"),
                "LIST_DROP_NFL_FROM": "3",
                "IS_ACTIVE_ANSWER": "inactive",
                "RESULT_ANSWER": "success",  # a clean exit, and still not enough
            },
        )
        assert "Deploy complete." not in r.stdout
        assert "finished=0" in r.stdout
        assert "DOWN (restarted by this deploy" in r.stdout
        assert r.returncode != 0

    def test_a_declared_finite_unit_that_crashed_is_still_down(self, root, stub_bin):
        """The declaration says "this unit may end"; it does NOT say "this unit
        may fail". A declared unit whose Result is not success stays fatal."""
        _stub(stub_bin, "systemctl", _SYSTEMCTL_MIXED_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "SIBYL_PROC_DIR": str(root / "proc"),
                "LIST_COUNT_FILE": str(root / "listcount"),
                "LIST_DROP_NFL_FROM": "3",
                "IS_ACTIVE_ANSWER": "inactive",
                "RESULT_ANSWER": "exit-code",
                "SIBYL_DEPLOY_FINITE_UNITS": "sibyl-paper-nfl.service",
            },
        )
        assert "Deploy complete." not in r.stdout
        assert "finished=0" in r.stdout
        assert r.returncode != 0

    def test_an_unreadable_result_is_not_treated_as_a_clean_exit(self, root, stub_bin):
        """`[ "$result" = "success" ]` is false for the empty string, so a
        failed Result query lands in `down`. Fail-closed: the one direction
        that cannot turn a crash into a pass."""
        _stub(stub_bin, "systemctl", _SYSTEMCTL_MIXED_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "SIBYL_PROC_DIR": str(root / "proc"),
                "LIST_COUNT_FILE": str(root / "listcount"),
                "LIST_DROP_NFL_FROM": "3",
                "IS_ACTIVE_ANSWER": "inactive",
                "RESULT_ANSWER": "",  # query failed
            },
        )
        assert "Deploy complete." not in r.stdout
        assert "result-unknown" in r.stdout
        assert r.returncode != 0

    def test_a_unit_that_came_up_mid_sweep_is_verified_not_condemned(self, root, stub_bin):
        """Round-5 panel (Kimi F-2), a real race in this round's own code.

        `observed` is a snapshot taken before the per-unit probes run, and
        probing 51 units is not instantaneous. A unit that was `activating` at
        listing time can be `active` by the time it is probed. Before the
        `active)` arm existed it fell to `*)` and was condemned as DOWN for a
        state it had already left.
        """
        _stub(stub_bin, "systemctl", _SYSTEMCTL_MIXED_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)
        # nfl leaves the listing but reports `active` when probed, and its pid
        # (4243) has no environ -> it is verified, and lands in `unstamped`
        # (it carries no EnvironmentFile), NOT in `down`.
        r = _run(
            root,
            stub_bin,
            extra_env={
                "SIBYL_PROC_DIR": str(root / "proc"),
                "LIST_COUNT_FILE": str(root / "listcount"),
                "LIST_DROP_NFL_FROM": "3",
                "IS_ACTIVE_ANSWER": "active",
            },
        )
        assert "Deploy complete." in r.stdout
        assert "down=0" in r.stdout
        assert "DOWN" not in r.stdout
        assert "unstamped=1" in r.stdout

    def test_verify_time_discovery_failure_aborts(self, root, stub_bin):
        """Round 3 captured the lister's status at the DISCOVERY call site and
        left the verifier reading `< <(sibyl_list_persistent_units)`, where
        process substitution discards it. A scope that erred at verify time
        verified half the fleet and reported green."""
        _stub(stub_bin, "systemctl", _SYSTEMCTL_MIXED_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)

        r = _run(
            root,
            stub_bin,
            extra_env={
                "SIBYL_PROC_DIR": str(root / "proc"),
                "LIST_COUNT_FILE": str(root / "listcount"),
                "LIST_FAIL_FROM": "3",
            },
        )
        assert "Deploy complete." not in r.stdout
        assert "could not re-enumerate" in (r.stdout + r.stderr)
        assert r.returncode != 0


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
        it must not block — but it must also never be counted as `current`.

        Deliberately a MIXED fleet. This test used to run a single unwired unit
        and assert success, which after the round-5 floor would be asserting
        that a deploy proving nothing is fine — the opposite of the contract.
        The gap only means anything next to a unit that did verify.
        """
        _stub(stub_bin, "systemctl", _SYSTEMCTL_MIXED_STUB)
        _stub(root / ".venv" / "bin", "python", "exit 0")
        _wire_current_unit(root)  # mlb verifies; nfl carries no stamp

        r = _run(root, stub_bin, extra_env={"SIBYL_PROC_DIR": str(root / "proc")})
        assert "Deploy complete." in r.stdout
        assert "carry no build stamp" in r.stdout
        # The gap is REPORTED, and the unwired unit is not laundered into the
        # evidence count: exactly one unit proved itself.
        assert "current=1" in r.stdout
        assert "unstamped=1" in r.stdout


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
