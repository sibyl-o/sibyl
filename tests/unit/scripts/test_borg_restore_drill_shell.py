"""Tests for scripts/borg_restore_drill.sh (A4 — monthly restore drill).

This script is the verdict authority for "are our backups actually
restorable?". It has a documented history of BOTH failure modes:

  * false-FAIL — the pre-#1307 script restored the TimescaleDB dump into a
    plain `postgres` container, which cannot load the `timescaledb`
    extension → thousands of pg_restore errors → the drill (correctly, but
    for the wrong reason) exited 1 every run. This is exactly what fired
    OPS #2202 (the 2026-07-12 00:00 monthly run).
  * false-PASS — the #1321 fix chased an initdb race: pg_isready succeeds
    against the entrypoint's TEMPORARY initdb server, which then shuts down,
    so the restore + every sentinel failed on a dead socket while the verdict
    still said PASSED. A restore drill that lies about success is worse than
    no drill.

Both were hand-patched the same day against a script with zero automated
coverage. These tests lock the fail-closed verdict so neither class can
silently regress.

Design mirrors tests/unit/scripts/test_borg_backup_shell.py: stub `borg`,
`docker`, `jq`, and `sleep` on PATH with controllable behaviour, and drive
the full script hermetically — no real borg, docker, postgres, repo, or
/home/sibyl / /etc writes. The script's env-defaulted seams
(SIBYL_DRILL_REPO / SIBYL_DRILL_HOME / SIBYL_BORG_ENV) redirect its scratch
dirs and env file into a tmp_path.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "borg_restore_drill.sh"


def _make_fake_bins(bindir: Path) -> None:
    """Write stub borg/docker/jq/sleep controlled by FAKE_* env vars."""
    bindir.mkdir(parents=True, exist_ok=True)

    # Fake borg: list emits one archive; check passes; extract drops a fake
    # pg_dump where the script's `find` will see it (cwd is $DRILL_DIR).
    borg = bindir / "borg"
    borg.write_text(
        "#!/bin/bash\n"
        'case "$1" in\n'
        "  list)\n"
        '    [ "${FAKE_BORG_NO_ARCHIVES:-0}" = "1" ] && exit 0\n'
        '    echo "sibyl-2026-07-12T08:32:15"; exit 0 ;;\n'
        '  check) exit "${FAKE_BORG_CHECK_RC:-0}" ;;\n'
        "  extract)\n"
        "    mkdir -p tmp\n"
        '    : > "tmp/sibyl-pg-dump-2026-07-12T08:32:15.dump"\n'
        "    exit 0 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    borg.chmod(0o755)

    # Fake docker: run/rm are no-ops; logs feeds the readiness gate; exec
    # dispatches on whether it is pg_restore or a psql -c "<SQL>".
    docker = bindir / "docker"
    docker.write_text(
        "#!/bin/bash\n"
        'case "$1" in\n'
        "  inspect)\n"
        "    # post-#1354 the drill pins its image to prod's live container via\n"
        "    # `docker inspect sibyl-db-1`; emit a fake digest by default so the\n"
        "    # behavioral tests exercise the PINNED path, or nothing (-> the\n"
        "    # floating-tag fallback) under FAKE_NO_PROD_CONTAINER=1.\n"
        '    [ "${FAKE_NO_PROD_CONTAINER:-0}" = "1" ] && exit 1\n'
        '    echo "sha256:deadbeefdrill1354"; exit 0 ;;\n'
        "  run)\n"
        '    [ -n "${FAKE_DOCKER_RUN_ARGS:-}" ] && printf "%s\\n" "$*" >> "$FAKE_DOCKER_RUN_ARGS"\n'
        "    exit 0 ;;\n"
        "  rm) exit 0 ;;\n"
        "  logs)\n"
        '    if [ "${FAKE_INIT_COMPLETE:-1}" = "1" ]; then\n'
        '      echo "PostgreSQL init process complete; ready for start up."\n'
        "    else\n"
        '      echo "database system is starting up"\n'
        "    fi\n"
        "    exit 0 ;;\n"
        "  exec)\n"
        '    if printf "%s\\n" "$@" | grep -q "pg_restore"; then\n'
        '      printf "%s\\n" "${FAKE_RESTORE_LOG:-}"\n'
        '      exit "${FAKE_RESTORE_RC:-0}"\n'
        "    fi\n"
        '    sql="${@: -1}"\n'
        '    case "$sql" in\n'
        '      "SELECT 1") exit "${FAKE_SELECT1_RC:-0}" ;;\n'
        "      *information_schema.tables*|*sibyl_events*|*lessons*)\n"
        '        case "${FAKE_SENTINEL_MODE:-numeric}" in\n'
        "          error)\n"
        '            echo "psql: error: connection to server on socket \\"/var/run/postgresql/.s.PGSQL.5432\\" failed: No such file or directory" >&2\n'
        "            exit 2 ;;\n"
        '          nonnumeric) echo "NOTaNUMBER"; exit 0 ;;\n'
        '          zero_tables) echo "0"; exit 0 ;;\n'
        "          *)\n"
        '            case "$sql" in\n'
        '              *information_schema.tables*) echo "73" ;;\n'
        '              *sibyl_events*) echo "1251" ;;\n'
        '              *lessons*) echo "11254" ;;\n'
        "            esac\n"
        "            exit 0 ;;\n"
        "        esac ;;\n"
        '      *"CREATE EXTENSION"*|*pre_restore*|*post_restore*) exit "${FAKE_TSDB_RC:-0}" ;;\n'
        "      *) exit 0 ;;\n"
        "    esac ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    docker.chmod(0o755)

    # jq is only used to build the (discarded) lessons JSON — emit a constant.
    jq = bindir / "jq"
    jq.write_text("#!/bin/bash\necho '{}'\n")
    jq.chmod(0o755)

    # sleep -> instant, so the 90-iteration readiness loop doesn't wall-clock
    # 90s in the never-ready regression test.
    sleep = bindir / "sleep"
    sleep.write_text("#!/bin/bash\nexit 0\n")
    sleep.chmod(0o755)

    # Fake `sibyl`: the drill emits its verdict (kind backup_drill_passed /
    # backup_drill_failed + a summary carrying FAIL_REASON) via `sibyl lessons
    # emit`. Most FAIL_REASONs are NOT echoed to stdout — they live only in
    # that row — so record the full call for the verdict assertions.
    sibyl = bindir / "sibyl"
    sibyl.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$FAKE_SIBYL_CALLS"\nexit 0\n')
    sibyl.chmod(0o755)


def _run_drill(
    tmp_path: Path, fake_env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess, str]:
    """Run the drill hermetically; return (result, combined stdout+stderr+log)."""
    bindir = tmp_path / "fakebin"
    _make_fake_bins(bindir)

    env_file = tmp_path / "borg.env"
    env_file.write_text("BORG_REPO=/tmp/fake-drill-repo\nBORG_PASSPHRASE=testonly\n")
    env_file.chmod(0o600)

    lessons_calls = tmp_path / "lessons_calls.log"
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin:/usr/local/bin",
        "SIBYL_DRILL_REPO": str(_REPO_ROOT),
        "SIBYL_DRILL_HOME": str(tmp_path / "drillhome"),
        "SIBYL_BORG_ENV": str(env_file),
        "SIBYL_BIN": str(bindir / "sibyl"),  # record verdict, don't hit PG
        "FAKE_SIBYL_CALLS": str(lessons_calls),
    }
    if fake_env:
        env.update(fake_env)

    result = subprocess.run(
        ["/bin/bash", str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    log_dir = tmp_path / "drillhome" / "claude-routines" / "logs"
    log_text = ""
    if log_dir.is_dir():
        for logf in log_dir.glob("borg-drill-*.log"):
            log_text += logf.read_text()
    lessons_text = lessons_calls.read_text() if lessons_calls.exists() else ""
    # The emitted lessons row carries the verdict kind + FAIL_REASON, which the
    # script does not always echo to stdout — fold it into the matched output.
    combined = result.stdout + result.stderr + log_text + lessons_text
    return result, combined


# ─── Static invariants — cheap, no subprocess ──────────────────────────────


class TestBorgRestoreDrillStatic:
    def test_script_exists_and_executable(self):
        assert _SCRIPT.exists(), f"missing {_SCRIPT}"
        assert _SCRIPT.stat().st_mode & 0o111, "script must be executable (chmod +x)"

    def test_uses_timescaledb_image_not_plain_postgres(self):
        """The OPS #2202 root cause: a plain `postgres` image can't load the
        TimescaleDB dump. Post-#1354 the run block uses "$DRILL_IMAGE",
        resolved from prod's live container (docker inspect sibyl-db-1) with
        the timescale tag as the only fallback — lock that resolution logic,
        and that no bare `postgres:` image can sneak into the run block."""
        body = _SCRIPT.read_text()
        assert "docker inspect sibyl-db-1" in body, "drill must pin to prod's live container"
        assert "timescale/timescaledb:latest-pg16" in body, "fallback must stay a TimescaleDB image"
        assert "docker run -d --rm --name" in body
        run_block = body[body.index("docker run -d") : body.index("docker run -d") + 400]
        assert '"$DRILL_IMAGE"' in run_block, f"run block must use $DRILL_IMAGE:\n{run_block}"
        assert "postgres:" not in run_block, f"bare postgres image in run block:\n{run_block}"

    def test_has_pipefail_and_nounset(self):
        assert "set -uo pipefail" in _SCRIPT.read_text()

    def test_readiness_gate_requires_init_complete(self):
        """The #1321 anti-false-pass gate: require the real (post-initdb)
        server, not the entrypoint's temporary one."""
        assert "PostgreSQL init process complete" in _SCRIPT.read_text()

    def test_env_seams_default_to_production_paths(self):
        """Unset env -> byte-identical production behaviour."""
        body = _SCRIPT.read_text()
        assert "SIBYL_DRILL_REPO:-/home/sibyl/sibyl" in body
        assert "SIBYL_DRILL_HOME:-/home/sibyl" in body
        assert "SIBYL_BORG_ENV:-/etc/sibyl/borg.env" in body


# ─── Behavioural verdict — the fail-closed contract ────────────────────────


class TestBorgRestoreDrillVerdict:
    def test_happy_path_passes(self, tmp_path: Path):
        """All fakes green -> exit 0, verdict PASSED, sentinels reported."""
        result, out = _run_drill(tmp_path)
        assert result.returncode == 0, f"happy path failed (rc={result.returncode})\n{out}"
        assert "Drill PASSED" in out, out
        assert "sentinel queries passed" in out
        assert "backup_drill_passed" in out, "a real pass must emit backup_drill_passed"

    def test_initdb_race_never_ready_fails(self, tmp_path: Path):
        """No 'init process complete' -> the readiness gate must FAIL, never
        false-pass (the #1321 regression)."""
        result, out = _run_drill(tmp_path, {"FAKE_INIT_COMPLETE": "0"})
        assert result.returncode == 1, f"never-ready did not fail (rc={result.returncode})\n{out}"
        assert "Drill PASSED" not in out
        assert "never became ready" in out
        assert "backup_drill_passed" not in out, (
            "false-pass: emitted a PASS verdict on a dead server"
        )

    def test_sentinel_connection_error_fails(self, tmp_path: Path):
        """A sentinel erroring on connection must fail the drill — the exact
        swallowed-error false-pass #1321 closed."""
        result, out = _run_drill(tmp_path, {"FAKE_SENTINEL_MODE": "error"})
        assert result.returncode == 1, f"sentinel error not caught (rc={result.returncode})\n{out}"
        assert "Drill PASSED" not in out
        assert "sentinel query errored" in out
        assert "backup_drill_passed" not in out, "false-pass: swallowed a sentinel connection error"

    def test_sentinel_nonnumeric_fails(self, tmp_path: Path):
        """A COUNT(*) that isn't a bare integer is a failure, not a pass."""
        result, out = _run_drill(tmp_path, {"FAKE_SENTINEL_MODE": "nonnumeric"})
        assert result.returncode == 1, out
        assert "Drill PASSED" not in out
        assert "non-numeric" in out

    def test_sentinel_zero_tables_fails(self, tmp_path: Path):
        """An empty public schema (0 tables) means nothing restored -> fail."""
        result, out = _run_drill(tmp_path, {"FAKE_SENTINEL_MODE": "zero_tables"})
        assert result.returncode == 1, out
        assert "Drill PASSED" not in out
        assert "returned 0" in out

    def test_restore_connection_failure_fails(self, tmp_path: Path):
        """pg_restore that can't connect means the restore never ran -> fail,
        even though the error count is tiny (1)."""
        result, out = _run_drill(
            tmp_path,
            {
                "FAKE_RESTORE_LOG": (
                    "pg_restore: error: connection to server on socket "
                    '"/var/run/postgresql/.s.PGSQL.5432" failed: No such file or directory'
                ),
            },
        )
        assert result.returncode == 1, (
            f"restore conn-fail not caught (rc={result.returncode})\n{out}"
        )
        assert "Drill PASSED" not in out
        assert "never ran" in out

    def test_restore_error_storm_exceeds_ceiling_fails(self, tmp_path: Path):
        """The literal OPS #2202 shape: a plain-postgres restore produced
        thousands of 'extension timescaledb is not available' errors. A storm
        over the sanity ceiling (100) must fail."""
        storm = "\n".join(
            'pg_restore: error: could not execute query: ERROR:  extension "timescaledb" is not available'
            for _ in range(150)
        )
        result, out = _run_drill(tmp_path, {"FAKE_RESTORE_LOG": storm})
        assert result.returncode == 1, f"error storm not caught (rc={result.returncode})\n{out}"
        assert "Drill PASSED" not in out
        assert "sanity ceiling" in out

    def test_no_archives_fails(self, tmp_path: Path):
        """An empty borg repo (nothing to restore) is a failure."""
        result, out = _run_drill(tmp_path, {"FAKE_BORG_NO_ARCHIVES": "1"})
        assert result.returncode == 1, out
        assert "Drill PASSED" not in out
        assert "no archives" in out

    def test_drill_runs_prods_pinned_image_when_container_exists(self, tmp_path: Path):
        """#1354: with sibyl-db-1 present, the throwaway container must run
        prod's exact image (the inspect digest), not the floating tag."""
        run_args = tmp_path / "docker_run_args.log"
        result, out = _run_drill(tmp_path, {"FAKE_DOCKER_RUN_ARGS": str(run_args)})
        assert result.returncode == 0, out
        assert "pinned to prod's" in out
        assert "sha256:deadbeefdrill1354" in run_args.read_text()

    def test_drill_falls_back_to_floating_tag_without_prod_container(self, tmp_path: Path):
        """No sibyl-db-1 (dev/CI box): the drill warns and uses the floating
        timescale tag — still a PASS, but the non-prod-faithful warning must
        be visible in the log."""
        run_args = tmp_path / "docker_run_args.log"
        result, out = _run_drill(
            tmp_path,
            {"FAKE_NO_PROD_CONTAINER": "1", "FAKE_DOCKER_RUN_ARGS": str(run_args)},
        )
        assert result.returncode == 0, out
        assert "falling back to floating" in out
        assert "timescale/timescaledb:latest-pg16" in run_args.read_text()


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
def test_smoke_bash_available():
    """Guard: these tests need a real bash to run the fakes + the script."""
    assert shutil.which("bash")
