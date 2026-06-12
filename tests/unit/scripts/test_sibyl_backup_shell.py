"""Tests for deploy/scripts/sibyl-backup (the sibyl-backup.service body).

This is the nightly pg_dump → borg → prune → check job installed to
``/usr/local/bin/sibyl-backup`` by ``deploy/scripts/install_sibyl_backup.sh``.
It used to live as an inline heredoc inside that installer — untestable, which
is exactly how it drifted from its sibling ``scripts/borg_backup.sh`` and
missed the PR #869 borg exit-code fix. OPS_TICKET #1285: a bare ``borg create``
under ``set -euo pipefail`` aborted the whole backup on borg's exit 1 (a
WARNING — e.g. a source file changed mid-read or a path was unreadable, which
the digest surfaced as a "Permission denied" cause_hint) even though the
archive was created.

Behavioral contract (mirrors ``TestBorgExitCodePolicy`` for borg_backup.sh):
 - borg exit 1 (warning) on create/prune/check is NON-fatal — the backup
   succeeds and later steps still run.
 - borg exit >=2 (real error) IS fatal — the run aborts and the operator sees
   it (the unit does NOT auto-restart, by design).
 - a non-zero ``borg list`` at the summary step must not fail an
   already-successful backup.

The fake ``borg``/``pg_dump``/``install`` stubs on PATH let the full pipeline
run hermetically — no real borg, postgres, repo, or root.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "deploy" / "scripts" / "sibyl-backup"
_INSTALLER = _REPO_ROOT / "deploy" / "scripts" / "install_sibyl_backup.sh"


class TestSibylBackupArtifact:
    def test_script_exists_and_executable(self):
        assert _SCRIPT.exists(), f"missing {_SCRIPT}"
        assert _SCRIPT.stat().st_mode & 0o111, "script must be executable (chmod +x)"

    def test_installer_installs_from_file_not_heredoc(self):
        """The installer must copy the standalone file, not re-embed a heredoc.

        Re-embedding the script as a ``<<'EOF'`` heredoc is what made it
        untestable and let it miss #869. Guard against that regression.
        """
        text = _INSTALLER.read_text()
        assert "deploy/scripts/sibyl-backup" in text, (
            "installer should install the standalone deploy/scripts/sibyl-backup file"
        )
        assert "/dev/stdin /usr/local/bin/sibyl-backup" not in text, (
            "installer re-embedded the backup script as a heredoc — keep it a "
            "standalone, testable file"
        )

    def test_script_routes_borg_through_run_borg(self):
        """Every borg create/prune/check goes through the tri-state run_borg.

        A bare ``borg create``/``prune``/``check`` under ``set -e`` is the exact
        exit-1-as-fatal bug. Assert the helper exists and the mutating calls use
        it (cheap static backstop for the behavioral tests below).
        """
        text = _SCRIPT.read_text()
        assert "run_borg()" in text, "run_borg helper missing"
        for sub in ("create", "prune", "check"):
            assert f'run_borg "borg {sub}" {sub}' in text, (
                f"borg {sub} is not routed through run_borg — exit-1 would be fatal"
            )


class TestSibylBackupBorgExitPolicy:
    """The live path must honor borg's tri-state exit codes (0/1/>=2)."""

    def _make_fake_bin(self, tmp_path: Path) -> Path:
        bindir = tmp_path / "fakebin"
        bindir.mkdir()
        # Fake borg: record each subcommand, then exit with its per-subcommand
        # code (default 0). `list` prints a plausible archive name so the
        # summary step has something to interpolate.
        borg = bindir / "borg"
        borg.write_text(
            "#!/bin/bash\n"
            'sub="$1"\n'
            '[ -n "${FAKE_BORG_CALLS:-}" ] && echo "$sub" >> "$FAKE_BORG_CALLS"\n'
            'case "$sub" in\n'
            '  create) exit "${FAKE_BORG_CREATE_RC:-0}" ;;\n'
            '  prune)  exit "${FAKE_BORG_PRUNE_RC:-0}" ;;\n'
            '  check)  exit "${FAKE_BORG_CHECK_RC:-0}" ;;\n'
            '  list)   echo "gmk-archive-1"; exit "${FAKE_BORG_LIST_RC:-0}" ;;\n'
            "  *) exit 0 ;;\n"
            "esac\n"
        )
        borg.chmod(0o755)
        # Fake pg_dump: honor --file=PATH by creating the dump file; exit 0.
        pg_dump = bindir / "pg_dump"
        pg_dump.write_text(
            "#!/bin/bash\n"
            'out=""\n'
            'for arg in "$@"; do case "$arg" in --file=*) out="${arg#--file=}" ;; esac; done\n'
            '[ -n "$out" ] && : > "$out"\n'
            "exit 0\n"
        )
        pg_dump.chmod(0o755)
        # Fake install: no-op the env.backup-only mirror (real one needs root).
        install = bindir / "install"
        install.write_text("#!/bin/bash\nexit 0\n")
        install.chmod(0o755)
        return bindir

    def _run_live(
        self,
        tmp_path: Path,
        *,
        create_rc: int = 0,
        prune_rc: int = 0,
        check_rc: int = 0,
        list_rc: int = 0,
    ) -> tuple[subprocess.CompletedProcess, list[str]]:
        """Run the script against fake borg/pg_dump; return (result, calls)."""
        bindir = self._make_fake_bin(tmp_path)
        dump_dir = tmp_path / "backups"
        calls = tmp_path / "calls.log"
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "SIBYL_BACKUP_DUMP_DIR": str(dump_dir),
            # Point the lesson-emit CLI at a no-op so the test never touches the
            # real lessons store / PG.
            "SIBYL_BACKUP_SIBYL_BIN": "/bin/true",
            "FAKE_BORG_CALLS": str(calls),
            "FAKE_BORG_CREATE_RC": str(create_rc),
            "FAKE_BORG_PRUNE_RC": str(prune_rc),
            "FAKE_BORG_CHECK_RC": str(check_rc),
            "FAKE_BORG_LIST_RC": str(list_rc),
        }
        result = subprocess.run(
            ["/bin/bash", str(_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        called = calls.read_text().split() if calls.exists() else []
        return result, called

    def test_create_warning_exit1_is_not_fatal(self, tmp_path: Path):
        """borg create exit 1 (warning) -> backup succeeds, prune+check run."""
        result, called = self._run_live(tmp_path, create_rc=1)
        assert result.returncode == 0, (
            f"create warning treated as fatal (rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert "create" in called and "prune" in called and "check" in called, (
            f"prune/check skipped after a benign create warning: {called}"
        )
        assert "warnings (exit 1)" in result.stderr

    def test_create_error_exit2_is_fatal(self, tmp_path: Path):
        """borg create exit 2 (error) -> abort with code 2, prune NOT reached."""
        result, called = self._run_live(tmp_path, create_rc=2)
        assert result.returncode == 2, (
            f"expected abort 2 on create error, got {result.returncode}\nstderr: {result.stderr}"
        )
        assert "borg create failed" in result.stderr
        assert "prune" not in called, f"prune ran after a fatal create: {called}"

    def test_prune_warning_exit1_is_not_fatal(self, tmp_path: Path):
        """borg prune exit 1 (warning) -> backup succeeds, check still runs."""
        result, called = self._run_live(tmp_path, prune_rc=1)
        assert result.returncode == 0, (
            f"prune warning treated as fatal (rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert "check" in called, f"check skipped after prune warning: {called}"

    def test_prune_error_exit2_is_fatal(self, tmp_path: Path):
        """borg prune exit 2 (error) -> abort, check NOT reached."""
        result, called = self._run_live(tmp_path, prune_rc=2)
        assert result.returncode == 2, f"expected abort on prune error, got {result.returncode}"
        assert "borg prune failed" in result.stderr
        assert "check" not in called, f"check ran after a fatal prune: {called}"

    def test_check_warning_exit1_is_not_fatal(self, tmp_path: Path):
        """borg check exit 1 (warning) -> backup still succeeds."""
        result, _ = self._run_live(tmp_path, check_rc=1)
        assert result.returncode == 0, (
            f"check warning treated as fatal (rc={result.returncode})\nstderr: {result.stderr}"
        )

    def test_check_error_exit2_is_fatal(self, tmp_path: Path):
        """borg check exit 2 (real inconsistency) -> abort so the operator sees it."""
        result, _ = self._run_live(tmp_path, check_rc=2)
        assert result.returncode == 2, f"expected abort on check error, got {result.returncode}"
        assert "borg check failed" in result.stderr

    def test_summary_list_nonzero_is_not_fatal(self, tmp_path: Path):
        """A non-zero ``borg list`` at the summary step must NOT fail the backup.

        create/prune/check already succeeded; under ``set -e`` a bare
        ``$(borg list ...)`` would propagate the non-zero and abort an
        otherwise-successful run. The ``|| true`` guard keeps it green.
        """
        result, called = self._run_live(tmp_path, list_rc=2)
        assert result.returncode == 0, (
            f"non-zero borg list aborted a successful backup (rc={result.returncode})\n"
            f"stderr: {result.stderr}"
        )
        assert "check" in called

    def test_happy_path_all_zero_runs_full_pipeline(self, tmp_path: Path):
        """All borg steps exit 0 -> create, prune, check run in order; rc 0."""
        result, called = self._run_live(tmp_path)
        assert result.returncode == 0, (
            f"happy path failed (rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert called[:3] == ["create", "prune", "check"], f"unexpected borg call order: {called}"
