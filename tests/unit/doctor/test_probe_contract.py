"""The `Finding` contract is load-bearing, so it gets tested like one.

`measured` being REQUIRED is not a style choice — it is the 2026-07-31 memory
incident encoded as a constructor invariant. That investigation reported
"3.5 GB/hour growth" which was really RSS/uptime (an average, not a rate), and
"8.3 index generations" computed against the wrong file. Both were plausible
conclusions stated without their inputs. A probe that cannot construct a Finding
without raw values cannot make that mistake silently.
"""

from __future__ import annotations

import pytest

from sibyl.doctor.probe import (
    Finding,
    ProbeResult,
    Severity,
    SkipProbe,
    run_probes,
)


class TestFindingRequiresItsInputs:
    def test_empty_measured_is_rejected(self):
        """A conclusion with no numbers behind it must not be constructible."""
        with pytest.raises(ValueError, match="no `measured` values"):
            Finding(
                probe="p",
                severity=Severity.WARN,
                headline="memory is growing at 3.5 GB/hour",
                measured={},
            )

    def test_a_finding_with_raw_values_is_fine(self):
        f = Finding(
            probe="p",
            severity=Severity.WARN,
            headline="process is large",
            measured={"rss_bytes": 12888528 * 1024, "uptime_seconds": 12600},
            inferred="rss/uptime = 3.5 GB/h, but this is an AVERAGE not a rate",
        )
        assert f.measured["rss_bytes"] > 0
        assert "AVERAGE" in f.inferred

    def test_findings_are_immutable(self):
        """A rendered finding must be the one the probe produced."""
        f = Finding(probe="p", severity=Severity.OK, headline="h", measured={"n": 1})
        with pytest.raises(Exception):
            f.headline = "something else"  # type: ignore[misc]


class TestSeverityOrdering:
    def test_severity_is_ordered_so_max_gives_the_worst(self):
        assert max([Severity.OK, Severity.CRITICAL, Severity.NOTE]) is Severity.CRITICAL

    def test_result_severity_is_the_worst_finding(self):
        r = ProbeResult(
            probe="p",
            findings=[
                Finding(probe="p", severity=Severity.NOTE, headline="a", measured={"n": 1}),
                Finding(probe="p", severity=Severity.CRITICAL, headline="b", measured={"n": 2}),
            ],
        )
        assert r.severity is Severity.CRITICAL

    def test_no_findings_is_ok(self):
        assert ProbeResult(probe="p").severity is Severity.OK

    def test_a_crashed_probe_is_ERROR_not_warn(self):
        """A broken instrument is not a yellow finding about the system.

        WARN is a claim about the fleet; a crash is a claim about the probe. If
        they collapse, a probe that dies on every run sits at a permanent yellow
        that reads as a known-noisy check rather than a broken one — which is the
        incident-bot flood under a different name.
        """
        assert ProbeResult(probe="p", error="boom").severity is Severity.ERROR

    def test_error_outranks_critical(self):
        """A confirmed fire is information; a broken instrument means you have
        none and cannot even rule the fire out."""
        assert Severity.ERROR > Severity.CRITICAL


class _Good:
    name = "good"
    summary = "s"

    def run(self):
        yield Finding(probe="good", severity=Severity.NOTE, headline="h", measured={"n": 1})


class _Explodes:
    name = "explodes"
    summary = "s"

    def run(self):
        raise RuntimeError("kaboom")


class _Skips:
    name = "skips"
    summary = "s"

    def run(self):
        raise SkipProbe("no systemd on this host")


class TestIsolation:
    def test_one_crashing_probe_does_not_deny_the_others(self):
        """During an incident, the probe nearest the problem crashes first."""
        results = {r.probe: r for r in run_probes([_Explodes(), _Good()])}
        assert results["explodes"].error is not None
        assert "kaboom" in results["explodes"].error
        assert len(results["good"].findings) == 1, "a sibling probe's crash lost real findings"

    def test_skip_is_distinct_from_no_findings(self):
        """Skipped must not be mistakable for a clean pass.

        A detector that silently reports nothing reads as "checked, all clear" —
        exactly the failure mode that left a dead dx engine unnoticed for a week.
        """
        skipped, clean = run_probes([_Skips(), _Good()])
        assert skipped.skipped == "no systemd on this host"
        assert skipped.findings == []
        assert clean.skipped is None, "a real run must not be marked skipped"

    def test_probe_order_is_preserved(self):
        """Output is read top-down during an incident; order is part of the design."""
        assert [r.probe for r in run_probes([_Skips(), _Good(), _Explodes()])] == [
            "skips",
            "good",
            "explodes",
        ]


class TestActionableFindingsCarryANumber:
    """`measured` being non-empty was too weak on its own.

    `{"note": "n/a"}` satisfied it, which let a WARN assert something with no
    number behind it — an assertion wearing a measurement's clothes, the exact
    thing this class exists to stop.
    """

    def test_a_warn_without_any_number_is_rejected(self):
        with pytest.raises(ValueError, match="no numeric value"):
            Finding(
                probe="p",
                severity=Severity.WARN,
                headline="memory looks high",
                measured={"note": "seemed large"},
            )

    def test_a_warn_with_a_number_is_fine(self):
        f = Finding(
            probe="p",
            severity=Severity.WARN,
            headline="memory is high",
            measured={"rss_bytes": 12888528 * 1024, "detail": "sibyl-paper-crypto"},
        )
        assert f.measured["rss_bytes"] > 0

    def test_booleans_do_not_count_as_numbers(self):
        """`True` is an int in Python; it is not a measurement."""
        with pytest.raises(ValueError, match="no numeric value"):
            Finding(
                probe="p",
                severity=Severity.CRITICAL,
                headline="uncapped",
                measured={"is_capped": False},
            )

    def test_ok_and_note_may_be_qualitative(self):
        """ "no systemd units matched" is a legitimate finding whose evidence is
        a string; only findings that ask for ACTION must carry a quantity."""
        f = Finding(
            probe="p",
            severity=Severity.NOTE,
            headline="nothing to report",
            measured={"scope": "user"},
        )
        assert f.severity is Severity.NOTE


class _PartiallyBroken:
    """Yields two real findings, then dies on the third question."""

    name = "partial"
    summary = "s"

    def run(self):
        yield Finding(probe="partial", severity=Severity.NOTE, headline="a", measured={"n": 1})
        yield Finding(probe="partial", severity=Severity.NOTE, headline="b", measured={"n": 2})
        raise RuntimeError("third question exploded")


class TestPartialFindingsSurvive:
    def test_findings_yielded_before_a_crash_are_kept(self):
        """One broken line inside a probe must not deny you that probe's
        preceding valid answers — the same rule as probe isolation, one level
        down. `list(probe.run())` would discard all of them.
        """
        (result,) = run_probes([_PartiallyBroken()])
        assert [f.headline for f in result.findings] == ["a", "b"], (
            "findings already yielded were lost when the generator raised"
        )
        assert result.error is not None, "the crash must still be reported"
        assert result.severity is Severity.ERROR
