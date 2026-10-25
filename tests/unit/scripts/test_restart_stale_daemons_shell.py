"""Fault-injection for the POST-MERGE convergence path.

`restart_stale_daemons.sh` is the other way daemons reach new code, and until
now it was covered only by static assertions against its source text — so every
behavioural claim about it was unverified. The PR review found three real
defects in it for exactly that reason (findings #5 and #6):

  * it discarded the shared lister's COULD-NOT-ASK status, so a discovery
    failure reported "nothing to restart";
  * it never installed changed unit definitions, so `daemon-reload` re-read the
    old installed copies;
  * it never rewrote build.env, so daemons it restarted onto new code reported
    the PREVIOUS sha for their whole lifetime.

These drive the real script against a scratch repo with stubbed `systemctl`,
`sudo` and `git`, the same shape as the deploy-postcondition suite.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
RESTART = REPO / "scripts" / "restart_stale_daemons.sh"

# Reports one running user unit, and lets a test make `list-units` FAIL so the
# could-not-ask path is exercised against the real lister contract.
_SYSTEMCTL_STUB = r"""
STUB_LOG="${STUB_LOG:-/dev/null}"
# PER-SCOPE failure injection. A single LIST_RC that broke both scopes let a
# test pass on the system-scope check while the user-scope capture was broken —
# which is exactly the PARTIAL failure (one scope fine, one erroring) that the
# status capture exists to catch. Caught by mutating the fix.
LIST_RC_USER="${LIST_RC_USER:-0}"
LIST_RC_SYS="${LIST_RC_SYS:-0}"
want_units=0; user_scope=0; prop=""; unit=""
for a in "$@"; do
  case "$a" in
    --user) user_scope=1 ;;
    list-units) want_units=1 ;;
    show-environment) exit 0 ;;
    daemon-reload) echo "RELOADED" >> "$STUB_LOG"; exit 0 ;;
    restart) shift; echo "RESTARTED $*" >> "$STUB_LOG"; exit 0 ;;
    --version) exit 0 ;;
    Type|MainPID|ExecStart|KillSignal) prop="$a" ;;
    *.service) unit="$a" ;;
  esac
done
if [ "$want_units" = "1" ]; then
  if [ "$user_scope" = "1" ]; then
    [ "$LIST_RC_USER" != "0" ] && exit "$LIST_RC_USER"
    echo "sibyl-paper-mlb.service loaded active running x"
  else
    [ "$LIST_RC_SYS" != "0" ] && exit "$LIST_RC_SYS"
  fi
  exit 0
fi
case "$prop" in
  Type) echo simple ;;
  MainPID) echo 4242 ;;
  ExecStart) echo "{ path=/x/py ; argv[]=/x/py -m sibyl ${STUB_EXECSTART_CONFIG:+--config ${STUB_EXECSTART_CONFIG}} ${STUB_EXECSTART_ARGS:-} ; ignore_errors=no }" ;;
  KillSignal) echo SIGTERM ;;
esac
exit 0
"""


def _stub(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/usr/bin/env bash\n" + body + "\n")
    p.chmod(0o755)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A scratch tree shaped like the repo, with the REAL scripts in it."""
    (tmp_path / "scripts" / "lib").mkdir(parents=True)
    (tmp_path / "data" / "deploy").mkdir(parents=True)
    (tmp_path / ".venv").mkdir()
    for rel in (
        "scripts/lib/systemd_targets.sh",
        "scripts/lib/build_stamp.sh",
        "scripts/sync_user_units.sh",
        "scripts/restart_stale_daemons.sh",
    ):
        shutil.copy(REPO / rel, tmp_path / rel)
    # The deps gate compares uv.lock's hash against the venv's recorded key;
    # make them agree so tests reach the code under test instead of deferring.
    (tmp_path / "uv.lock").write_text("lock-v1\n")
    digest = subprocess.run(
        ["shasum", "-a", "256", str(tmp_path / "uv.lock")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[0]
    (tmp_path / ".venv" / ".sibyl-uv-lock-sha256").write_text(digest + "\n")
    return tmp_path


@pytest.fixture
def stub_bin(tmp_path: Path) -> Path:
    d = tmp_path / "stubbin"
    d.mkdir()
    _stub(d, "systemctl", _SYSTEMCTL_STUB)
    _stub(d, "sudo", "exit 1")  # no passwordless sudo, like a detached hook
    # `git rev-parse --show-toplevel` must resolve to the scratch root, and
    # `rev-parse HEAD` supplies the sha the stamp is written from.
    _stub(
        d,
        "git",
        'case "$*" in\n'
        '  *"--show-toplevel"*) echo "$SIBYL_TEST_ROOT" ;;\n'
        '  *"rev-parse HEAD"*) echo "NEWSHA000000" ;;\n'
        # the paths a pull changed, for the diff gate (`--since`): one per line
        # A large list comes from a FILE: Linux caps one env string at 128 KiB.
        '  *"diff --name-only"*) if [ -n "${STUB_CHANGED_FILE:-}" ]; then cat "$STUB_CHANGED_FILE";'
        ' else printf "%s" "${STUB_CHANGED:-}"; fi ;;\n'
        "  *) exit 0 ;;\n"
        "esac",
    )
    return d


def _run(root: Path, stub_bin: Path, *args: str, extra_env: dict | None = None):
    env = dict(os.environ)
    env["PATH"] = f"{stub_bin}:{env['PATH']}"
    env["SIBYL_TEST_ROOT"] = str(root)
    # Sandbox the unit-install destination. Unset, sync_user_units.sh resolves
    # it to the DEVELOPER'S OWN ~/.config/systemd/user and a unit test would
    # overwrite real units.
    env["XDG_CONFIG_HOME"] = str(root / "xdg")
    env["SIBYL_RESTART_STAGGER_S"] = "0"
    env.update(extra_env or {})
    # Linux caps a single argv/env string at MAX_ARG_STRLEN (131072 bytes); one larger
    # fails the exec with E2BIG before bash runs, on CI's runners but not on a Mac.
    # A large changed-path list goes through STUB_CHANGED_FILE instead.
    big = {k: len(v.encode()) for k, v in env.items() if len(v.encode()) > 100_000}
    assert not big, f"env values over 100 KB would E2BIG on Linux: {big}"
    return subprocess.run(
        ["bash", str(RESTART), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=root,
        timeout=120,
    )


class TestDiscoveryFailureIsNotNothingToDo:
    """Review finding #6.

    The lister returns 2 for COULD NOT ASK. `mapfile -t x < <(lister)` discarded
    that, leaving an empty array that fell straight into the "no running
    persistent sibyl daemons found" branch and exited 0 — a discovery failure
    reported as success, on the one path whose entire job is noticing stale
    daemons.
    """

    # Each scope INDEPENDENTLY, because the realistic failure is partial — one
    # scope answers fine while the other errors — and a test that breaks both
    # can pass on whichever check happens to still work.
    @pytest.mark.parametrize(
        "failing_scope, env",
        [("user", {"LIST_RC_USER": "7"}), ("system", {"LIST_RC_SYS": "7"})],
    )
    def test_a_failed_lister_does_not_report_nothing_to_restart(
        self, root, stub_bin, failing_scope, env
    ):
        r = _run(root, stub_bin, "--all", extra_env=env)
        assert "no running persistent sibyl daemons found" not in r.stdout, (
            f"{failing_scope}-scope discovery failure reported as 'nothing to do'"
        )
        assert "DISCOVERY FAILED" in r.stdout
        assert r.returncode != 0

    @pytest.mark.parametrize("env", [{"LIST_RC_USER": "7"}, {"LIST_RC_SYS": "7"}])
    def test_the_failure_leaves_a_durable_marker(self, root, stub_bin, env):
        """This runs DETACHED from a git hook, so stdout goes nowhere a human
        reads. An early exit with no artifact makes the box's staleness
        unexplainable an hour later."""
        _run(root, stub_bin, "--all", extra_env=env)
        marker = root / "data" / "deploy" / "pending-restart.json"
        assert marker.exists()
        assert "discovery_failed" in marker.read_text()

    @pytest.mark.parametrize("env", [{"LIST_RC_USER": "7"}, {"LIST_RC_SYS": "7"}])
    def test_nothing_is_restarted_when_discovery_failed(self, root, stub_bin, env):
        log = root / "stub.log"
        _run(root, stub_bin, "--all", extra_env={**env, "STUB_LOG": str(log)})
        recorded = log.read_text() if log.exists() else ""
        assert "RESTARTED" not in recorded


class TestPostMergeMaintainsTheProvenanceContract:
    """Review finding #5.

    systemd pins EnvironmentFile= at exec. Restarting daemons onto NEW code
    while build.env still held the PREVIOUS sha meant every process started here
    reported the wrong build for its entire lifetime — into the ledger the
    2026-08-19 look reads. A confidently wrong provenance record is worse than
    an absent one.
    """

    def test_build_env_is_rewritten_before_restarting(self, root, stub_bin):
        stamp = root / "data" / "deploy" / "build.env"
        stamp.write_text("SIBYL_BUILD_SHA=OLDSHA111111\n")

        r = _run(root, stub_bin, "--all")
        assert "NEWSHA000000" in stamp.read_text(), (
            "daemons were restarted onto new code while the stamp still carried the previous sha"
        )
        assert r.returncode == 0

    def test_the_stamp_is_written_before_the_restart_not_after(self, root, stub_bin):
        """Ordering is the whole point — systemd reads the file at exec, so a
        stamp written afterwards is a stamp the running processes never saw."""
        text = "\n".join(
            ln for ln in RESTART.read_text().splitlines() if not ln.lstrip().startswith("#")
        )
        stamp_at = text.find("sibyl_write_build_provenance")
        restart_at = text.find("systemctl --user restart")
        assert stamp_at != -1 and restart_at != -1
        assert stamp_at < restart_at

    def test_unit_definitions_are_installed_before_restarting(self, root, stub_bin):
        unit_src = root / "deploy" / "systemd-user"
        unit_src.mkdir(parents=True)
        (unit_src / "sibyl-fixture.service").write_text("[Service]\nExecStart=/bin/true\n")

        _run(root, stub_bin, "--all")
        installed = root / "xdg" / "systemd" / "user" / "sibyl-fixture.service"
        assert installed.exists(), "restarted without installing the changed unit definition"

    def test_a_failed_unit_install_blocks_the_restart(self, root, stub_bin):
        unit_src = root / "deploy" / "systemd-user"
        unit_src.mkdir(parents=True)
        (unit_src / "sibyl-fixture.service").write_text("[Service]\nExecStart=/bin/true\n")
        dst = root / "xdg" / "systemd" / "user"
        dst.mkdir(parents=True)
        dst.chmod(0o500)  # traversable, not writable
        log = root / "stub.log"
        try:
            r = _run(root, stub_bin, "--all", extra_env={"STUB_LOG": str(log)})
            assert "unit installation FAILED" in r.stdout
            recorded = log.read_text() if log.exists() else ""
            assert "RESTARTED" not in recorded
            assert r.returncode != 0
        finally:
            dst.chmod(0o700)


class TestRelevanceGateSeesUnitFilesAndOcaml:
    """Review finding #5, the predicate half.

    A pull that changed ONLY a unit file was classified "docs/tests only" and
    restarted nothing; a pull that changed OCaml restarted daemons against a
    binary nothing had rebuilt.
    """

    def _git_with_diff(self, stub_bin: Path, root: Path, changed: str) -> None:
        _stub(
            stub_bin,
            "git",
            'case "$*" in\n'
            '  *"--show-toplevel"*) echo "$SIBYL_TEST_ROOT" ;;\n'
            '  *"rev-parse HEAD"*) echo "NEWSHA000000" ;;\n'
            '  *"rev-parse --verify"*) echo "OLDSHA" ;;\n'
            f'  *"diff --name-only"*) printf "%s\\n" "{changed}" ;;\n'
            "  *) exit 0 ;;\n"
            "esac",
        )

    def test_a_unit_file_change_is_daemon_relevant(self, root, stub_bin):
        self._git_with_diff(stub_bin, root, "deploy/systemd-user/sibyl-paper-crypto.service")
        r = _run(root, stub_bin, "--since", "OLDSHA")
        assert "no daemon-relevant code changed" not in r.stdout, (
            "a changed unit definition is the daemon's code as much as src/ is"
        )

    def test_an_ocaml_change_defers_instead_of_restarting_a_stale_binary(self, root, stub_bin):
        self._git_with_diff(stub_bin, root, "ocaml/lib/trading/trader.ml")
        log = root / "stub.log"
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env={"STUB_LOG": str(log)})
        assert "ocaml/ changed" in r.stdout
        recorded = log.read_text() if log.exists() else ""
        assert "RESTARTED" not in recorded
        marker = root / "data" / "deploy" / "pending-restart.json"
        assert marker.exists() and "ocaml_changed" in marker.read_text()

    def test_a_config_change_defers_instead_of_going_live_silently(self, root, stub_bin):
        """A config change is a behaviour change, and this repo pre-registers those.

        Nine live paper books read their config straight out of the checkout, so a
        pull that touched configs/ has already staged new parameters for them —
        and this script would make them live, fleet-wide, with no per-file review.
        The autonomous dev loop pushes to main, so the author of that change is
        not necessarily a human.

        The file still lands. It just must not become live silently.
        """
        self._git_with_diff(stub_bin, root, "configs/paper_mlb.toml")
        log = root / "stub.log"
        r = _run(
            root,
            stub_bin,
            "--since",
            "OLDSHA",
            extra_env={
                "STUB_LOG": str(log),
                # the one unit the stub lists reads exactly this file
                "STUB_EXECSTART_CONFIG": "configs/paper_mlb.toml",
            },
        )
        assert "configs/ changed" in r.stdout
        assert "RESTARTED" not in (log.read_text() if log.exists() else ""), (
            "the unit that READS the changed config must not be restarted into it"
        )
        assert "deferred 1" in r.stdout and "paper-mlb" in r.stdout, (
            "a deferred unit must be NAMED — 'N deferred' does not tell an "
            "operator which book is running old code an hour later"
        )
        marker = root / "data" / "deploy" / "pending-restart.json"
        assert marker.exists() and "configs_changed" in marker.read_text(), (
            "a deferral must be a tracked state, not a memory — otherwise "
            "'why is this box stale?' is unanswerable an hour later"
        )

    def test_a_unit_that_does_NOT_read_the_changed_config_still_restarts(self, root, stub_bin):
        """The gate is per unit, not fleet-wide.

        The first version exited 0 on any `configs/` touch, withholding the CODE
        restart from every daemon on the box over a file none of them read.
        Measured on this repo: 62 of 890 commits in 90 days touched configs/, and
        50 of those ALSO touched src/. So ~50 code deploys would have been
        silently skipped — the exact staleness this script exists to prevent,
        reported as exit 0 success.
        """
        self._git_with_diff(stub_bin, root, "configs/paper_weather.toml")
        log = root / "stub.log"
        r = _run(
            root,
            stub_bin,
            "--since",
            "OLDSHA",
            extra_env={
                "STUB_LOG": str(log),
                # the listed unit reads a DIFFERENT config than the one that changed
                "STUB_EXECSTART_CONFIG": "configs/paper_mlb.toml",
            },
        )
        assert "configs/ changed" in r.stdout, "the change is still reported"
        assert "RESTARTED" in (log.read_text() if log.exists() else ""), (
            "a daemon that does not read the changed config must still get its "
            "CODE restart — otherwise one config touch strands the whole fleet"
        )

    # ── review 2 (PR #2705), finding 1b: the recorder REGISTRY is a config too ──────────
    # Both book recorders read configs/book_recorder_series.toml through `--registry <path>`,
    # not `--config`: a gate that matched only `--config` restarted the live weather recorder
    # straight into an edited registry, undeferred.

    def _registry_run(self, root, stub_bin, changed: str, args: str):
        self._git_with_diff(stub_bin, root, changed)
        log = root / "stub.log"
        r = _run(
            root, stub_bin, "--since", "OLDSHA",
            extra_env={"STUB_LOG": str(log), "STUB_EXECSTART_ARGS": args},
        )  # fmt: skip
        return r, (log.read_text() if log.exists() else "")

    @staticmethod
    def _real_execstart_args(unit: str) -> str:
        """The argv after the interpreter and script, from the REAL unit file's ExecStart."""
        text = (REPO / "deploy" / "systemd-user" / unit).read_text()
        (line,) = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
        return line.split("weather_v4_book_recorder.py", 1)[1].strip()

    @pytest.mark.parametrize(
        "unit",
        ["sibyl-v4-kalshi-book-recorder.service", "sibyl-crypto-kalshi-book-recorder.service"],
    )
    def test_a_registry_change_defers_each_real_recorder_unit(self, root, stub_bin, unit):
        args = self._real_execstart_args(unit)
        assert "--registry /home/sibyl/sibyl/configs/book_recorder_series.toml" in args, args
        r, recorded = self._registry_run(root, stub_bin, "configs/book_recorder_series.toml", args)
        assert "configs/ changed" in r.stdout
        assert "RESTARTED" not in recorded, "a unit reading the changed registry was restarted"
        assert "deferred 1" in r.stdout, r.stdout

    @pytest.mark.parametrize(
        "args",
        [
            "--registry /home/sibyl/sibyl/configs/book_recorder_series.toml",
            "--registry=/home/sibyl/sibyl/configs/book_recorder_series.toml",
            "--registry '/home/sibyl/sibyl/configs/book_recorder_series.toml'",
            # a unit with BOTH flags: the registry is not the first match
            "--config configs/paper_mlb.toml --registry configs/book_recorder_series.toml",
        ],
    )
    def test_the_registry_flag_is_matched_in_each_form(self, root, stub_bin, args):
        r, recorded = self._registry_run(root, stub_bin, "configs/book_recorder_series.toml", args)
        assert "RESTARTED" not in recorded and "deferred 1" in r.stdout, r.stdout

    def test_a_both_flags_unit_still_defers_on_its_config(self, root, stub_bin):
        args = "--config configs/paper_mlb.toml --registry configs/book_recorder_series.toml"
        r, recorded = self._registry_run(root, stub_bin, "configs/paper_mlb.toml", args)
        assert "RESTARTED" not in recorded and "deferred 1" in r.stdout, r.stdout

    def test_a_unit_reading_another_registry_still_restarts(self, root, stub_bin):
        r, recorded = self._registry_run(
            root, stub_bin, "configs/book_recorder_series.toml", "--registry configs/other.toml"
        )
        assert "configs/ changed" in r.stdout
        assert "RESTARTED" in recorded, "the gate stays per unit: another registry restarts"

    def test_a_code_change_still_restarts(self, root, stub_bin):
        """The gate must stay narrow. Deferring on configs/ must not defer on
        ordinary code, or the hook stops doing its job entirely."""
        self._git_with_diff(stub_bin, root, "src/sibyl/execution/live_trader.py")
        log = root / "stub.log"
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env={"STUB_LOG": str(log)})
        assert "configs/ changed" not in r.stdout

    def test_a_docs_only_change_still_restarts_nothing(self, root, stub_bin):
        """The gate must stay a gate — widening it to unit files must not
        widen it to everything."""
        self._git_with_diff(stub_bin, root, "docs/SESSION_LOG.md")
        r = _run(root, stub_bin, "--since", "OLDSHA")
        assert "no daemon-relevant code changed" in r.stdout


class TestTransientUnitsAreNotDeployTargets:
    """2026-08-14: the post-merge hook restarted ``sibyl-rsi-run3.service`` — a
    TRANSIENT systemd-run unit hosting a ~23h × 12-core null-suite compute run
    — as a "stale daemon", relaunching the experiment from scratch. A transient
    unit has no installed definition to converge onto and no stale-code
    contract; "restart" simply re-runs its command from zero. The shared lister
    must never surface one as a deploy target (which also keeps the
    deploy-postcondition verifier consistent, since both call the same
    function)."""

    _TRANSIENT_STUB = r"""
STUB_LOG="${STUB_LOG:-/dev/null}"
want_units=0; user_scope=0; prop=""; unit=""
for a in "$@"; do
  case "$a" in
    --user) user_scope=1 ;;
    list-units) want_units=1 ;;
    show-environment) exit 0 ;;
    daemon-reload) echo "RELOADED" >> "$STUB_LOG"; exit 0 ;;
    restart) shift; echo "RESTARTED $*" >> "$STUB_LOG"; exit 0 ;;
    --version) exit 0 ;;
    Type|MainPID|ExecStart|KillSignal|Transient) prop="$a" ;;
    *.service) unit="$a" ;;
  esac
done
if [ "$want_units" = "1" ]; then
  if [ "$user_scope" = "1" ]; then
    echo "sibyl-paper-mlb.service loaded active running x"
    echo "sibyl-rsi-run3.service loaded active running x"
  fi
  exit 0
fi
case "$prop" in
  Type) echo simple ;;
  Transient)
    if [ -n "${TRANS_FAIL_UNIT:-}" ] && [ "$unit" = "$TRANS_FAIL_UNIT" ]; then exit 1; fi
    if [ "$unit" = "sibyl-rsi-run3.service" ]; then echo yes; else echo no; fi ;;
  MainPID) echo 4242 ;;
  ExecStart) echo "{ path=/x/py ; argv[]=/x/py -m sibyl ${STUB_EXECSTART_CONFIG:+--config ${STUB_EXECSTART_CONFIG}} ; ignore_errors=no }" ;;
  KillSignal) echo SIGTERM ;;
esac
exit 0
"""

    def test_a_transient_unit_is_not_restarted(self, root, stub_bin, tmp_path):
        _stub(stub_bin, "systemctl", self._TRANSIENT_STUB)
        log = tmp_path / "stub.log"
        r = _run(root, stub_bin, "--all", extra_env={"STUB_LOG": str(log)})
        recorded = log.read_text() if log.exists() else ""
        assert "sibyl-paper-mlb.service" in recorded, (
            "the persistent daemon must still be restarted"
        )
        assert "sibyl-rsi-run3" not in recorded, (
            "a TRANSIENT systemd-run unit was swept as a stale daemon — "
            "this relaunches (and thereby destroys) a long compute run"
        )
        assert r.returncode == 0

    def test_an_unreadable_transient_property_fails_toward_skipping(self, root, stub_bin, tmp_path):
        """Panel of #1808 (6/7 legs, confirmed): the first draft failed OPEN on
        an unreadable Transient property — but for an actually-transient unit
        that direction IS the incident (restart → destroyed compute), while a
        persistent unit wrongly skipped merely stays stale for one sweep. A
        failed property query must skip the unit, loudly, and not fail the
        sweep for the units that did answer."""
        _stub(stub_bin, "systemctl", self._TRANSIENT_STUB)
        log = tmp_path / "stub.log"
        r = _run(
            root,
            stub_bin,
            "--all",
            extra_env={"STUB_LOG": str(log), "TRANS_FAIL_UNIT": "sibyl-rsi-run3.service"},
        )
        recorded = log.read_text() if log.exists() else ""
        assert "sibyl-paper-mlb.service" in recorded
        assert "sibyl-rsi-run3" not in recorded, (
            "an unreadable Transient property must fail toward NOT restarting"
        )
        assert "cannot read Transient" in r.stdout + r.stderr
        assert r.returncode == 0


class TestOnlyAMigrationRevisionDefersTheRestart:
    """tau, 2026-10-06: the schema gate matched ANY path under migrations/, so a
    docs-only merge that touched migrations/README.md deferred every restart
    ("migrations changed — NOT auto-restarting") until a manual deploy-local.sh.

    Only a revision under migrations/versions/ changes the schema. README.md,
    env.py, alembic.ini and script.py.mako do not, and neither does a file under
    versions/ that is not a .py revision. Each case drives the real script through
    the `--since` diff gate."""

    @pytest.mark.parametrize(
        "path",
        [
            "migrations/README.md",
            "migrations/env.py",
            "migrations/alembic.ini",
            "migrations/script.py.mako",
            "migrations/versions/README.md",
            "migrations/versions/070_add_x.py.bak",
            # CONTROL for the anchor: not under the top-level migrations/ at all
            "docs/migrations/versions/070_add_x.py",
        ],
    )
    def test_a_path_that_is_not_a_revision_does_not_defer(self, root, stub_bin, path):
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env={"STUB_CHANGED": path + "\n"})
        assert "migrations changed" not in r.stdout, r.stdout
        # the gate went on to the daemon-relevance check, which a docs path fails
        assert "no daemon-relevant code changed" in r.stdout, r.stdout
        assert not (root / "data" / "deploy" / "pending-restart.json").exists()
        assert r.returncode == 0

    @pytest.mark.parametrize(
        "changed",
        [
            "migrations/versions/070_add_x.py",
            "docs/a.md\nmigrations/README.md\nmigrations/versions/070_add_x.py",
            # a nested revision directory still defers: fail closed
            "migrations/versions/archive/070_add_x.py",
        ],
        ids=["a-revision", "a-revision-among-docs", "a-nested-revision"],
    )
    def test_a_revision_still_defers(self, root, stub_bin, changed):
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env={"STUB_CHANGED": changed + "\n"})
        assert "migrations changed — NOT auto-restarting" in r.stdout, r.stdout
        marker = root / "data" / "deploy" / "pending-restart.json"
        assert marker.exists() and "migrations_changed" in marker.read_text()
        assert r.returncode == 0

    def test_a_readme_beside_daemon_code_restarts_instead_of_deferring(self, root, stub_bin):
        """The fleet-wide cost of the over-broad match: daemon code that changed in
        the same pull as the migrations README never restarted."""
        log = root / "stub.log"
        r = _run(
            root,
            stub_bin,
            "--since",
            "OLDSHA",
            extra_env={
                "STUB_CHANGED": "migrations/README.md\nsrc/sibyl/x.py\n",
                "STUB_LOG": str(log),
            },
        )
        assert "migrations changed" not in r.stdout, r.stdout
        assert "RESTARTED" in (log.read_text() if log.exists() else ""), r.stdout


class TestEveryOcamlPathButAKnownNonBuildFileDefersTheRestart:
    """The `^ocaml/` gate had the migrations/ gate's defect: any path under ocaml/,
    a README or a design doc included, deferred every restart (tau, 2026-10-06).

    FAIL-CLOSED (panel round 1: DeepSeek HIGH, Kimi MEDIUM). Every changed ocaml/
    path defers unless it is on the deny-list of known non-build files: a .md
    anywhere, ocaml/docs/, the top-level .gitignore, and test/*.py. An allow-list of
    build inputs misses the next one (an included dune.inc, a data file a rule
    embeds) and restarts daemons onto a stale binary; the deny-list's worst case is a
    deferred restart. ocaml/configs/*.toml, which the dx-deribit units pass as
    `-config`, stay deferring."""

    @pytest.mark.parametrize(
        "path",
        [
            "ocaml/README.md",
            "ocaml/lib/pricing/NOTES.md",
            "ocaml/docs/plans/2026-02-26-dx-phase6-plan.md",
            "ocaml/docs/diagram.png",
            "ocaml/docs/architecture.svg",
            "ocaml/docs/photo.jpg",
            "ocaml/docs/notes.txt",
            "ocaml/.gitignore",
            "ocaml/test/reference_rough_prices.py",
            # CONTROL for the anchor: not under the top-level ocaml/ at all
            "docs/ocaml/pricing.ml",
        ],
    )
    def test_each_known_non_build_file_alone_does_not_defer(self, root, stub_bin, path):
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env={"STUB_CHANGED": path + "\n"})
        assert "ocaml/ changed" not in r.stdout, r.stdout
        assert "no daemon-relevant code changed" in r.stdout, r.stdout
        assert not (root / "data" / "deploy" / "pending-restart.json").exists()
        assert r.returncode == 0

    @pytest.mark.parametrize(
        "changed",
        [
            "ocaml/lib/pricing.ml",
            "ocaml/lib/pricing.mli",
            "ocaml/lib/dune",
            "ocaml/dune-project",
            "ocaml/sibyl_dx.opam",
            "ocaml/configs/paper_vol_arb.toml",
            # unknown NEW files: fail closed
            "ocaml/lib/params.json",
            "ocaml/lib/dune.inc",
            "ocaml/lib/stubs.c",
            "ocaml/lib/pricing.ml.orig",
            "ocaml/README.md.orig",
            "ocaml/lib/.gitignore",
            "ocaml/test/test_pricing.ml",
            "ocaml/docs.ml",
            "ocaml/docs-logo.png",
            # docs/ counts only by a non-build extension
            "ocaml/docs/x.ml",
            "ocaml/docs/dune",
            # a mixed change
            "ocaml/README.md\nocaml/lib/pricing.ml",
        ],
    )
    def test_any_other_ocaml_path_defers(self, root, stub_bin, changed):
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env={"STUB_CHANGED": changed + "\n"})
        assert "ocaml/ changed — NOT auto-restarting" in r.stdout, r.stdout
        marker = root / "data" / "deploy" / "pending-restart.json"
        assert marker.exists() and "ocaml_changed" in marker.read_text()
        assert r.returncode == 0

    def test_a_readme_beside_daemon_code_restarts_instead_of_deferring(self, root, stub_bin):
        log = root / "stub.log"
        r = _run(
            root,
            stub_bin,
            "--since",
            "OLDSHA",
            extra_env={"STUB_CHANGED": "ocaml/README.md\nsrc/sibyl/x.py\n", "STUB_LOG": str(log)},
        )
        assert "ocaml/ changed" not in r.stdout, r.stdout
        assert "RESTARTED" in (log.read_text() if log.exists() else ""), r.stdout


#: Larger than any pipe buffer (64 KiB), so a `printf | grep -q` that stops at the
#: first match leaves printf writing into a closed pipe: SIGPIPE, rc 141, and under
#: pipefail the test reads FALSE. 4,000 paths is about 150 KB.
_BULK = "".join(f"tests/unit/bulk/test_module_{i:05d}.py\n" for i in range(4000))


def _changed_file(root: Path, text: str) -> dict[str, str]:
    """A changed-path list too large for one env string, through a file."""
    path = root / "changed_paths.txt"
    path.write_text(text)
    return {"STUB_CHANGED_FILE": str(path)}


class TestALargePullIsGatedLikeASmallOne:
    """Measured 2026-10-06: with 6,000 changed paths and a migration revision listed
    FIRST, the `printf | grep -q` gate did not defer, in 5 runs of 5. Every gate reads
    its whole input now (`changed_matching`)."""

    def test_a_revision_first_in_a_large_pull_still_defers(self, root, stub_bin):
        changed = "migrations/versions/070_add_x.py\n" + _BULK
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env=_changed_file(root, changed))
        assert "migrations changed — NOT auto-restarting" in r.stdout, r.stdout[-500:]

    def test_an_ocaml_source_first_in_a_large_pull_still_defers(self, root, stub_bin):
        changed = "ocaml/lib/pricing.ml\n" + _BULK
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env=_changed_file(root, changed))
        assert "ocaml/ changed — NOT auto-restarting" in r.stdout, r.stdout[-500:]

    def test_daemon_code_first_in_a_large_pull_still_restarts(self, root, stub_bin):
        """The relevance check failed the other way: SIGPIPE read as "docs/tests only",
        so a large pull with code changes restarted nothing, silently."""
        log = root / "stub.log"
        changed = "src/sibyl/x.py\n" + _BULK
        r = _run(
            root,
            stub_bin,
            "--since",
            "OLDSHA",
            extra_env={**_changed_file(root, changed), "STUB_LOG": str(log)},
        )
        assert "no daemon-relevant code changed" not in r.stdout, r.stdout[-500:]
        assert "RESTARTED" in (log.read_text() if log.exists() else ""), r.stdout[-500:]

    def test_the_bulk_is_larger_than_any_pipe_buffer(self):
        """The cases above prove nothing unless the list outruns the pipe buffer."""
        assert len(_BULK.encode()) > 2 * 65536

    def test_control_a_large_docs_only_pull_restarts_nothing(self, root, stub_bin):
        r = _run(root, stub_bin, "--since", "OLDSHA", extra_env=_changed_file(root, _BULK))
        assert "no daemon-relevant code changed" in r.stdout, r.stdout[-500:]


def _gate_pattern(name: str) -> str:
    """The script's own pattern, read from its assignment line by bash itself."""
    done = subprocess.run(
        ["bash", "-c", f'eval "$(grep -E "^{name}=" "$0")"; printf %s "${name}"', str(RESTART)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout, name
    return done.stdout


def _matching(name: str, paths: list[str], *, invert: bool = False) -> set[str]:
    done = subprocess.run(
        ["grep", "-vE" if invert else "-E", _gate_pattern(name)],
        input="".join(p + "\n" for p in paths),
        capture_output=True,
        text=True,
    )
    return set(done.stdout.splitlines())


def _tracked(prefix: str) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", prefix], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert out, prefix
    return out


def test_every_tracked_migration_file_is_classified_by_its_kind() -> None:
    """Against the REAL tree: every revision defers, and nothing else does."""
    tracked = _tracked("migrations")
    revisions = {p for p in tracked if p.startswith("migrations/versions/") and p.endswith(".py")}
    assert revisions, "no revisions found"
    assert _matching("MIGRATION_REVISION", tracked) == revisions


def test_every_tracked_ocaml_file_is_classified_by_its_kind() -> None:
    """Against the REAL tree: only the docs, the top-level .gitignore and the test
    reference scripts are non-build; every source, build file and config defers."""
    tracked = _tracked("ocaml")
    non_build = {
        p
        for p in tracked
        if p.endswith(".md")
        or (p.startswith("ocaml/docs/") and p.endswith((".md", ".png", ".svg", ".jpg", ".txt")))
        or p == "ocaml/.gitignore"
        or (p.startswith("ocaml/test/") and p.endswith(".py"))
    }
    assert non_build and len(non_build) < len(tracked)
    assert _matching("OCAML_NON_BUILD", tracked) == non_build
    deferring = _matching("OCAML_NON_BUILD", tracked, invert=True)
    assert deferring == set(tracked) - non_build
    assert {p for p in tracked if p.endswith((".ml", ".mli"))} <= deferring


def test_every_tracked_ocaml_config_defers() -> None:
    """The dx-deribit units pass these as `-config`: a changed one is a behaviour change."""
    configs = [p for p in _tracked("ocaml/configs") if p.endswith(".toml")]
    assert configs
    assert _matching("OCAML_NON_BUILD", configs) == set()


def test_no_dune_rule_names_a_python_file_a_doc_or_docs() -> None:
    """test/*.py and the docs are on the deny-list only because no dune rule names one
    (Kimi; DeepSeek for the docs). A rule that did would make it a build input, and its
    change would restart daemons onto a binary built without it. On 2026-10-06, 0 of the
    18 tracked dune files name a .py, a .md or docs/."""
    dune_files = [p for p in _tracked("ocaml") if re.search(r"(^|/)dune[^/]*$", p)]
    assert len(dune_files) >= 18
    offenders = [
        f"{p}: {line.strip()}"
        for p in dune_files
        for line in (REPO / p).read_text().splitlines()
        if re.search(r"\.py\b|\.md\b|docs/", line)
    ]
    assert not offenders, offenders
