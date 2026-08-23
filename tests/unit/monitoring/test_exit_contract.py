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


class TestLauncherLintFalsePositives:
    """Both cases below came from the FIRST live sweep, not from imagination.

    A lint with a high false-positive rate is worse than none: this module's own
    docstring says flagging prose "would train the reader to ignore the lint,
    which is how a real finding gets missed." These pin the two ways it did.
    """

    def test_ignores_prose_reflowed_so_the_token_starts_a_line(self) -> None:
        """docs/SESSION_LOG.md:3347, verbatim.

        The sentence is "...which for a systemd-run unit means re-running the
        command from scratch." Markdown reflow put the token at column 0, and a
        first-token heuristic read narrative prose as a launch.
        """
        from sibyl.monitoring.exit_contract import lint_launch_text

        prose = (
            'included the *transient* `sibyl-rsi-run3.service` and "restarted" it — which for a\n'
            "systemd-run unit means re-running the command from scratch. ~23 hours × 12 cores of\n"
            "null-suite compute destroyed by a docs deploy.\n"
        )

        assert lint_launch_text(prose, source="SESSION_LOG.md") == [], (
            "reflowed prose is not a launch site; a real command carries "
            "systemd-run flags (--unit=, --user, --property=, ...)"
        )

    def test_non_detector_job_may_opt_out_explicitly(self) -> None:
        """docs/runbooks/v17_cohort_deploy.md:153 — a TRAINING job.

        Not every transient unit is a detector. A trainer correctly uses plain
        0/non-zero semantics and must NOT carry SuccessExitStatus. Demanding it
        everywhere is the mirror of the bug this module fixes. But silence is
        still a defect: the launch must make a visible CHOICE, so the opt-out is
        an explicit, greppable marker rather than an absence.
        """
        from sibyl.monitoring.exit_contract import lint_launch_text

        launch = (
            "# sibyl: no-exit-contract (trainer, not a detector)\n"
            "systemd-run --user --unit=v17-train-tft.service \\\n"
            "  --working-directory=/home/sibyl/sibyl \\\n"
            "  --property=MemoryMax=30G \\\n"
            "  bash -c '/venv/bin/python scripts/train_crypto_v17_cohort.py --arch tft'\n"
        )

        assert lint_launch_text(launch, source="v17_cohort_deploy.md") == []

    def test_a_real_launch_without_either_marker_is_still_flagged(self) -> None:
        """The opt-out must not become a way to be silent by default."""
        from sibyl.monitoring.exit_contract import lint_launch_text

        launch = (
            "systemd-run --user --unit=v17-train-tft.service \\\n"
            "  --property=MemoryMax=30G \\\n"
            "  bash -c '/venv/bin/python scripts/train.py'\n"
        )

        assert len(lint_launch_text(launch, source="v17.md")) == 1


class TestRenderLaunchBlockRoundTrip:
    """The producer and its gate must agree — test the ROUND TRIP.

    The A7 freeze record was emitted by a generator that hardcoded the launch
    command as string literals with no exit contract, then asserted in its own
    commit message that it was "never hand-transcribed". The gate (lint) and the
    producer (generator) were written apart, so the producer could emit exactly
    what the gate forbids. A rendered launch block must lint clean by
    construction, not by anyone remembering.
    """

    def test_rendered_block_passes_its_own_lint(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text, render_launch_block

        block = render_launch_block(
            unit="sibyl-probe",
            command=["/venv/bin/python", "scripts/probe.py"],
        )

        assert lint_launch_text(block, source="generated.md") == [], (
            "a generated launch block must satisfy the lint by construction"
        )

    def test_rendered_legacy_block_also_passes_and_shows_the_exemption(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text, render_launch_block

        block = render_launch_block(
            unit="sibyl-a7-collect",
            command=["/venv/bin/python", "scripts/rsi_a7_collect.py"],
            legacy_detected_code=2,
        )

        assert lint_launch_text(block, source="freeze_record.md") == []
        assert "SuccessExitStatus=2" in block, "the exemption must be visible in the record"

    def test_rendered_block_is_a_fenced_code_block(self) -> None:
        from sibyl.monitoring.exit_contract import render_launch_block

        block = render_launch_block(unit="u", command=["/bin/true"])

        assert block.startswith("```"), "docs embed launches in fenced blocks"
        assert block.rstrip().endswith("```")


class TestExtraLaunchArgs:
    """Real launches carry more than a unit name — working directory, an
    EnvironmentFile, PATH and binary overrides. If the builder cannot express
    them, callers fall back to hand-written literals, which is exactly how the
    A7 record lost its exit contract."""

    def test_extra_args_appear_before_the_command(self) -> None:
        from sibyl.monitoring.exit_contract import build_launch_argv

        argv = build_launch_argv(
            unit="sibyl-a7-collect",
            command=["/venv/bin/python", "scripts/rsi_a7_collect.py"],
            extra_args=[
                "--working-directory=/home/sibyl/sibyl",
                "--property=EnvironmentFile=/etc/sibyl/env",
            ],
            legacy_detected_code=2,
        )

        assert "--working-directory=/home/sibyl/sibyl" in argv
        assert "--property=EnvironmentFile=/etc/sibyl/env" in argv
        assert argv.index("--working-directory=/home/sibyl/sibyl") < argv.index(
            "/venv/bin/python"
        ), "systemd-run options must precede the command it runs"

    def test_extra_args_cannot_smuggle_a_conflicting_contract(self) -> None:
        """A caller passing its own SuccessExitStatus would silently override
        the contract — the one thing this module exists to guarantee."""
        import pytest

        from sibyl.monitoring.exit_contract import build_launch_argv

        with pytest.raises(ValueError, match="SuccessExitStatus"):
            build_launch_argv(
                unit="u",
                command=["/bin/true"],
                extra_args=["--property=SuccessExitStatus=2"],
            )


class TestContractValueIsVerifiedNotJustPresent:
    """Panel F3, CRITICAL (Gemini/OpenAI/Grok/GLM): the lint checked for the
    SUBSTRING "SuccessExitStatus", which certifies the wrong thing. Every case
    below launders a CRASH into a successful unit while the lint stays silent —
    the forbidden direction."""

    def test_blessing_the_broken_code_is_rejected(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        cmd = "systemd-run --user --property=SuccessExitStatus=1 --unit=u /bin/detector\n"
        assert lint_launch_text(cmd, source="x.md"), (
            "SuccessExitStatus=1 declares BROKEN_EXIT_CODE a success — a crashed "
            "detector would report OK, which is the ipc-staleness bug verbatim"
        )

    def test_blessing_a_signal_name_is_rejected(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        cmd = "systemd-run --user --property=SuccessExitStatus=SIGSEGV --unit=u /bin/d\n"
        assert lint_launch_text(cmd, source="x.md"), "a segfault is not a detection"

    def test_blessing_the_rejected_getopt_code_is_flagged_without_a_waiver(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        cmd = "systemd-run --user --property=SuccessExitStatus=2 --unit=u /bin/d\n"
        assert lint_launch_text(cmd, source="x.md"), (
            "bare =2 recreates the blanket design panel F2 rejected 7/7; the A7 "
            "exemption must be declared, not assumed"
        )

    def test_the_property_after_the_command_is_not_an_option(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        cmd = "systemd-run --user --unit=u /bin/detector --property=SuccessExitStatus=42\n"
        assert lint_launch_text(cmd, source="x.md"), (
            "after the executable this is an argument TO the detector, not a "
            "systemd-run option — systemd never sees it"
        )

    def test_the_string_in_a_comment_does_not_satisfy_the_lint(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        cmd = "systemd-run --user --unit=u /bin/detector  # TODO: add SuccessExitStatus\n"
        assert lint_launch_text(cmd, source="x.md")

    def test_a_correct_launch_is_still_accepted(self) -> None:
        from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE, lint_launch_text

        cmd = (
            f"systemd-run --user --property=SuccessExitStatus={DETECTED_EXIT_CODE} "
            "--unit=u /bin/detector\n"
        )
        assert lint_launch_text(cmd, source="x.md") == []


class TestWrappedLaunchForms:
    """Panel F3, CRITICAL: false negatives are the dangerous direction — a
    missed launch site is exactly how the A7 record shipped unprotected."""

    def test_sudo_prefixed_launch_is_found(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        assert lint_launch_text("sudo systemd-run --user --unit=u /bin/d\n", source="x")

    def test_env_prefixed_launch_is_found(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        assert lint_launch_text("env FOO=1 systemd-run --user --unit=u /bin/d\n", source="x")

    def test_shell_prompt_prefixed_launch_is_found(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        assert lint_launch_text("$ systemd-run --user --unit=u /bin/d\n", source="x")

    def test_prose_still_ignored_despite_the_looser_match(self) -> None:
        """Widening the match must not resurrect the SESSION_LOG false positive."""
        from sibyl.monitoring.exit_contract import lint_launch_text

        prose = "systemd-run unit means re-running the command from scratch. ~23 hours\n"
        assert lint_launch_text(prose, source="x") == []


class TestJoinerDefects:
    """Panel F3, HIGH (Gemini #5, GLM H4)."""

    def test_a_second_launch_after_a_continuation_is_not_swallowed(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        text = "systemd-run --user --unit=a /bin/true \\\nsystemd-run --user --unit=b /bin/true\n"
        assert len(lint_launch_text(text, source="x")) == 2, (
            "the second launch is a distinct unprotected site, not a continuation"
        )

    def test_a_neighbour_line_cannot_satisfy_the_contract(self) -> None:
        """An escaped literal backslash is not a continuation; treating it as one
        lets a protected NEIGHBOUR clear an unprotected launch."""
        from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE, lint_launch_text

        text = (
            "systemd-run --user --unit=a /bin/echo ending-in-literal-backslash \\\\\n"
            f"--property=SuccessExitStatus={DETECTED_EXIT_CODE}\n"
        )
        assert lint_launch_text(text, source="x"), (
            "the launch on line 1 is unprotected; line 2 is a different token run"
        )


class TestBuildLaunchArgvHardening:
    """Panel F3, HIGH/MEDIUM (Gemini #4, Grok MEDIUM)."""

    def test_legacy_code_may_not_bless_the_broken_code(self) -> None:
        import pytest

        from sibyl.monitoring.exit_contract import build_launch_argv

        with pytest.raises(ValueError, match="reserved"):
            build_launch_argv(unit="u", command=["/bin/d"], legacy_detected_code=1)

    def test_legacy_code_may_not_bless_clean(self) -> None:
        import pytest

        from sibyl.monitoring.exit_contract import build_launch_argv

        with pytest.raises(ValueError, match="reserved"):
            build_launch_argv(unit="u", command=["/bin/d"], legacy_detected_code=0)

    def test_option_looking_command_cannot_be_eaten_by_systemd_run(self) -> None:
        """systemd-run consumes options until the first non-option. Without a
        `--` separator a command whose first token starts with `-` is parsed as
        a systemd-run option and can override the contract."""
        from sibyl.monitoring.exit_contract import build_launch_argv

        argv = build_launch_argv(unit="u", command=["--wait", "/bin/d"])

        assert "--" in argv, "a -- separator must terminate systemd-run's options"
        assert argv.index("--") < argv.index("--wait")


class TestSupersededMarker:
    """A signed historical launch command must be markable WITHOUT rewriting it.

    The A7 freeze record's recorded command omits the contract; the command that
    actually ran carried it, and LAUNCH DEVIATION №1 says so. The signed block is
    deliberately left byte-identical, so the marker has to sit outside it — which
    means the lookback must clear a fenced-code delimiter.
    """

    def test_superseded_marker_above_a_fence_clears_the_finding(self) -> None:
        from sibyl.monitoring.exit_contract import lint_launch_text

        doc = (
            "# sibyl: exit-contract-superseded (see LAUNCH DEVIATION №1)\n"
            "```\n"
            "systemd-run --user --unit=sibyl-a7-collect \\\n"
            "  /venv/bin/python scripts/rsi_a7_collect.py\n"
            "```\n"
        )

        assert lint_launch_text(doc, source="freeze.md") == []

    def test_marker_three_lines_up_does_not_reach(self) -> None:
        """Lookback stays tight so one marker cannot silence a whole file."""
        from sibyl.monitoring.exit_contract import lint_launch_text

        doc = "# sibyl: exit-contract-superseded\n\n```\nsystemd-run --user --unit=u /bin/d\n```\n"

        assert lint_launch_text(doc, source="x.md"), "a 3-line gap must not clear it"
