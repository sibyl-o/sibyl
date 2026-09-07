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
import statistics
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]


def _unescaped(body: str) -> list[str]:
    """Systemd escapes: `%%` for a literal percent, `$$` for a literal dollar.

    Strip the valid pairs, THEN look — a lookaround-based check mis-handles odd
    runs like `%%%s`. Only SHELL-SPECIAL `$` is flagged; plain `$VAR` is a real
    systemd feature and banning it would be a false positive.
    """
    bad = []
    if "%" in body.replace("%%", ""):
        bad.append("unescaped %")
    if re.search(r"\$[?!#*@0-9-]", body.replace("$$", "")):
        bad.append("shell-special $")
    return bad


#: Directives whose VALUE is a payload systemd rewrites before handing it to a
#: process or an environment: the shell-in-ExecStart bug class. A unit-reference
#: directive such as `OnFailure=sibyl-alert@%N.service` uses a specifier ON
#: PURPOSE — `%N` IS the feature — so it is outside the rule, not an exception
#: to it.
_PAYLOAD_DIRECTIVE = re.compile(r"^(Exec[A-Za-z]*|Environment[A-Za-z]*)=")


def _unescaped_line(text: str) -> list[str]:
    out = []
    for ln in text.splitlines():
        if _PAYLOAD_DIRECTIVE.match(ln):
            out += [f"{r} : {ln}" for r in _unescaped(ln.split("=", 1)[1])]
    return out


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


def _run(
    stub: Path, halt_file: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    env = {**os.environ, "SIBYL_BIN": str(stub), "SIBYL_HALT_FILE": str(halt_file)}
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(_SCRIPT), "testtag"], capture_output=True, text=True, env=env
    )


def _fake_curl(tmp_path: Path, body: str) -> dict[str, str]:
    """A `curl` on PATH that plays the webhook; returns the env that selects it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text("#!/usr/bin/env bash\n" + body)
    curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "SLACK_WEBHOOK_URL": "https://hooks.slack.invalid/T0/B0/x",
    }


#: Number words the static prose uses for the draw count, decoded rather than
#: rewritten — the guard reads the sentence as the operator does.
_NUMBER_WORDS = "zero one two three four five six seven eight nine ten eleven twelve".split()
_NUM = "|".join([*_NUMBER_WORDS, r"\d+"])


def _num(token: str) -> int:
    return int(token) if token.isdigit() else _NUMBER_WORDS.index(token.lower())


#: Answers `--help` (so preflight passes) and then does what the test needs.
_PREFLIGHT = '[[ "$3" == "--help" ]] && exit 0\n'


def _signed_in(text: str, draw: float) -> bool:
    """Does `text` contain `draw` WITH ITS SIGN?

    `f"{abs(draw):.4f}" in text` — the retired form — cannot tell `+0.0503` from
    `-0.0503`, and the sign is the entire content of these draws: it is what puts
    every one of them below the HALT band. Markdown writes the minus as U+2212,
    so both dashes count; a positive draw must NOT be preceded by either.
    """
    digits = re.escape(f"{abs(draw):.4f}")
    pattern = rf"[-\u2212]{digits}" if draw < 0 else rf"(?<![-\u2212]){digits}"
    return re.search(pattern, text) is not None


#: The re-arm condition this round replaced — kept as the null test's input.
_RETIRED_REARM_CONDITION = (
    "K repeated fits of the recipe on ONE frozen store (separating seed scatter "
    "from store drift), recorded here, with the band re-derived on that sd"
)


def _rearm_condition_failures(text: str) -> list[str]:
    """What is missing from a re-arm condition that lets the shortcut satisfy it.

    A re-arm condition is executable prose: someone will run it verbatim. So it
    must (a) name a statistic whose denominator the measurement it prescribes
    actually IS, and (b) say out loud that a frozen-store sd alone is not that
    denominator for the band as gated today. Anything less and "K fits on one
    frozen store" reads as sufficient — which is how this defect got written.
    """
    lowered = text.lower()
    missing: list[str] = []

    # Route (A): the paired statistic, whose noise the frozen-store sd IS.
    if "paired" not in lowered:
        missing.append("does not name the PAIRED statistic (route A)")
    if "incumbent" not in lowered:
        missing.append("does not name the incumbent term the paired delta needs")

    # Route (B): operational draws, whose sd the absolute band needs.
    if "operational" not in lowered:
        missing.append("does not name the OPERATIONAL-draw route (route B)")
    if "recorded_draws" not in text:
        missing.append("does not point at recorded_draws, where operational draws accrue")

    # And the disqualifier, without which both routes are decoration.
    if "frozen" not in lowered:
        missing.append("does not mention the frozen store at all")
    else:
        disqualifiers = (
            "alone satisfies neither",
            "never substituted",
            "never be substituted",
            "too tight",
            "not for this absolute one",
        )
        if not any(d in lowered for d in disqualifiers):
            missing.append(
                "mentions the frozen store without disqualifying it as the sole measurement"
            )

    # A number, not a variable name.
    if not re.search(r"K\s*=\s*\d+", text):
        missing.append("states K as a letter, not a number")

    return missing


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
        script = _SCRIPT.read_text()
        assert '"$EXIT_HALT_ADVISORY") icon=' in script, "no Slack branch for the advisory verdict"
        assert "ADVISORY" in script
        assert "3=HALT-ADVISORY" in script, "the exit legend must list it"

    def test_the_unit_renders_BROKEN_distinctly_from_HALT(self) -> None:
        script = _SCRIPT.read_text()
        assert '"$EXIT_BROKEN")' in script and "BROKEN" in script
        assert "NOT a verdict" in script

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

    def test_the_deployed_artifact_classifies_HALT_and_actuates_NOTHING(self) -> None:
        """The defect is pinned as PRESENT, because it is.

        This test used to assert `verdict != "HALT"` — i.e. that restating the
        bands had fixed it. The restatement was withdrawn (it was ungoverned and
        independently mis-scaled), so the retired bands are live again and v7's
        own corrected IC still classifies HALT. That is not a regression; it is
        the acknowledged state, and the containment is HALT_AUTHORITY rather
        than the band. What must stay true is that the classification actuates
        nothing: the advisory code, never the code that writes the sentinel.
        """
        from sibyl.cli.equities_revalidate import (
            EXIT_HALT,
            EXIT_HALT_ADVISORY,
            HALT_AUTHORITY,
            classify_verdict,
        )

        verdict, code = classify_verdict(0.0474)  # v7's corrected rank IC, ADR-028
        assert verdict == "HALT"
        assert HALT_AUTHORITY is False
        assert code == EXIT_HALT_ADVISORY
        assert code != EXIT_HALT, "a disarmed band must never emit the actuating code"

    def test_a_healthy_recipe_retrain_ALSO_classifies_HALT(self) -> None:
        """0.0563 is what a retrain of the current recipe scores on the corrected
        basis, and it too lands below the retired 0.08. Both ends of the healthy
        range classify HALT, which is the whole argument for the disarm."""
        from sibyl.cli.equities_revalidate import EXIT_HALT_ADVISORY, classify_verdict

        assert classify_verdict(0.0563) == ("HALT", EXIT_HALT_ADVISORY)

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

        # The live bands are NOT derived from the recorded reference, and the
        # dict has to say that in a field rather than leave a reader to infer it
        # from two numbers that happen not to line up.
        assert THRESHOLD_BASIS["live_bands_are_derived_from_this"] is False
        assert THRESHOLD_BASIS["live_pass_threshold"] == PASS_THRESHOLD
        assert THRESHOLD_BASIS["live_halt_threshold"] == HALT_THRESHOLD
        assert "RETIRED" in THRESHOLD_BASIS["live_band_basis"].upper()
        assert THRESHOLD_BASIS["reference_source"], "the reference must name where it came from"
        # The corrected measurement is still recorded so VS-20 need not re-derive
        # it — but spending it on a threshold requires governance, stated here.
        assert THRESHOLD_BASIS["reference_rank_ic"]
        assert THRESHOLD_BASIS["se_mean"]
        assert "VS-20" in THRESHOLD_BASIS["restatement_requires"]

    def test_the_bands_are_STILL_the_retired_pair_and_the_module_says_so(self) -> None:
        """The inverse of what this once asserted, and deliberately.

        A restatement needs TODOS VS-20 plus an operator-signed pre-registration
        ID. Until then the honest state is a visibly retired band that classifies
        everything HALT, not a plausible-looking one that greens on its own
        anchor. This pins BOTH halves: the values, and the module admitting it.
        """
        import sibyl.cli.equities_revalidate as mod

        assert mod.PASS_THRESHOLD == pytest.approx(0.111)
        assert mod.HALT_THRESHOLD == pytest.approx(0.08)
        src = Path(mod.__file__).read_text()
        assert "RETIRED BASIS" in src, "the bands must be labelled retired at the constant"
        assert "WITHDRAWN" in src, "the withdrawn restatement must stay on the record"


class TestEveryOperatorSurfaceCarriesTheSameCaveat:
    """A threshold shown to the operator is part of the control.

    The bands appear in three places: the constants, the systemd unit's header
    comment, and the Festina dashboard. They drifted once already — the
    constants were restated while the unit and the dashboard still advertised
    the old pair — so all three are pinned together. With the restatement
    withdrawn the requirement inverted: each surface must show the live band
    AND label it retired-basis, because the number alone reads as a verdict.
    """

    @pytest.mark.parametrize(
        "rel",
        [
            "src/sibyl/monitoring/static/portal/pages/festina.html",
            "deploy/systemd-user/sibyl-equities-revalidate.service",
        ],
    )
    def test_every_operator_surface_shows_the_live_band_AND_marks_it_retired(
        self, rel: str
    ) -> None:
        """Retired and live are the SAME pair now, so the test changes shape.

        This used to assert the retired numbers were absent and the restated
        ones present. The restatement was withdrawn, so 0.111/0.08 are live
        again — and a surface showing them without saying they are retired-basis
        would tell an operator that a HALT means decay. It means uncalibrated.
        Both halves are required: the number, and the disclaimer next to it.
        """
        from sibyl.cli.equities_revalidate import HALT_THRESHOLD, PASS_THRESHOLD

        text = (_REPO / rel).read_text()
        assert f"{PASS_THRESHOLD}" in text, f"{rel} does not show the live PASS band"
        assert f"{HALT_THRESHOLD}" in text, f"{rel} does not show the live HALT band"
        assert "RETIRED BASIS" in text.upper(), (
            f"{rel} shows the band without saying it is retired-basis — an "
            "operator reading it would take a HALT for decay"
        )
        assert "VS-20" in text, f"{rel} does not point at what would replace it"

    def test_the_festina_chart_draws_the_threshold_the_alert_pages_on(self) -> None:
        """The composite-IC chart and `festina_ic_alert.sh` render the SAME
        series; drawing a line no alert honors makes the chart lie about where
        attention will be summoned.

        The chart hardcoded the retired-basis ADR-002 0.08 while the alert was
        recalibrated to a collapse-only interim of -0.02 (panel F20, 2026-09-02)
        — one knob, two numbers. Pin them together.
        """
        import re

        alert = (_REPO / "scripts/festina_ic_alert.sh").read_text()
        m = re.search(r'THRESHOLD="\$\{FESTINA_IC_ALERT_THRESHOLD:-(-?[0-9.]+)\}"', alert)
        assert m, "could not read the alert's default threshold"
        default = float(m.group(1))

        html = (_REPO / "src/sibyl/monitoring/static/portal/pages/festina.html").read_text()
        drawn = re.search(r"threshold: \{ value: (-?[0-9.]+),", html)
        assert drawn, "the composite-IC chart no longer declares a threshold line"
        assert float(drawn.group(1)) == pytest.approx(default), (
            "the chart's threshold line and the weekly alert's default disagree"
        )
        assert 'label: "ADR-002 trigger 0.08"' not in html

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

    The withdrawn restatement was z-distances from the mean IC across 50
    periods WITHIN one training run (SE 0.00424 = 0.0563 / 1.88 / sqrt(50)). The
    scheduled path RETRAINS and reads a single fresh headline IC, whose
    across-draw scatter the module computes from the recorded operational draws
    (sample sd 0.0369 over five weeklies as of 2026-09-05 — ~8.7x that SE).
    EVERY recorded corrected-basis retrain of this same recipe classifies HALT
    under the live retired bands; the count is derived, not stored.

    So HALT is still classified and still paged; actuation is off until the
    retrain distribution is calibrated. The 2026-09-02 null that missed this
    used `--use-existing`, which scores the stable ARTIFACT rather than a
    retrain — the right control measured against the wrong distribution.
    """

    def test_actuation_is_off_by_default(self) -> None:
        from sibyl.cli.equities_revalidate import HALT_AUTHORITY

        assert HALT_AUTHORITY is False, (
            "turning this on requires the retrain-scatter calibration recorded "
            "beside it; every recorded operational draw currently classifies HALT"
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

    def test_every_recorded_draw_classifies_to_its_SPECIFIC_expected_code(self) -> None:
        """Replay the rule over EVERY recorded draw, pinning the exact outcome.

        Renamed from `test_no_recorded_draw_can_stop_trading`, which asserted
        only `code != EXIT_HALT` — and with HALT_AUTHORITY False, `classify_verdict`
        cannot return EXIT_HALT for ANY input, so that assertion would have held
        with the draws replaced by zeros, by NaNs, or by the empty list. It
        exercised the flag, not the draws.

        The expected pair per draw is stated outright: all five weekly retrains
        land in the HALT band and get the ADVISORY code, against the retired
        bands that are deliberately still live. That is the claim the module
        comment, the ADR and the unit header all make, and it is the claim under
        test — so if a restatement ever moves the bands, this reddens.
        """
        from sibyl.cli.equities_revalidate import (
            EXIT_HALT,
            EXIT_HALT_ADVISORY,
            EXIT_PASS,
            HALT_ACTUATION_BASIS,
            PASS_THRESHOLD,
            classify_verdict,
        )

        # NO `gate_bar` ENTRY. It was the reference the bands are measured from,
        # so its PASS was arithmetic rather than evidence; it now lives in
        # THRESHOLD_BASIS alone. Every remaining draw is an operational retrain.
        expected = {
            "2026-08-08": ("HALT", EXIT_HALT_ADVISORY),
            "2026-08-15": ("HALT", EXIT_HALT_ADVISORY),
            "2026-08-22": ("HALT", EXIT_HALT_ADVISORY),
            "2026-08-29": ("HALT", EXIT_HALT_ADVISORY),
        }
        # EVERY operational draw, source-vouched or not — `n_draws` counts the
        # union, so a test that walked only `recorded_draws` would leave the
        # newest draw unclassified by the very replay that exists to classify
        # every one of them.
        draws = HALT_ACTUATION_BASIS["all_operational_draws"]
        labels = [
            *HALT_ACTUATION_BASIS["draw_labels"],
            *(d["label"] for d in HALT_ACTUATION_BASIS["draws_after_source"]),
        ]
        expected["2026-09-05"] = ("HALT", EXIT_HALT_ADVISORY)
        assert len(draws) == len(labels) == HALT_ACTUATION_BASIS["n_draws"] == 5
        assert set(labels) == set(expected), "a draw was added or renamed without an expectation"

        for draw, label in zip(draws, labels, strict=True):
            verdict, code = classify_verdict(draw)
            assert (verdict, code) == expected[label], (
                f"draw {label}={draw} classified {verdict}/{code}, expected {expected[label]}"
            )
            # The original claim, kept — but no longer the only one.
            assert code != EXIT_HALT, f"draw {draw} would have stopped live trading"

        # NON-VACUITY, restated for a band that halts everything.
        #
        # It used to be "exactly one draw PASSes, and it is the maximum" — which
        # only worked while the anchor was in the list. With every recorded draw
        # below the band, "they all HALT" would also be satisfied by a rule that
        # returned HALT unconditionally, so the discrimination is pinned
        # directly: a value above the live PASS band must still PASS, and the
        # draws must be distinct observations rather than a repeated constant.
        assert classify_verdict(PASS_THRESHOLD + 0.01)[1] == EXIT_PASS
        assert classify_verdict(PASS_THRESHOLD)[1] == EXIT_PASS
        assert len(set(draws)) == len(draws), "the draws are not distinct observations"

    def test_the_recorded_flag_and_the_live_flag_are_the_same_decision(self) -> None:
        """`HALT_ACTUATION_BASIS["actuates"]` is a CLAIM about `HALT_AUTHORITY`.

        Nothing tied them. Flipping the flag without editing the evidence block
        would leave the record asserting the opposite of the running behaviour —
        and the record is what the ADR, the unit header and this suite all cite.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS, HALT_AUTHORITY

        assert HALT_ACTUATION_BASIS["actuates"] is HALT_AUTHORITY

    def test_the_band_SE_in_the_evidence_is_the_band_SE_in_the_derivation(self) -> None:
        """`band_se` argues about the bands, so it must BE the bands' SE.

        It was a retyped 0.00424 sitting next to `THRESHOLD_BASIS["se_mean"]`
        with nothing asserting they agreed; a rebaseline editing one would leave
        the disarm argument reasoning from a number the gate no longer uses. The
        module now aliases it, and this pins the alias.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS, THRESHOLD_BASIS

        assert HALT_ACTUATION_BASIS["band_se"] == THRESHOLD_BASIS["se_mean"]
        # And the 7-10x claim is arithmetic over THAT number, not a coincidence.
        assert HALT_ACTUATION_BASIS["across_draw_sd"] / THRESHOLD_BASIS["se_mean"] > 7.0

    def test_EVERY_operational_draw_WOULD_have_halted_if_armed(self) -> None:
        """The null of this control, executable.

        With actuation on, this counts how many ordinary retrains of the current
        recipe would have written the sentinel that stops Festina. The answer is
        five of five — which is why it is off. The module DERIVES that count
        (`n_draws_classified_halt`) and every operator-facing string that quotes
        it is an f-string over the same data, so if a rebaseline ever moves the
        bands, this number moves with it and this test — not a stale sentence in
        the module comment, the ADR or the unit header — is what reddens.
        """
        from unittest.mock import patch

        from sibyl.cli.equities_revalidate import (
            EXIT_HALT,
            HALT_ACTUATION_BASIS,
            classify_verdict,
        )

        with patch("sibyl.cli.equities_revalidate.HALT_AUTHORITY", True):
            halting = [
                d
                for d in HALT_ACTUATION_BASIS["all_operational_draws"]
                if classify_verdict(d)[1] == EXIT_HALT
            ]
        assert len(halting) == HALT_ACTUATION_BASIS["n_draws_classified_halt"] == 5, (
            f"recorded claim is 5 of 5; the bands now halt {len(halting)}"
        )
        # EVERY draw, not "four of five". The fifth entry used to be 0.0563 —
        # the reference a restated band is measured FROM, which clears any
        # `reference - k*SE` band by construction and was also the maximum of
        # the set. Scoring a calibration point against its own calibration is
        # not evidence; dropping it makes the claim stronger, and this pins that
        # it stays dropped. (The fifth entry NOW is the 2026-09-05 weekly, an
        # operational draw harvested after the cited source was filed.)
        assert 0.0563 not in HALT_ACTUATION_BASIS["recorded_draws"], (
            "the band's own anchor is back in the sample used to judge the band"
        )
        assert len(halting) == len(HALT_ACTUATION_BASIS["all_operational_draws"])

    def test_the_static_prose_quotes_the_count_the_module_derives(self) -> None:
        """The unit header and the ADR are plain text, not f-strings.

        The page and `--help` are formatted from `HALT_ACTUATION_BASIS` and
        cannot drift; "five of five" in the unit and "Every one of the five" in
        the ADR are typed, so the day a sixth weekly is appended they keep saying
        five while the module says 6 of 6 (round 3: OpenAI, Grok, DeepSeek).
        Every "N of N" the unit states, its "n=N as of" re-arm count, and the
        ADR's two counts are decoded and compared with the derived pair. TODOS
        is not pinned: it carries no "N of N" sentence, only an `(n=5)` beside a
        figure `test_se_mean_is_derived_from_the_reference_it_describes` already
        reproduces.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS

        n_halt, n_draws = (
            HALT_ACTUATION_BASIS["n_draws_classified_halt"],
            HALT_ACTUATION_BASIS["n_draws"],
        )
        # Whitespace-tolerant on purpose (round-4 panel): prose reflows across
        # `# ` continuation lines and spacing around `=` must not read as drift;
        # only the NUMBERS are pinned.
        ws = r"[\s#]*"  # any run of spaces/newlines/`# ` comment leaders
        unit = _unit_text()
        claims = re.findall(rf"\b({_NUM}){ws}of{ws}({_NUM})\b", unit)
        assert claims, "the unit header no longer states the count at all"
        for halt, total in claims:
            assert (_num(halt), _num(total)) == (n_halt, n_draws), (
                f"unit header says '{halt} of {total}'; the module derives {n_halt} of {n_draws}"
            )
        rearm_n = re.findall(rf"\(n\s*=\s*(\d+){ws}as{ws}of{ws}\d{{4}}-\d{{2}}-\d{{2}}", unit)
        assert rearm_n, "the unit's re-arm passage no longer states its n"
        assert all(int(n) == n_draws for n in rearm_n), f"unit re-arm n={rearm_n}, live {n_draws}"

        adr = (_REPO / "docs/adr/002-festina-operating-discipline.md").read_text()
        every = re.search(rf"Every\s+one\s+of\s+the\s+({_NUM})\s+classifies\s+HALT", adr)
        assert every, "the ADR no longer states that every recorded draw classifies HALT"
        assert _num(every.group(1)) == n_draws == n_halt, (
            f"ADR says every one of {every.group(1)}; the module derives {n_halt} of {n_draws}"
        )
        adr_n = re.findall(r"\(n\s*=\s*(\d+)\s*,\s*ddof\s*=\s*1", adr) + re.findall(
            r"n\s*=\s*(\d+)\s+as\s+of\s+\d{4}-\d{2}-\d{2}", adr
        )
        assert len(adr_n) >= 2, "the ADR lost its sd n or its re-arm n"
        assert all(int(n) == n_draws for n in adr_n), f"ADR n={adr_n}, live {n_draws}"

    def test_the_actuation_evidence_cites_a_source_that_says_so(self) -> None:
        """A recorded number whose source does not contain it is not evidence.

        SIGNED. The check was `f"{abs(draw):.4f}" in text`, so a source saying
        `+0.0503` would have satisfied a recorded `-0.0503` — and the sign is the
        whole content of these draws: it is what puts every one of them below
        the band. `_signed_in` requires the minus (ASCII or U+2212) for a
        negative draw and forbids one for a positive draw.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS

        src = _REPO / HALT_ACTUATION_BASIS["source"].split(" §")[0]
        assert src.exists(), f"cited source is missing: {src}"
        text = src.read_text()
        for draw in HALT_ACTUATION_BASIS["recorded_draws"]:
            assert _signed_in(text, draw), (
                f"draw {draw} does not appear in {src.name} WITH ITS SIGN"
            )
        assert "0.030" in text and "0.041" in text, "the across-draw sd is not in the source"
        # ONE ESTIMATOR, AND IT IS RECOMPUTED HERE FROM THE DRAWS THEMSELVES.
        # The pair (0.030, 0.041) that used to be stored mixed conventions at
        # each end — population sd of four weeklies against sample sd of five
        # INCLUDING the anchor — which is the widest of the four available
        # combinations. The dict now stores one sample sd, and it must agree
        # with the list it claims to describe.
        assert HALT_ACTUATION_BASIS["sd_convention"].startswith("sample")
        # OVER EVERY OPERATIONAL DRAW, not just the source-vouched subset. A
        # first cut computed this from `recorded_draws` alone, so the 2026-09-05
        # weekly — split out to preserve the source guarantee — was silently
        # absent from the module's own dispersion. This pins the union.
        assert HALT_ACTUATION_BASIS["all_operational_draws"] == [
            *HALT_ACTUATION_BASIS["recorded_draws"],
            *(d["rank_ic"] for d in HALT_ACTUATION_BASIS["draws_after_source"]),
        ]
        assert HALT_ACTUATION_BASIS["across_draw_sd"] == pytest.approx(
            statistics.stdev(HALT_ACTUATION_BASIS["all_operational_draws"]), abs=5e-5
        )
        assert HALT_ACTUATION_BASIS["n_draws"] == len(HALT_ACTUATION_BASIS["all_operational_draws"])
        assert HALT_ACTUATION_BASIS["frozen_store_seed_sd"] == pytest.approx(
            statistics.stdev(HALT_ACTUATION_BASIS["frozen_store_seed_draws"]), abs=5e-5
        )
        # And the scale mismatch that disarms the band, stated as arithmetic.
        se = HALT_ACTUATION_BASIS["band_se"]
        assert HALT_ACTUATION_BASIS["across_draw_sd"] / se > 7.0
        assert HALT_ACTUATION_BASIS["rearm_requires"], "no re-arm condition recorded"

    def test_that_citation_check_actually_REJECTS_a_flipped_sign(self) -> None:
        """Null test — flip a sign in the source and confirm the checker reddens.

        The old `abs()` form passes this; the signed form must not.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS

        src = _REPO / HALT_ACTUATION_BASIS["source"].split(" §")[0]
        text = src.read_text()
        negative = [d for d in HALT_ACTUATION_BASIS["recorded_draws"] if d < 0]
        assert negative, "no negative draw left to test the sign check with"
        for draw in negative:
            digits = f"{abs(draw):.4f}"
            flipped = re.sub(rf"[-\u2212]{re.escape(digits)}", f"+{digits}", text)
            assert flipped != text, f"failed to flip the sign of {draw}"
            assert not _signed_in(flipped, draw), (
                f"a source saying +{digits} satisfied a recorded {draw}"
            )
            # ...and the retired abs() form would have accepted it.
            assert digits in flipped

    # -- TASK 1: the re-arm condition must forbid its own shortcut --------------

    def test_the_rearm_condition_cannot_be_satisfied_by_a_frozen_store_alone(self) -> None:
        """The finding that opened this round, pinned as a checker.

        The previous condition read "K repeated fits of the recipe on ONE frozen
        store (separating seed scatter from store drift), recorded here, with the
        band re-derived on that sd." A future operator executes a string like
        that verbatim — and a frozen store measures SEED SCATTER, which is a
        strictly smaller dispersion than the one this band's statistic actually
        samples (seed scatter PLUS store drift, a new data end-date, Boruta
        reselection, early stopping). Re-deriving a 4-sigma single-draw band on
        it re-arms the band too tight: the fictional-bar failure, one calibration
        later, in the direction opposite the one this module just fixed.

        Nothing constrained it: `test_the_actuation_evidence_cites_a_source_that_says_so`
        only asserted the string was non-empty. So the condition is now checked
        for the two things that make it executable without recreating the bug —
        it names which sd belongs to which statistic, and it disqualifies the
        frozen-store-only route by name.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS

        failures = _rearm_condition_failures(HALT_ACTUATION_BASIS["rearm_requires"])
        assert failures == [], f"the re-arm condition is under-specified: {failures}"

    def test_that_checker_REJECTS_the_condition_it_REPLACED(self) -> None:
        """Null test — a checker that accepts everything also accepts the fix.

        The retired wording is the exact defect. It must fail, and it must fail
        specifically on the frozen-store clause, not merely on some incidental
        missing word.
        """
        failures = _rearm_condition_failures(_RETIRED_REARM_CONDITION)
        assert failures, "the checker accepts the very string it was written to forbid"
        assert any("frozen" in f for f in failures), f"rejected for the wrong reason: {failures}"
        assert any("paired" in f or "operational" in f for f in failures)

    def test_the_rearm_condition_states_a_NUMBER_for_K(self) -> None:
        """ "K repeated fits" is not an instruction; it is a variable name.

        The letter K left the sample size to whoever ran it, and an sd estimated
        on too few fits is exactly how a band gets re-derived on noise.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS

        k = HALT_ACTUATION_BASIS["rearm_k"]
        assert isinstance(k, int) and k >= 8, "K must be a number, and >= 8 to mean anything"
        assert f"K={k}" in HALT_ACTUATION_BASIS["rearm_requires"], (
            "the pinned K and the prose K disagree"
        )
        assert HALT_ACTUATION_BASIS["rearm_k_basis"], "K is stated without its derivation"

    def test_each_dispersion_is_mapped_to_the_statistic_it_denominates(self) -> None:
        """The defect in one line: a denominator attached to the wrong numerator.

        Three dispersions are in play and only one of them belongs to the band as
        it is gated today. The map makes that explicit so the next reader does
        not have to re-derive it from prose.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS

        mapping = HALT_ACTUATION_BASIS["sd_to_statistic"]
        assert set(mapping) == {
            "within_run_se",
            "frozen_store_seed_sd",
            "operational_across_draw_sd",
        }
        # The one that governs TODAY's gated statistic.
        assert "headline" in mapping["operational_across_draw_sd"].lower()
        # The frozen-store number is admissible only for the PAIRED statistic.
        assert "paired" in mapping["frozen_store_seed_sd"].lower()
        # And the current scale is labelled as the wrong one.
        assert "wrong" in mapping["within_run_se"].lower()

    @pytest.mark.parametrize(
        "rel, needle",
        [
            ("docs/adr/002-festina-operating-discipline.md", "What re-arms it"),
            ("deploy/systemd-user/sibyl-equities-revalidate.service", "WHAT RE-ARMS IT"),
        ],
    )
    def test_the_other_two_copies_carry_the_same_disqualifier(self, rel: str, needle: str) -> None:
        """Three surfaces state this condition; all three must forbid the shortcut.

        The constants are the source of truth, but the ADR is what a reviewer
        reads and the unit header is what an operator reads at 3am. A repaired
        constant beside two copies still recommending the frozen-store route is
        the same failure the retired 0.111/0.08 bands had across four surfaces.
        """
        text = (_REPO / rel).read_text()
        assert needle in text, f"{rel} lost its re-arm passage"
        lowered = text.lower()
        assert "frozen" in lowered
        assert "paired" in lowered, f"{rel} does not offer the paired route"
        assert "operational" in lowered, f"{rel} does not offer the operational-draw route"
        assert "K = 30" in text or "K=30" in text, f"{rel} does not state the numeric K"
        assert "too tight" in lowered, (
            f"{rel} mentions the frozen store without saying what it gets wrong"
        )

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


class TestTheAdvisoryVerdictVerifiesTheStateItDescribes:
    """Exit 3 verified NOTHING about the sentinel, and the unit asserted a fact.

    Not demanding a FRESH sentinel is correct — actuation is off by design, so
    requiring corroboration would invert the check. But the branch also never
    looked at the sentinel at all, while the unit rendered exit 3 as
    "HALT ADVISORY (classified, NOT actuated - no sentinel, trading continues)".
    If a halt file existed from any other source, or appeared mid-run, that
    message was false: the operator was told trading continues while Festina was
    stopped.

    The advisory branch makes one narrow, checkable claim — THIS RUN wrote
    nothing and left the executor untouched — and `halt_existed` / `snap_ok` were
    already computed before the CLI ran. So the claim is now checked against them.

    THE BROKEN-vs-LOUD-LOG SPLIT, and why it falls where it does:

    * **Changed during the run** (created, mutated, or removed) -> **BROKEN**.
      The advisory claim is falsified, and this script exists to refuse a report
      it cannot corroborate. The verdict is not lost: it is in the journal and in
      `model_revalidations`; what is withheld is the routine orange-diamond
      rendering that would say the executor is untouched when something touched it.
    * **Pre-existing and unchanged, or pre-existing and unreadable** -> **exit 3
      with a loud log line**, NOT broken. The instrument did exactly what it
      promised; a foreign halt is a real operational fact but not an instrument
      failure. Calling it BROKEN would attribute someone else's halt to this gate
      AND suppress the advisory reading — the board-#2010 direction, where a
      blessed code made a real verdict look clean for three days. Note the
      deliberate asymmetry with the exit-2 branch, where an unreadable sentinel
      IS broken: there, refusing withholds a CLAIM (a halt happened); here, it
      would withhold a READING.
    """

    def test_no_sentinel_before_or_after_is_a_clean_advisory(self, tmp_path: Path) -> None:
        stub = _stub(tmp_path, _PREFLIGHT + "exit 3\n")
        r = _run(stub, tmp_path / "halt.json")
        assert r.returncode == 3
        assert "not actuated" in r.stdout
        # Nothing was there and nothing appeared, so nothing is reported about it.
        assert "UNVERIFIED" not in r.stdout
        assert "BROKEN" not in r.stdout

    def test_a_preexisting_UNCHANGED_sentinel_reports_advisory_AND_says_so(
        self, tmp_path: Path
    ) -> None:
        """The false-message case. Trading is NOT continuing, and it must be said."""
        halt = tmp_path / "halt.json"
        halt.write_text('{"halted":true,"from":"an unrelated killswitch"}')
        stub = _stub(tmp_path, _PREFLIGHT + "exit 3\n")
        r = _run(stub, halt)
        assert r.returncode == 3, "a foreign halt is not this instrument failing"
        assert "UNCHANGED" in r.stdout
        assert "TRADING IS NOT" in r.stdout, "the operator must not be told trading continues"
        # The content is untouched — the runner only reads it.
        assert halt.read_text() == '{"halted":true,"from":"an unrelated killswitch"}'

    def test_a_sentinel_CREATED_during_an_advisory_run_is_BROKEN(self, tmp_path: Path) -> None:
        halt = tmp_path / "halt.json"
        stub = _stub(tmp_path, _PREFLIGHT + f'echo \'{{"halted":true}}\' > "{halt}"\nexit 3\n')
        r = _run(stub, halt)
        assert r.returncode == BROKEN
        assert "APPEARED" in r.stdout

    def test_a_preexisting_sentinel_MUTATED_during_the_run_is_BROKEN(self, tmp_path: Path) -> None:
        halt = tmp_path / "halt.json"
        halt.write_text('{"halted":true,"from":"earlier"}')
        stub = _stub(
            tmp_path, _PREFLIGHT + f'echo \'{{"halted":true,"new":1}}\' > "{halt}"\nexit 3\n'
        )
        r = _run(stub, halt)
        assert r.returncode == BROKEN
        assert "CHANGED" in r.stdout

    def test_a_preexisting_sentinel_REMOVED_during_the_run_is_BROKEN(self, tmp_path: Path) -> None:
        halt = tmp_path / "halt.json"
        halt.write_text('{"halted":true,"from":"earlier"}')
        stub = _stub(tmp_path, _PREFLIGHT + f'rm -f "{halt}"\nexit 3\n')
        r = _run(stub, halt)
        assert r.returncode == BROKEN
        assert "REMOVED" in r.stdout

    @pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="root reads a 0o000 file, so the unreadable case cannot be staged",
    )
    def test_a_preexisting_UNREADABLE_sentinel_is_REPORTED_not_silently_passed(
        self, tmp_path: Path
    ) -> None:
        """Unprovable, but not this instrument's fault — report, do not suppress."""
        halt = tmp_path / "halt.json"
        halt.write_text('{"halted":true,"from":"earlier"}')
        halt.chmod(0o000)
        try:
            stub = _stub(tmp_path, _PREFLIGHT + "exit 3\n")
            r = _run(stub, halt)
            assert r.returncode == 3, (
                "suppressing the advisory verdict here would be the #2010 direction"
            )
            assert "UNVERIFIED" in r.stdout
            assert "unprovable" in r.stdout
        finally:
            halt.chmod(0o600)

    def test_the_unit_no_longer_asserts_that_trading_continues(self) -> None:
        """The Slack line the runner could not back."""
        unit = _unit_text()
        assert "no sentinel, trading continues" not in unit, (
            "the unit still asserts a fact the runner never established"
        )
        # The Slack case moved into the runner when the shell left ExecStart.
        script = _SCRIPT.read_text()
        assert "no sentinel, trading continues" not in script
        branch = [ln for ln in script.splitlines() if '"$EXIT_HALT_ADVISORY") icon=' in ln]
        assert branch, "the advisory Slack branch is gone"
        line = branch[0]
        assert "this gate wrote no sentinel" in line, (
            "the branch must claim only what the CLI's advisory path guarantees"
        )
        if "trading continues" in line:
            assert "before assuming" in line or "check the journal" in line, (
                "'trading continues' may appear only as a hedge, never as an assertion"
            )


class TestTheCliHasItsOwnBrokenCode:
    """A broken instrument must not emit the code reserved for decay.

    Three CLI paths raised `typer.Exit(2)`: a missing `metadata.json`, a
    malformed one, and a retrain that produced nothing. Exit 2 is HALT — the
    verdict that stops live trading once actuation returns. The runner rescued
    them (exit 2 without a fresh sentinel reads as BROKEN), but only as a
    side-effect of the sentinel check, which evaporates the day HALT_AUTHORITY
    flips. The CLI now exits 10 on its own, and the runner passes that through
    EXPLICITLY rather than via the `*)` catch-all.
    """

    def test_the_cli_and_the_runner_agree_on_the_BROKEN_value(self) -> None:
        from sibyl.cli.equities_revalidate import EXIT_BROKEN

        assert EXIT_BROKEN == BROKEN == 10
        code = _executable_lines(_SCRIPT)
        assert "EXIT_BROKEN=10" in code

    def test_the_cli_BROKEN_code_is_passed_through_explicitly(self, tmp_path: Path) -> None:
        stub = _stub(tmp_path, _PREFLIGHT + "exit 10\n")
        r = _run(stub, tmp_path / "halt.json")
        assert r.returncode == BROKEN
        assert "instrument failure" in r.stdout
        assert "unexpected exit" not in r.stdout, (
            "exit 10 must be a contract, not a fall-through to the catch-all"
        )

    def test_a_broken_instrument_never_writes_a_sentinel_and_never_reads_as_HALT(
        self, tmp_path: Path
    ) -> None:
        halt = tmp_path / "halt.json"
        stub = _stub(tmp_path, _PREFLIGHT + "exit 10\n")
        r = _run(stub, halt)
        assert r.returncode != HALT
        assert not halt.exists()

    def test_the_script_documents_the_cli_to_runner_mapping(self) -> None:
        """The mapping is a contract; an undocumented one is a coincidence."""
        text = _SCRIPT.read_text()
        assert "HOW THE CLI'S CODES MAP HERE" in text
        assert "CLI 10" in text


class TestTheUnitsSuccessExitStatusDecisionIsPinned:
    """`Type=oneshot` + no `SuccessExitStatus=` means every non-zero exit renders
    the unit FAILED — PASS / WARN / HALT-ADVISORY / BROKEN collapse into one
    state at the service-manager layer.

    The decision is `SuccessExitStatus=0 3`: bless the ADVISORY code and nothing
    else, written out so the choice is visible in the file rather than inferred
    from an absent line (the pattern `sibyl-nfl-props-{capture,backfill}.service`
    already uses for `0`).

    Why not `SuccessExitStatus=1 2 3`: 1, 2 and 10 are READINGS an operator must
    see, and blessing a verdict code is how board #2010 lost three days. Exit 3
    is different under the interim regime — with the band restatement withdrawn
    every corrected-basis observation classifies HALT, so 3 is the GUARANTEED
    quarterly outcome, and a unit that fails on schedule teaches the operator
    that its failure carries no information. Operator decision 2026-09-05,
    ratified 2026-09-07 (panel 5/7). What pays for the blessing: a page that was
    attempted and FAILED on the advisory escalates 3 -> 10, which is unblessed,
    and every unblessed exit now pages via `OnFailure=`. Nothing is lost:
    `ExecMainStatus` still carries the exact code, and an `OnCalendar` +
    `Persistent=true` timer fires next quarter regardless. Contrast
    `sibyl-verdict-shepherd.service`, which blesses 42 at a 15-minute cadence —
    cadence and expected frequency are what separate the cases, not principle.

    Pinned so the choice cannot silently flip in either direction.
    """

    def test_only_zero_and_the_advisory_are_blessed(self) -> None:
        """Exit 3 blessed by operator decision 2026-09-05; 1, 2 and 10 are not.

        The earlier version of this test pinned `{"0"}` and asserted 3 must
        "stay a failed unit". That was right for a gate where exit 3 is rare.
        With the band restatement withdrawn, every corrected-basis observation
        on record classifies HALT, so exit 3 is the GUARANTEED quarterly
        outcome — and a unit that fails on schedule teaches the operator that
        its failure carries no information, which costs more than it buys.
        """
        directives = re.findall(r"^SuccessExitStatus=(.*)$", _unit_text(), re.M)
        assert len(directives) == 1, f"expected exactly one directive, found {directives}"
        blessed = set(directives[0].split())
        assert blessed == {"0", "3"}
        for band, why in (
            ("1", "WARN — unreachable under the retired bands, so it means something moved"),
            ("2", "HALT — actuating; the sentinel is written and trading stops"),
            ("10", "BROKEN — no verdict was reached"),
        ):
            assert band not in blessed, f"exit {band} must stay a failed unit ({why})"

    def test_the_reasoning_travels_with_the_directive(self) -> None:
        """A pinned decision whose rationale is elsewhere gets reverted by the
        next person who reads only the file."""
        unit = _unit_text()
        paras = [para for para in _comment_paragraphs(unit) if "SuccessExitStatus" in para]
        assert paras, "the SuccessExitStatus choice is undocumented in the unit"
        joined = "\n".join(paras)
        assert "#2010" in joined, "the counter-precedent that decided it is not cited"
        assert "operator" in joined.lower(), "a blessing must record WHO decided it"
        # The blessing is an artefact of the interim regime, not a standing
        # judgement — without a revisit condition it silently outlives its reason.
        assert "VS-20" in joined, "no condition recorded for withdrawing the blessing"

    def test_blessing_the_advisory_did_not_orphan_it(self) -> None:
        """The cost of blessing 3, and the thing that pays it.

        Blessing removes the failed-unit surface from the one verdict whose only
        other surface is the Slack post — a clean unit plus a dead webhook is a
        verdict nobody sees, which is the #2010 shape the blessing argued past.
        The runner escalates a page-failure on the advisory to BROKEN, and this
        pins that the unit and the runner still agree about which codes fail.
        """
        script = _SCRIPT.read_text()
        assert "EXIT_HALT_ADVISORY && paged == 1" in script, (
            "the advisory no longer escalates when its page fails, but the unit "
            "still blesses exit 3 — the verdict can now vanish entirely"
        )
        blessed = set(re.findall(r"^SuccessExitStatus=(.*)$", _unit_text(), re.M)[0].split())
        assert "10" not in blessed, "the escalation target must fail the unit"

    @pytest.mark.parametrize(
        "failure, fake_curl, want",
        [
            # Control: the page lands, the advisory stays 3 — escalation must not
            # manufacture a failed unit out of a delivered page.
            ("delivered", "exit 0\n", 3),
            # HTTP-level: a rotated webhook answers 404/410, and curl exits 0 on
            # ANY HTTP response unless `--fail` is on the line. The fake models
            # exactly that, so dropping `--fail` from the runner reddens this
            # case — a fake that exited 22 unconditionally would stay green
            # without the flag and prove nothing about it.
            (
                "http_4xx",
                'for a in "$@"; do case "$a" in -f|--fail|--fail-with-body) exit 22;; esac; done\n'
                "exit 0\n",
                BROKEN,
            ),
            # Transport-level: unreachable host, curl's own rc=7.
            ("transport", "exit 7\n", BROKEN),
        ],
    )
    def test_a_failed_page_on_an_advisory_escalates_to_BROKEN(
        self, tmp_path: Path, failure: str, fake_curl: str, want: int
    ) -> None:
        """The behavioural twin of the string pin above; the unit header cites this name.

        Round 3 (OpenAI, Grok, DeepSeek, GLM): the runner's `curl` had no
        `--fail`, so a webhook that ANSWERS and REJECTS counted as a delivered
        page — `paged` stayed 0, exit 3 stayed blessed, no OnFailure, no post:
        the #2010 shape with a different cause. Only transport failures (rc
        7/28) reached the escalation. This drives the real script with a fake
        `curl` on PATH standing in for the webhook and asserts the exit code,
        not a substring of the source.
        """
        env = _fake_curl(tmp_path, fake_curl)
        stub = _stub(tmp_path, _PREFLIGHT + "exit 3\n")
        r = _run(stub, tmp_path / "halt.json", extra_env=env)
        assert r.returncode == want, f"{failure}: exit {r.returncode}\n{r.stdout}\n{r.stderr}"
        # The reading itself is in the journal either way — escalation reports
        # the lost surface, it does not erase the verdict.
        assert "verdict exit=3 (HALT-ADVISORY)" in r.stdout
        if want == BROKEN:
            assert "Slack post failed (curl rc=" in r.stdout, "the failed page was not logged"
            assert "Escalating to BROKEN" in r.stdout
        else:
            assert "Escalating to BROKEN" not in r.stdout, "a delivered page was escalated"

    def test_the_unit_still_renders_every_code_distinctly_to_slack(self) -> None:
        """Refusing the blessing only works if the codes stay distinguishable
        where the operator actually reads them."""
        script = _SCRIPT.read_text()
        for name in ("EXIT_PASS", "EXIT_WARN", "EXIT_HALT", "EXIT_HALT_ADVISORY", "EXIT_BROKEN"):
            assert f'"${name}") icon=' in script, f"no Slack branch for {name}"
        # Distinct icons, or "distinguishable" is only a claim.
        icons = re.findall(r'icon=":([a-z_]+):"', script)
        assert len(icons) == len(set(icons)), f"two verdicts share an icon: {icons}"


class TestTheUnitParses:
    """The unit had a stray closing quote — it would not have run at all.

    This PR exists because the unit never successfully invoked anything; a
    substring grep for the script name cannot catch a quoting error, so the
    ExecStart payload is extracted and syntax-checked as the shell it is.

    REMOVED (2026-09-02): `test_the_execstart_block_quotes_are_balanced`, which
    counted `'` inside the extracted ExecStart block and asserted the count was
    even. It could not catch the bug it was named for — the stray quote lands on
    its own line AFTER the block ends, so the extractor never saw it and the
    count was two either way — and it would go red on any apostrophe in the Slack
    payload, i.e. on ordinary English. `test_every_line_is_something_systemd_can_parse`
    catches the real defect (and has a null test proving it), and
    `test_the_execstart_payload_is_valid_bash` catches genuine quoting errors via
    `bash -n`. A check that cannot fail for its stated reason but can fail for an
    unrelated one is worse than no check.
    """

    def test_the_execstart_has_no_shell_for_systemd_to_rewrite(self) -> None:
        """The successor to `test_the_execstart_payload_is_valid_bash`.

        That test extracted the single-quoted `/bin/bash -c '...'` payload,
        ran `.replace("%%", "%")` on it, and handed the result to `bash -n`. It
        proved the payload was valid BASH. It could not prove it was valid
        SYSTEMD, and that gap is exactly where both live defects sat: `%s`
        expanded to the user's shell, and `$?` was consumed outright. Mutating
        `%%s` back to `%s` left all of this file green.

        There is no payload to check now — the ExecStart is a bare path — so the
        check is the stronger one: nothing there for systemd to touch.
        """
        line = next(ln for ln in _unit_text().splitlines() if ln.startswith("ExecStart="))
        assert "/bin/bash" not in line, "the shell is back in ExecStart"
        assert "$" not in line, f"a variable reference in ExecStart: {line}"
        assert "%" not in line, f"a systemd specifier in ExecStart: {line}"
        assert line == "ExecStart=/home/sibyl/sibyl/scripts/equities_revalidate_cycle.sh"

    def test_no_payload_directive_carries_an_unescaped_specifier_or_dollar(self) -> None:
        """The rule the old suite knew and never asserted.

        `%` must be doubled and `$` must be doubled for systemd to pass them
        through to a process. This walks every PAYLOAD directive — `Exec*` and
        `Environment*`, not just ExecStart — so the escaping cannot regress into
        `ExecStartPre`, `Environment`, or a future `ExecStopPost` either.

        It deliberately does NOT walk unit-reference directives: the OnFailure
        line added 2026-09-07 is `sibyl-alert@%N.service`, where `%N` is the
        specifier systemd is SUPPOSED to expand (the failing unit's own name).
        An earlier form of this test walked every directive and would have
        flagged it — a guard that reddens on the fleet's standard paging hook is
        a guard someone disables.
        """
        offenders = _unescaped_line(_unit_text())
        assert not offenders, "\n".join(offenders)

    def test_that_escaping_check_REJECTS_the_bugs_it_was_written_for(self) -> None:
        """Null test. A guard that cannot redden is a comment.

        Both real defects are replayed, plus the two cases a first attempt at
        this check got wrong. That attempt used lookarounds —
        `(?<!%)%(?!%)` and its dollar twin — and had a false negative AND a
        false positive: `%%%s` is an escaped `%` followed by a live `%s`
        specifier, which the lookbehind skipped; and banning every lone `$`
        outlawed `Environment=PATH=$PATH:/opt`, which is valid systemd. Stripping
        the escaped pairs first, then looking for SHELL-SPECIAL `$`, does both.
        """
        assert _unescaped_line(_unit_text()) == [], "the real unit must be clean"
        assert _unescaped('printf "%s" x'), "the %s bug slipped through"
        assert _unescaped("EXIT=$?"), "the $? bug slipped through"
        assert _unescaped("echo %%%s"), "the %%-then-%s false negative is back"
        assert _unescaped("echo %%s $$?") == [], "escaped forms must pass"
        assert _unescaped("PATH=$PATH:/opt") == [], "valid systemd $VAR must not be banned"
        # Scope: a specifier on a unit-reference directive is the feature, not
        # the bug; the same specifier inside an Exec payload is still flagged.
        assert _unescaped_line("OnFailure=sibyl-alert@%N.service") == [], (
            "the fleet's OnFailure form must not be flagged"
        )
        assert _unescaped_line("ExecStart=/bin/bash -c 'printf \"%N\"'"), (
            "a specifier inside an Exec payload must still be flagged"
        )
        assert _unescaped_line("Environment=SLACK_TEXT=%s"), "Environment payloads are in scope"


class TestTheInterimRegimeAnnouncesItsOwnFix:
    """The retired bands are an interim state; nothing here should outlive them.

    The suite pins `healthy retrain => HALT` in several places, which is the
    truth today and a RATCHET tomorrow: those assertions require the pathology
    VS-20 exists to remove, so the fix PR has to rewrite tests rather than watch
    them turn green. This class holds the counterweight — the target behaviour,
    marked strict-xfail. While the bands are retired it xfails silently; the
    moment a calibrated band makes a healthy retrain PASS it XPASSes, and
    `strict=True` turns that into a FAILURE that names itself.
    """

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "INTERIM (TODOS VS-20). The bands are retired-basis, so a healthy "
            "corrected-basis retrain classifies HALT. When VS-20 replaces them "
            "this xfail becomes an XPASS and reddens: that is the signal to "
            "delete the interim assertions in TestTheBandsCannotHaltAHealthyBook."
        ),
    )
    def test_TARGET_a_healthy_recipe_retrain_should_PASS(self) -> None:
        from sibyl.cli.equities_revalidate import classify_verdict

        # 0.0563 is v7's recipe retrained on the corrected basis — the best
        # observation on record. A calibrated gate must not call it decay.
        assert classify_verdict(0.0563)[0] == "PASS"

    def test_the_interim_pins_carry_the_tracker_that_will_retire_them(self) -> None:
        """A temporary assertion with no pointer becomes a permanent one."""
        import sibyl.cli.equities_revalidate as mod

        assert "VS-20" in Path(mod.__file__).read_text()
        assert "VS-20" in _unit_text()


class TestTheThingsTheDirectExecMadeLoadBearing:
    """`ExecStart` is a bare path now, so two properties became structural."""

    def test_the_runner_is_executable(self) -> None:
        """203/EXEC has no IN-SCRIPT mitigation.

        With `/bin/bash -c` gone there is no interpreter in the unit; systemd
        execs the file directly. A lost exec bit is a failure the runner cannot
        page (the EXIT trap cannot fire in a process that never started), so the
        mode is part of the contract rather than an accident of how it was
        committed. The unit's `OnFailure=` is the page for that class — see
        `test_the_unit_pages_on_unit_failure_via_the_user_scope_template` — and
        this pins that it should not be needed.
        """
        assert _SCRIPT.stat().st_mode & stat.S_IXUSR, f"{_SCRIPT} lost its exec bit"

    def test_the_unit_pages_on_unit_failure_via_the_user_scope_template(self) -> None:
        """The 203/EXEC no-page trade was REJECTED (decision 2026-09-07).

        Moving the Slack post into the runner left one silent-failure mode: a
        runner that never starts posts nothing and only fails the unit. The
        incident this PR closes is "the gate never ran and nobody noticed", so a
        failed unit nobody is paged about is that incident again. The fleet's
        answer is `OnFailure=sibyl-alert@%N.service` — the USER-scope template
        (OnFailure resolves only within its own scope), in exactly the form the
        other timer units use, so it is pinned against one of them rather than
        against a string typed here.
        """
        unit = _unit_text()
        ours = re.findall(r"^OnFailure=(.*)$", unit, re.M)
        assert ours == ["sibyl-alert@%N.service"], f"OnFailure is missing or wrong: {ours}"
        # Same form as the fleet, byte for byte.
        sibling = (_REPO / "deploy/systemd-user/sibyl-nfl-props-backfill.service").read_text()
        theirs = re.findall(r"^OnFailure=(.*)$", sibling, re.M)
        assert ours == theirs, "the OnFailure form drifted from the fleet's"
        # Same scope: the template it names must exist as a USER unit.
        assert (_REPO / "deploy/systemd-user/sibyl-alert@.service").exists()
        # In [Unit], where systemd reads it — not [Service], where it is ignored.
        unit_section = unit.split("[Service]", 1)[0]
        assert "OnFailure=sibyl-alert@%N.service" in unit_section
        # And the reason travels with the directive: the class it exists for.
        paras = [para for para in _comment_paragraphs(unit) if "OnFailure" in para]
        assert paras, "the OnFailure choice is undocumented in the unit"
        joined = "\n".join(paras)
        assert "203/EXEC" in joined, "the failure class the page exists for is not named"
        assert "REJECTED" in joined, "the reversal of the earlier no-page trade is not recorded"
        # It pages the codes that fail the unit, and only those: 3 is blessed,
        # so the routine advisory reading must never reach the pager this way.
        blessed = set(re.findall(r"^SuccessExitStatus=(.*)$", unit, re.M)[0].split())
        assert "3" in blessed and "10" not in blessed

    def test_the_unit_points_at_a_file_that_exists(self) -> None:
        line = next(ln for ln in _unit_text().splitlines() if ln.startswith("ExecStart="))
        target = line.split("=", 1)[1].strip()
        assert target.endswith("scripts/equities_revalidate_cycle.sh")
        assert _SCRIPT.exists()

    def test_the_two_code_tables_in_the_runner_agree(self) -> None:
        """`_verdict_name` and `notify_slack` both map code -> meaning.

        Two tables that must agree and nothing checking they do is how a legend
        drifts from the thing it legends. Compare the case labels directly.
        """
        script = _SCRIPT.read_text()
        tables = re.findall(r'case "\$(?:1|code)" in\n(.*?)\n    esac', script, re.S)
        assert len(tables) == 2, f"expected 2 case tables, found {len(tables)}"
        labels = [set(re.findall(r'"\$(EXIT_[A-Z_]+)"\)', tbl)) for tbl in tables]
        assert labels[0] == labels[1], f"the code tables disagree: {labels[0] ^ labels[1]}"
        assert labels[0] == {
            "EXIT_PASS",
            "EXIT_WARN",
            "EXIT_HALT",
            "EXIT_HALT_ADVISORY",
            "EXIT_BROKEN",
        }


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
            "the help must not imply a HALT stops trading while HALT_AUTHORITY is off"
        )
        # The help shows 0.111/0.08 because they ARE the live bands again — the
        # restatement was withdrawn. What this pins is that the caveat travels
        # with them: `sibyl equities revalidate --help` is an operator surface,
        # and a band list without "retired basis" beside it reads as a verdict.
        assert "RETIRED-BASIS" in doc.upper() or "RETIRED BASIS" in doc.upper(), (
            "the help lists the bands without saying they are retired-basis"
        )
        assert "VS-20" in doc, "the help does not name what would replace them"

    def test_help_carries_the_derived_halt_count(self) -> None:
        """The help said "four of five" while the module derived five of five.

        A docstring cannot be an f-string, so the module formats it after the
        fact from the same data the page quotes. Typer reads `__doc__` lazily,
        so what this asserts on is what `--help` renders — and a placeholder
        left unformatted would show up here as a literal brace.
        """
        from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS, revalidate_cmd

        doc = revalidate_cmd.__doc__ or ""
        n_halt, n_draws = (
            HALT_ACTUATION_BASIS["n_draws_classified_halt"],
            HALT_ACTUATION_BASIS["n_draws"],
        )
        assert f"{n_halt} of {n_draws} recorded draws" in doc
        assert HALT_ACTUATION_BASIS["as_of"] in doc
        assert "{" not in doc and "}" not in doc, "an unformatted placeholder reached --help"
        assert "four of five" not in doc
