"""The revalidation runner must not report a halt it cannot evidence.

`sibyl equities revalidate` exits 2 to mean HALT — a verdict that writes
`/tmp/sibyl-dx/halt.json` and stops the Festina executor. Typer ALSO exits 2 for
"no such command". The live unit invoked `sibyl revalidate-equities`, which does
not exist, so every firing would have exited 2 and been rendered as
":red_circle: HALT" in Slack — an alarm for a halt that never happened, since
the sentinel is written by the CLI and the CLI never ran.

An exit code cannot carry that distinction, so the runner corroborates it: a
real HALT leaves a fresh sentinel behind. Exit 2 with one is a verdict; exit 2
without one is a broken instrument (exit 10).

These tests drive the real script with stub binaries, because the bug they
address lived in a systemd `ExecStart=` string where no test could reach it.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts/equities_revalidate_cycle.sh"

PASS, WARN, HALT, BROKEN = 0, 1, 2, 10


def _executable_lines(path: Path) -> str:
    """Lines that can run — comments stripped.

    Both the script and the unit NAME the nonexistent command in their comments,
    because explaining the bug is the opposite of the bug. An assertion that
    forbids the mention rather than the use goes red against the very prose that
    documents the fix — the same trap `test_no_hardcoded_equities_bar` hit and
    solved by stripping comments first.
    """
    out = []
    for line in path.read_text().splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append(line.split(" #", 1)[0])
    return "\n".join(out)


def _unit_text() -> str:
    return (_REPO / "deploy/systemd-user/sibyl-equities-revalidate.service").read_text()


def _stray_unit_lines(unit_text: str) -> list[str]:
    """Lines that systemd could not parse — the check that catches a stray quote.

    A doubled closing quote does not unbalance anything a counter would notice:
    the FIRST `'` closes `ExecStart=`, and the second becomes a line of its own in
    `[Service]` that is neither a directive, a comment, a section header, nor a
    continuation. Counting quotes inside the ExecStart block would still return
    two and pass. So the assertion is over every line of the file: after
    continuations are consumed, anything that is not one of those four shapes is
    a line systemd rejects.
    """
    bad: list[str] = []
    continuing = False
    for raw in unit_text.splitlines():
        if continuing:
            continuing = raw.rstrip().endswith("\\")
            continue
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            continue
        if re.match(r"^[A-Za-z][A-Za-z0-9_]*\s*=", line):
            continuing = raw.rstrip().endswith("\\")
            continue
        bad.append(raw)
    return bad


def _comment_paragraphs(unit_text: str) -> list[str]:
    """Header comment blocks, split on bare `#` separator lines."""
    paras: list[str] = []
    cur: list[str] = []
    for raw in unit_text.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            body = line.lstrip("#").strip()
            if not body:
                if cur:
                    paras.append("\n".join(cur))
                    cur = []
            else:
                cur.append(body)
        elif cur:
            paras.append("\n".join(cur))
            cur = []
    if cur:
        paras.append("\n".join(cur))
    return paras


def _stub(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "sibyl_stub"
    p.write_text("#!/usr/bin/env bash\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


def _run(stub: Path, halt_file: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "SIBYL_BIN": str(stub), "SIBYL_HALT_FILE": str(halt_file)}
    return subprocess.run(
        ["bash", str(_SCRIPT), "testtag"], capture_output=True, text=True, env=env
    )


#: Answers `--help` (so preflight passes) and then does what the test needs.
_PREFLIGHT = '[[ "$3" == "--help" ]] && exit 0\n'


class TestTheLiveBug:
    def test_a_nonexistent_subcommand_is_BROKEN_not_HALT(self, tmp_path: Path) -> None:
        """The shape that has been in the unit: typer's usage error is also exit 2."""
        stub = _stub(tmp_path, "echo \"No such command 'revalidate-equities'.\" >&2\nexit 2\n")
        r = _run(stub, tmp_path / "halt.json")
        assert r.returncode == BROKEN
        assert "not invocable" in r.stdout
        assert "HALT" not in r.stdout.split("BROKEN")[0], "must not read as a verdict"

    def test_preflight_runs_before_anything_can_be_believed(self, tmp_path: Path) -> None:
        """A renamed subcommand must fail at the door, not via its exit code."""
        stub = _stub(tmp_path, "exit 2\n")  # fails --help too
        assert _run(stub, tmp_path / "halt.json").returncode == BROKEN


class TestExitTwoIsCorroborated:
    def test_a_real_halt_writes_a_sentinel_and_is_reported(self, tmp_path: Path) -> None:
        halt = tmp_path / "halt.json"
        stub = _stub(tmp_path, _PREFLIGHT + f'echo \'{{"halted":true}}\' > "{halt}"\nexit 2\n')
        r = _run(stub, halt)
        assert r.returncode == HALT
        assert "corroborated" in r.stdout

    def test_exit_two_with_NO_sentinel_is_broken(self, tmp_path: Path) -> None:
        """The decoupling, stated as behaviour."""
        stub = _stub(tmp_path, _PREFLIGHT + "exit 2\n")
        r = _run(stub, tmp_path / "halt.json")
        assert r.returncode == BROKEN
        assert "no fresh sentinel" in r.stdout
        assert "NOT reporting a trading halt" in r.stdout

    def test_a_PREEXISTING_sentinel_is_not_this_runs_evidence(self, tmp_path: Path) -> None:
        """A halt from any earlier source must not launder a broken run.

        Content is compared, not mtime: `stat -c %Y` is GNU-only and returned
        nothing on BSD, which reported a REAL halt as BROKEN — found by running
        these scenarios locally before trusting the script.
        """
        halt = tmp_path / "halt.json"
        halt.write_text('{"halted":true,"from":"an earlier incident"}')
        stub = _stub(tmp_path, _PREFLIGHT + "exit 2\n")
        r = _run(stub, halt)
        assert r.returncode == BROKEN

    def test_a_sentinel_REWRITTEN_in_the_same_second_still_counts(self, tmp_path: Path) -> None:
        """Content compare catches what an mtime compare would miss."""
        halt = tmp_path / "halt.json"
        halt.write_text('{"halted":true,"from":"earlier"}')
        stub = _stub(
            tmp_path, _PREFLIGHT + f'echo \'{{"halted":true,"new":1}}\' > "{halt}"\nexit 2\n'
        )
        assert _run(stub, halt).returncode == HALT


class TestTheHealthyBands:
    @pytest.mark.parametrize("code,want", [(0, PASS), (1, WARN)])
    def test_pass_and_warn_pass_through(self, tmp_path: Path, code: int, want: int) -> None:
        stub = _stub(tmp_path, _PREFLIGHT + f"exit {code}\n")
        assert _run(stub, tmp_path / "halt.json").returncode == want

    def test_an_unexpected_code_is_broken_not_silently_ok(self, tmp_path: Path) -> None:
        stub = _stub(tmp_path, _PREFLIGHT + "exit 7\n")
        assert _run(stub, tmp_path / "halt.json").returncode == BROKEN


class TestTheUnitInvokesSomethingThatExists:
    """The assertion that could not exist while this lived in ExecStart."""

    def test_the_unit_calls_the_script(self) -> None:
        unit_path = _REPO / "deploy/systemd-user/sibyl-equities-revalidate.service"
        code = _executable_lines(unit_path)
        assert "equities_revalidate_cycle.sh" in code
        assert "revalidate-equities" not in code, (
            "the nonexistent command must not be INVOKED (naming it in a comment "
            "to explain the incident is fine)"
        )

    def test_the_header_runbook_hands_over_a_command_that_EXISTS(self) -> None:
        """`_executable_lines` strips comments, so nothing watched the runbook.

        The header told the operator to fire it ad-hoc with
        `sibyl revalidate-equities --tag ...` — the nonexistent command this
        whole change is about, handed over as an instruction. Naming it to
        EXPLAIN the incident is fine; a paragraph that INSTRUCTS (one carrying a
        `--tag` invocation) must name the real command, and any paragraph that
        mentions the dead one must disarm it.
        """
        paras = _comment_paragraphs(_unit_text())
        instructing = [para for para in paras if "--tag" in para]
        assert instructing, "the header no longer contains an ad-hoc runbook line"
        for para in instructing:
            assert "sibyl equities revalidate" in para, (
                f"runbook paragraph does not name the real command:\n{para}"
            )
        disclaimers = ("There is no", "does not exist", "never existed", "used to")
        for para in paras:
            if "revalidate-equities" in para:
                assert any(d in para for d in disclaimers), (
                    f"the dead command is mentioned without disarming it:\n{para}"
                )

    def test_the_unit_renders_the_advisory_code_distinctly(self) -> None:
        """Exit 3 must not fall through to `*) error`.

        The runner gained an ADVISORY code; a unit that did not learn it would
        render the most common non-PASS verdict as an unexplained failure.
        """
        unit = _unit_text()
        assert "3) ICON=" in unit, "no Slack branch for the advisory verdict"
        assert "ADVISORY" in unit
        assert "3=HALT-ADVISORY" in unit, "the exit legend must list it"

    def test_the_unit_renders_BROKEN_distinctly_from_HALT(self) -> None:
        unit = (_REPO / "deploy/systemd-user/sibyl-equities-revalidate.service").read_text()
        assert "10)" in unit and "BROKEN" in unit
        assert "NOT a verdict" in unit

    def test_the_script_invokes_a_subcommand_that_EXISTS(self) -> None:
        """Pinned against the CLI, so a rename cannot pass unnoticed again.

        This is the assertion whose absence is the entire incident: the unit
        named a command nobody had ever resolved.
        """
        code = _executable_lines(_SCRIPT)
        assert "equities revalidate" in code
        assert "revalidate-equities" not in code, "the nonexistent name must not be invoked"
        # The command must actually resolve in this checkout.
        from sibyl.cli.equities_revalidate import equities_app

        names = {c.name for c in equities_app.registered_commands}
        assert "revalidate" in names, f"`equities revalidate` is gone; found {names}"


class TestTheBandsCannotHaltAHealthyBook:
    """The null of this control, pinned — it was measured failing.

    On 2026-09-02, run against the real production model with the then-current
    bands, `sibyl equities revalidate --use-existing` returned
    `new_ic=0.047400 verdict=HALT exit_code=2` and WROTE the halt sentinel. The
    thresholds (0.111 / 0.08) were derived from v7's pre-ADR-028 rank IC of
    0.139116; on the corrected basis a healthy model scores 0.047-0.056, i.e.
    below the old HALT band. The gate would have stopped live trading on a
    working book the first time it ran.

    It had never run, because the systemd unit invoked a command that does not
    exist. Repairing that invocation is what made this urgent.
    """

    def test_the_deployed_artifact_does_not_halt(self) -> None:
        from sibyl.cli.equities_revalidate import HALT_THRESHOLD, classify_verdict

        artifact_ic = 0.0474  # v7's corrected rank IC, ADR-028
        verdict, code = classify_verdict(artifact_ic)
        assert verdict != "HALT", (
            f"the production model's own IC ({artifact_ic}) trips HALT at "
            f"{HALT_THRESHOLD} — this control halts a healthy book"
        )
        assert code != 2

    def test_a_healthy_recipe_retrain_passes(self) -> None:
        from sibyl.cli.equities_revalidate import classify_verdict

        # What a retrain of the current recipe scores on the corrected basis.
        assert classify_verdict(0.0563)[0] == "PASS"

    def test_the_old_bands_would_have_halted_both(self) -> None:
        """Pin the defect itself, so its removal is verifiable.

        Both the deployed artifact and a healthy recipe retrain sat below the
        retired HALT threshold of 0.08.
        """
        retired_halt = 0.08
        assert 0.0474 < retired_halt
        assert 0.0563 < retired_halt

    def test_the_thresholds_carry_their_measurement(self) -> None:
        """A threshold whose provenance is unrecorded cannot be rebaselined.

        0.111 and 0.08 were "derived from" 0.139116 and nothing in the module
        said so, which is why ADR-028 invalidated the anchor without anyone
        finding the numbers that depended on it.
        """
        from sibyl.cli.equities_revalidate import (
            HALT_THRESHOLD,
            PASS_THRESHOLD,
            THRESHOLD_BASIS,
        )

        ref = THRESHOLD_BASIS["reference_rank_ic"]
        se = THRESHOLD_BASIS["se_mean"]
        assert PASS_THRESHOLD == pytest.approx(ref + THRESHOLD_BASIS["pass_z"] * se, abs=5e-4)
        assert HALT_THRESHOLD == pytest.approx(ref + THRESHOLD_BASIS["halt_z"] * se, abs=5e-4)
        assert THRESHOLD_BASIS["reference_source"], "the reference must name where it came from"

    def test_the_retired_numbers_are_gone_from_the_bands(self) -> None:
        from sibyl.cli.equities_revalidate import HALT_THRESHOLD, PASS_THRESHOLD

        assert PASS_THRESHOLD != pytest.approx(0.111)
        assert HALT_THRESHOLD != pytest.approx(0.08)


class TestNothingElseStillShowsTheRetiredBands:
    """A threshold shown to the operator is part of the control.

    The bands appeared in three places: the constants, the systemd unit's
    header comment, and the Festina dashboard. Only the constants were changed
    at first — leaving the operator reading `PASS >= 0.111 / HALT < 0.08` on a
    page describing a gate that no longer uses those numbers.
    """

    @pytest.mark.parametrize(
        "rel",
        [
            "src/sibyl/monitoring/static/portal/pages/festina.html",
            "deploy/systemd-user/sibyl-equities-revalidate.service",
        ],
    )
    def test_no_operator_surface_advertises_the_retired_bands(self, rel: str) -> None:
        from sibyl.cli.equities_revalidate import HALT_THRESHOLD, PASS_THRESHOLD

        text = (_REPO / rel).read_text()
        # The retired pair may be NAMED (explaining why it changed) but must not
        # be presented as the live band.
        assert "PASS &ge; 0.111" not in text and "IC>=0.111" not in text
        assert f"{PASS_THRESHOLD}" in text, f"{rel} does not show the live PASS band"
        assert f"{HALT_THRESHOLD}" in text, f"{rel} does not show the live HALT band"

    def test_the_unit_does_not_claim_criteria_the_code_lacks(self) -> None:
        """It advertised `IC>=0.111 ∧ IR>=0.84 ∧ hit>=0.85`.

        `classify_verdict` takes a single argument and has never gated on IR or
        hit rate; they are recorded only. A comment that adds conjuncts the code
        does not implement makes the gate look stricter than it is.
        """
        import inspect

        from sibyl.cli import equities_revalidate as mod

        sig = inspect.signature(mod.classify_verdict)
        assert list(sig.parameters) == ["new_ic"], "verdict is IC-only"
        unit = (_REPO / "deploy/systemd-user/sibyl-equities-revalidate.service").read_text()
        assert "IR>=0.84" not in unit and "hit>=0.85" not in unit


class TestTheUnreadableSentinelPath:
    """A sentinel that cannot be read must not become evidence.

    `halt_existed` was gated on `cp` SUCCEEDING rather than on the file
    existing. A present-but-unreadable sentinel therefore left it 0, and the
    post-run `[[ -f ]]` then read as "nothing before, something now" — a HALT
    reported for a run that wrote nothing. Exactly the false-HALT the script's
    contract forbids, reached from the other side.
    """

    @pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="root reads a 0o000 file, so the unreadable case cannot be staged",
    )
    def test_an_unreadable_preexisting_sentinel_is_BROKEN(self, tmp_path: Path) -> None:
        halt = tmp_path / "halt.json"
        halt.write_text('{"halted":true,"from":"earlier"}')
        halt.chmod(0o000)
        try:
            stub = _stub(tmp_path, _PREFLIGHT + "exit 2\n")
            r = _run(stub, halt)
            assert r.returncode == BROKEN, "unprovable freshness must not read as a verdict"
            assert "unprovable" in r.stdout
        finally:
            halt.chmod(0o600)


class TestHaltIsClassifiedButNotActuated:
    """One retrain draw may not stop the book.

    The bands are z-distances from the mean IC across 50 periods WITHIN one
    training run (SE 0.00424). The scheduled path RETRAINS and reads a single
    fresh headline IC, whose across-draw scatter the repo has already measured
    at sd ~ 0.030-0.041 — 7-10x that SE. Four of the five recorded corrected-
    basis retrains of this same recipe classify HALT under these bands.

    So HALT is still classified and still paged; actuation is off until the
    retrain distribution is calibrated. The 2026-09-02 null that missed this
    used `--use-existing`, which scores the stable ARTIFACT rather than a
    retrain — the right control measured against the wrong distribution.
    """

    def test_actuation_is_off_by_default(self) -> None:
        from sibyl.cli.equities_revalidate import HALT_ACTUATES

        assert HALT_ACTUATES is False, (
            "turning this on requires the retrain-scatter calibration recorded "
            "beside it; four of five recorded draws currently classify HALT"
        )

    def test_a_halt_classification_yields_the_advisory_code(self) -> None:
        from sibyl.cli.equities_revalidate import (
            EXIT_HALT_ADVISORY,
            HALT_THRESHOLD,
            classify_verdict,
        )

        verdict, code = classify_verdict(HALT_THRESHOLD - 0.001)
        assert verdict == "HALT", "the reading must still be reported honestly"
        assert code == EXIT_HALT_ADVISORY, "but it must not claim actuation"

    def test_no_recorded_draw_can_stop_trading(self) -> None:
        """Replay the rule over EVERY recorded draw, from the recorded list.

        The evidence is enumerated in `HALT_ACTUATION_BASIS`, so this iterates
        that list rather than a literal copy of it: adding a draw there without
        re-checking it against the rule is not possible.
        """
        from sibyl.cli.equities_revalidate import (
            EXIT_HALT,
            HALT_ACTUATION_BASIS,
            classify_verdict,
        )

        draws = HALT_ACTUATION_BASIS["recorded_draws"]
        assert len(draws) == HALT_ACTUATION_BASIS["n_draws"] == 5
        for draw in draws:
            _, code = classify_verdict(draw)
            assert code != EXIT_HALT, f"draw {draw} would have stopped live trading"

    def test_four_of_the_five_draws_WOULD_have_halted_if_armed(self) -> None:
        """The null of this control, executable.

        With actuation on, this counts how many ordinary retrains of the current
        recipe would have written the sentinel that stops Festina. The answer is
        four of five — which is why it is off. If a rebaseline ever moves the
        bands, this number moves with it and the claim in the module comment,
        the ADR and the unit header stops being true silently.
        """
        from unittest.mock import patch

        from sibyl.cli.equities_revalidate import (
            EXIT_HALT,
            HALT_ACTUATION_BASIS,
            classify_verdict,
        )

        with patch("sibyl.cli.equities_revalidate.HALT_ACTUATES", True):
            halting = [
                d
                for d in HALT_ACTUATION_BASIS["recorded_draws"]
                if classify_verdict(d)[1] == EXIT_HALT
            ]
        assert len(halting) == HALT_ACTUATION_BASIS["n_draws_below_halt_threshold"] == 4, (
            f"recorded claim is 4 of 5; the bands now halt {len(halting)}"
        )
        # The one survivor is the gate bar itself — the largest of the five.
        assert max(HALT_ACTUATION_BASIS["recorded_draws"]) not in halting

    def test_the_actuation_evidence_cites_a_source_that_says_so(self) -> None:
        """A recorded number whose source does not contain it is not evidence."""
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS

        src = _REPO / HALT_ACTUATION_BASIS["source"].split(" §")[0]
        assert src.exists(), f"cited source is missing: {src}"
        text = src.read_text()
        for draw in HALT_ACTUATION_BASIS["recorded_draws"]:
            assert f"{abs(draw):.4f}" in text, f"draw {draw} is not in {src.name}"
        assert "0.030" in text and "0.041" in text, "the across-draw sd is not in the source"
        assert HALT_ACTUATION_BASIS["across_draw_sd_low"] == 0.030
        assert HALT_ACTUATION_BASIS["across_draw_sd_high"] == 0.041
        # And the scale mismatch that disarms the band, stated as arithmetic.
        se = HALT_ACTUATION_BASIS["band_se"]
        assert HALT_ACTUATION_BASIS["across_draw_sd_low"] / se > 7.0
        assert HALT_ACTUATION_BASIS["rearm_requires"], "no re-arm condition recorded"

    def test_no_surface_states_the_withdrawn_p_value_as_fact(self) -> None:
        """`p ~ 3e-5` was a tail probability for the WRONG distribution.

        It described a 4-SE deviation of the WITHIN-run mean; the gate classifies
        a BETWEEN-run retrain draw. The number may be named where it is
        withdrawn, but must not annotate the constant or the ADR's band table.
        """
        mod = (_REPO / "src/sibyl/cli/equities_revalidate.py").read_text()
        const = [ln for ln in mod.splitlines() if ln.startswith("HALT_THRESHOLD")]
        assert const, "HALT_THRESHOLD is gone"
        assert "3e-5" not in const[0], "the constant still carries the withdrawn p-value"

        adr = (_REPO / "docs/adr/002-festina-operating-discipline.md").read_text()
        row = [ln for ln in adr.splitlines() if ln.startswith("| HALT")]
        assert row, "the ADR band table lost its HALT row"
        assert "3e-5" not in row[0], "the ADR band table still carries it"

        for name, text in (("module", mod), ("ADR", adr)):
            if "3e-5" in text:
                assert "withdrawn" in text or "NO P-VALUE" in text or "No p-value" in text, (
                    f"{name} names the p-value without withdrawing it"
                )

    def test_the_advisory_code_expects_no_sentinel(self, tmp_path: Path) -> None:
        """The runner must not demand corroboration for a non-actuating verdict."""
        stub = _stub(tmp_path, _PREFLIGHT + "exit 3\n")
        r = _run(stub, tmp_path / "halt.json")
        assert r.returncode == 3
        assert "not actuated" in r.stdout


class TestTheUnitParses:
    """The unit had a stray closing quote — it would not have run at all.

    This PR exists because the unit never successfully invoked anything; a
    substring grep for the script name cannot catch a quoting error, so the
    ExecStart payload is extracted and syntax-checked as the shell it is.
    """

    def test_the_execstart_payload_is_valid_bash(self) -> None:
        unit = _unit_text()
        m = re.search(r"^ExecStart=/bin/bash -c '(.*?)^'$", unit, re.S | re.M)
        assert m, "could not extract a single-quoted ExecStart payload"
        payload = m.group(1).replace("\\\n", "\n").replace("%%", "%")
        r = subprocess.run(["bash", "-n", "-c", payload], capture_output=True, text=True)
        assert r.returncode == 0, f"ExecStart payload is not valid bash: {r.stderr}"

    def test_every_line_is_something_systemd_can_parse(self) -> None:
        """The general form of the bug, not the literal string it took.

        The stray `'` was a line in `[Service]` that is not a directive, a
        comment, a section header or a continuation. Asserting the absence of
        one exact byte sequence would go green against the next variant, and
        counting quotes INSIDE the ExecStart block would still return two.
        """
        assert _stray_unit_lines(_unit_text()) == []

    def test_that_check_actually_REJECTS_the_bug_it_was_written_for(self) -> None:
        """Null test — reinstate the defect and confirm the checker reddens.

        Without this the assertion above could be vacuous: a checker that
        accepts everything also accepts the current file.
        """
        unit = _unit_text()
        broken = unit.replace("  exit $EXIT \\\n'\n", "  exit $EXIT \\\n'\n'\n")
        assert broken != unit, "failed to reproduce the doubled quote"
        assert _stray_unit_lines(broken) == ["'"]

    def test_the_execstart_block_quotes_are_balanced(self) -> None:
        """The other half of the check: the `-c` argument must actually close."""
        block: list[str] = []
        continuing = False
        for raw in _unit_text().splitlines():
            if raw.startswith("ExecStart="):
                block.append(raw)
                continuing = raw.rstrip().endswith("\\")
            elif continuing:
                block.append(raw)
                continuing = raw.rstrip().endswith("\\")
        joined = "\n".join(block)
        assert joined, "no ExecStart block found"
        assert joined.count("'") % 2 == 0, f"unbalanced single quotes:\n{joined}"


class TestTheCliHelpIsAnOperatorSurfaceToo:
    """`--help` is what an operator reads before running it by hand.

    The band list lives in `revalidate_cmd`'s docstring, which Typer renders
    verbatim. Updating the constants, the unit and the dashboard still left
    `--help` advertising `PASS >= 0.111 / HALT < 0.08` — a fourth copy, and the
    one closest to the person about to type the command.
    """

    def test_help_shows_the_live_bands(self) -> None:
        """Read the docstring Typer renders, not a subprocess.

        Invoking the CLI as a module is environment-dependent; the rendered help
        IS this docstring, so asserting on it tests the same surface without
        depending on how the entrypoint is reachable.
        """
        from sibyl.cli.equities_revalidate import (
            HALT_THRESHOLD,
            PASS_THRESHOLD,
            revalidate_cmd,
        )

        doc = revalidate_cmd.__doc__ or ""
        assert str(PASS_THRESHOLD) in doc, "help must show the live PASS band"
        assert str(HALT_THRESHOLD) in doc, "help must show the live HALT band"

    def test_help_says_halt_is_not_actuated(self) -> None:
        from sibyl.cli.equities_revalidate import revalidate_cmd

        doc = revalidate_cmd.__doc__ or ""
        assert "ADVISORY" in doc or "not actuated" in doc.lower(), (
            "the help must not imply a HALT stops trading while HALT_ACTUATES is off"
        )
        assert "0.111" not in doc.split("retired")[0], "the live band list must not show 0.111"
