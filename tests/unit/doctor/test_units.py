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
from sibyl.doctor.probes.units import CommandResult, UnitsProbe, split_show_records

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
    load_state: str = "loaded",
) -> str:
    """One unit's block of `systemctl show` output, in the order systemd prints it.

    THE ORDER IS THE POINT. This helper used to put ``Id`` first, which is the
    one order gmk never produces: systemd 257 prints properties in ITS order,
    so ``MainPID``/``Memory*`` come BEFORE ``Id`` and ``ActiveState``/``SubState``
    after it, with a blank line between units (see
    ``fixtures/gmk_systemctl_show_user_2026-09-16.txt``). A fixture that led
    with ``Id`` could not fail against a parser that split records on the next
    ``Id`` — which is exactly how issue #2172 survived a green suite.
    ``test_show_block_helper_keeps_modelling_the_real_property_order`` pins this
    order, because the helper drifting back is how the miss recurs.

    ``load_state`` sits immediately after ``Id``, which is where gmk prints it
    once ``-p LoadState`` is asked for (verbatim, 2026-09-16). It defaults to
    ``"loaded"`` because that is what a real unit answers; ``"not-found"`` is
    the phantom of issue #2178, whose every OTHER property is identical to an
    idle unit's.
    """
    return (
        f"MainPID={pid}\n"
        f"MemoryCurrent={current}\n"
        f"MemoryHigh={memory_high}\n"
        f"MemoryMax={memory_max}\n"
        f"Id={unit}\n"
        f"LoadState={load_state}\n"
        f"ActiveState={active}\n"
        f"SubState={sub}\n"
        "\n"
    )


def list_line(
    unit: str, *, active: str = "active", sub: str = "running", load: str = "loaded"
) -> str:
    """One `list-units --no-legend --plain` row.

    ``load`` is the LOAD column. It really can read ``not-found`` for a unit the
    manager still lists — verbatim from gmk's user manager, 2026-09-16:
    ``postgresql.service not-found inactive dead postgresql.service``.
    """
    return f"{unit} {load} {active} {sub} Some sibyl daemon"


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

    Not gmk's shape (see ``show_block``): this models an answer whose blank-line
    separators are missing, which is the only case where the parser has to cut
    at an ``Id``. Cutting there is correct ONLY because ``Id`` comes first here
    — with gmk's ordering the same cut is the #2172 misattribution, which is why
    the parser counts every such cut instead of trusting it.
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


def test_show_block_helper_keeps_modelling_the_real_property_order(tmp_path):
    """Guard the HELPER, not only the on-disk fixture.

    Every non-fixture test in this file feeds `show_block`. #2172 survived a
    green suite because that helper emitted an order gmk never produces, so a
    future tidy-up that puts `Id` back on the first line has to fail here.
    """
    keys = [line.split("=", 1)[0] for line in show_block("sibyl-x.service").splitlines() if line]
    assert keys[0] == "MainPID", "Id-first is the one order the real manager never prints"
    assert keys.index("Id") == 4
    assert keys[-1] == "SubState"
    assert keys[5] == "LoadState", (
        "gmk prints LoadState immediately after Id; a helper that omits it lets a "
        "phantom unit model as a real one (#2178)"
    )
    assert show_block("sibyl-x.service").endswith("\n\n"), "units are blank-line separated"


def test_show_output_is_split_per_unit_without_relying_on_blank_lines(tmp_path):
    """Some systemd versions omit the blank line between property blocks.

    The split still happens — and is REPORTED, because the parser cannot know
    that this particular no-separator output put `Id` first (the only ordering
    in which that cut is correct).
    """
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
    assert findings[0].measured["show_blocks_split_on_id"] == 1
    assert findings[0].measured["show_records_unattributable"] == 0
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
    (systemd 257.13-1~deb13u1). This is the dump issue #2172 was diagnosed
    from, and the assertions below are ITS bytes — pid 9942, the 9.8 GiB
    reading — so it is never re-captured.

    The probe's argv has since gained ``-p LoadState`` (#2178). That contract is
    pinned against ``CURRENT_ARGV_FIXTURE``
    (``gmk_systemctl_show_user_2026-09-16.txt``), the same three units captured
    2026-09-16 with the current list::

        systemctl --user show sibyl-dashboard.service sibyl-apns-notifier.service \
            sibyl-daily-digest.service \
            -p Id -p LoadState -p MemoryCurrent -p MemoryMax -p MemoryHigh \
            -p ActiveState -p SubState -p MainPID

    Nothing was reordered, reformatted or trimmed. The bug in #2172 IS a
    property of the byte order, so a fixture that normalised it could not
    catch it. This host has no systemd (``systemctl: not found``), so the
    dump is replayed through the injected runner and nothing shells out.
    """

    FIXTURE = Path(__file__).parent / "fixtures" / "gmk_systemctl_show_user_2026-09-10.txt"
    # The SAME three units re-captured with the probe's current `-p` list (which
    # now includes LoadState). Kept separate because the assertions in this class
    # are the 09-10 dump's own numbers — pid 9942, the 9.8 GiB reading — and a
    # re-capture moves them. Only the argv contract follows the probe.
    CURRENT_ARGV_FIXTURE = (
        Path(__file__).parent / "fixtures" / "gmk_systemctl_show_user_2026-09-16.txt"
    )

    # What the fixture actually says, keyed by unit — the assertions below are
    # these bytes, not a re-derivation.
    DASHBOARD = "sibyl-dashboard.service"
    APNS = "sibyl-apns-notifier.service"
    DIGEST = "sibyl-daily-digest.service"

    def dump(self) -> str:
        return self.FIXTURE.read_text(encoding="utf-8")

    def test_fixture_is_the_shape_the_parser_must_survive(self):
        """Guard the fixture itself: `Id` mid-block (index 4 of 7), blank-line separated."""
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

        Under the `Id`-boundary split on THIS dump, ``sibyl-dashboard`` was
        reported with apns-notifier's pid 7119 and 21 MB, apns-notifier
        inherited the digest's ``[not set]``, the final record kept no memory
        keys at all, and the 9.8 GB reading appeared nowhere.
        """
        probe = UnitsProbe(runner=lambda argv, timeout: CommandResult(0))
        parsed, anomalies = probe._parse_show(self.dump())
        units = {u.unit: u for u in parsed}

        assert anomalies.is_clean, "gmk's own output must leave nothing unplaced"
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
        assert host.measured["show_records_unattributable"] == 1
        assert host.measured["show_blocks_split_on_id"] == 0
        flagged = [
            f
            for f in findings
            if f.measured.get("show_records_unattributable") and "mem_total_kb" not in f.measured
        ]
        assert flagged, "a record with no Id vanished without a finding of its own"
        assert flagged[0].severity is Severity.ERROR, (
            "WARN exits 0 under the unattended default (cli/doctor_cli.py: "
            "_UNATTENDED_FAIL_FROM = Severity.CRITICAL), so a hole in the census "
            "would page nobody"
        )
        assert "could not be attributed to a unit" in flagged[0].headline

    def test_an_empty_id_names_no_unit(self, tmp_path):
        """`Id=` with no value is a block that names nothing, not a unit called ''."""
        empty_id = "MainPID=11\nMemoryCurrent=1024\nId=\nActiveState=active\nSubState=running\n\n"
        probe, _ = make_probe(
            tmp_path,
            listing=list_line("sibyl-paper-crypto.service"),
            show=empty_id + show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
        )
        findings = probe.run()

        assert findings[0].measured["show_records_unattributable"] == 1
        assert findings[0].measured["units_matching_prefix"] == 1
        assert not any(f.measured.get("unit") == "" for f in findings)

    def test_a_block_with_no_key_value_line_is_still_counted(self, tmp_path):
        """Output the parser throws away is exactly what #2172 cost."""
        junk = "Failed to get properties: Connection timed out\n\n"
        probe, _ = make_probe(
            tmp_path,
            listing=list_line("sibyl-paper-crypto.service"),
            show=junk + show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES)),
        )
        findings = probe.run()

        assert findings[0].measured["show_records_unattributable"] == 1
        assert any(f.severity is Severity.ERROR for f in findings)

    def test_id_mid_block_without_blank_lines_is_flagged_not_served(self, tmp_path):
        """The one shape where the `Id` fallback silently reproduces #2172.

        No blank-line separators AND `Id` printed after the memory properties:
        the cut lands after the NEXT unit's leading properties, so attribution
        is wrong and the parser cannot tell. It must therefore not be served as
        a measurement — the probe reports the shape instead.
        """
        fused = (
            "MainPID=9942\nMemoryCurrent=9812504576\nMemoryMax=infinity\nMemoryHigh=infinity\n"
            "Id=sibyl-a.service\nActiveState=active\nSubState=running\n"
            "MainPID=7119\nMemoryCurrent=21778432\nMemoryMax=infinity\nMemoryHigh=infinity\n"
            "Id=sibyl-b.service\nActiveState=active\nSubState=running\n"
        )
        records, anomalies = split_show_records(fused)

        assert [r["Id"] for r in records] == ["sibyl-a.service", "sibyl-b.service"]
        assert anomalies.unattributable == 0
        assert anomalies.id_split_blocks == 1, (
            "an Id-cut block is the #2172 shape and must be counted, not trusted"
        )

        probe, _ = make_probe(
            tmp_path,
            listing="\n".join([list_line("sibyl-a.service"), list_line("sibyl-b.service")]),
            show=fused,
        )
        findings = probe.run()
        assert findings[0].measured["show_blocks_split_on_id"] == 1
        errors = [f for f in findings if f.severity is Severity.ERROR]
        assert errors, "misattributed output was served with no instrument warning"
        assert "cut at an Id" in errors[0].headline

    def test_a_whitespace_only_separator_still_separates_units(self, tmp_path):
        """`\\n \\n` is a blank line to systemd and must be one here.

        Kills the `re.split(r"\\n\\s*\\n", ...)` -> `split("\\n\\n")` mutation:
        under that mutation this input fuses into one block, the `Id` fallback
        fires, and gmk's ordering misattributes exactly as #2172 did.
        """
        spaced = self.dump().replace("\n\n", "\n \n")
        records, anomalies = split_show_records(spaced)

        assert [r["Id"] for r in records] == [self.DASHBOARD, self.APNS, self.DIGEST]
        assert anomalies.is_clean
        assert records[0]["MainPID"] == "9942" and records[1]["MainPID"] == "7119"

    def test_the_fixture_is_the_argv_the_probe_actually_issues(self, tmp_path):
        """A fixture must model THIS probe's read, not a read like it.

        `fixtures/README.md` records the capture command. If `_show_units`
        changes its `-p` list, a "verbatim" dump silently stops modelling the
        probe's input — the same "fixture doesn't model the source" failure
        this class was written for. Not hypothetical: adding `-p LoadState` for
        #2178 is exactly such a change, which is why `CURRENT_ARGV_FIXTURE` was
        RE-CAPTURED rather than the README row edited to match.
        """
        probe, runner = make_probe(tmp_path, listing=list_line(self.DASHBOARD), show=self.dump())
        probe.run()

        show_argv = next(argv for argv in runner.calls if "show" in argv)
        requested = [argv for prev, argv in zip(show_argv, show_argv[1:]) if prev == "-p"]
        readme = (self.FIXTURE.parent / "README.md").read_text(encoding="utf-8")
        for prop in requested:
            assert f"-p {prop}" in readme, (
                f"the probe asks for {prop} but the recorded capture command does not"
            )
        assert "systemctl --user show" in readme

        # And the capture that CLAIMS to be the current argv must carry every
        # property the probe asks for. A README row is prose; these are bytes.
        captured = self.CURRENT_ARGV_FIXTURE.read_text(encoding="utf-8")
        keys = {line.split("=", 1)[0] for line in captured.splitlines() if "=" in line}
        assert set(requested) <= keys, (
            f"{self.CURRENT_ARGV_FIXTURE.name} is missing {sorted(set(requested) - keys)}; "
            "re-capture it with the probe's current -p list"
        )


# ---------------------------------------------------------------------------
# Issue #2178: rc=0 is not the same as "answered", and a count needs a scope
# ---------------------------------------------------------------------------


class TestAnswerWithHoles:
    """A `systemctl show` that exits 0 having named fewer units than it was asked.

    Provenance of the shape: on gmk, 2026-09-12, `systemctl --user show
    sibyl-dashboard.service --property=NoSuchProperty` exits 0 and prints ZERO
    bytes. A manager racing `list-units`, or partially hung, does the same for a
    real property list. Before the fix that answer walked into `_assess` as an
    empty unit list and came back out as the NOTE "0 of 0 sibyl units are
    running" — measured on the same host, verbatim:

        [NOTE] host has 24.67 GiB available of 58.68 GiB
               units_matching_prefix=0  units_running=0

    from a probe that had just listed two units.
    """

    LISTING = "\n".join(
        [list_line("sibyl-dashboard.service"), list_line("sibyl-paper-mlb.service")]
    )

    def test_empty_but_successful_show_is_an_error_not_a_clean_bill(self, tmp_path):
        probe, _ = make_probe(tmp_path, listing=self.LISTING, show="")

        findings = probe.run()

        errors = by_severity(findings, Severity.ERROR)
        assert errors, (
            "a show that named none of the units asked about produced no ERROR: "
            "the host finding's units_running=0 then reads as 'no daemon can eat "
            "the host', from an instrument that saw no daemon at all (#2178)"
        )
        err = errors[0]
        assert err.measured["show_units_requested"] == 2
        assert err.measured["show_units_accounted_for"] == 0
        assert err.measured["show_units_unaccounted_for"] == 2
        assert err.measured["unnamed_units_best_effort"] == [
            "sibyl-dashboard.service",
            "sibyl-paper-mlb.service",
        ]

    def test_the_error_names_the_scope_it_read(self, tmp_path):
        """Which manager was asked is the first thing a reader needs.

        The same unit name answers differently in the two scopes (see
        ``TestScopesDisagree``), so "0 of 2 answered" without a scope is not a
        checkable statement.
        """
        probe, _ = make_probe(tmp_path, listing=self.LISTING, show="")
        err = by_severity(probe.run(), Severity.ERROR)[0]

        assert err.measured["scope"] == "user"
        assert "user scope" in err.headline

        runner = FakeSystemctl(
            list_result=CommandResult(0, stdout=self.LISTING),
            show_result=CommandResult(0, stdout=""),
        )
        system = UnitsProbe(meminfo_path=write_meminfo(tmp_path), scope="system", runner=runner)
        err = by_severity(system.run(), Severity.ERROR)[0]
        assert err.measured["scope"] == "system"
        assert "system scope" in err.headline

    def test_a_partial_answer_is_an_error_too(self, tmp_path):
        """Two asked, one named back: the other is UNMEASURED, not idle."""
        probe, _ = make_probe(
            tmp_path,
            listing=self.LISTING,
            show=show_block("sibyl-dashboard.service", current="1048576"),
        )

        err = by_severity(probe.run(), Severity.ERROR)[0]

        assert err.measured["show_units_requested"] == 2
        assert err.measured["show_units_accounted_for"] == 1
        assert err.measured["unnamed_units_best_effort"] == ["sibyl-paper-mlb.service"]
        assert "only 1 of 2 units" in err.headline

    def test_error_not_warn_because_warn_exits_zero_unattended(self, tmp_path):
        """`cli/doctor_cli.py` sets `_UNATTENDED_FAIL_FROM = Severity.CRITICAL`.

        A WARN here would exit 0 and page nobody about a census with a hole in it.
        """
        probe, _ = make_probe(tmp_path, listing=self.LISTING, show="")
        holes = [f for f in probe.run() if "show_units_unaccounted_for" in f.measured]

        assert [f.severity for f in holes] == [Severity.ERROR]

    def test_a_complete_answer_raises_no_hole_finding(self, tmp_path):
        """The control: the check must not fire on the healthy path.

        Without this, "always ERROR" would pass every other test in this class.
        """
        probe, _ = make_probe(
            tmp_path,
            listing=self.LISTING,
            show=(
                show_block("sibyl-dashboard.service", current="1048576")
                + show_block("sibyl-paper-mlb.service", current="1048576")
            ),
        )

        findings = probe.run()

        assert not [f for f in findings if "show_units_unaccounted_for" in f.measured]
        assert not by_severity(findings, Severity.ERROR)

    def test_the_hole_is_reported_before_the_numbers_it_undermines(self, tmp_path):
        """Order matters on an incident page: the caveat must precede the counts."""
        probe, _ = make_probe(
            tmp_path,
            listing=self.LISTING,
            show=show_block("sibyl-dashboard.service", current="1048576"),
        )

        findings = probe.run()

        assert "show_units_unaccounted_for" in findings[0].measured, (
            "the host finding's units_running would otherwise be read first"
        )


class TestEveryFindingNamesItsScope:
    """A unit count with no scope on it is not a fact about the host.

    gmk runs ~200 unit FILES under both managers and they disagree; the probe
    reads exactly one of them per run. A per-unit remedy ("write a drop-in") is
    wrong in the other scope, so the scope has to ride on every finding, not
    only on the summary.
    """

    def test_scope_rides_on_every_finding_including_per_unit_ones(self, tmp_path):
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

        assert len(findings) >= 4
        for finding in findings:
            assert finding.measured.get("scope") == "user", (
                f"{finding.headline!r} carries no scope; a reader cannot tell which "
                "manager it describes, and the drop-in path in its remedy depends on it"
            )

    def test_the_drop_in_remedy_points_at_the_scope_that_was_read(self, tmp_path):
        """A drop-in under the wrong scope is a silent no-op on this unit."""
        runner = FakeSystemctl(
            list_result=CommandResult(0, stdout=list_line("sibyl-paper-crypto.service")),
            show_result=CommandResult(
                0, stdout=show_block("sibyl-paper-crypto.service", current=str(CRYPTO_BYTES))
            ),
        )
        probe = UnitsProbe(meminfo_path=write_meminfo(tmp_path), scope="system", runner=runner)

        critical = by_severity(probe.run(), Severity.CRITICAL)[0]

        assert "/etc/systemd/system/sibyl-paper-crypto.service.d/" in (critical.remedy or "")
        assert "/etc/systemd/user/" not in (critical.remedy or "")
        assert "systemctl daemon-reload" in (critical.remedy or "")

    def test_scope_selects_the_manager_that_is_actually_asked(self, tmp_path):
        """`--user` must be present for user scope and ABSENT for system scope."""
        for scope, expect_user_flag in (("user", True), ("system", False)):
            runner = FakeSystemctl(
                list_result=CommandResult(0, stdout=list_line("sibyl-paper-crypto.service")),
                show_result=CommandResult(
                    0, stdout=show_block("sibyl-paper-crypto.service", current="1048576")
                ),
            )
            UnitsProbe(meminfo_path=write_meminfo(tmp_path), scope=scope, runner=runner).run()
            assert runner.calls
            for argv in runner.calls:
                assert ("--user" in argv) is expect_user_flag, (scope, argv)

    def test_an_unknown_scope_is_refused_at_construction(self):
        with pytest.raises(ValueError, match="scope must be one of"):
            UnitsProbe(scope="session")

    def test_zero_units_is_a_zero_for_one_scope_not_for_the_host(self, tmp_path):
        """The NOTE must not upgrade a scope reading into a host claim.

        On gmk the system manager lists no `sibyl-dashboard*` service at all
        while the user manager has it active/running — measured 2026-09-12. The
        old text, "this host does not run the sibyl daemons", was false there.
        """
        runner = FakeSystemctl(
            list_result=CommandResult(0, stdout=list_line("ssh-agent.service")),
            show_result=CommandResult(0),
        )
        probe = UnitsProbe(meminfo_path=write_meminfo(tmp_path), scope="system", runner=runner)

        note = probe.run()[0]

        assert note.severity is Severity.NOTE
        assert note.measured["scope"] == "system"
        assert note.measured["scope_not_read"] == "user"
        assert "system scope" in note.headline
        assert "does not run the sibyl daemons" not in (note.inferred or ""), (
            "a zero in one manager is not a fact about the host"
        )
        assert "systemctl --user list-units" in (note.remedy or "")


class TestReconcilingOnRecordsNotNames:
    """A name the manager answers under a DIFFERENT `Id` is answered, not missing.

    Found by the PR #2200 panel (4 of 6 legs), and the mechanism is real —
    verbatim from gmk, 2026-09-12::

        $ systemctl show default.target --property=Id --property=Names
        Id=multi-user.target
        Names=multi-user.target runlevel4.target ... default.target ...

    `systemctl show <alias>` answers with the CANONICAL `Id`. A reconciliation
    that differenced NAME SETS would call the alias unanswered on a manager that
    answered it perfectly — and this finding is ERROR, which pages (`Severity`
    ranks ERROR above CRITICAL and `_UNATTENDED_FAIL_FROM` is CRITICAL). That is
    #2178's defect pointed the other way: an instrument crying wolf.

    Not currently reachable on gmk — measured the same day, 258/258 and 469/469
    requested names matched a returned `Id` in the two scopes, and no sibyl unit
    file declares `Alias=`. Pinned anyway, because the next alias is a rename
    away and nothing else in the suite would notice.
    """

    def test_an_alias_answering_under_its_canonical_id_is_not_a_hole(self, tmp_path):
        probe, _ = make_probe(
            tmp_path,
            listing=list_line("sibyl-alias.service"),
            # One unit asked about, one record back — but under another name.
            show=show_block("sibyl-canonical.service", current="1048576"),
        )

        findings = probe.run()

        assert not [f for f in findings if "show_units_unaccounted_for" in f.measured], (
            "the manager produced a record for the one unit asked about; calling that "
            "a hole would page an operator about a healthy manager"
        )
        assert not by_severity(findings, Severity.ERROR)

    def test_a_record_the_parser_could_not_place_is_not_counted_twice(self, tmp_path):
        """An unattributable block IS a record — the anomaly finding owns it.

        Without the `anomalies.unattributable` term the same lost `Id` would be
        reported as a parse anomaly AND as a missing unit, and the headline
        would claim the manager produced fewer records than it did.
        """
        headless = "MainPID=11\nMemoryCurrent=1024\nMemoryMax=infinity\n\n"
        probe, _ = make_probe(
            tmp_path,
            listing="\n".join([list_line("sibyl-a.service"), list_line("sibyl-b.service")]),
            show=headless + show_block("sibyl-a.service", current="1048576"),
        )

        findings = probe.run()

        assert findings[0].measured["show_records_unattributable"] == 1
        assert not [f for f in findings if "show_units_unaccounted_for" in f.measured], (
            "two records arrived for two units asked about; one was unplaceable, "
            "which the anomaly finding already reports"
        )

    def test_the_best_effort_name_list_is_bounded_and_says_how_much_it_dropped(self, tmp_path):
        """21 missing units: 20 listed, the 21st counted. The COUNT is the fact."""
        names = [f"sibyl-d{i:02d}.service" for i in range(21)]
        probe, _ = make_probe(
            tmp_path,
            listing="\n".join(list_line(n) for n in names),
            show="",
        )

        err = by_severity(probe.run(), Severity.ERROR)[0]

        assert err.measured["show_units_requested"] == 21
        assert err.measured["show_units_unaccounted_for"] == 21
        assert len(err.measured["unnamed_units_best_effort"]) == 20
        assert err.measured["unnamed_units_truncated"] == 1
        assert err.measured["unnamed_units_best_effort"] == sorted(names)[:20]


class TestAListedUnitTheManagerDoesNotHave:
    """`LoadState=not-found` is a phantom, not an idle daemon (#2178, UnitsProbe half).

    THE OTHER HALF OF #2178. `StateProbe.parse_show` triaged `not-found` records
    from the start of PR #2200; `UnitsProbe` did not — it never even requested
    `LoadState`, so it could not. Measured on gmk 2026-09-16 with the probe's
    own `-p` list, the two answers are identical in every property it read::

        $ systemctl --user show postgresql.service -p Id -p MemoryCurrent \
              -p MemoryMax -p MemoryHigh -p ActiveState -p SubState -p MainPID
        MainPID=0
        MemoryCurrent=[not set]
        MemoryHigh=infinity
        MemoryMax=infinity
        Id=postgresql.service
        ActiveState=inactive
        SubState=dead

    That unit is `LoadState=not-found` in that manager, and that manager lists
    it anyway (`postgresql.service not-found inactive dead postgresql.service`).
    Run against the real host, the probe reported `units_matching_prefix=1,
    units_running=0` — "0 of 1 sibyl units are running" — a green NOTE for a
    unit the manager does not have. Identical before and after the rest of this
    PR, which is why this class exists.
    """

    PHANTOM_FIXTURE = (
        Path(__file__).parent / "fixtures" / "gmk_systemctl_show_user_phantom_2026-09-16.txt"
    )

    def test_the_fixture_is_the_verbatim_phantom_it_claims(self):
        """Guard the fixture: without this, every assertion below tests the wrong bytes."""
        blocks = [
            b for b in self.PHANTOM_FIXTURE.read_text(encoding="utf-8").split("\n\n") if b.strip()
        ]
        by_id = {
            dict(line.split("=", 1) for line in b.splitlines() if "=" in b and "=" in line)[
                "Id"
            ]: dict(line.split("=", 1) for line in b.splitlines() if "=" in line)
            for b in blocks
        }
        phantom = by_id["postgresql.service"]
        real = by_id["sibyl-dashboard.service"]
        assert phantom["LoadState"] == "not-found"
        assert real["LoadState"] == "loaded"
        # The whole point: every OTHER property the probe reads is idle-shaped.
        assert (phantom["ActiveState"], phantom["SubState"]) == ("inactive", "dead")
        assert phantom["MainPID"] == "0"
        assert phantom["MemoryCurrent"] == "[not set]"
        assert real["ActiveState"] == "active", (
            "the pair must include a REAL unit, or a probe that called everything "
            "a phantom would pass"
        )

    def test_the_probe_asks_for_load_state_at_all(self, tmp_path):
        """It cannot tell a phantom from an idle unit without this property."""
        probe, runner = make_probe(
            tmp_path, listing=list_line("sibyl-a.service"), show=show_block("sibyl-a.service")
        )
        probe.run()

        show_argv = next(argv for argv in runner.calls if "show" in argv)
        requested = [argv for prev, argv in zip(show_argv, show_argv[1:]) if prev == "-p"]
        assert "LoadState" in requested, (
            "without LoadState the manager's answer for a unit it does not have is "
            "byte-for-byte an idle unit's"
        )

    def test_a_phantom_is_an_error_and_never_a_counted_unit(self, tmp_path):
        probe, _ = make_probe(
            tmp_path,
            listing="\n".join(
                [
                    list_line("sibyl-real.service"),
                    list_line(
                        "sibyl-ghost.service", load="not-found", active="inactive", sub="dead"
                    ),
                ]
            ),
            show=(
                show_block("sibyl-real.service", current="1048576", memory_max="2147483648")
                + show_block(
                    "sibyl-ghost.service",
                    load_state="not-found",
                    active="inactive",
                    sub="dead",
                    pid="0",
                    current="[not set]",
                )
            ),
        )

        findings = probe.run()
        errors = by_severity(findings, Severity.ERROR)

        assert len(errors) == 1, "a listed unit the manager has no unit file for must page"
        assert errors[0].measured["phantom_units"] == ["sibyl-ghost.service"]
        assert errors[0].measured["scope"] == "user"
        assert "LoadState=not-found" in errors[0].headline
        host = next(f for f in findings if "units_matching_prefix" in f.measured)
        assert host.measured["units_matching_prefix"] == 1, (
            "the phantom must not be counted as a sibyl unit — counting it is the "
            "#2178 confusion, just spelled with a census instead of a timestamp"
        )
        assert host.measured["units_running"] == 1

    def test_a_phantom_is_reported_before_the_numbers_it_undermines(self, tmp_path):
        probe, _ = make_probe(
            tmp_path,
            listing=list_line(
                "sibyl-ghost.service", load="not-found", active="inactive", sub="dead"
            ),
            show=show_block(
                "sibyl-ghost.service",
                load_state="not-found",
                active="inactive",
                sub="dead",
                pid="0",
            ),
        )

        findings = probe.run()

        assert "phantom_units" in findings[0].measured, (
            "the host finding's units_matching_prefix would otherwise be read first"
        )

    def test_a_phantom_is_not_also_reported_as_a_hole(self, tmp_path):
        """It IS a record the manager produced. Reporting it twice would double-count.

        The control for the reconciliation: `_reconcile` must count the phantom
        as accounted for, or the same unit lands in `show_units_unaccounted_for`
        AND in `phantom_units`, and the headline claims the manager answered for
        fewer units than it did.
        """
        probe, _ = make_probe(
            tmp_path,
            listing=list_line(
                "sibyl-ghost.service", load="not-found", active="inactive", sub="dead"
            ),
            show=show_block(
                "sibyl-ghost.service",
                load_state="not-found",
                active="inactive",
                sub="dead",
                pid="0",
            ),
        )

        findings = probe.run()

        assert not [f for f in findings if "show_units_unaccounted_for" in f.measured]
        assert len(by_severity(findings, Severity.ERROR)) == 1

    def test_an_all_loaded_answer_raises_no_phantom_finding(self, tmp_path):
        """The control: "always ERROR" must not pass."""
        probe, _ = make_probe(
            tmp_path,
            listing="\n".join([list_line("sibyl-a.service"), list_line("sibyl-b.service")]),
            show=(
                show_block("sibyl-a.service", current="1048576", memory_max="2147483648")
                + show_block("sibyl-b.service", current="1048576", memory_max="2147483648")
            ),
        )

        findings = probe.run()

        assert not [f for f in findings if "phantom_units" in f.measured]
        assert not by_severity(findings, Severity.ERROR)

    def test_the_real_gmk_phantom_capture_is_triaged(self, tmp_path):
        """End to end on the verbatim bytes, not on the helper."""
        # The capture pairs a sibyl unit with a non-sibyl one, so the prefixes
        # are widened to ask about both — exactly the argv the real run issued.
        runner = FakeSystemctl(
            list_result=CommandResult(
                0,
                stdout="\n".join(
                    [
                        list_line("sibyl-dashboard.service"),
                        list_line(
                            "postgresql.service", load="not-found", active="inactive", sub="dead"
                        ),
                    ]
                ),
            ),
            show_result=CommandResult(0, stdout=self.PHANTOM_FIXTURE.read_text(encoding="utf-8")),
        )
        probe = UnitsProbe(
            prefixes=("sibyl-", "postgresql"),
            meminfo_path=write_meminfo(tmp_path),
            runner=runner,
        )

        findings = probe.run()
        errors = by_severity(findings, Severity.ERROR)

        assert [e.measured["phantom_units"] for e in errors] == [["postgresql.service"]]
        host = next(f for f in findings if "units_matching_prefix" in f.measured)
        assert host.measured["units_matching_prefix"] == 1
        assert host.measured["units_running"] == 1

    def test_the_request_list_keeps_the_order_it_was_issued_in(self, tmp_path):
        """`Reconciliation.requested` documents "in the order it was issued".

        Found by the PR #2200 panel as a mutation the suite did not catch:
        `dict.fromkeys(requested)` -> `set(requested)` passed all 387 tests.
        Nothing downstream depends on the order TODAY (the count is what drives
        the verdict and `unnamed` is sorted before display), so this is a
        contract the docstring asserts and nothing else held — which is how a
        later reader comes to rely on it and is quietly wrong.
        """
        from sibyl.doctor.probes.units import ShowAnomalies, _reconcile

        names = ["sibyl-z.service", "sibyl-a.service", "sibyl-m.service", "sibyl-a.service"]
        recon = _reconcile(names, set(), 0, ShowAnomalies())

        assert recon.requested == ["sibyl-z.service", "sibyl-a.service", "sibyl-m.service"], (
            "de-duplicated, but in issue order — not set order"
        )
        assert recon.shortfall == 3, "the duplicate must not inflate the denominator"
