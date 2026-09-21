"""Task 10c: sibyl-verdict-shepherd unit-file pins.

The shepherd tick (T10a/T10b) is a *detector*, unlike the collector (T3): a
tick that stages a PR, confirms a page, or writes a parse-error row is a
genuine finding, not a plain success/failure. The unit contract has to encode
that without repeating the A7 lesson (board #2010): a hidden
`SuccessExitStatus=2` there made a real TERMINAL verdict render as clean
success and sit unread for 3 days.

Parse-only, same idiom as ``test_research_slice_units.py``: this NEVER starts
the units — it guards the unit-file contract so a future edit can't silently
drop the research-slice membership, un-bless 42, widen the timeout/memory
cap, or reintroduce ``Persistent=true`` (which would defeat the store's
single-runner lock's idempotency argument for dropping it).
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SERVICE_FILE = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-verdict-shepherd.service"
TIMER_FILE = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-verdict-shepherd.timer"
#: The unit this timer's cadence is defined to match (see the OnCalendar test).
HOUSE_CADENCE_FILE = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-anomaly-triage.timer"


def _section_lines(content: str, section: str) -> list[str]:
    """Lines inside a named INI section (raw, not via configparser)."""
    lines: list[str] = []
    in_section = False
    for raw in content.splitlines():
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == f"[{section}]"
            continue
        if in_section:
            lines.append(raw)
    return lines


def _directive(lines: list[str], key: str) -> list[str]:
    """Every value assigned to a systemd directive, in file order."""
    prefix = f"{key}="
    return [s[len(prefix) :] for line in lines if (s := line.strip()).startswith(prefix)]


def _directive_joined(lines: list[str], key: str) -> str:
    """The FULL logical value of the first `key=` directive, joining any
    `\\`-continued lines the way systemd itself does.

    `_directive` alone only sees the single physical line that literally
    starts with `key=` — for `ExecStart`'s multi-line backslash-continued
    form, that is just the binary + subcommand, and the `--root`/
    `--store-dir`/`--allowlist` arguments on the following lines went
    unpinned. This walks forward from that line, stripping and re-joining
    each continued line, until a line WITHOUT a trailing `\\` is found
    (inclusive)."""
    prefix = f"{key}="
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped.startswith(prefix):
            continue
        parts = [stripped[len(prefix) :]]
        j = i
        while parts[-1].rstrip().endswith("\\"):
            parts[-1] = parts[-1].rstrip()[:-1].rstrip()
            j += 1
            parts.append(lines[j].strip())
        return " ".join(parts)
    return ""


# --- existence -----------------------------------------------------------


def test_service_file_exists() -> None:
    assert SERVICE_FILE.is_file(), f"{SERVICE_FILE} missing"


def test_timer_file_exists() -> None:
    assert TIMER_FILE.is_file(), f"{TIMER_FILE} missing"


# --- service: description + slice + exit contract ------------------------


def test_service_has_description() -> None:
    content = SERVICE_FILE.read_text()
    unit_lines = _section_lines(content, "Unit")
    descriptions = _directive(unit_lines, "Description")
    assert descriptions, "sibyl-verdict-shepherd.service must have [Unit] Description"
    desc = " ".join(descriptions).lower()
    assert "shepherd" in desc, "Description must mention the shepherd (the unit's purpose)"


def test_service_joins_research_slice() -> None:
    """[Service] must set Slice=sibyl-research.slice (Task 3's B-6 slice)."""
    content = SERVICE_FILE.read_text()
    service_lines = _section_lines(content, "Service")
    slices = _directive(service_lines, "Slice")
    assert slices == ["sibyl-research.slice"], (
        f"[Service] must set Slice=sibyl-research.slice, got {slices!r}"
    )


def test_service_has_onfailure_alert() -> None:
    """[Unit] must set OnFailure=sibyl-alert@%N.service — the shepherd's own
    breakage (exit 1) must page just as loudly as the collector's does."""
    content = SERVICE_FILE.read_text()
    unit_lines = _section_lines(content, "Unit")
    failures = _directive(unit_lines, "OnFailure")
    assert failures == ["sibyl-alert@%N.service"], (
        f"[Unit] must set OnFailure=sibyl-alert@%N.service, got {failures!r}"
    )


def test_service_is_oneshot() -> None:
    content = SERVICE_FILE.read_text()
    service_lines = _section_lines(content, "Service")
    types_ = _directive(service_lines, "Type")
    assert types_ == ["oneshot"], f"[Service] Type must be oneshot, got {types_!r}"


def test_service_success_exit_status_is_42() -> None:
    """42 must be BLESSED — it is the detection code from T10b's truth table
    (a PR staged / a confirmed page / a parse-error row written), and it must
    keep the unit's own Result 'success' so a detecting tick never renders
    FAILED and the 15-minute timer keeps firing on schedule."""
    content = SERVICE_FILE.read_text()
    service_lines = _section_lines(content, "Service")
    statuses = _directive(service_lines, "SuccessExitStatus")
    assert statuses == ["42"], (
        f"[Service] must set SuccessExitStatus=42 exactly, got {statuses!r} — "
        "this is the pinned detection code from the T10b CLI exit contract."
    )


def test_service_success_exit_status_has_a7_lesson_comment() -> None:
    """The blessed-42 directive needs a comment tying it to the A7 lesson
    (board #2010) — the whole reason this project exists is a detection that
    went dark behind a hidden SuccessExitStatus."""
    content = SERVICE_FILE.read_text()
    assert "#2010" in content, (
        "unit must reference board #2010 (the A7 hidden-SuccessExitStatus lesson) "
        "explaining why 42 is blessed rather than silently swallowed"
    )


def test_service_blessed_42_is_journal_observable_not_show_observable() -> None:
    """Comment must explain that a blessed 42 is observable via the journal
    and the tick's own artifacts, NOT via `systemctl show`, because this unit
    deliberately does not set RemainAfterExit."""
    content = SERVICE_FILE.read_text()
    lowered = content.lower()
    assert "remainafterexit" in lowered, (
        "unit must comment on RemainAfterExit — this unit does not set it, so "
        "the blessed exit status is only visible via journal/artifact, not "
        "`systemctl show`"
    )
    assert "artifact" in lowered, (
        "unit must state the artifact (job/adjudication ledgers, the staged PR) "
        "is the durable observability channel, house-consistent with "
        "sibyl-verdict-collect.service"
    )
    service_lines = _section_lines(content, "Service")
    remain = _directive(service_lines, "RemainAfterExit")
    assert remain == [], (
        f"[Service] must NOT set RemainAfterExit, got {remain!r} — the brief "
        "pins the comment explaining visibility WITHOUT it"
    )


# --- service: timeout + memory --------------------------------------------


def test_service_timeout_start_sec_is_1500() -> None:
    """1500s = one 600s Claude CLI call + one 600s lint-retry call (1200s) +
    overhead — one draft per tick by construction (T10a step 4)."""
    content = SERVICE_FILE.read_text()
    service_lines = _section_lines(content, "Service")
    timeouts = _directive(service_lines, "TimeoutStartSec")
    assert timeouts == ["1500"], f"[Service] TimeoutStartSec must be 1500, got {timeouts!r}"


def test_service_timeout_has_arithmetic_comment() -> None:
    content = SERVICE_FILE.read_text()
    assert "600s" in content and "1200s" in content, (
        "TimeoutStartSec comment must show the arithmetic (600s call + 600s "
        "lint retry = 1200s + overhead)"
    )
    assert "one draft per tick" in content.lower(), (
        "TimeoutStartSec comment must note this bounds ONE draft, not N "
        "identities (T10a step 4 constrains the tick to a single draft)"
    )


def test_service_memory_max_is_768m() -> None:
    content = SERVICE_FILE.read_text()
    service_lines = _section_lines(content, "Service")
    caps = _directive(service_lines, "MemoryMax")
    assert caps == ["768M"], f"[Service] MemoryMax must be 768M, got {caps!r}"


def test_service_memory_max_has_measured_comment() -> None:
    """The 768M cap is sized from the first live tick's observation (T12
    checklist step, completed 2026-09-01) — the comment must carry the
    measured figure so the next re-size starts from data, not a guess."""
    content = SERVICE_FILE.read_text()
    assert "MEASURED" in content and "UNMEASURED" not in content, (
        "MemoryMax comment must carry the MEASURED figure (T12 step done)"
    )
    assert "362209280" in content, "MemoryMax comment must pin the observed MemoryPeak bytes"
    assert "claude" in content.lower(), (
        "MemoryMax comment must name the `claude` child as the moving part"
    )


def test_service_execstart_invokes_verdict_shepherd_cli() -> None:
    content = SERVICE_FILE.read_text()
    service_lines = _section_lines(content, "Service")
    starts = _directive(service_lines, "ExecStart")
    assert starts, "[Service] must set ExecStart"
    assert "sibyl monitor verdict-shepherd" in starts[0], (
        f"ExecStart must invoke the T10b CLI 'sibyl monitor verdict-shepherd', got {starts[0]!r}"
    )


def test_service_execstart_joined_pins_allowlist_and_store_dir() -> None:
    """`test_service_execstart_invokes_verdict_shepherd_cli` above only sees
    ExecStart's FIRST physical line (the binary + subcommand, ending in a
    `\\` continuation) — the `--allowlist a7,a8` and `--store-dir` arguments
    live on the backslash-continued lines after it and were unpinned. Join
    the continuation the way systemd does and assert on the full command."""
    content = SERVICE_FILE.read_text()
    service_lines = _section_lines(content, "Service")
    joined = _directive_joined(service_lines, "ExecStart")
    assert "--allowlist a7,a8" in joined, (
        f"ExecStart's joined command must pin --allowlist a7,a8 (T10b's M1 "
        f"pilot scope), got {joined!r}"
    )
    assert "--store-dir" in joined, (
        f"ExecStart's joined command must set --store-dir, got {joined!r}"
    )


# --- timer: cadence + no Persistent ---------------------------------------


def test_timer_oncalendar_is_house_form() -> None:
    """The same 15-minute house cadence as sibyl-anomaly-triage.timer.

    Compared against that unit rather than a literal. This test pinned
    ``*:0/15`` and went red in #2117, when every cadence gained an explicit
    ``UTC`` — a bare cadence is read in the host zone and skips the hour DST
    repeats. The literal made the house form two facts that could drift; the
    docstring always said it was one.
    """
    calendars = _directive(_section_lines(TIMER_FILE.read_text(), "Timer"), "OnCalendar")
    house = _directive(_section_lines(HOUSE_CADENCE_FILE.read_text(), "Timer"), "OnCalendar")
    assert calendars == house, (
        f"[Timer] OnCalendar must match the house cadence in "
        f"{HOUSE_CADENCE_FILE.name} ({house!r}), got {calendars!r}"
    )
    assert calendars == ["*:0/15 UTC"], (
        f"[Timer] OnCalendar must be '*:0/15 UTC' — 15-minute cadence, zone "
        f"named per #2117 — got {calendars!r}"
    )


def test_timer_has_no_persistent() -> None:
    """Deliberately NO Persistent=true — unlike sibyl-anomaly-triage.timer.
    A missed fire is caught by the next regular 15-minute tick; the store's
    single-runner lock already makes ticks idempotent, so there's no state a
    catch-up run would recover."""
    content = TIMER_FILE.read_text()
    timer_lines = _section_lines(content, "Timer")
    persistents = _directive(timer_lines, "Persistent")
    assert persistents == [], (
        f"[Timer] must NOT set Persistent=, got {persistents!r} — the brief pins "
        "NO Persistent=true for this timer"
    )


def test_timer_points_at_shepherd_service() -> None:
    content = TIMER_FILE.read_text()
    timer_lines = _section_lines(content, "Timer")
    units = _directive(timer_lines, "Unit")
    assert units == ["sibyl-verdict-shepherd.service"], (
        f"[Timer] Unit must be sibyl-verdict-shepherd.service, got {units!r}"
    )


def test_timer_wanted_by_timers_target() -> None:
    content = TIMER_FILE.read_text()
    install_lines = _section_lines(content, "Install")
    wanted = _directive(install_lines, "WantedBy")
    assert wanted == ["timers.target"], f"[Install] WantedBy must be timers.target, got {wanted!r}"
