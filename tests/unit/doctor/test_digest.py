"""Daily doctor digest — the operator-facing rendering.

Built because nfl stopped producing on 2026-07-08 and nobody noticed for seven
weeks. The DETECTOR already existed: `LedgerProbe` reports "3 of 7 domains have
0 settled rows". It had simply never been scheduled, and nothing rendered it
anywhere a human would look.

So the failure this guards is SILENCE, and the tests are written against that:
a digest that says nothing when a probe fails to run, or that buries an ERROR
below a CRITICAL, would reproduce the original defect in a new place.
"""

from __future__ import annotations

import pytest

from sibyl.doctor.digest import SEVERITY_ORDER, render_digest, worst_severity


def _probe(name, severity, findings=(), skipped=None, error=None):
    return {
        "probe": name,
        "severity": severity,
        "skipped": skipped,
        "error": error,
        "findings": [
            {"severity": s, "headline": h, "measured": m, "inferred": None, "remedy": None}
            for s, h, m in findings
        ],
    }


def test_error_outranks_critical():
    """The doctor's own rule: a broken instrument means you cannot rule the fire
    out, so ERROR sorts above CRITICAL rather than below it."""
    assert SEVERITY_ORDER.index("ERROR") < SEVERITY_ORDER.index("CRITICAL")
    assert worst_severity(["OK", "WARN", "CRITICAL"]) == "CRITICAL"
    assert worst_severity(["CRITICAL", "ERROR"]) == "ERROR"


def test_worst_severity_of_nothing_is_not_ok():
    """An empty run is not a clean run. If no probe reported, the honest answer
    is that nothing is known — the exact reading that let nfl die quietly."""
    assert worst_severity([]) == "ERROR"


def test_a_probe_that_did_not_run_is_reported_not_omitted():
    out = render_digest(
        [_probe("units", "OK"), _probe("ledger", "ERROR", error="connection refused")],
        expected_probes=("units", "ledger", "capacity"),
    )
    assert "capacity" in out, "a probe that never reported must be NAMED"
    assert "did not report" in out
    assert "connection refused" in out


def test_all_clear_still_names_what_was_checked():
    """A green digest that does not say what it checked is indistinguishable
    from a digest whose checks all silently vanished."""
    out = render_digest(
        [_probe("units", "OK"), _probe("ledger", "OK")],
        expected_probes=("units", "ledger"),
    )
    assert "OK" in out
    assert "units" in out and "ledger" in out


def test_findings_carry_their_measured_numbers():
    """Repo convention: a verdict without the numbers it divided cannot be
    audited."""
    out = render_digest(
        [
            _probe(
                "ledger",
                "WARN",
                findings=[
                    (
                        "WARN",
                        "3 of 7 domains have 0 settled rows",
                        {"domains_with_zero_settled_rows": ["equities", "nfl", "nhl"]},
                    )
                ],
            )
        ],
        expected_probes=("ledger",),
    )
    assert "3 of 7 domains" in out
    assert "nfl" in out


def test_the_headline_states_the_worst_severity_first():
    out = render_digest(
        [
            _probe("units", "OK"),
            _probe("parity", "CRITICAL", findings=[("CRITICAL", "book disagrees", {})]),
        ],
        expected_probes=("units", "parity"),
    )
    assert out.splitlines()[0].startswith("CRITICAL")


def test_ok_probes_are_summarised_not_expanded():
    """An operator reads this daily. Clean probes get ONE line in the trailing
    summary; only things above OK get a section, or the signal drowns.

    Asserting merely that an OK finding's text is absent was too weak — the
    inner severity filter suppresses that text anyway, so the test passed even
    with the outer skip removed. Mutation testing caught it. The real property
    is that an OK probe gets NO SECTION HEADER of its own.
    """
    out = render_digest(
        [
            _probe("a", "OK", findings=[("OK", "fine", {})]),
            _probe("b", "WARN", findings=[("WARN", "the thing", {"n": 1})]),
        ],
        expected_probes=("a", "b"),
    )
    assert "the thing" in out
    assert "fine" not in out
    sections = [ln for ln in out.splitlines() if ln.startswith("  ") and not ln.startswith("    ")]
    assert not any(ln.strip().startswith("OK  a") for ln in sections), (
        "an OK probe must not get its own section header"
    )
    assert "OK: a" in out, "it belongs in the trailing one-line summary instead"


def test_a_crash_does_not_erase_the_findings_the_probe_ALREADY_made():
    """`run_probes` keeps what a probe yielded before it died — so must this.

    Its accumulate-as-they-arrive loop exists for one stated reason: "if it
    raises on its fourth question, the three answers it already yielded are real
    and must survive." This renderer read `error` first and `continue`d, so those
    answers were printed nowhere: the operator saw "probe errored" and no trace
    of the fire the instrument had already seen. During an incident the probe
    most likely to crash is the one nearest the problem, which makes these the
    findings that matter most.
    """
    out = render_digest(
        [
            _probe(
                "ledger",
                "ERROR",
                findings=[("CRITICAL", "3 of 7 domains have 0 settled rows", {"domains": 3})],
                error="RuntimeError: PG went away",
            )
        ],
        expected_probes=("ledger",),
    )
    assert "PG went away" in out, "the crash must still be named"
    assert "3 of 7 domains have 0 settled rows" in out, (
        "the finding the probe made BEFORE crashing vanished from the digest"
    )
    assert "domains = 3" in out, "and it must still carry the number it was derived from"


def test_a_skip_does_not_erase_the_findings_the_probe_ALREADY_made():
    """Same shape via `SkipProbe`: `run_probes` catches it on the same loop."""
    out = render_digest(
        [
            _probe(
                "units",
                "CRITICAL",
                findings=[("CRITICAL", "sibyl-dx-kernel is dead", {"failed_units": 1})],
                skipped="no systemd beyond this point",
            )
        ],
        expected_probes=("units",),
    )
    assert "no systemd beyond this point" in out
    assert "sibyl-dx-kernel is dead" in out


@pytest.mark.parametrize("sev", ["ERROR", "CRITICAL", "WARN"])
def test_anything_above_ok_appears_in_the_digest(sev):
    out = render_digest(
        [_probe("p", sev, findings=[(sev, f"a {sev} thing", {})])], expected_probes=("p",)
    )
    assert f"a {sev} thing" in out
