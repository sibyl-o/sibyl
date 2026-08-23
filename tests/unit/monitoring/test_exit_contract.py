"""B-1: the exit-contract launcher.

Detectors use a three-state vocabulary — 0 clean, 1 broke, DETECTED_EXIT_CODE
found-something. systemd calls any non-zero exit `failed` unless the unit sets
`SuccessExitStatus`, and TRANSIENT units (`systemd-run`) inherit nothing. That
gap rendered three real RSI verdicts as crashes.

Panel F2 (7/7 legs) rejected exit code 2 for "detected": 2 is the getopt
USAGE-ERROR convention, so argparse, click, bash parse errors, grep, diff, tar,
make and gzip-on-warning all produce it. Blessing 2 launders every one of those
into a successful detection. The detection code moves to an otherwise-unused
value so the collision class disappears rather than being policed.
"""

from __future__ import annotations


class TestDetectedExitCode:
    def test_detected_code_is_not_a_getopt_usage_error(self) -> None:
        from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE

        assert DETECTED_EXIT_CODE != 2, (
            "2 is the getopt usage-error convention — argparse, click, bash "
            "parse errors and most GNU tools emit it. Blessing it makes a "
            "typo'd flag indistinguishable from a scientific detection."
        )
        assert DETECTED_EXIT_CODE not in (0, 1), "0=clean and 1=broke are taken"
        assert 0 < DETECTED_EXIT_CODE < 126, (
            "must be a real exit status: 126/127 are shell exec failures and 128+n are signals"
        )


class TestBuildLaunchArgv:
    def test_injects_success_exit_status_for_the_detected_code(self) -> None:
        from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE, build_launch_argv

        argv = build_launch_argv(unit="sibyl-probe", command=["/bin/true"])

        assert f"--property=SuccessExitStatus={DETECTED_EXIT_CODE}" in argv

    def test_command_is_passed_through_last_and_intact(self) -> None:
        from sibyl.monitoring.exit_contract import build_launch_argv

        cmd = ["/venv/bin/python", "scripts/probe.py", "--out-dir", "data/x"]
        argv = build_launch_argv(unit="sibyl-probe", command=cmd)

        assert argv[-len(cmd) :] == cmd, "the target command must survive verbatim"


class TestLegacyExemption:
    """A lineage mid-experiment cannot be remapped: A7 pins driver_sha256 in its
    freeze record and refuses on drift. The exemption must be explicit at the
    call site so it appears in the recorded launch command."""

    def test_legacy_code_overrides_the_default(self) -> None:
        from sibyl.monitoring.exit_contract import build_launch_argv

        argv = build_launch_argv(
            unit="sibyl-a7-collect", command=["/bin/true"], legacy_detected_code=2
        )

        assert "--property=SuccessExitStatus=2" in argv
        assert "--property=SuccessExitStatus=42" not in argv

    def test_no_ambient_default_hides_an_exemption(self) -> None:
        """Omitting the argument must give the modern code, never a legacy one.

        If the default were ever flipped to 2 "for compatibility", every launch
        would silently inherit the laundering this module exists to remove.
        """
        from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE, build_launch_argv

        argv = build_launch_argv(unit="sibyl-probe", command=["/bin/true"])

        assert f"--property=SuccessExitStatus={DETECTED_EXIT_CODE}" in argv
        assert "--property=SuccessExitStatus=2" not in argv


class TestLauncherLint:
    """Panel F2, Kimi amendment 3 — the lint must cover GENERATED artifacts.

    Bite #3 was a launch command inside a machine-generated, operator-signed
    freeze record. That record IS a launch site, and it was executed as signed,
    so a CI-on-commit lint would have been too late.
    """

    def test_flags_a_raw_systemd_run_launch_missing_the_contract(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        record = (
            "systemd-run --user --unit=sibyl-a7-collect \\\n"
            "  --working-directory=/home/sibyl/sibyl \\\n"
            "  --property=EnvironmentFile=/etc/sibyl/env \\\n"
            "  /home/sibyl/sibyl/.venv/bin/python scripts/rsi_a7_collect.py\n"
        )

        findings = lint_launch_text(record, source="freeze_record.md")

        assert findings, "a systemd-run launch with no SuccessExitStatus must be flagged"
        assert any("SuccessExitStatus" in f.message for f in findings)
        assert findings[0].source == "freeze_record.md"

    def test_accepts_a_launch_that_carries_the_contract(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        record = "systemd-run --user --unit=sibyl-probe --property=SuccessExitStatus=42 /bin/true\n"

        assert lint_launch_text(record, source="ok.md") == []

    def test_ignores_prose_that_merely_mentions_systemd_run(self) -> None:
        """The freeze record is prose around commands; a sentence naming the
        tool is not a launch site. Flagging it would train the operator to
        ignore the lint."""
        from sibyl.monitoring.exit_contract import lint_launch_text

        prose = "Launch is an OPERATOR CHECKPOINT; use systemd-run for transient units.\n"

        assert lint_launch_text(prose, source="doc.md") == []
