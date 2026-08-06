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

    def test_dry_run_reflects_custom_retention(self, tmp_path: Path):
        """BORG_KEEP_* override -> dry-run prints the configured retention.

        The offsite unit runs 3/1/1; the operator must see the real numbers in
        a `--dry-run` plan, not a hardcoded 7d/4w/6m that lies about what the
        live run would prune.
        """
        env = {
            "SIBYL_BORG_ENV": str(tmp_path / "nonexistent.env"),
            "BORG_KEEP_DAILY": "3",
            "BORG_KEEP_WEEKLY": "1",
            "BORG_KEEP_MONTHLY": "1",
        }
        result = _run(["--dry-run"], env=env)
        combined = result.stdout + result.stderr
        assert "3d" in combined and "1w" in combined and "1m" in combined, (
            f"dry-run did not reflect custom retention:\n{combined}"
        )
        assert "7d" not in combined, "stale default retention leaked into dry-run"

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
            # Full argv per call (one line each) — lets tests assert flags like
            # --exclude actually reached borg, not just that the step ran.
            '[ -n "${FAKE_BORG_ARGV:-}" ] && echo "$*" >> "$FAKE_BORG_ARGV"\n'
            'case "$sub" in\n'
            "  create)\n"
            # Model borg's archive atomicity: when FAKE_BORG_ARCHIVES is set and
            # this create "commits" (default), record the repo::archive name so a
            # later `borg list` reflects it — even if create then exits >=2. That
            # is the remote "committed the archive, then the final commit/SSH
            # teardown dropped" case the script must recover from.
            '    if [ -n "${FAKE_BORG_ARCHIVES:-}" ] && [ "${FAKE_BORG_CREATE_COMMITS:-1}" = "1" ]; then\n'
            '      for a in "$@"; do case "$a" in *::*) echo "${a##*::}${FAKE_BORG_ARCHIVE_SUFFIX:-}" >> "$FAKE_BORG_ARCHIVES" ;; esac; done\n'
            "    fi\n"
            '    exit "${FAKE_BORG_CREATE_RC:-0}" ;;\n'
            '  prune)  exit "${FAKE_BORG_PRUNE_RC:-0}" ;;\n'
            '  compact) exit "${FAKE_BORG_COMPACT_RC:-0}" ;;\n'
            "  list)\n"
            # Panel: count EVERY list call so tests can pin exact retry counts
            # (an off-by-one or a retry on an authoritative miss passes
            # outcome-only assertions invisibly).
            '    if [ -n "${FAKE_BORG_LIST_CALLS:-}" ]; then\n'
            '      echo x >> "${FAKE_BORG_LIST_CALLS}"\n'
            "    fi\n"
            # Transient-failure injection: FAKE_BORG_LIST_FAIL_FILE holds a
            # countdown; while it is >0 the fake decrements it and exits 2 (repo
            # unreachable), then behaves normally. Models a flaky WAN link that
            # drops the immediate post-create confirmation list but recovers on
            # a retry — the OPS #2668 archive_committed bounded-retry path.
            '    if [ -n "${FAKE_BORG_LIST_FAIL_FILE:-}" ]; then\n'
            '      _rem=$(cat "${FAKE_BORG_LIST_FAIL_FILE}" 2>/dev/null || echo 0)\n'
            '      if [ "${_rem:-0}" -gt 0 ]; then\n'
            '        echo $(( _rem - 1 )) > "${FAKE_BORG_LIST_FAIL_FILE}"\n'
            "        exit 2\n"
            "      fi\n"
            "    fi\n"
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
        list_fail_times: int | None = None,
        repo_url: str | None = None,
        track_archives: bool = False,
        create_commits: bool = True,
        archive_suffix: str | None = None,
        excludes: str | None = None,
        keep_daily: str | None = None,
        keep_weekly: str | None = None,
        keep_monthly: str | None = None,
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
        list_fail_times: make the first N ``borg list`` calls exit 2 (repo
            unreachable) before behaving normally — a transiently flaky WAN link
            that drops the post-create confirmation list but recovers on retry
            (exercises the OPS #2668 ``archive_committed`` bounded retry).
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
            # Keep dumps inside this test's sandbox: parallel (xdist) workers
            # sweeping a SHARED /tmp deleted each other's live dumps mid-run,
            # failing the victim's `du` size probe under pipefail.
            "SIBYL_BORG_TMPDIR": str(tmp_path),
            "FAKE_BORG_CALLS": str(calls),
            "FAKE_BORG_ARGV": str(tmp_path / "argv.log"),
            "FAKE_BORG_CREATE_RC": str(create_rc),
            "FAKE_BORG_PRUNE_RC": str(prune_rc),
            "FAKE_BORG_LIST_RC": str(list_rc),
            # Never sleep between archive-confirmation retries in tests (default
            # is 5s) — keeps the OPS #2668 retry path fast to exercise.
            "SIBYL_BORG_CONFIRM_SLEEP": "0",
            # Every list invocation appends here — tests assert EXACT counts.
            "FAKE_BORG_LIST_CALLS": str(tmp_path / "list_calls"),
        }
        if archive_suffix is not None:
            # The committed manifest entry gets this suffix (e.g. ".checkpoint"
            # — an interrupted create's leftover, which must never confirm).
            env["FAKE_BORG_ARCHIVE_SUFFIX"] = archive_suffix
        if list_fail_times is not None:
            # File-backed countdown consumed by the fake `borg list`: the first
            # `list_fail_times` confirmation lists exit 2 (repo unreachable),
            # then lists behave normally — a transiently flaky WAN link.
            fail_file = tmp_path / "list_fail_counter"
            fail_file.write_text(str(list_fail_times))
            env["FAKE_BORG_LIST_FAIL_FILE"] = str(fail_file)
        if excludes is not None:
            env["SIBYL_BORG_EXCLUDES"] = excludes
        if keep_daily is not None:
            env["BORG_KEEP_DAILY"] = keep_daily
        if keep_weekly is not None:
            env["BORG_KEEP_WEEKLY"] = keep_weekly
        if keep_monthly is not None:
            env["BORG_KEEP_MONTHLY"] = keep_monthly
        if track_archives:
            env["FAKE_BORG_ARCHIVES"] = str(tmp_path / "committed_archives.log")
            env["FAKE_BORG_CREATE_COMMITS"] = "1" if create_commits else "0"
        result = _run([], env=env)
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
        """borg create exit 2 (error) -> abort with code 2, but prune ALREADY ran.

        2026-07-29 prune-first reorder: prune+compact run BEFORE create, so a
        quota-full repo (create fails — e.g. BorgBase at its 10 GB cap) still
        reclaims space every run instead of wedging with zero reclamation
        (the observed 10-straight-day offsite failure).
        """
        result, called = self._run_live(tmp_path, create_rc=2)
        assert result.returncode == 2, f"expected abort 2 on create error, got {result.returncode}"
        assert "borg create failed" in result.stderr
        assert "prune" in called and "compact" in called, (
            f"prune/compact must self-heal BEFORE a failing create: {called}"
        )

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

    def test_create_error_exit2_remote_committed_confirm_retries_then_recovers(
        self, tmp_path: Path
    ):
        """Remote create commits, but the confirmation `borg list` is transiently
        flaky (fails twice) before succeeding -> the bounded retry confirms the
        committed archive and the run recovers (exit 0, create_recovered:true).

        The confirmation list runs over the SAME flaky WAN link that just dropped
        create's final commit, so a single unretried check false-negates a
        genuinely-committed archive and cries wolf (OPS #2668: a full --stats
        block in the journal, yet "borg create failed (exit 2)"). The retry gives
        the link a bounded chance to recover so it can actually confirm the
        archive instead of aborting on the first transient list failure.
        """
        result, _ = self._run_live(
            tmp_path,
            create_rc=2,
            repo_url="ssh://fake@offsite.example/./repo",
            track_archives=True,
            create_commits=True,
            list_fail_times=2,  # first two confirmation lists fail, third succeeds
        )
        assert result.returncode == 0, (
            f"transient confirm-list failure not retried to recovery "
            f"(rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert "retrying" in result.stderr, (
            f"expected a retry WARN on the flaky confirmation list:\n{result.stderr}"
        )
        assert "committed to the remote repo" in result.stderr
        summary = (tmp_path / "summary.jsonl").read_text()
        assert '"create_recovered":true' in summary, f"recovery not surfaced in summary: {summary}"
        # Exact bound (panel): 2 failed + 1 successful CONFIRMATION lists, plus
        # the success path's ARCHIVES_AFTER summary list = exactly 4 total.
        # (Abort paths exit before the summary, hence 3 in the fatal test.)
        assert len((tmp_path / "list_calls").read_text().splitlines()) == 4

    def test_create_error_exit2_remote_committed_confirm_persistent_failure_is_fatal(
        self, tmp_path: Path
    ):
        """Remote create commits, but the confirmation `borg list` NEVER reaches
        the repo (persistent link failure) -> retries exhaust and the run aborts
        loud (exit 2).

        The bounded retry must never fabricate success from an unconfirmable
        archive: a repo we cannot reach might be genuinely broken, and the safe
        direction for a backup is to page. So after exhausting its attempts the
        confirmation returns "not committed" and the caller aborts, exactly as an
        unretried check would — the retry only ever RESCUES a link that recovers.
        """
        result, _ = self._run_live(
            tmp_path,
            create_rc=2,
            repo_url="ssh://fake@offsite.example/./repo",
            track_archives=True,
            create_commits=True,
            list_rc=2,  # every confirmation list fails — link stays down
        )
        assert result.returncode == 2, (
            f"persistent confirm-list failure must still abort loud, got "
            f"{result.returncode}\nstderr: {result.stderr}"
        )
        assert "retrying" in result.stderr, "should have attempted bounded retries first"
        assert "giving up after 3 attempt(s)" in result.stderr
        assert "borg create failed" in result.stderr
        # Exact bound (panel): exhaustion = exactly 3 list calls, never more.
        assert len((tmp_path / "list_calls").read_text().splitlines()) == 3

    def test_reachable_repo_without_archive_never_retries(self, tmp_path: Path):
        """THE central invariant (panel: unpinned in the draft): a clean listing
        that lacks the archive is DEFINITIVE not-committed — exactly one list
        call, no retry, immediate loud abort. A regression that hoists the
        retry outside the rc-check passes every other test but reddens here."""
        result, _ = self._run_live(
            tmp_path,
            create_rc=2,
            repo_url="ssh://fake@offsite.example/./repo",
            track_archives=True,
            create_commits=False,  # nothing written — manifest authoritative
        )
        assert result.returncode == 2
        assert "retrying" not in result.stderr, (
            f"an authoritative miss must not retry:\n{result.stderr}"
        )
        assert len((tmp_path / "list_calls").read_text().splitlines()) == 1

    def test_checkpoint_archive_never_counts_as_committed(self, tmp_path: Path):
        """Exact-match pin (panel): an interrupted create leaves
        '<name>.checkpoint' in the manifest — a substring/grep match would
        fabricate success from it. Only the exact name may confirm."""
        result, archives = self._run_live(
            tmp_path,
            create_rc=2,
            repo_url="ssh://fake@offsite.example/./repo",
            track_archives=True,
            create_commits=True,
            archive_suffix=".checkpoint",
        )
        assert result.returncode == 2, (
            f"a .checkpoint entry must never confirm the archive "
            f"(rc={result.returncode})\nstderr: {result.stderr}"
        )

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
        # Prune-first order: prune legitimately ran before the fatal create.
        assert called.index("prune") < called.index("create"), (
            f"prune must precede create: {called}"
        )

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
        # Prune-first order: prune legitimately ran before the fatal create.
        assert called.index("prune") < called.index("create"), (
            f"prune must precede create: {called}"
        )

    def test_prune_warning_exit1_is_not_fatal(self, tmp_path: Path):
        """borg prune exit 1 (warning) -> backup succeeds, compact still runs."""
        result, called = self._run_live(tmp_path, prune_rc=1)
        assert result.returncode == 0, (
            f"prune warning treated as fatal (rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert "compact" in called, f"compact skipped after prune warning: {called}"

    def test_prune_error_exit2_defers_but_still_exits_3(self, tmp_path: Path):
        """borg prune exit 2 -> backup STILL runs (create lands), exit 3 at end.

        Panel review 2026-07-29: under prune-first, aborting on a prune error
        would cost tonight's archive on a transient ssh flake — a harder
        failure semantic than create itself gets. The failure is deferred:
        compact+create still run, and the script exits 3 afterward so the
        prune failure still pages.
        """
        result, called = self._run_live(tmp_path, prune_rc=2)
        assert result.returncode == 3, f"expected exit 3 on prune error, got {result.returncode}"
        assert "borg prune failed" in result.stderr
        assert "create" in called and "compact" in called, (
            f"create/compact must still run after a deferred prune failure: {called}"
        )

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

    def test_excludes_env_adds_exclude_args_to_create(self, tmp_path: Path):
        """SIBYL_BORG_EXCLUDES (colon-separated prefixes) -> --exclude pp:… on create.

        2026-07-29: the quota-capped BorgBase offsite repo cannot fit the full
        source set (data/dashboard-audit alone ~9.6 GB of regenerable
        artifacts); borg-offsite.env sets this to slim the offsite archive.
        """
        result, _ = self._run_live(
            tmp_path, excludes="/home/sibyl/sibyl/data/dashboard-audit:/home/sibyl/sibyl/data/lob"
        )
        assert result.returncode == 0, f"run failed: {result.stderr}"
        argv = (tmp_path / "argv.log").read_text()
        create_line = next(line for line in argv.splitlines() if line.startswith("create"))
        # Leading slash STRIPPED (pp:home/…, not pp:/home/…): borg stores
        # archive paths without it. borg 1.4 normalizes the pattern too, but
        # the script strips explicitly to be independent of that behavior.
        assert "--exclude pp:home/sibyl/sibyl/data/dashboard-audit" in create_line
        assert "--exclude pp:/home" not in create_line
        assert "--exclude pp:home/sibyl/sibyl/data/lob" in create_line
        # Excludes apply to create only — prune must not grow flags.
        prune_line = next(line for line in argv.splitlines() if line.startswith("prune"))
        assert "--exclude" not in prune_line

    def test_excludes_trailing_colon_and_empty_fields_are_skipped(self, tmp_path: Path):
        """'/x:/y:' and '::' segments -> run succeeds with exactly the real excludes.

        Regression for the panel-claimed set -e hazard: an empty field's
        `[ -n … ]` guard is errexit-exempt (non-final command of the if), so a
        stray trailing colon in borg-offsite.env must not kill the backup.
        """
        result, _ = self._run_live(tmp_path, excludes="/home/sibyl/sibyl/data/dashboard-audit::")
        assert result.returncode == 0, (
            f"trailing/empty colon fields killed the run: {result.stderr}"
        )
        argv = (tmp_path / "argv.log").read_text()
        create_line = next(line for line in argv.splitlines() if line.startswith("create"))
        assert create_line.count("--exclude") == 1
        assert "--exclude pp:home/sibyl/sibyl/data/dashboard-audit" in create_line

    def test_no_excludes_env_means_no_exclude_args(self, tmp_path: Path):
        """Unset SIBYL_BORG_EXCLUDES -> create argv has no --exclude (prior behavior)."""
        result, _ = self._run_live(tmp_path)
        assert result.returncode == 0, f"run failed: {result.stderr}"
        argv = (tmp_path / "argv.log").read_text()
        create_line = next(line for line in argv.splitlines() if line.startswith("create"))
        assert "--exclude" not in create_line

    def test_prune_uses_default_retention_when_unset(self, tmp_path: Path):
        """Unset BORG_KEEP_* -> prune runs with the 7d/4w/6m default.

        The TrueNAS + external USB units have room for full history and set no
        override, so their prune flags stay byte-identical to prior behavior.
        """
        result, _ = self._run_live(tmp_path)
        assert result.returncode == 0, f"run failed: {result.stderr}"
        argv = (tmp_path / "argv.log").read_text()
        prune_line = next(line for line in argv.splitlines() if line.startswith("prune"))
        assert "--keep-daily=7" in prune_line
        assert "--keep-weekly=4" in prune_line
        assert "--keep-monthly=6" in prune_line

    def test_prune_honors_per_repo_retention_override(self, tmp_path: Path):
        """BORG_KEEP_* (set by the offsite unit) -> prune uses the tight retention.

        The quota-capped BorgBase offsite repo (10 GB free tier) sets 3/1/1 so
        `borg prune` actually drops archives — the roomy 7/4/6 default frees
        NOTHING when keep-daily >= the archive count, wedging the repo at its
        cap (OPS #2441/#2485). Retention affects prune only, never create.
        """
        result, _ = self._run_live(tmp_path, keep_daily="3", keep_weekly="1", keep_monthly="1")
        assert result.returncode == 0, f"run failed: {result.stderr}"
        argv = (tmp_path / "argv.log").read_text()
        prune_line = next(line for line in argv.splitlines() if line.startswith("prune"))
        assert "--keep-daily=3 --keep-weekly=1 --keep-monthly=1" in prune_line
        assert "--keep-daily=7" not in prune_line
        # Retention is a prune knob — create must not grow --keep-* flags.
        create_line = next(line for line in argv.splitlines() if line.startswith("create"))
        assert "--keep-" not in create_line

    def test_happy_path_all_zero_runs_full_pipeline(self, tmp_path: Path):
        """All borg steps exit 0 -> prune, compact, create run in order; rc 0.

        Prune-first (2026-07-29): retention frees quota headroom before the
        new archive needs it — see test_create_error_exit2_is_fatal.
        """
        result, called = self._run_live(tmp_path)
        assert result.returncode == 0, (
            f"happy path failed (rc={result.returncode})\nstderr: {result.stderr}"
        )
        assert called[:3] == ["prune", "compact", "create"], f"unexpected borg call order: {called}"
