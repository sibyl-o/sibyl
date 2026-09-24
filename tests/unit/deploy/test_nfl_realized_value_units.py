"""``sibyl-nfl-realized-value.{service,timer}`` — the shape the unit depends on.

The unit makes ``scripts/backfill_realized_value.py`` recurring for the NFL book.
Measured on gmk 2026-09-20: 208 of 244 settled non-backtest NFL rows carried a
``realized_value`` and the 36 that settled after the 2026-09-17 hand-run carried none,
because nothing re-ran the script. The script's own behaviour is covered by
``tests/unit/scripts/test_backfill_realized_value.py``, including the two properties a
DAILY run leans on (a caught-up run exits 0; a disagreement is written, so exit 2 does
not latch). What is left is the unit text, and a unit file is exactly the kind of
artifact that is never executed in CI and therefore drifts silently.

Parse-only. Nothing here starts, installs or contacts a unit.

Each assertion below is a mutation someone could plausibly make while "tidying" the
unit, and each one is silent in production:

* drop ``--apply`` — the unit runs forever as a dry run, the journal fills with
  "36 row(s) would be written", and the column never moves.
* rename or move the script — ``ExecStart`` points at a path that no longer exists and
  the unit fails every morning with a bare "No such file or directory".
* add ``2`` to ``SuccessExitStatus`` — a disagreement between our recorded ``outcome``
  and the venue's box score, the finding this whole instrument exists to surface,
  becomes a silent success.
* give the ``.service`` an ``[Install]`` block — it stops being ``static``, so the
  service-failure digest no longer skips it while idle, and ``sync_user_units.sh``
  auto-enables a network- and DB-dependent oneshot into boot.
* point ``OnFailure=`` at the system-scope alert template — ``OnFailure=`` only
  resolves units in the SAME scope, so the page silently never fires.
* drop the zone from ``OnCalendar=`` — systemd evaluates a bare spec in the host's
  local zone and the schedule moves by an hour at each DST transition. (Zone PRESENCE
  is also enforced fleet-wide by ``scripts/check_timer_timezones.py``; the assertion
  here is the stronger one that it is the specific zone this unit's prose reasons in.)
"""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_USER_UNITS = _REPO_ROOT / "deploy" / "systemd-user"
_BASE = "sibyl-nfl-realized-value"

_SERVICE = _USER_UNITS / f"{_BASE}.service"
_TIMER = _USER_UNITS / f"{_BASE}.timer"


def _directives(path: Path) -> list[tuple[str, str]]:
    """``(key, value)`` for every non-comment ``key=value`` line, in file order.

    A line scan rather than ``configparser``: systemd allows a key to repeat within a
    section (``ExecStartPre=`` here does), which an INI parser collapses, and repetition
    is part of what these tests read.
    """
    out: list[tuple[str, str]] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        out.append((key.strip(), value.strip()))
    return out


def _values(path: Path, key: str) -> list[str]:
    return [v for k, v in _directives(path) if k == key]


def _one(path: Path, key: str) -> str:
    vals = _values(path, key)
    assert len(vals) == 1, f"{path.name}: expected exactly one {key}=, found {len(vals)}"
    return vals[0]


def _sections(path: Path) -> set[str]:
    return {
        line.strip()[1:-1]
        for line in path.read_text().splitlines()
        if line.strip().startswith("[") and line.strip().endswith("]") and " " not in line.strip()
    }


@pytest.mark.parametrize("path", [_SERVICE, _TIMER])
def test_the_unit_file_exists(path: Path) -> None:
    assert path.is_file(), f"{path} missing — the timer pair is incomplete"


def test_exec_start_actually_writes() -> None:
    """``--apply`` is the difference between filling the column and narrating it.

    Without it ``backfill_realized_value.py`` is a dry run that prints
    "N row(s) would be written" and exits 0 — a green unit, a growing gap.
    """
    exec_start = _one(_SERVICE, "ExecStart")
    argv = exec_start.split()
    assert "--apply" in argv, (
        "ExecStart has no --apply, so the unit is a dry run: it will report rows it "
        "would have written and write none of them, while the unit stays green."
    )
    assert argv[argv.index("--domain") + 1] == "nfl", (
        "this unit is scoped to the NFL book; another domain's outage must not be able "
        "to make NFL's measurement look BROKEN."
    )
    # EXACT after the interpreter and script. Membership let two silent mutations
    # survive (round-7 panel, run): `--limit 50` freezes the fill once 50 rows are
    # valued while the unit stays green, and a trailing `--domain mlb` passes the
    # `argv.index` read above (the FIRST occurrence) while argparse keeps the LAST.
    # Every token here carries a reason, so the list is the constant.
    assert argv[2:] == ["--domain", "nfl", "--apply"], (
        f"ExecStart arguments are {argv[2:]!r}. Any extra flag changes what the daily "
        f"fill does without failing the unit."
    )


def test_exec_start_names_an_absolute_script_that_exists() -> None:
    """``systemctl show -p ExecStart`` is what runs, and this repo has config twins.

    Both halves are absolute so the line says unambiguously which interpreter and which
    checkout it means, and the script it names is checked against the tree so a rename
    breaks here rather than at 06:20 on the host.
    """
    argv = _one(_SERVICE, "ExecStart").split()
    interpreter, script = argv[0], argv[1]
    assert interpreter == "/home/sibyl/sibyl/.venv/bin/python", interpreter
    assert script.startswith("/home/sibyl/sibyl/"), (
        f"{script} is not absolute — it resolves against WorkingDirectory, which is the "
        f"ambiguity this project has been bitten by before."
    )
    rel = script[len("/home/sibyl/sibyl/") :]
    assert (_REPO_ROOT / rel).is_file(), (
        f"ExecStart names {rel}, which does not exist in the repo. A unit pointing at a "
        f"moved or renamed script fails on the host, not in CI."
    )


def test_the_readiness_gate_and_the_run_budget_are_pinned() -> None:
    """The directives this unit's own prose calls load-bearing, and did not test.

    Five reviewers independently named the same gap, and running it confirmed
    them: deleting `ExecStartPre=` entirely, or `TimeoutStartSec=900`, left all
    53 tests green. This file's docstring claims one assertion per plausible
    tidying mutation; for these two that claim was false.

    Both matter for the same scenario the unit spends a paragraph on. The gate
    is why a `Persistent=true` catch-up shortly after boot does not race the
    Docker PG container — without it that fire is a connection error and a page.
    The 900s budget is why a catch-up pass over a backlog is not SIGKILLed at
    systemd's 90s default; the unit header records a bulk pass of 171 rows in
    one day, each needing an ESPN lookup.
    """
    gate = _one(_SERVICE, "ExecStartPre")
    assert "pg_isready" in gate, (
        f"ExecStartPre={gate!r} no longer waits for PG. A user unit cannot order on "
        f"the Docker PG container across systemd scopes, so this loop is the only "
        f"thing standing between a post-boot catch-up and a connection-error page."
    )
    assert gate.startswith("/usr/bin/timeout 120 "), (
        f"ExecStartPre={gate!r} has no timeout bound. Unbounded, a PG that never "
        f"comes up hangs the unit until TimeoutStartSec instead of failing at 124."
    )
    # A BAND, not the literal. The load-bearing property is "not systemd's 90s
    # default, and large enough for a 171-row catch-up at one ESPN lookup each" —
    # raising it after a longer backlog is a legitimate tune, and four legs
    # pointed out that pinning the exact digits makes that read as a regression.
    # Two-sided, though: a reviewer noted that a lower bound alone contradicts
    # the gate message two assertions up, whose named hazard is "a PG that never
    # comes up hangs the unit until TimeoutStartSec" — and 100000 IS that hazard,
    # just 27.8 hours slow. 1200 or 3600 passes; an extra digit does not.
    timeout = int(_one(_SERVICE, "TimeoutStartSec"))
    assert 900 <= timeout <= 86400, (
        f"TimeoutStartSec={timeout} is outside [900, 86400]. Below 900, a catch-up "
        "pass over a settled-row backlog can be SIGKILLed mid-pass, which pages AND "
        "leaves the fill half-done. Above a day, the directive no longer bounds "
        "anything a human would be paged for."
    )


def test_the_readiness_loop_is_the_fleets_loop() -> None:
    """The gate test above reads a substring and a prefix, and round 7 ran what
    that admits: `until` -> `while` (inverted polarity), port 5432 -> 5433, a
    single `pg_isready ... || true` with no wait, `/bin/true pg_isready`, and
    an unquoted `sh -c` payload all passed it.

    Pinning this unit's literal would be a transcription. The property is that
    it waits for the SAME database the same way as every other PG-gated user
    unit (the #1612 pattern) — so the loop is compared to the fleet's, and a
    fleet-wide change moves this test with it instead of reading as a
    regression.

    This loop is the ONLY thing ordering the unit after the network and PG.
    Deleting `After=`/`Wants=network-online.target` survives the suite, and
    should: measured on gmk 2026-09-23T23:22:58Z, the user manager reports
    `network-online.target` as `LoadState=not-found`, so both directives are
    no-ops in user scope, here and in every sibling user unit that carries them.
    """
    gate = shlex.split(_one(_SERVICE, "ExecStartPre"))
    assert gate[:4] == ["/usr/bin/timeout", "120", "/bin/sh", "-c"] and len(gate) == 5, (
        f"ExecStartPre parses to {gate!r}: not one bounded `sh -c '<loop>'`."
    )
    fleet = {
        unit.name: shlex.split(value)[-1]
        for unit in sorted(_USER_UNITS.glob("*.service"))
        if unit != _SERVICE
        for value in _values(unit, "ExecStartPre")
        if "pg_isready" in value
    }
    # A comparison against nothing passes. Five other units carried the loop when
    # this was written (2026-09-23); fewer than three would make it a coin flip.
    assert len(fleet) >= 3, f"too few PG-gated user units to define the fleet loop: {fleet}"
    assert len(set(fleet.values())) == 1, (
        f"the fleet's PG-gated user units no longer agree on the readiness loop: {fleet}"
    )
    assert gate[4] == next(iter(fleet.values())), (
        f"this unit waits for PG differently from the rest of the fleet: {gate[4]!r} vs "
        f"{next(iter(fleet.values()))!r}"
    )


def test_the_timer_fires_this_service() -> None:
    """Nothing read `Unit=`, so `Unit=some-other.service` survived (round 7): the
    timer would fire every morning and this fill would never run, all green."""
    assert _values(_TIMER, "Unit") in ([], [f"{_BASE}.service"]), _values(_TIMER, "Unit")


def test_the_resource_and_privilege_bounds_are_pinned() -> None:
    """Untested surface a tidy would remove silently. Neither is load-bearing for
    correctness, which is why these sit apart from the gate above — but a oneshot
    that can grow without bound or gain privileges is not what this unit says it
    is, and nothing read either directive."""
    # MemoryMax: presence and a sane ceiling, not the exact figure. 512M is a
    # guess, not a decision, so `512M -> 1G` after an OOM is a tune and should
    # not read as a bug. What must hold is that a bound EXISTS and is not
    # absurd. `NoNewPrivileges` is a two-value safety invariant, so it is pinned
    # exactly — the distinction four legs drew, and it is the right one: pin the
    # constants whose value carries the reason, bound the ones that do not.
    #
    # The suffix gate is deliberately a WHITELIST evaluated before any parsing,
    # and it is what rejects the regression this test exists to catch: systemd's
    # `MemoryMax=infinity` ends in neither M nor G, so it fails here with the
    # offending value in the message rather than reaching int(). Measured —
    # `infinity`, `20%`, `512K`, `2T` and bare bytes all fail at this line, and
    # four reviewers corrected me when I claimed otherwise. Case-insensitive and
    # mantissa-checked so a legitimate `512m` is not a false red and a fractional
    # `1.5G` fails with this message instead of a bare ValueError.
    memory_max = _one(_SERVICE, "MemoryMax").strip()
    suffix = memory_max[-1:].upper()
    assert suffix in {"M", "G"}, (
        f"MemoryMax={memory_max!r} is not expressed in M or G. `infinity` lands here, "
        f"which is the unbounded-growth regression this assertion exists to catch; so "
        f"do percentages and K/T suffixes, which are legal systemd but not what this "
        f"unit means."
    )
    # `isascii() and isdigit()`, not `isdigit()` alone: `"²".isdigit()` is True
    # while `int("²")` RAISES, so the bare predicate would pass the gate and then
    # die on the next line with a traceback instead of this message — the exact
    # failure mode this assertion exists to replace.
    #
    # The gate is NOT equivalent to `int()`, and an earlier version of this
    # comment claimed it was. Measured: `int("+5")`, `int("5_0")` (PEP 515) and
    # `int(" 5")` all succeed where this predicate is False. What IS true is the
    # half that matters — the predicate's True-set is exactly the non-empty
    # ASCII-digit strings, every one of which `int()` accepts — so the
    # pass-the-gate-then-traceback mode is closed, and every disagreement is in
    # the rejecting direction, which fails with this message. Stricter than
    # `int()` is also correct here: systemd size syntax has no signs, spaces or
    # underscores.
    mantissa = memory_max[:-1]
    assert mantissa.isascii() and mantissa.isdigit(), (
        f"MemoryMax={memory_max!r} has a non-integer size {mantissa!r}. Legal systemd, "
        f"but express it as whole ASCII M or G here so the bound below reads "
        f"unambiguously."
    )
    megabytes = int(mantissa) * (1024 if suffix == "G" else 1)
    assert 128 <= megabytes <= 2048, (
        f"MemoryMax={memory_max} is outside the sane band for a oneshot that reads a "
        f"ledger and calls a box-score API; a bound must exist and mean something."
    )
    assert _one(_SERVICE, "NoNewPrivileges") == "yes"


def test_the_service_runs_as_a_oneshot_with_the_fleet_environment() -> None:
    assert _one(_SERVICE, "Type") == "oneshot"
    assert _one(_SERVICE, "EnvironmentFile") == "/etc/sibyl/env"
    assert _one(_SERVICE, "WorkingDirectory") == "/home/sibyl/sibyl"


def test_a_detected_disagreement_is_a_unit_failure() -> None:
    """Exit 2 means "I measured, and the ledger contradicts the venue".

    That is the finding, not an inconvenience, so it must not be blessed into success.
    Exit 1 (could not measure) must not be blessed either.
    """
    blessed = set()
    for value in _values(_SERVICE, "SuccessExitStatus"):
        blessed.update(value.split())
    assert blessed == {"0"}, (
        f"SuccessExitStatus blesses {sorted(blessed)}. Exit 2 is a detected disagreement "
        f"between our recorded outcome and the box score and exit 1 is a failure to "
        f"measure; neither may be reported as success."
    )


def test_a_failure_pages_through_the_same_scope_template() -> None:
    """``OnFailure=`` only resolves units in the SAME systemd scope.

    That is why ``sibyl-alert@.service`` exists twice in this repo. A user-scope unit
    naming the system-scope template gets a ``LoadState=not-found`` stub and no page.
    """
    on_failure = _one(_SERVICE, "OnFailure")
    assert on_failure == "sibyl-alert@%N.service", on_failure
    assert (_USER_UNITS / "sibyl-alert@.service").is_file(), (
        "the user-scope alert template is missing, so this OnFailure= would never fire"
    )


def test_the_service_is_static_and_the_timer_carries_the_install() -> None:
    """Timer-driven oneshot: the ``.timer`` is the only trigger.

    No ``[Install]`` on the ``.service`` keeps it ``UnitFileState=static`` (the state the
    service-failure digest skips while it sits idle between fires) and keeps
    ``sync_user_units.sh`` from auto-enabling it — that auto-enable fires for a newly
    installed service carrying ``WantedBy=default.target`` and would run this
    network- and DB-dependent oneshot during boot.
    """
    assert "Install" not in _sections(_SERVICE), (
        f"{_BASE}.service grew an [Install] block — it is no longer `static`."
    )
    assert "Install" in _sections(_TIMER), (
        f"{_BASE}.timer has no [Install] block, so nothing can enable it and the "
        f"`static` service can never run."
    )
    assert _one(_TIMER, "WantedBy") == "timers.target"


def test_the_schedule_names_its_zone_and_survives_a_missed_run() -> None:
    """A bare ``OnCalendar=`` is evaluated in the host's local zone and moves at DST.

    ``Persistent=true`` is the other half: a run missed over downtime is caught up, and
    that is safe rather than merely tolerable because the script skips already-valued
    rows and its UPDATE is ``IS NULL``-guarded.
    """
    on_calendar = _one(_TIMER, "OnCalendar")
    assert on_calendar.endswith(" America/New_York"), (
        f"OnCalendar={on_calendar!r} does not name a zone, or names another one than the "
        f"America/New_York the unit's comments reason in."
    )
    assert _one(_TIMER, "Persistent") == "true"
    assert _one(_TIMER, "OnCalendar").startswith("*-*-* "), (
        f"OnCalendar={on_calendar!r} is not daily. NFL settled_at timestamps measured on "
        f"gmk 2026-09-20 span six distinct weekdays, so a weekly slot leaves rows "
        f"unscored for most of a week."
    )
    # The HOUR, which the three assertions above do not pin. Three reviewers
    # named the same mutation and it survived: `*-*-* 23:45:00 America/New_York`
    # passes everything else in this file while firing during a Sunday or Monday
    # night game — the exact situation 06:20 was chosen to sit after. "Move it to
    # off-peak" is the most likely re-schedule anyone makes. The string is a
    # constant; pin the constant.
    assert on_calendar == "*-*-* 06:20:00 America/New_York", (
        f"OnCalendar={on_calendar!r}. 06:20 ET is after the latest kickoff window has "
        f"gone final (a ~20:15 ET night game, overtime included) and after the venue "
        f"has had the night to settle; another hour breaks that reasoning silently."
    )
    # RandomizedDelaySec only ever pushes LATER, which is the safe direction
    # here, but nothing read it and a tidy to 0 would remove the spread.
    # A FLOOR, not the exact figure. `> 0` was the first attempt and three
    # reviewers pointed out it admits `1`, which is a spread that exists in the
    # config and not in the world — the directive's whole purpose is that the
    # daily hit on ESPN is not at a fixed instant. A minute is the smallest
    # spread that means anything here and still admits every plausible tune
    # (300 today, 600, 1800); a tidy to 0, and now also a tidy to 1, fails.
    spread = int(_one(_TIMER, "RandomizedDelaySec"))
    assert spread >= 60, (
        f"RandomizedDelaySec={spread} is under a minute, which is functionally no "
        "spread for a once-daily timer. The directive only ever pushes LATER, so "
        "raising it is safe; removing it in a tidy is what this pins against."
    )
    # And a CEILING — "raising it is safe" held only up to a point, and round 7
    # found no upper bound (43200 and 86400 both passed). The delay moves the
    # fire later than the pinned hour, and the reasoning that pins the hour
    # holds only while the fire lands before the earliest kickoff the timer's
    # own comment names: 09:30 ET, an international game. 43200 could fire at
    # 18:20 ET on a Sunday, mid-slate. Derived from the pinned OnCalendar
    # rather than retyping 06:20, so moving the hour moves this bound.
    hh, mm, _ss = (int(x) for x in on_calendar.split()[1].split(":"))
    earliest_kickoff_s = 9 * 3600 + 30 * 60
    assert spread < earliest_kickoff_s - (hh * 3600 + mm * 60), (
        f"RandomizedDelaySec={spread} can push the {hh:02d}:{mm:02d} ET fire past the "
        f"09:30 ET earliest kickoff, which is the situation the hour was chosen to avoid."
    )
