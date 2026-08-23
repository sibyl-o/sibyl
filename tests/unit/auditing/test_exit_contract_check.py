"""B-1: the audit check that keeps launch sites protected.

The lint exists (`monitoring/exit_contract.lint_launch_text`) and the repo is
currently clean, so this check is a real gate rather than a standing WARN. It
runs at `warn` severity: a new unprotected site is a latent risk, and the
framework's `warn_delta` machinery alerts on NEW signatures without
re-announcing standing ones every week.
"""

from __future__ import annotations

from pathlib import Path


class TestScanRepoLaunchSites:
    def test_finds_an_unprotected_launch_in_a_scanned_file(self, tmp_path: Path) -> None:
        from sibyl.auditing.checks.exit_contract import scan_repo_launch_sites

        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "runbook.md").write_text(
            "systemd-run --user --unit=probe /bin/detector\n"
        )

        found = scan_repo_launch_sites(tmp_path)

        assert len(found) == 1
        assert found[0].source.endswith("runbook.md")

    def test_protected_and_declared_launches_are_clean(self, tmp_path: Path) -> None:
        from sibyl.auditing.checks.exit_contract import scan_repo_launch_sites
        from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE

        (tmp_path / "ok.md").write_text(
            f"systemd-run --user --property=SuccessExitStatus={DETECTED_EXIT_CODE} "
            "--unit=p /bin/d\n"
        )
        (tmp_path / "trainer.sh").write_text(
            "# sibyl: no-exit-contract (trainer)\nsystemd-run --user --unit=t /bin/train\n"
        )

        assert scan_repo_launch_sites(tmp_path) == []

    def test_skips_vendored_and_vcs_directories(self, tmp_path: Path) -> None:
        """A dependency's own docs are not our launch sites, and scanning .git
        would report blobs."""
        from sibyl.auditing.checks.exit_contract import scan_repo_launch_sites

        for d in (".git", ".venv", "node_modules"):
            (tmp_path / d).mkdir()
            (tmp_path / d / "x.md").write_text("systemd-run --user --unit=u /bin/d\n")

        assert scan_repo_launch_sites(tmp_path) == []


class TestRegisteredCheck:
    def test_check_is_registered_under_a_stable_signature(self) -> None:
        """warn_delta keys on `surface::check_id`; both must be stable or every
        run looks like a new WARN."""
        import sibyl.auditing.checks.exit_contract  # noqa: F401
        from sibyl.auditing.framework import registered_checks

        ids = {(c.surface, c.check_id) for c in registered_checks()}
        assert ("repo/launch-sites", "exit_contract_launch_sites") in ids

    def test_clean_repo_yields_an_ok_finding(self, tmp_path: Path) -> None:
        from sibyl.auditing.checks.exit_contract import check_launch_sites

        finding = check_launch_sites(root=tmp_path)

        assert finding.ok is True
        assert finding.severity == "warn"

    def test_dirty_repo_yields_a_not_ok_finding_naming_the_sites(self, tmp_path: Path) -> None:
        from sibyl.auditing.checks.exit_contract import check_launch_sites

        (tmp_path / "bad.md").write_text("systemd-run --user --unit=u /bin/detector\n")

        finding = check_launch_sites(root=tmp_path)

        assert finding.ok is False
        assert "bad.md" in str(finding.detail)
        assert finding.remediation, "an audit finding must say what to do"
