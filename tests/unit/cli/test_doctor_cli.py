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
