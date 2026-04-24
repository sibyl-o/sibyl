"""Tests for scripts/borg_backup.sh (item 5 — daily backup + DR).

Behavioral contract:
 1. `--dry-run` exits 0 and prints "dry run" context + every expected
    source path, WITHOUT requiring `borg` or `docker` to be installed.
 2. `--dry-run` never invokes `borg` or `pg_dump` (no side effects, no
    `/tmp/sibyl-pg-dump-*.dump` files created).
 3. Unknown args exit non-zero (guards against silent misuse).
 4. `-h` / `--help` exits 0 and prints usage.

The script is designed to be CI-friendly: dry-run mode works on any
machine, even without borg installed. The live path is only exercised
on the target GMK host. If `borg` IS present, we still don't run the
live path in tests — we only verify dry-run is a pure planning step.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "borg_backup.sh"


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Invoke the script with controlled env."""
    base_env = {"PATH": "/usr/bin:/bin:/usr/local/bin"}
    if env:
        base_env.update(env)
    return subprocess.run(
        ["/bin/bash", str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=base_env,
    )


class TestBorgBackupShell:
    def test_script_exists_and_executable(self):
        assert _SCRIPT.exists(), f"missing {_SCRIPT}"
        assert _SCRIPT.stat().st_mode & 0o111, "script must be executable (chmod +x)"

    def test_dry_run_exits_zero(self, tmp_path: Path):
        """--dry-run succeeds even with no env file and no borg installed."""
        # Point SIBYL_BORG_ENV at a nonexistent path so the script skips
        # sourcing any real /etc/sibyl/borg.env on the test host.
        env = {"SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env")}
        result = _run(["--dry-run"], env=env)
        assert result.returncode == 0, (
            f"dry-run failed (rc={result.returncode})\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )

    def test_dry_run_mentions_dry_run(self, tmp_path: Path):
        """Operator sees clear 'dry run' framing — no ambiguity."""
        env = {"SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env")}
        result = _run(["--dry-run"], env=env)
        combined = result.stdout + result.stderr
        assert "dry run" in combined.lower(), (
            f"no 'dry run' in output:\n{combined}"
        )

    def test_dry_run_lists_all_source_paths(self, tmp_path: Path):
        """Every whitelisted path must appear in the dry-run plan."""
        env = {"SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env")}
        result = _run(["--dry-run"], env=env)
        combined = result.stdout + result.stderr
        expected = [
            "/home/sibyl/sibyl/data",
            "/home/sibyl/sibyl/models",
            "/home/sibyl/sibyl/configs",
            "/home/sibyl/.config/sibyl",
            "/home/sibyl/.claude",
        ]
        for path in expected:
            assert path in combined, f"missing source path in dry-run output: {path}"

    def test_dry_run_mentions_pg_dump_and_retention(self, tmp_path: Path):
        """Dry-run must surface the PG dump plan and retention policy."""
        env = {"SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env")}
        result = _run(["--dry-run"], env=env)
        combined = result.stdout + result.stderr
        assert "pg_dump" in combined.lower(), "dry-run should mention pg_dump"
        assert "sibyl-db-1" in combined, "dry-run should name the PG container"
        assert "7d" in combined and "4w" in combined and "6m" in combined, (
            "dry-run should display retention policy (7d/4w/6m)"
        )

    def test_dry_run_no_side_effects(self, tmp_path: Path):
        """--dry-run must not create any /tmp/sibyl-pg-dump-*.dump files."""
        env = {"SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env")}
        # Record any pre-existing leftovers (shouldn't be any in CI).
        before = set(Path("/tmp").glob("sibyl-pg-dump-*.dump"))
        result = _run(["--dry-run"], env=env)
        after = set(Path("/tmp").glob("sibyl-pg-dump-*.dump"))
        assert result.returncode == 0
        assert after == before, f"dry-run leaked dump files: {after - before}"

    def test_unknown_arg_rejected(self, tmp_path: Path):
        """Unknown args must exit non-zero to guard against silent misuse."""
        env = {"SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env")}
        result = _run(["--wipe-everything"], env=env)
        assert result.returncode != 0, "unknown arg should not exit 0"

    def test_help_flag_prints_usage(self, tmp_path: Path):
        """-h / --help exits 0 and prints the header comment block."""
        env = {"SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env")}
        result = _run(["--help"], env=env)
        assert result.returncode == 0
        # Header mentions the env file path the script reads.
        assert "/etc/sibyl/borg.env" in result.stdout

    def test_passphrase_never_logged_in_dry_run(self, tmp_path: Path):
        """If an env file DOES set BORG_PASSPHRASE, dry-run must not leak it."""
        env_file = tmp_path / "borg.env"
        env_file.write_text(
            "BORG_REPO=/tmp/fake-repo\n"
            "BORG_PASSPHRASE=SUPERSECRET_TESTONLY_VALUE\n"
            "BACKUP_SIZE_WARN_GB=10\n"
        )
        env_file.chmod(0o600)
        env = {"SIBYL_BORG_ENV": str(env_file)}
        result = _run(["--dry-run"], env=env)
        assert result.returncode == 0
        combined = result.stdout + result.stderr
        assert "SUPERSECRET_TESTONLY_VALUE" not in combined, (
            "passphrase LEAKED to log output — this is a security bug"
        )

    @pytest.mark.skipif(
        shutil.which("borg") is None,
        reason="borg not installed — live path not exercisable here",
    )
    def test_live_path_fails_cleanly_without_passphrase(self, tmp_path: Path):
        """Without BORG_PASSPHRASE in live mode, script aborts with code 4."""
        # Point at a bogus env file so no passphrase gets loaded.
        env = {"SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env")}
        result = _run([], env=env)
        assert result.returncode == 4, (
            f"expected exit 4 (missing passphrase), got {result.returncode}\n"
            f"stderr: {result.stderr}"
        )
        assert "BORG_PASSPHRASE" in result.stderr
