"""Tests for the ``units`` probe — systemd memory versus declared cap.

Every test runs on a laptop with no systemd, no user manager and no database:
the systemctl calls go through an injected runner and ``/proc/meminfo`` through
a tmp_path file. The one test that touches the real environment asserts only
the property that must hold everywhere ("skip cleanly or return findings"), so
it passes on macOS and on the Linux runners alike.

The numbers in the fixtures are the 2026-07-31 incident's: sibyl-paper-crypto
at ~12.3 GiB with MemoryMax=infinity on a 58 GB box.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.doctor.probe import Finding, Probe, Severity, SkipProbe
from sibyl.doctor.probes.units import CommandResult, UnitsProbe

# The incident's actual reading: 12,888,528 kB as reported at the time.
CRYPTO_BYTES = 12_888_528 * 1024
# A 58 GB box, in the kB /proc/meminfo prints.
MEM_TOTAL_KB = 60_817_408
MEM_AVAILABLE_KB = 41_000_000


def write_meminfo(tmp_path, *, total_kb=MEM_TOTAL_KB, available_kb=MEM_AVAILABLE_KB) -> str:
    """Write a /proc/meminfo-shaped file and return its path."""
    path = tmp_path / "meminfo"
    path.write_text(
        f"MemTotal:       {total_kb} kB\n"
        f"MemFree:         1234567 kB\n"
        f"MemAvailable:   {available_kb} kB\n"
        f"Buffers:          123456 kB\n",
        encoding="utf-8",
    )
    return str(path)


def show_block(
    unit: str,
    *,
    current: str = "1073741824",
    memory_max: str = "infinity",
    memory_high: str = "infinity",
    active: str = "active",
    sub: str = "running",
    pid: str = "4242",
) -> str:
    """One unit's block of `systemctl show` output, in the order systemd prints it.

    THE ORDER IS THE POINT. This helper used to put ``Id`` first, which is the
    one order gmk never produces: systemd 257 prints properties in ITS order,
    so ``MainPID``/``Memory*`` come BEFORE ``Id`` and ``ActiveState``/``SubState``
    after it, with a blank line between units (see
    ``fixtures/gmk_systemctl_show_user_2026-09-10.txt``). A fixture that led
    with ``Id`` could not fail against a parser that split records on the next
    ``Id`` — which is exactly how issue #2172 survived a green suite.
    """
    return (
        f"MainPID={pid}\n"
        f"MemoryCurrent={current}\n"
        f"MemoryHigh={memory_high}\n"
        f"MemoryMax={memory_max}\n"
        f"Id={unit}\n"
        f"ActiveState={active}\n"
        f"SubState={sub}\n"
        "\n"
    )


def list_line(unit: str, *, active: str = "active", sub: str = "running") -> str:
    return f"{unit} loaded {active} {sub} Some sibyl daemon"


class FakeSystemctl:
    """Records every argv it is asked to run and replays canned output.

    Recording is not incidental — ``test_probe_issues_only_read_only_commands``
    asserts on it, because "the probe is read-only" is a property of the
    commands actually issued, not of the docstring claiming it.
    """

    def __init__(self, *, list_result: CommandResult, show_result: CommandResult) -> None:
        self.list_result = list_result
        self.show_result = show_result
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout_seconds: float) -> CommandResult:
        self.calls.append(list(argv))
        self.timeout_seconds = timeout_seconds
        if "list-units" in argv:
            return self.list_result
        return self.show_result


def make_probe(tmp_path, *, listing: str, show: str, **kwargs) -> tuple[UnitsProbe, FakeSystemctl]:
    runner = FakeSystemctl(
        list_result=CommandResult(0, stdout=listing),
        show_result=CommandResult(0, stdout=show),
    )
    probe = UnitsProbe(meminfo_path=write_meminfo(tmp_path, **kwargs), runner=runner)
    return probe, runner


def by_severity(findings: list[Finding], severity: Severity) -> list[Finding]:
    return [f for f in findings if f.severity is severity]


# ---------------------------------------------------------------------------
# Wrong environment — the probe must skip, never fake an all-clear
# ---------------------------------------------------------------------------


def test_skips_cleanly_when_systemctl_is_absent(monkeypatch, tmp_path):
    """A macOS dev box has no systemctl at all: that is a skip, not a failure."""
    import shutil

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    probe = UnitsProbe(meminfo_path=write_meminfo(tmp_path))

    with pytest.raises(SkipProbe) as excinfo:
        probe.run()

    assert "systemctl" in str(excinfo.value)


def test_skips_when_user_manager_is_not_running(tmp_path):
    """systemd exists but no user bus — e.g. a headless box without lingering."""
    runner = FakeSystemctl(
        list_result=CommandResult(1, stderr="Failed to connect to bus: No medium found\n"),
        show_result=CommandResult(0),
    )
    probe = UnitsProbe(meminfo_path=write_meminfo(tmp_path), runner=runner)

    with pytest.raises(SkipProbe) as excinfo:
        probe.run()

    assert "Failed to connect to bus" in str(excinfo.value)


def test_skip_is_raised_when_run_is_called_not_when_iterated(monkeypatch, tmp_path):
    """run() must not be a generator, or SkipProbe would surface at iteration."""
    import shutil

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(SkipProbe):
        UnitsProbe(meminfo_path=write_meminfo(tmp_path)).run()


def test_real_environment_either_skips_or_reports(tmp_path):
    """Whatever host runs this, the probe skips cleanly or returns findings.

    Deliberately environment-agnostic: on macOS it exercises the SkipProbe
    path, on the Linux runners the live systemctl path. What it forbids is the
    third outcome — an unexpected exception, or a silent empty result that
    would read as 'checked, all clear'.
    """
    try:
        findings = UnitsProbe().run()
    except SkipProbe:
        return
    assert findings, "a probe that ran must say something, even if only NOTE"
    assert all(f.probe == "units" for f in findings)


def test_no_sibyl_units_is_a_note_not_silence(tmp_path):
    """A Linux box with systemd but no sibyl units: a measured zero, reported."""
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("ssh-agent.service") + "\n" + list_line("pipewire.service"),
        show="",
    )

    findings = probe.run()

    assert len(findings) == 1
    assert findings[0].severity is Severity.NOTE
    assert findings[0].measured["units_matching_prefix"] == 0
    assert findings[0].measured["services_listed"] == 2


# ---------------------------------------------------------------------------
# The incident this probe exists for
# ---------------------------------------------------------------------------


def test_uncapped_large_running_unit_is_critical(tmp_path):
    """sibyl-paper-crypto at 12.3 GiB with MemoryMax=infinity on a 58 GB box."""
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-crypto.service"),
        show=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
    )

    findings = probe.run()
    critical = by_severity(findings, Severity.CRITICAL)

    assert len(critical) == 1
    finding = critical[0]
    assert "sibyl-paper-crypto.service" in finding.headline
    assert finding.measured["memory_current_bytes"] == CRYPTO_BYTES
    assert finding.measured["memory_max_bytes"] is None
    assert finding.measured["memory_max_raw"] == "infinity"


def test_critical_finding_carries_both_operands_of_its_percentage(tmp_path):
    """The design rule: a share goes in `inferred`, its inputs in `measured`."""
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-crypto.service"),
        show=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
    )

    finding = by_severity(probe.run(), Severity.CRITICAL)[0]

    # The percentage is derived, so it must not be the only place the numbers
    # appear — both operands are present and the prose names them.
    assert "%" in (finding.inferred or "")
    assert finding.measured["memory_current_bytes"] == CRYPTO_BYTES
    assert finding.measured["mem_total_kb"] == MEM_TOTAL_KB
    assert "memory_current_bytes" in (finding.inferred or "")
    assert "mem_total_kb" in (finding.inferred or "")
    # And the headline must not smuggle a ratio in on its own.
    assert "%" not in finding.headline


def test_every_derived_percentage_names_measured_keys(tmp_path):
    """Applied to the whole finding set, not just the CRITICAL one."""
    probe, _ = make_probe(
        tmp_path,
        listing="\n".join(
            [
                list_line("sibyl-paper-crypto.service"),
                list_line("sibyl-paper-equities.service"),
                list_line("sibyl-festina-execute.service"),
            ]
        ),
        show="\n".join(
            [
                show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
                show_block(
                    "sibyl-paper-equities.service",
                    current=str(int(2 * 1024**3 * 0.95)),
                    memory_max=str(2 * 1024**3),
                ),
                show_block("sibyl-festina-execute.service", current="104857600"),
            ]
        ),
    )

    findings = probe.run()

    assert findings
    for finding in findings:
        assert finding.measured, "measured is required by the contract"
        if "%" in finding.headline:
            pytest.fail(f"derived share in headline of {finding.headline!r}")
        if finding.inferred and "%" in finding.inferred:
            # Whichever ratio it is, at least one operand key must be named in
            # the prose and present in measured.
            named = [k for k in finding.measured if k in finding.inferred]
            assert named, f"{finding.headline!r} shows a share naming no measured key"


def test_verdicts_carry_the_threshold_they_were_judged_against(tmp_path):
    """A severity is derived too, so its comparand belongs in `measured`.

    Without this a reader who disagrees with a CRITICAL has to read the probe's
    source to find out what "large" meant.
    """
    probe, _ = make_probe(
        tmp_path,
        listing="\n".join(
            [list_line("sibyl-paper-crypto.service"), list_line("sibyl-paper-equities.service")]
        ),
        show="\n".join(
            [
                show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
                show_block(
                    "sibyl-paper-equities.service",
                    current=str(int(2 * 1024**3 * 0.95)),
                    memory_max=str(2 * 1024**3),
                ),
            ]
        ),
    )

    findings = probe.run()

    critical = by_severity(findings, Severity.CRITICAL)[0]
    assert critical.measured["large_share_of_host_threshold"] == pytest.approx(0.10)
    near_cap = [f for f in by_severity(findings, Severity.WARN) if "against a" in f.headline][0]
    assert near_cap.measured["hot_share_of_cap_threshold"] == pytest.approx(0.80)
    assert findings[0].measured["low_headroom_share_threshold"] == pytest.approx(0.10)


def test_uncapped_but_small_units_aggregate_to_one_warn(tmp_path):
    """The 23-uncapped-units fact is one systemic finding, not 23 alarms."""
    units = [f"sibyl-paper-{n}.service" for n in ("nfl", "mlb", "nhl", "weather")]
    probe, _ = make_probe(
        tmp_path,
        listing="\n".join(list_line(u) for u in units),
        show="\n".join(show_block(u, current="52428800") for u in units),
    )

    findings = probe.run()
    warns = [
        f for f in by_severity(findings, Severity.WARN) if "no effective MemoryMax" in f.headline
    ]

    assert len(warns) == 1
    assert warns[0].headline.startswith("4 running sibyl units")
    assert warns[0].measured["uncapped_unit_count"] == 4
    # Every unit's raw byte count survives into measured — aggregating the
    # finding must not aggregate away the evidence.
    per_unit = warns[0].measured["memory_current_bytes_by_unit"]
    assert set(per_unit) == set(units)
    assert all(v == 52428800 for v in per_unit.values())


def test_capped_unit_above_eighty_percent_warns(tmp_path):
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-equities.service"),
        show=show_block(
            "sibyl-paper-equities.service",
            current=str(int(2 * 1024**3 * 0.91)),
            memory_max=str(2 * 1024**3),
        ),
    )

    findings = probe.run()
    warns = [f for f in by_severity(findings, Severity.WARN) if "against a" in f.headline]

    assert len(warns) == 1
    assert warns[0].measured["memory_max_bytes"] == 2 * 1024**3
    assert "91" in (warns[0].inferred or "")


def test_capped_unit_well_below_cap_is_ok(tmp_path):
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-equities.service"),
        show=show_block(
            "sibyl-paper-equities.service",
            current=str(256 * 1024**2),
            memory_max=str(2 * 1024**3),
        ),
    )

    findings = probe.run()
    oks = by_severity(findings, Severity.OK)

    assert len(oks) == 1
    assert oks[0].measured["capped_ok_unit_count"] == 1
    assert oks[0].measured["memory_max_bytes_by_unit"] == {
        "sibyl-paper-equities.service": 2 * 1024**3
    }
    assert not by_severity(findings, Severity.CRITICAL)


def test_cap_at_or_above_host_ram_is_not_treated_as_protection(tmp_path):
    """A 64 GB cap on a 58 GB box is a declaration, not a limit."""
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-crypto.service"),
        show=show_block(
            "sibyl-paper-crypto.service",
            current=str(CRYPTO_BYTES),
            memory_max=str(64 * 1024**3),
        ),
    )

    critical = by_severity(probe.run(), Severity.CRITICAL)

    assert len(critical) == 1
    # The declared cap is still reported raw — the judgement is in `inferred`.
    assert critical[0].measured["memory_max_bytes"] == 64 * 1024**3
    assert "host RAM" in (critical[0].inferred or "")


def test_inactive_units_do_not_produce_findings(tmp_path):
    """A dead unit holds no memory; reporting it would be noise, not signal."""
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-allocate.service", active="inactive", sub="dead"),
        show=show_block(
            "sibyl-allocate.service",
            current="[not set]",
            active="inactive",
            sub="dead",
        ),
    )

    findings = probe.run()

    assert [f.severity for f in findings] == [Severity.NOTE]  # the host finding only
    assert findings[0].measured["units_running"] == 0
    assert findings[0].measured["units_matching_prefix"] == 1


# ---------------------------------------------------------------------------
# Absent measurements must never be rendered as measured zeros
# ---------------------------------------------------------------------------


def test_running_unit_without_accounting_is_not_reported_as_zero(tmp_path):
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-nfl.service"),
        show=show_block("sibyl-paper-nfl.service", current="[not set]"),
    )

    findings = probe.run()
    warns = [f for f in by_severity(findings, Severity.WARN) if "no MemoryCurrent" in f.headline]

    assert len(warns) == 1
    assert warns[0].measured["units"] == ["sibyl-paper-nfl.service"]
    # The literal the manager printed, quoted rather than assumed.
    assert warns[0].measured["memory_current_raw_by_unit"] == {
        "sibyl-paper-nfl.service": "[not set]"
    }
    assert warns[0].headline.startswith("1 running sibyl unit ")
    # It must not have been folded into any byte-count aggregate as a zero.
    for finding in findings:
        per_unit = finding.measured.get("memory_current_bytes_by_unit", {})
        assert "sibyl-paper-nfl.service" not in per_unit


def test_uint64_max_sentinel_is_treated_as_unset(tmp_path):
    """Older systemd prints UINT64_MAX where newer prints `infinity`."""
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-crypto.service"),
        show=show_block(
            "sibyl-paper-crypto.service",
            current=str(CRYPTO_BYTES),
            memory_max=str(2**64 - 1),
        ),
    )

    critical = by_severity(probe.run(), Severity.CRITICAL)

    assert len(critical) == 1
    assert critical[0].measured["memory_max_bytes"] is None
    assert critical[0].measured["memory_max_raw"] == str(2**64 - 1)


# ---------------------------------------------------------------------------
# Host totals
# ---------------------------------------------------------------------------


def test_host_totals_are_reported_in_the_kb_the_kernel_printed(tmp_path):
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-crypto.service"),
        show=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
    )

    host = probe.run()[0]

    assert host.measured["mem_total_kb"] == MEM_TOTAL_KB
    assert host.measured["mem_available_kb"] == MEM_AVAILABLE_KB


def test_low_host_headroom_warns(tmp_path):
    probe, _ = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-crypto.service"),
        show=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
        available_kb=int(MEM_TOTAL_KB * 0.04),
    )

    host = probe.run()[0]

    assert host.severity is Severity.WARN
    assert host.remedy


def test_missing_meminfo_still_reports_units(tmp_path):
    """No /proc on macOS — the per-unit answers must survive its absence."""
    runner = FakeSystemctl(
        list_result=CommandResult(0, stdout=list_line("sibyl-paper-crypto.service")),
        show_result=CommandResult(
            0, stdout=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES))
        ),
    )
    probe = UnitsProbe(meminfo_path=str(tmp_path / "absent"), runner=runner)

    findings = probe.run()

    assert findings[0].measured["mem_total_kb"] is None
    assert "unavailable" in findings[0].headline
    # 12.3 GiB clears the absolute fallback threshold even without host context.
    assert by_severity(findings, Severity.CRITICAL)


# ---------------------------------------------------------------------------
# Hard rules: read-only, short timeout, never silently empty
# ---------------------------------------------------------------------------


def test_probe_issues_only_read_only_commands(tmp_path):
    probe, runner = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-crypto.service"),
        show=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
    )

    probe.run()

    assert runner.calls
    mutating = {
        "start",
        "stop",
        "restart",
        "reload",
        "kill",
        "enable",
        "disable",
        "set-property",
        "daemon-reload",
        "reset-failed",
    }
    for argv in runner.calls:
        assert argv[0] == "systemctl"
        verbs = [a for a in argv[1:] if not a.startswith("-")]
        assert verbs[0] in {"show", "list-units"}, argv
        assert not mutating.intersection(argv), argv


def test_a_mutating_command_is_refused_by_construction():
    """The read-only rule is enforced, not merely documented."""
    probe = UnitsProbe(runner=lambda argv, timeout: CommandResult(0))

    with pytest.raises(AssertionError, match="non-read-only"):
        probe._run(["systemctl", "--user", "restart", "sibyl-paper-crypto.service"])


def test_timeout_is_short_and_passed_through(tmp_path):
    probe, runner = make_probe(
        tmp_path,
        listing=list_line("sibyl-paper-crypto.service"),
        show=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
    )

    probe.run()

    # An unhealthy box is exactly when systemctl blocks, so the budget must
    # stay small enough that `sibyl doctor` still returns during an incident.
    assert runner.timeout_seconds <= 10


def test_hung_systemctl_reports_a_warning_rather_than_skipping(tmp_path):
    """A hang is a symptom of the very problem being investigated."""
    runner = FakeSystemctl(
        list_result=CommandResult(-1, stderr="timed out after 5.0s", timed_out=True),
        show_result=CommandResult(0),
    )
    probe = UnitsProbe(meminfo_path=write_meminfo(tmp_path), runner=runner)

    findings = probe.run()

    assert len(findings) == 1
    assert findings[0].severity is Severity.WARN
    assert findings[0].measured["timeout_seconds"] == 5.0
    assert "did not answer" in findings[0].headline


def test_unreadable_properties_never_read_as_all_clear(tmp_path):
    runner = FakeSystemctl(
        list_result=CommandResult(0, stdout=list_line("sibyl-paper-crypto.service")),
        show_result=CommandResult(1, stderr="Failed to get properties\n"),
    )
    probe = UnitsProbe(meminfo_path=write_meminfo(tmp_path), runner=runner)

    findings = probe.run()

    assert len(findings) == 1
    assert findings[0].severity is Severity.WARN
    assert findings[0].measured["units"] == ["sibyl-paper-crypto.service"]


def test_every_finding_carries_measured_values(tmp_path):
    """The contract raises on an empty `measured`; assert we never rely on that."""
    probe, _ = make_probe(
        tmp_path,
        listing="\n".join(
            [
                list_line("sibyl-paper-crypto.service"),
                list_line("sibyl-paper-nfl.service"),
                list_line("sibyl-paper-equities.service"),
                list_line("sibyl-festina-execute.service"),
            ]
        ),
        show="\n".join(
            [
                show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
                show_block("sibyl-paper-nfl.service", current="[not set]"),
                show_block(
                    "sibyl-paper-equities.service",
                    current=str(int(2 * 1024**3 * 0.95)),
                    memory_max=str(2 * 1024**3),
                ),
                show_block(
                    "sibyl-festina-execute.service",
                    current="104857600",
                    memory_max=str(2 * 1024**3),
                ),
            ]
        ),
    )

    findings = probe.run()

    assert {f.severity for f in findings} >= {Severity.CRITICAL, Severity.WARN, Severity.OK}
    for finding in findings:
        assert finding.measured
        assert finding.probe == "units"


# ---------------------------------------------------------------------------
# Parsing details that a systemd version bump could break
# ---------------------------------------------------------------------------


def id_first_block(unit: str, *, current: str, memory_max: str = "infinity") -> str:
    """A block with ``Id`` FIRST and no trailing blank line.

    The shape systemd < 209 produced, and the only shape in which the ``Id``
    fallback can split correctly: when a manager both omits the blank line and
    prints ``Id`` last, the boundary is genuinely ambiguous and the parser is
    best-effort. Do not use this helper as the general fixture — see
    ``show_block``.
    """
    return (
        f"Id={unit}\n"
        f"MemoryCurrent={current}\n"
        f"MemoryMax={memory_max}\n"
        f"MemoryHigh=infinity\n"
        f"ActiveState=active\n"
        f"SubState=running\n"
        f"MainPID=4242\n"
    )


def test_show_output_is_split_per_unit_without_relying_on_blank_lines(tmp_path):
    """Some systemd versions omit the blank line between property blocks."""
    probe, _ = make_probe(
        tmp_path,
        listing="\n".join(
            [list_line("sibyl-paper-crypto.service"), list_line("sibyl-paper-nfl.service")]
        ),
        show=(
            id_first_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES))
            + id_first_block("sibyl-paper-nfl.service", current="104857600")
        ),
    )

    findings = probe.run()

    assert findings[0].measured["units_running"] == 2
    critical = by_severity(findings, Severity.CRITICAL)
    assert [f.measured["unit"] for f in critical] == ["sibyl-paper-crypto.service"]


def test_status_bullet_prefix_is_stripped_from_unit_names(tmp_path):
    probe, _ = make_probe(
        tmp_path,
        listing="● sibyl-paper-crypto.service loaded active running Sibyl crypto paper trader",
        show=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
    )

    findings = probe.run()

    assert findings[0].measured["units_matching_prefix"] == 1
    assert by_severity(findings, Severity.CRITICAL)


def test_non_sibyl_units_are_counted_but_not_probed(tmp_path):
    probe, runner = make_probe(
        tmp_path,
        listing="\n".join(
            [
                list_line("gh-runner.service"),
                list_line("sibyl-paper-crypto.service"),
                list_line("openclaw-gateway.service"),
            ]
        ),
        show=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
    )

    findings = probe.run()

    assert findings[0].measured["services_listed"] == 3
    assert findings[0].measured["units_matching_prefix"] == 1
    show_argv = next(a for a in runner.calls if "show" in a)
    assert "gh-runner.service" not in show_argv


def test_biggest_unit_is_reported_first(tmp_path):
    """During an incident the reader starts at the top of the list."""
    probe, _ = make_probe(
        tmp_path,
        listing="\n".join(
            [
                list_line("sibyl-paper-small.service"),
                list_line("sibyl-paper-crypto.service"),
            ]
        ),
        show="\n".join(
            [
                show_block("sibyl-paper-small.service", current=str(7 * 1024**3)),
                show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
            ]
        ),
    )

    critical = by_severity(probe.run(), Severity.CRITICAL)

    assert [f.measured["unit"] for f in critical] == [
        "sibyl-paper-crypto.service",
        "sibyl-paper-small.service",
    ]


def test_probe_satisfies_the_protocol():
    assert isinstance(UnitsProbe(), Probe)
    assert UnitsProbe().name == "units"
    assert UnitsProbe().summary


class TestUnreadableHostRamCannotProduceAnAllClear:
    """The all-clear must never rest on a comparison that did not run.

    `_effective_cap` treats a MemoryMax at/above host RAM as no cap at all,
    because the host OOM killer reaches the unit first. That demotion needs
    MemTotal. When /proc/meminfo is unreadable the comparison is IMPOSSIBLE — and
    the first version of this probe responded by accepting the declared cap,
    which turned the 2026-07-31 incident unit, at its incident size, into
    `OK | 1 running sibyl unit capped and well below the ceiling`.

    That is the precise defect this whole surface exists to prevent: a
    conclusion asserted in `inferred` whose input was never in `measured`, on an
    OK finding — the one nobody re-reads.
    """

    _INCIDENT_BYTES = 12888528 * 1024  # sibyl-paper-crypto at the incident, from ps

    def _findings(self, tmp_path, monkeypatch, *, memory_max: str):
        runner = FakeSystemctl(
            list_result=CommandResult(0, stdout=list_line("sibyl-paper-crypto.service")),
            show_result=CommandResult(
                0,
                stdout=show_block(
                    "sibyl-paper-crypto.service",
                    current=str(self._INCIDENT_BYTES),
                    memory_max=memory_max,
                ),
            ),
        )
        # No meminfo anywhere: the host-RAM comparison cannot be made.
        probe = UnitsProbe(meminfo_path=str(tmp_path / "does-not-exist"), runner=runner)
        return list(probe.run())

    def test_a_cap_above_host_ram_is_not_reported_as_protection(self, tmp_path, monkeypatch):
        # 64 GiB declared on a 58 GB box — a declaration, not a limit.
        findings = self._findings(tmp_path, monkeypatch, memory_max=str(64 * 1024**3))
        oks = by_severity(findings, Severity.OK)
        assert not any("well below the ceiling" in f.headline for f in oks), (
            "reported an all-clear for a 12.3 GiB unit whose cap was never "
            "compared against host RAM — the comparison could not run"
        )

    def test_the_incident_unit_is_still_flagged_without_meminfo(self, tmp_path, monkeypatch):
        findings = self._findings(tmp_path, monkeypatch, memory_max="infinity")
        assert any(f.severity >= Severity.WARN for f in findings), (
            "an uncapped 12.3 GiB daemon produced nothing above NOTE"
        )

    def test_an_all_clear_always_carries_the_host_ram_it_compared_against(self, tmp_path):
        """Whenever the OK bucket IS reached, its input must be present."""
        runner = FakeSystemctl(
            list_result=CommandResult(0, stdout=list_line("sibyl-small.service")),
            show_result=CommandResult(
                0,
                stdout=show_block(
                    "sibyl-small.service",
                    current=str(100 * 1024**2),
                    memory_max=str(2 * 1024**3),
                ),
            ),
        )
        probe = UnitsProbe(meminfo_path=write_meminfo(tmp_path), runner=runner)
        oks = [f for f in probe.run() if "well below the ceiling" in f.headline]
        assert oks, "expected the capped-and-small unit to reach the OK bucket"
        assert oks[0].measured.get("mem_total_kb"), (
            "the all-clear asserts the cap is below host RAM but does not carry "
            "host RAM in `measured`, so the claim cannot be re-checked"
        )


# ---------------------------------------------------------------------------
# Issue #2172: gmk prints `Id` LAST, so a record cannot end at the next `Id`
# ---------------------------------------------------------------------------


class TestRealGmkShowOutput:
    """Parsed against a VERBATIM gmk dump, not a hand-written approximation.

    Provenance of ``fixtures/gmk_systemctl_show_user_2026-09-10.txt``: captured
    2026-09-10 by ``ssh gmk`` as user ``sibyl`` on host ``gmk``
    (systemd 257.13-1~deb13u1), running exactly the argv
    ``UnitsProbe._show_units`` builds::

        systemctl --user show sibyl-dashboard.service sibyl-apns-notifier.service \
            sibyl-daily-digest.service \
            -p Id -p MemoryCurrent -p MemoryMax -p MemoryHigh \
            -p ActiveState -p SubState -p MainPID

    Nothing was reordered, reformatted or trimmed. The bug in #2172 IS a
    property of the byte order, so a fixture that normalised it could not
    catch it. This host has no systemd (``systemctl: not found``), so the
    dump is replayed through the injected runner and nothing shells out.
    """

    FIXTURE = Path(__file__).parent / "fixtures" / "gmk_systemctl_show_user_2026-09-10.txt"

    # What the fixture actually says, keyed by unit — the assertions below are
    # these bytes, not a re-derivation.
    DASHBOARD = "sibyl-dashboard.service"
    APNS = "sibyl-apns-notifier.service"
    DIGEST = "sibyl-daily-digest.service"

    def dump(self) -> str:
        return self.FIXTURE.read_text(encoding="utf-8")

    def test_fixture_is_the_shape_the_parser_must_survive(self):
        """Guard the fixture itself: `Id` last, blank line between units."""
        text = self.dump()
        blocks = [b for b in text.strip().split("\n\n") if b.strip()]
        assert len(blocks) == 3, "gmk separates units with a blank line"
        for block in blocks:
            keys = [line.split("=", 1)[0] for line in block.splitlines()]
            assert keys[0] == "MainPID", f"expected MainPID first, got {keys[0]}"
            assert keys.index("Id") == 4, f"expected Id at index 4, got {keys.index('Id')}"
            assert keys[-1] == "SubState", "ActiveState/SubState follow Id on gmk"

    def test_each_unit_keeps_its_own_pid_and_memory(self):
        """The regression: properties must not slide onto the previous unit.

        Under the `Id`-boundary split, ``sibyl-dashboard.service`` was reported
        with ``sibyl-apns-notifier``'s 21 MB and pid 7119, and the LAST unit in
        the dump lost its MainPID/Memory* entirely.
        """
        probe = UnitsProbe(runner=lambda argv, timeout: CommandResult(0))
        units = {u.unit: u for u in probe._parse_show(self.dump())[0]}

        assert list(units) == [self.DASHBOARD, self.APNS, self.DIGEST]

        assert units[self.DASHBOARD].main_pid == 9942
        assert units[self.DASHBOARD].current_raw == "9812504576"
        assert units[self.DASHBOARD].max_raw == "infinity"
        assert units[self.DASHBOARD].active_state == "active"
        assert units[self.DASHBOARD].sub_state == "running"

        assert units[self.APNS].main_pid == 7119
        assert units[self.APNS].current_raw == "21778432"
        assert units[self.APNS].max_raw == "536870912"

        assert units[self.DIGEST].main_pid is None, "MainPID=0 is 'no process', not pid 0"
        assert units[self.DIGEST].current_raw == "[not set]"
        assert units[self.DIGEST].active_state == "failed"

    def test_probe_attributes_the_9_8_gb_reading_to_the_dashboard(self, tmp_path):
        """End-to-end, not just the helper: the finding must name the right unit."""
        listing = "\n".join(
            [
                list_line(self.DASHBOARD),
                list_line(self.APNS),
                list_line(self.DIGEST, active="failed", sub="failed"),
            ]
        )
        probe, _ = make_probe(tmp_path, listing=listing, show=self.dump())
        findings = probe.run()

        uncapped_large = [f for f in findings if f.measured.get("unit") == self.DASHBOARD]
        assert uncapped_large, (
            "the 9.8 GB uncapped reading was not attributed to sibyl-dashboard.service"
        )
        assert uncapped_large[0].measured["memory_current_bytes"] == 9812504576
        assert not any(f.measured.get("unit") == self.APNS for f in findings), (
            "the 21 MB capped unit must not be escalated"
        )

    def test_a_record_with_no_id_is_counted_not_dropped(self, tmp_path):
        """A block systemd truncated is an error row, never a silent skip."""
        headless = "MainPID=11\nMemoryCurrent=1024\nMemoryMax=infinity\n\n"
        probe, _ = make_probe(
            tmp_path,
            listing=list_line("sibyl-paper-crypto.service"),
            show=headless + show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
        )
        findings = probe.run()

        host = findings[0]
        assert host.measured["show_records_without_id"] == 1
        anomalies = [f for f in findings if f.measured.get("records_without_id")]
        assert anomalies, "a record with no Id vanished without a finding"
        assert anomalies[0].severity >= Severity.WARN
