"""Unit tests for the ``capacity`` probe.

Everything here runs on a laptop: tmp_path, no systemd, no database, and no
file larger than a few kilobytes. The one case that genuinely needs the 2 GB
incident numbers exercises the pure classifier instead of conjuring the file,
which is why that classifier is a separate function.
"""

from __future__ import annotations

import pathlib

import pytest

from sibyl.doctor.probe import Finding, Probe, Severity, SkipProbe
from sibyl.doctor.probes.capacity import (
    _EXPECTATIONS,
    CapacityProbe,
    FileExpectation,
    _severity_for,
)

# The real 2026-07-31 census, kept as literals so a threshold change that would
# have let this incident through fails a test.
INCIDENT_SIZE_BYTES = 2_337_252_888
INCIDENT_LINES = 4_710_699


def _expectation(glob: str = "big.jsonl", max_bytes: int = 1000, **kw) -> FileExpectation:
    return FileExpectation(
        glob=glob,
        max_bytes=max_bytes,
        consumer=kw.pop("consumer", "FakeConsumer parses the whole thing"),
        note=kw.pop("note", "a test fixture"),
        **kw,
    )


def _write(path: pathlib.Path, size_bytes: int) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size_bytes)
    return path


def _breaches(findings: list[Finding]) -> list[Finding]:
    """The per-file findings, i.e. everything but the trailing summary."""
    return [f for f in findings if "size_bytes" in f.measured]


def _summary(findings: list[Finding]) -> Finding:
    return findings[-1]


# ── the wrong environment ────────────────────────────────────────────────────


def test_skips_when_data_dir_missing(tmp_path):
    probe = CapacityProbe(tmp_path / "nope", expectations=(_expectation(),))
    with pytest.raises(SkipProbe) as exc:
        probe.run()
    assert "nope" in str(exc.value)


def test_skips_when_data_dir_is_a_file(tmp_path):
    not_a_dir = tmp_path / "data"
    not_a_dir.write_text("")
    with pytest.raises(SkipProbe):
        CapacityProbe(not_a_dir, expectations=(_expectation(),)).run()


def test_missing_data_dir_never_reads_as_all_clear(tmp_path):
    """A skip must not be expressible as "ran, found nothing" — that is a lie."""
    probe = CapacityProbe(tmp_path / "nope", expectations=(_expectation(),))
    try:
        result = probe.run()
    except SkipProbe:
        return
    pytest.fail(f"returned {result!r} instead of raising SkipProbe")


# ── classification ───────────────────────────────────────────────────────────


def test_under_threshold_yields_no_breach(tmp_path):
    _write(tmp_path / "big.jsonl", 500)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    assert _breaches(findings) == []
    assert _summary(findings).severity is Severity.OK


def test_exactly_at_threshold_is_not_a_breach(tmp_path):
    _write(tmp_path / "big.jsonl", 1000)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    assert _breaches(findings) == []


def test_past_threshold_warns(tmp_path):
    _write(tmp_path / "big.jsonl", 1500)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    (breach,) = _breaches(findings)
    assert breach.severity is Severity.WARN


def test_past_four_x_is_critical(tmp_path):
    _write(tmp_path / "big.jsonl", 4001)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    (breach,) = _breaches(findings)
    assert breach.severity is Severity.CRITICAL


def test_exactly_four_x_is_still_only_warn(tmp_path):
    _write(tmp_path / "big.jsonl", 4000)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    (breach,) = _breaches(findings)
    assert breach.severity is Severity.WARN


@pytest.mark.parametrize(
    ("size_bytes", "max_bytes", "expected"),
    [
        (0, 1000, Severity.OK),
        (1000, 1000, Severity.OK),
        (1001, 1000, Severity.WARN),
        (4000, 1000, Severity.WARN),
        (4001, 1000, Severity.CRITICAL),
    ],
)
def test_severity_boundaries(size_bytes, max_bytes, expected):
    assert _severity_for(size_bytes, max_bytes) is expected


def test_the_2026_07_31_incident_would_have_been_critical():
    """The whole point: 2.34 GB against the shipped validator_decisions budget."""
    decisions = next(e for e in _EXPECTATIONS if e.glob == "validator_decisions.jsonl")
    assert _severity_for(INCIDENT_SIZE_BYTES, decisions.max_bytes) is Severity.CRITICAL


# ── the design rule: derived numbers must show their inputs ──────────────────


def test_ratio_operands_are_both_in_measured(tmp_path):
    _write(tmp_path / "big.jsonl", 2500)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    (breach,) = _breaches(findings)
    assert breach.measured["size_bytes"] == 2500
    assert breach.measured["threshold_max_bytes"] == 1000
    # The ratio is a conclusion, so it belongs under `inferred`, not `headline`.
    assert "2.5x" in breach.inferred
    assert "2.5x" not in breach.headline


def test_headline_carries_only_raw_numbers(tmp_path):
    _write(tmp_path / "big.jsonl", 2500)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    (breach,) = _breaches(findings)
    for raw in (str(breach.measured["size_bytes"]), str(breach.measured["threshold_max_bytes"])):
        assert raw in breach.headline


def test_line_estimate_is_labelled_and_shows_its_divisor(tmp_path):
    _write(tmp_path / "big.jsonl", 5000)
    expectation = _expectation(max_bytes=1000, bytes_per_line=10)
    findings = CapacityProbe(tmp_path, expectations=(expectation,)).run()
    (breach,) = _breaches(findings)
    # Both operands present, and the estimate never claims to be a count.
    assert breach.measured["assumed_bytes_per_line"] == 10
    assert "500 lines" in breach.inferred
    assert "ESTIMATED from size, not counted" in breach.inferred


def test_no_line_estimate_when_bytes_per_line_was_never_measured(tmp_path):
    """An ungrounded divisor is how "8.3 index generations" happened. Don't guess."""
    _write(tmp_path / "big.jsonl", 5000)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    (breach,) = _breaches(findings)
    assert "assumed_bytes_per_line" not in breach.measured
    assert "lines" not in breach.inferred


def test_every_finding_carries_measured_values(tmp_path):
    _write(tmp_path / "big.jsonl", 5000)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    assert findings
    for finding in findings:
        assert finding.measured, f"{finding.headline} has empty measured"


# ── stat-only: this probe must never open the files it is about ──────────────


def test_probe_never_reads_file_contents(tmp_path, monkeypatch):
    """Opening a 2 GB file is the failure mode; a diagnostic must not repeat it."""
    _write(tmp_path / "big.jsonl", 5000)

    def explode(*args, **kwargs):
        raise AssertionError("capacity probe must stat(), never read")

    monkeypatch.setattr(pathlib.Path, "open", explode)
    monkeypatch.setattr(pathlib.Path, "read_bytes", explode)
    monkeypatch.setattr(pathlib.Path, "read_text", explode)

    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    assert _breaches(findings)


# ── coverage accounting: a glob that matches nothing is not a pass ───────────


def test_unmatched_glob_is_reported_as_a_note(tmp_path):
    findings = CapacityProbe(tmp_path, expectations=(_expectation(glob="absent.jsonl"),)).run()
    summary = _summary(findings)
    assert summary.severity is Severity.NOTE
    assert summary.measured["globs_without_match"] == ["absent.jsonl"]
    assert summary.measured["files_matched"] == 0


def test_summary_counts_what_was_actually_examined(tmp_path):
    _write(tmp_path / "a.jsonl", 10)
    _write(tmp_path / "b.jsonl", 10)
    probe = CapacityProbe(
        tmp_path,
        expectations=(_expectation(glob="a.jsonl"), _expectation(glob="b.jsonl")),
    )
    summary = _summary(probe.run())
    assert summary.measured["files_matched"] == 2
    assert summary.measured["expectations_declared"] == 2
    assert summary.measured["globs_without_match"] == []


def test_nested_glob_matches_per_domain_sidecars(tmp_path):
    _write(tmp_path / "crypto" / "rolling_ic.jsonl", 3000)
    _write(tmp_path / "nfl" / "rolling_ic.jsonl", 10)
    expectation = _expectation(glob="*/rolling_ic.jsonl", max_bytes=1000)
    findings = CapacityProbe(tmp_path, expectations=(expectation,)).run()
    (breach,) = _breaches(findings)
    # Path is reported relative to the data dir, so the domain is legible.
    assert breach.measured["path"] in ("crypto/rolling_ic.jsonl", "crypto\\rolling_ic.jsonl")


def test_findings_are_ordered_worst_first(tmp_path):
    _write(tmp_path / "warn.jsonl", 1500)
    _write(tmp_path / "crit.jsonl", 9000)
    probe = CapacityProbe(
        tmp_path,
        expectations=(
            _expectation(glob="warn.jsonl", max_bytes=1000),
            _expectation(glob="crit.jsonl", max_bytes=1000),
        ),
    )
    severities = [f.severity for f in _breaches(probe.run())]
    assert severities == [Severity.CRITICAL, Severity.WARN]


def test_summary_is_emitted_even_when_breaches_exist(tmp_path):
    _write(tmp_path / "big.jsonl", 9000)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    assert _summary(findings).measured["files_matched"] == 1


def test_remedy_names_the_consumer_and_the_tuning_knob(tmp_path):
    _write(tmp_path / "big.jsonl", 9000)
    findings = CapacityProbe(tmp_path, expectations=(_expectation(max_bytes=1000),)).run()
    (breach,) = _breaches(findings)
    assert "FakeConsumer" in breach.remedy
    assert "max_bytes" in breach.remedy


# ── the shipped table and the protocol ───────────────────────────────────────


def test_conforms_to_the_probe_protocol():
    probe = CapacityProbe()
    assert isinstance(probe, Probe)
    assert probe.name == "capacity"
    assert probe.summary


def test_default_data_dir_is_the_repo_data_dir():
    assert CapacityProbe()._data_dir.name == "data"


def test_shipped_expectations_are_wellformed():
    assert _EXPECTATIONS
    for expectation in _EXPECTATIONS:
        assert expectation.glob
        assert expectation.max_bytes > 0
        # A threshold without a named consumer is unauditable — nobody can tell
        # later whether it is still the right number.
        assert expectation.consumer
        assert expectation.note
        if expectation.bytes_per_line is not None:
            assert expectation.bytes_per_line > 0


def test_shipped_globs_are_unique():
    globs = [e.glob for e in _EXPECTATIONS]
    assert len(globs) == len(set(globs))


def test_validator_decisions_bytes_per_line_matches_the_census():
    """Guards the divisor against drift away from the number it came from."""
    decisions = next(e for e in _EXPECTATIONS if e.glob == "validator_decisions.jsonl")
    assert decisions.bytes_per_line == round(INCIDENT_SIZE_BYTES / INCIDENT_LINES)


def test_shipped_expectations_run_against_a_real_data_dir(tmp_path):
    """The shipped table must survive a real directory, not just fixtures."""
    _write(tmp_path / "validator_decisions.jsonl", 10)
    findings = CapacityProbe(tmp_path).run()
    summary = _summary(findings)
    assert summary.measured["files_matched"] == 1
    assert "validator_outcomes.jsonl" in summary.measured["globs_without_match"]
