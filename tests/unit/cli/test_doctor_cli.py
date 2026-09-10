"""Exit codes for `sibyl doctor run`.

These are the interface an unattended caller sees, and the default is
deliberately NOT "non-zero on anything imperfect". A cron that goes red every
run gets muted, and a muted check is worse than no check because it reads as
coverage — that is how a dead dx engine went unnoticed for five days. So the
default pages only for CRITICAL (the system is on fire) and ERROR (the
instrument broke); `--strict` is there for a deploy gate that wants every WARN.

The severity is still rendered and still in `--json` either way — only the
process exit code is softened, so nothing is hidden from a human or a log.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from sibyl.cli import app as root_app
from sibyl.doctor.probe import Finding, Severity


class _Fixed:
    """A probe that reports exactly one severity, so the test controls the input."""

    summary = "test double"

    def __init__(self, severity: Severity):
        self.name = f"fixed_{severity.label.lower()}"
        self._severity = severity

    def run(self):
        yield Finding(
            probe=self.name,
            severity=self._severity,
            headline="synthetic",
            measured={"n": 1},
        )


class _Crashes:
    name = "crashes"
    summary = "test double"

    def run(self):
        raise RuntimeError("instrument broke")


def _invoke(probes, args=()):
    """Run the CLI against an injected probe set rather than the real host.

    The probes must be substituted at the CLI's own reference — the command
    resolves `all_probes` at call time, which is what makes this patchable and
    is also why probe construction had to move off module import.
    """
    import sibyl.cli.doctor_cli as mod

    runner = CliRunner()
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(mod, "all_probes", lambda: tuple(probes))
        return runner.invoke(root_app, ["doctor", "run", *args])
    finally:
        monkey.undo()


def test_clean_run_exits_zero():
    assert _invoke([_Fixed(Severity.NOTE)]).exit_code == 0


def test_a_warn_does_not_fail_an_unattended_run():
    """The whole point of the default. On a dev laptop the capacity probe WARNs
    simply because the data files are absent."""
    result = _invoke([_Fixed(Severity.WARN)])
    assert result.exit_code == 0, result.output
    assert "WARN" in result.output, "the WARN must still be VISIBLE — only the exit code softens"


def test_strict_fails_on_a_warn():
    assert _invoke([_Fixed(Severity.WARN)], ["--strict"]).exit_code == 1


def test_critical_fails_even_without_strict():
    """A fire pages regardless of flags."""
    assert _invoke([_Fixed(Severity.CRITICAL)]).exit_code == 2


def test_a_crashed_probe_fails_even_without_strict():
    """A broken instrument is not something to soften. It is the one state where
    you cannot conclude anything at all, so it must never exit 0."""
    result = _invoke([_Crashes()])
    assert result.exit_code == 3, result.output


def test_worst_severity_wins_across_probes():
    assert _invoke([_Fixed(Severity.NOTE), _Fixed(Severity.CRITICAL)]).exit_code == 2


def test_json_reports_the_severity_the_exit_code_hid():
    """A softened exit must not soften the RECORD. A machine reader has to be
    able to see the WARN the exit code declined to page on."""
    result = _invoke([_Fixed(Severity.WARN)], ["--json"])
    assert result.exit_code == 0
    (payload,) = json.loads(result.output)
    assert payload["severity"] == "WARN"
    assert payload["findings"][0]["measured"] == {"n": 1}


# ---------------------------------------------------------------------------
# `sibyl doctor state` — the oracle has its own exit contract
# ---------------------------------------------------------------------------
#
# `run` pages on severity. `state` exists to be QUOTED, so an UNMEASURABLE
# section (an ERROR finding) is a completed read and exits 0 — the brief says
# which sections are gmk-only. Only a crashed probe exits 1, because then there
# is nothing to quote.


class _FakeStateProbe:
    name = "state"
    summary = "test double"
    hostname = "testhost"
    findings: list = []
    crash: Exception | None = None

    def __init__(self, *, sections=None):
        self.sections = sections

    def run(self):
        if self.crash is not None:
            raise self.crash
        return list(self.findings)


def _state_findings(severity: Severity) -> list[Finding]:
    return [
        Finding(
            probe="state",
            severity=severity,
            headline="units: synthetic",
            measured={
                "section": "units",
                "observed_at": "2026-09-10T12:00:00+00:00",
                "system_units": 1,
                "user_units": 0,
                "units": [],
                "unmeasurable": {},
                "unmeasurable_count": 0,
            },
            inferred="synthetic",
        )
    ]


def _invoke_state(findings, args=(), crash=None):
    import sibyl.doctor as doctor_pkg

    runner = CliRunner()
    monkey = pytest.MonkeyPatch()
    try:
        fake = type("Fake", (_FakeStateProbe,), {"findings": findings, "crash": crash})
        monkey.setattr(doctor_pkg, "StateProbe", fake)
        return runner.invoke(root_app, ["doctor", "state", *args])
    finally:
        monkey.undo()


def test_state_brief_exits_zero_even_when_a_section_is_unmeasurable():
    result = _invoke_state(_state_findings(Severity.ERROR), ["--brief"])
    assert result.exit_code == 0, result.output
    lines = result.output.rstrip("\n").splitlines()
    assert lines[0].startswith("LIVE STATE host=testhost measured=")
    assert lines[-1].startswith("sha256=")
    assert "## units observed=2026-09-10T12:00:00+00:00 ERROR" in result.output


def test_state_brief_is_under_the_cap():
    result = _invoke_state(_state_findings(Severity.OK), ["--brief"])
    assert len(result.output.encode("utf-8")) <= 8192


def test_state_json_carries_sections_and_content_sha():
    result = _invoke_state(_state_findings(Severity.OK), ["--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["probe"] == "state" and payload["host"] == "testhost"
    assert len(payload["content_sha256"]) == 64
    assert payload["findings"][0]["section"] == "units"
    assert payload["findings"][0]["severity"] == "OK"
    assert payload["findings"][0]["measured"]["system_units"] == 1


def test_state_human_view_exits_zero_and_shows_the_sha():
    result = _invoke_state(_state_findings(Severity.OK))
    assert result.exit_code == 0, result.output
    assert "sha256=" in result.output


def _big_units_findings() -> list[Finding]:
    """A fleet large enough that the budgeted brief truncates and the full one does not."""
    rows = [
        {
            "name": f"sibyl-t-{i:03d}.timer",
            "scope": "system",
            "unit_file_state": "enabled",
            "active_state": "active",
            "sub_state": "waiting",
            "main_pid": None,
            "exec_main_start": "",
            "next_elapse": "Sat 2026-09-12 12:00:14 EDT",
            "last_trigger": "Sat 2026-09-05 12:08:07 EDT",
        }
        for i in range(300)
    ]
    return [
        Finding(
            probe="state",
            severity=Severity.OK,
            headline="units: synthetic fleet",
            measured={
                "section": "units",
                "observed_at": "2026-09-10T12:00:00+00:00",
                "system_units": len(rows),
                "user_units": 0,
                "timers_active": len(rows),
                "units": rows,
                "unmeasurable": {},
                "unmeasurable_count": 0,
            },
        )
    ]


def test_state_human_view_prints_the_briefs_own_hash_not_a_second_one():
    """R10. The human view rendered every section in full and then printed a sha
    OF THAT full rendering — a hash of bytes nobody was shown, and a different
    hash from the one `--brief` injects. One run, one quotable hash."""
    human = _invoke_state(_big_units_findings())
    brief = _invoke_state(_big_units_findings(), ["--brief"])
    assert human.exit_code == 0 and brief.exit_code == 0
    brief_sha = brief.output.rstrip().splitlines()[-1]
    assert brief_sha.startswith("sha256=")
    assert brief_sha in human.output
    # The human view still shows what the brief had to cut.
    assert "[truncated: " in brief.output
    assert human.output.count("sibyl-t-299.timer") == 1


def test_state_measured_at_is_stamped_after_the_read_not_before():
    """R17. `measured=` is when the facts were taken; stamping first back-dates
    the answer by however long the probe ran."""
    import sibyl.cli.doctor_cli as mod
    import sibyl.doctor as doctor_pkg

    order: list[str] = []

    class Recording(_FakeStateProbe):
        findings = _state_findings(Severity.OK)

        def run(self):
            order.append("run")
            return list(self.findings)

    def stamp() -> str:
        order.append("stamp")
        return "2026-09-10T12:00:00+00:00"

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(doctor_pkg, "StateProbe", Recording)
        monkey.setattr(mod, "_utc_now_iso", stamp)
        result = CliRunner().invoke(root_app, ["doctor", "state", "--brief"])
    finally:
        monkey.undo()
    assert result.exit_code == 0, result.output
    assert order == ["run", "stamp"]
    assert "measured=2026-09-10T12:00:00+00:00" in result.output


def test_state_crash_exits_one_and_says_so_in_brief_mode():
    result = _invoke_state([], ["--brief"], crash=RuntimeError("instrument broke"))
    assert result.exit_code == 1
    assert "UNAVAILABLE: probe crashed (RuntimeError: instrument broke)" in result.output


def test_state_crash_exits_one_in_json_mode():
    result = _invoke_state([], ["--json"], crash=RuntimeError("boom"))
    assert result.exit_code == 1
    # The crash notice goes to stderr; stdout stays parseable JSON.
    assert json.loads(result.stdout)["error"] == "RuntimeError: boom"
    assert "probe crashed" in result.stderr


def test_state_rejects_an_unknown_section():
    result = _invoke_state(_state_findings(Severity.OK), ["--section", "nope"])
    assert result.exit_code == 2
    assert "unknown section" in result.output


def test_state_passes_requested_sections_to_the_probe():
    seen = {}

    class Spy(_FakeStateProbe):
        findings = _state_findings(Severity.OK)

        def __init__(self, *, sections=None):
            seen["sections"] = sections

    import sibyl.doctor as doctor_pkg

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(doctor_pkg, "StateProbe", Spy)
        result = CliRunner().invoke(
            root_app, ["doctor", "state", "--section", "units", "-s", "flags", "--json"]
        )
    finally:
        monkey.undo()
    assert result.exit_code == 0, result.output
    assert seen["sections"] == ["units", "flags"]
