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
        assert "dry run" in combined.lower(), f"no 'dry run' in output:\n{combined}"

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

    def test_dry_run_retention_reflects_env_override(self, tmp_path: Path):
        """The offsite unit tightens retention via env — dry-run must reflect it."""
        env = {
            "SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env"),
            "BORG_KEEP_DAILY": "2",
            "BORG_KEEP_WEEKLY": "1",
            "BORG_KEEP_MONTHLY": "1",
        }
        result = _run(["--dry-run"], env=env)
        combined = result.stdout + result.stderr
        assert "2d" in combined and "1w" in combined and "1m" in combined, (
            f"dry-run should reflect the retention override (2d/1w/1m):\n{combined}"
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


class TestBorgExitCodePolicy:
    """The live path must honor borg's tri-state exit codes.

    borg returns 0 = success, 1 = WARNING (the archive/prune still completed —
    e.g. a source file changed or vanished mid-read, which is routine on a live
    box where the paper trader writes data/ and many Claude sessions churn
    .claude/), and >=2 = a real error. The original `if ! borg ...; then abort`
    treated warnings as fatal, so the backup spuriously "failed" with status 2
    and skipped prune/compact whenever any file moved under a multi-minute
    create — the recurring sibyl-borg-backup[-external] trips.

    These tests stub `borg` and `docker` on PATH with controllable exit codes,
    so the full live path runs hermetically — no real borg, docker, or repo.
    """

    def _make_fake_bin(self, tmp_path: Path) -> Path:
        bindir = tmp_path / "fakebin"
        bindir.mkdir()
        # Fake borg: append each subcommand to FAKE_BORG_CALLS, then exit with
        # the per-subcommand code (default 0). list/info return plausible
        # output so the post-create steps (size check, archive count) succeed.
        borg = bindir / "borg"
        borg.write_text(
            "#!/bin/bash\n"
            'sub="$1"\n'
            '[ -n "${FAKE_BORG_CALLS:-}" ] && echo "$sub" >> "$FAKE_BORG_CALLS"\n'
            'case "$sub" in\n'
            "  create)\n"
            # Quota mode: model borgbase rejecting a create because the repo is at
            # its storage cap ("The storage quota ... has been exceeded"). "always"
            # -> every create fails on quota; "once" -> only the first, so a
            # reclaim-then-retry can succeed. A quota reject NEVER commits the
            # archive. A counter file tells the attempts apart.
            '    if [ -n "${FAKE_BORG_CREATE_QUOTA:-}" ]; then\n'
            '      _cc="${FAKE_BORG_CALLS:-/tmp/fbcc}.createcount"\n'
            '      _n=0; [ -f "$_cc" ] && _n="$(cat "$_cc")"; _n=$((_n + 1)); echo "$_n" > "$_cc"\n'
            '      if [ "${FAKE_BORG_CREATE_QUOTA}" = "always" ] || [ "$_n" = "1" ]; then\n'
            '        echo "The storage quota (10.00 GB) has been exceeded (10.00 GB). Try deleting some archives." >&2\n'
            "        exit 2\n"
            "      fi\n"
            "    fi\n"
            # Model borg's archive atomicity: when FAKE_BORG_ARCHIVES is set and
            # this create "commits" (default), record the repo::archive name so a
            # later `borg list` reflects it — even if create then exits >=2. That
            # is the remote "committed the archive, then the final commit/SSH
            # teardown dropped" case the script must recover from.
            '    if [ -n "${FAKE_BORG_ARCHIVES:-}" ] && [ "${FAKE_BORG_CREATE_COMMITS:-1}" = "1" ]; then\n'
            '      for a in "$@"; do case "$a" in *::*) echo "${a##*::}" >> "$FAKE_BORG_ARCHIVES" ;; esac; done\n'
            "    fi\n"
            '    exit "${FAKE_BORG_CREATE_RC:-0}" ;;\n'
            "  prune)\n"
            # Record the full prune argv (so tests can assert the retention flags
            # the script passes) then honor the configured exit code.
            '    [ -n "${FAKE_BORG_PRUNE_ARGS:-}" ] && echo "$*" >> "$FAKE_BORG_PRUNE_ARGS"\n'
            '    exit "${FAKE_BORG_PRUNE_RC:-0}" ;;\n'
            '  compact) exit "${FAKE_BORG_COMPACT_RC:-0}" ;;\n'
            "  list)\n"
            '    if [ -n "${FAKE_BORG_ARCHIVES:-}" ] && [ -f "${FAKE_BORG_ARCHIVES}" ]; then\n'
            '      cat "${FAKE_BORG_ARCHIVES}"\n'
            "    else\n"
            '      echo "sibyl-archive-1"\n'
            "    fi\n"
            '    exit "${FAKE_BORG_LIST_RC:-0}" ;;\n'
            '  info) echo \'{"cache":{"stats":{"unique_csize":1024}}}\'; exit 0 ;;\n'
            "  *) exit 0 ;;\n"
            "esac\n"
        )
        borg.chmod(0o755)
        # Fake docker: `docker exec sibyl-db-1 pg_dump ...` emits a fake dump
        # to stdout (the script redirects it to the dump file).
        docker = bindir / "docker"
        docker.write_text(
            '#!/bin/bash\nif [ "$1" = "exec" ]; then echo "FAKE_PG_DUMP"; exit 0; fi\nexit 0\n'
        )
        docker.chmod(0o755)
        return bindir

    def _run_live(
        self,
        tmp_path: Path,
        *,
        create_rc: int = 0,
        prune_rc: int = 0,
        list_rc: int = 0,
        repo_url: str | None = None,
        track_archives: bool = False,
        create_commits: bool = True,
        create_quota: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess, list[str]]:
        """Run the live path against fake borg/docker; return (result, calls).

        repo_url: use this as BORG_REPO instead of a local dir — pass an
            ``ssh://`` URL to exercise the remote-repo branches (size check via
            ``borg info``, and the create-committed recovery). All borg calls
            still hit the fake binary, so nothing touches the network.
        track_archives: the fake borg records committed archive names so a later
            ``borg list`` reflects them (models borg's archive atomicity).
        create_commits: with ``track_archives``, whether create records the
            archive BEFORE honoring its exit code — the "committed then dropped"
            (True) vs "nothing written" (False) distinction.
        create_quota: ``"once"`` or ``"always"`` — model borgbase rejecting the
            create because the repo is at its storage quota. ``"once"`` fails
            only the first attempt so the reclaim-then-retry path can succeed.
        extra_env: extra environment vars (e.g. ``BORG_KEEP_DAILY``) merged into
            the script's env — used to exercise the per-repo retention overrides.

        The full ``borg prune`` argv of every prune call is recorded to
        ``tmp_path/prune_args.log`` so tests can assert the retention flags.
        """
        bindir = self._make_fake_bin(tmp_path)
        if repo_url is not None:
            repo_value = repo_url
        else:
            repo = tmp_path / "repo"
            repo.mkdir()  # local repo path -> step 5 uses `du`, not ssh `borg info`
            repo_value = str(repo)
        env_file = tmp_path / "borg.env"
        env_file.write_text(
            f"BORG_REPO={repo_value}\nBORG_PASSPHRASE=testonly\nBACKUP_SIZE_WARN_GB=50\n"
        )
        env_file.chmod(0o600)
        calls = tmp_path / "calls.log"
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin:/usr/local/bin",
            "SIBYL_BORG_ENV": str(env_file),
            "SIBYL_BORG_LOG_FILE": str(tmp_path / "summary.jsonl"),
            "FAKE_BORG_CALLS": str(calls),
            "FAKE_BORG_CREATE_RC": str(create_rc),
            "FAKE_BORG_PRUNE_RC": str(prune_rc),
            "FAKE_BORG_LIST_RC": str(list_rc),
            "FAKE_BORG_PRUNE_ARGS": str(tmp_path / "prune_args.log"),
        }
        if track_archives:
            env["FAKE_BORG_ARCHIVES"] = str(tmp_path / "committed_archives.log")
            env["FAKE_BORG_CREATE_COMMITS"] = "1" if create_commits else "0"
        if create_quota is not None:
            env["FAKE_BORG_CREATE_QUOTA"] = create_quota
        if extra_env:
            env.update(extra_env)
        # The live path writes a timestamped dump to /tmp; the prune-error
        # branch aborts before cleaning it up. Sweep any new dumps so the test
        # leaves /tmp as it found it.
        before = set(Path("/tmp").glob("sibyl-pg-dump-*.dump"))
        try:
            result = _run([], env=env)
        finally:
            for leaked in set(Path("/tmp").glob("sibyl-pg-dump-*.dump")) - before:
                leaked.unlink(missing_ok=True)
        called = calls.read_text().split() if calls.exists() else []
        return result, called

    def test_create_warning_exit1_is_not_fatal(self, tmp_path: Path):
        """borg create exit 1 (warning) -> backup succeeds, prune+compact run."""
        result, called = self._run_live(tmp_path, create_rc=1)
        assert result.returncode == 0, (
            f"create warning treated as fatal (rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert "create" in called and "prune" in called and "compact" in called, (
            f"prune/compact skipped after a benign create warning: {called}"
        )
        assert "warnings (exit 1)" in result.stderr

    def test_create_error_exit2_is_fatal(self, tmp_path: Path):
        """borg create exit 2 (error) -> abort with code 2, prune NOT reached."""
        result, called = self._run_live(tmp_path, create_rc=2)
        assert result.returncode == 2, f"expected abort 2 on create error, got {result.returncode}"
        assert "borg create failed" in result.stderr
        assert "prune" not in called, f"prune ran after a fatal create: {called}"

    def test_create_error_exit2_remote_committed_recovers(self, tmp_path: Path):
        """Remote (ssh://) repo: create exits 2 but the archive COMMITTED -> continue.

        The offsite borgbase repo can commit the archive (borg prints its
        --stats block: Repository / Archive name / Archive fingerprint) and THEN
        exit >=2 when the final repository commit or SSH channel drops on the
        flaky WAN link (OPS #2407). The archive is safely in the repo, so the run
        must succeed AND still prune+compact — otherwise the quota-capped offsite
        repo grows unreclaimed toward its cap (a self-reinforcing failure).
        """
        result, called = self._run_live(
            tmp_path,
            create_rc=2,
            repo_url="ssh://fake@offsite.example/./repo",
            track_archives=True,
            create_commits=True,
        )
        assert result.returncode == 0, (
            f"committed-archive create error not recovered (rc={result.returncode})\n"
            f"stderr: {result.stderr}"
        )
        assert "prune" in called and "compact" in called, (
            f"prune/compact skipped after a recoverable remote create blip: {called}"
        )
        assert "committed to the remote repo" in result.stderr
        summary = (tmp_path / "summary.jsonl").read_text()
        assert '"create_recovered":true' in summary, f"recovery not surfaced in summary: {summary}"

    def test_create_error_exit2_remote_not_committed_is_fatal(self, tmp_path: Path):
        """Remote repo: create exits 2 and NO archive committed -> abort 2.

        A genuine failure — nothing written; a dropped connection also yields no
        listable archive — must still fail loud. Recovery never fabricates
        success from an absent archive (the safe direction).
        """
        result, called = self._run_live(
            tmp_path,
            create_rc=2,
            repo_url="ssh://fake@offsite.example/./repo",
            track_archives=True,
            create_commits=False,
        )
        assert result.returncode == 2, (
            f"expected abort 2 on a genuine remote create failure, got {result.returncode}\n"
            f"stderr: {result.stderr}"
        )
        assert "borg create failed" in result.stderr
        assert "prune" not in called, f"prune ran after a fatal create: {called}"

    def test_create_error_exit2_local_committed_still_fatal(self, tmp_path: Path):
        """Local repo: the committed-archive recovery is remote (ssh://) only.

        A local create exit 2 stays fatal even when the archive would be
        listable — a local-repo error is likelier a real disk fault worth
        failing loud on, and the recovery branch is gated on ssh://.
        """
        result, called = self._run_live(
            tmp_path,
            create_rc=2,
            track_archives=True,
            create_commits=True,  # archive "present", but the local repo isn't ssh://
        )
        assert result.returncode == 2, (
            f"local create error must stay fatal, got {result.returncode}\nstderr: {result.stderr}"
        )
        assert "prune" not in called, f"prune ran after a fatal local create: {called}"

    def test_create_quota_exceeded_remote_reclaims_and_retries(self, tmp_path: Path):
        """Remote repo hits its storage quota -> reclaim (prune+compact) + retry.

        borg runs create BEFORE prune, so a full quota-capped offsite repo can
        never self-heal — create aborts before prune reclaims, wedging the unit
        red every day (OPS #2441). On a quota rejection the script must prune to
        the configured retention, compact (returns freed space to the quota),
        and retry create ONCE — landing the backup and exiting 0.
        """
        result, called = self._run_live(
            tmp_path,
            repo_url="ssh://fake@offsite.example/./repo",
            track_archives=True,
            create_quota="once",  # first create fails on quota; the retry succeeds
        )
        assert result.returncode == 0, (
            f"quota rejection not recovered (rc={result.returncode})\nstderr: {result.stderr}"
        )
        # create attempted twice (initial + retry), with a reclaim prune+compact
        # BETWEEN them (the archive_committed check's `borg list` runs first).
        assert called.count("create") == 2, f"expected a single retry create: {called}"
        retry_at = [i for i, c in enumerate(called) if c == "create"][1]
        assert "prune" in called[:retry_at] and "compact" in called[:retry_at], (
            f"reclaim did not prune+compact before the retry create: {called}"
        )
        assert "storage quota exceeded" in result.stderr
        assert "reclaiming space" in result.stderr
        summary = (tmp_path / "summary.jsonl").read_text()
        assert '"create_recovered":true' in summary, f"recovery not surfaced in summary: {summary}"

    def test_create_quota_exceeded_retry_still_fails_is_fatal(self, tmp_path: Path):
        """Quota still exceeded after reclaim -> abort 2, don't fabricate success.

        If even a reclaim+compact can't make room (the working set alone exceeds
        the quota), the retry create fails again and no archive commits. The run
        must fail loud so the operator tightens retention further or raises the
        quota — never silently 'succeed' without a backup.
        """
        result, called = self._run_live(
            tmp_path,
            repo_url="ssh://fake@offsite.example/./repo",
            track_archives=True,
            create_quota="always",  # every create fails on quota, retry included
        )
        assert result.returncode == 2, (
            f"expected abort 2 when quota reclaim can't help, got {result.returncode}\n"
            f"stderr: {result.stderr}"
        )
        assert called.count("create") == 2, f"expected exactly one retry then abort: {called}"
        assert "prune" in called, f"reclaim prune should have been attempted: {called}"
        assert "still failed after quota reclaim" in result.stderr

    def test_create_quota_local_repo_stays_fatal(self, tmp_path: Path):
        """The quota-reclaim retry is remote (ssh://) only — local stays fatal.

        A local repo emitting a quota-like error must NOT trigger the reclaim
        retry (the branch is gated on ssh://); a local create error is likelier
        a real disk fault worth failing loud on immediately.
        """
        result, called = self._run_live(
            tmp_path,
            track_archives=True,
            create_quota="once",  # local repo, so the ssh:// gate skips the retry
        )
        assert result.returncode == 2, (
            f"local quota-like error must stay fatal, got {result.returncode}\n"
            f"stderr: {result.stderr}"
        )
        assert called.count("create") == 1, f"local repo must not retry create: {called}"
        assert "prune" not in called, f"local repo must not reclaim/prune: {called}"

    def test_prune_uses_configured_retention(self, tmp_path: Path):
        """BORG_KEEP_{DAILY,WEEKLY,MONTHLY} flow through to `borg prune`.

        The offsite unit sets these DOWN (2/1/1) to fit the 10 GB borgbase cap;
        the default (7/4/6) must otherwise be preserved. Assert the exact flags
        the script hands borg prune.
        """
        result, _called = self._run_live(
            tmp_path,
            extra_env={
                "BORG_KEEP_DAILY": "2",
                "BORG_KEEP_WEEKLY": "1",
                "BORG_KEEP_MONTHLY": "1",
            },
        )
        assert result.returncode == 0, f"backup failed (rc={result.returncode})\n{result.stderr}"
        prune_args = (tmp_path / "prune_args.log").read_text()
        assert "--keep-daily=2" in prune_args, f"keep-daily override not applied: {prune_args}"
        assert "--keep-weekly=1" in prune_args, f"keep-weekly override not applied: {prune_args}"
        assert "--keep-monthly=1" in prune_args, f"keep-monthly override not applied: {prune_args}"

    def test_prune_defaults_to_7_4_6_when_unset(self, tmp_path: Path):
        """With no override, prune keeps the generous 7d/4w/6m default."""
        result, _called = self._run_live(tmp_path)
        assert result.returncode == 0, f"backup failed (rc={result.returncode})\n{result.stderr}"
        prune_args = (tmp_path / "prune_args.log").read_text()
        assert "--keep-daily=7" in prune_args, f"default keep-daily not 7: {prune_args}"
        assert "--keep-weekly=4" in prune_args, f"default keep-weekly not 4: {prune_args}"
        assert "--keep-monthly=6" in prune_args, f"default keep-monthly not 6: {prune_args}"

    def test_prune_warning_exit1_is_not_fatal(self, tmp_path: Path):
        """borg prune exit 1 (warning) -> backup succeeds, compact still runs."""
        result, called = self._run_live(tmp_path, prune_rc=1)
        assert result.returncode == 0, (
            f"prune warning treated as fatal (rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert "compact" in called, f"compact skipped after prune warning: {called}"

    def test_prune_error_exit2_is_fatal(self, tmp_path: Path):
        """borg prune exit 2 (error) -> abort with code 3."""
        result, called = self._run_live(tmp_path, prune_rc=2)
        assert result.returncode == 3, f"expected abort 3 on prune error, got {result.returncode}"
        assert "borg prune failed" in result.stderr

    def test_archive_count_list_nonzero_is_not_fatal(self, tmp_path: Path):
        """A non-zero `borg list` at the count step must NOT fail the backup.

        create/prune/compact already succeeded by then; under `set -o pipefail`
        a bare `VAR=$(borg list | wc -l)` would propagate borg's non-zero and
        abort with the misleading "backup" failure. The `|| true` guard keeps
        the run successful (count falls back to 0).
        """
        result, called = self._run_live(tmp_path, list_rc=2)
        assert result.returncode == 0, (
            f"non-zero borg list aborted a successful backup (rc={result.returncode})\n"
            f"stderr: {result.stderr}"
        )
        assert "compact" in called

    def test_happy_path_all_zero_runs_full_pipeline(self, tmp_path: Path):
        """All borg steps exit 0 -> create, prune, compact run in order; rc 0."""
        result, called = self._run_live(tmp_path)
        assert result.returncode == 0, (
            f"happy path failed (rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert called[:3] == ["create", "prune", "compact"], f"unexpected borg call order: {called}"
