"""The pre-round straddle tripwire (#2436): a weather event whose legs settle on both
sides of a Monday round's as_of is scored in two rounds, and F1 skips the older one.

RED on main: there is no ``weather_straddle`` probe, so a partially settled event the
night before a round pages nobody (``get_probe`` raises, and ``all_probes`` names no
such check).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.doctor import all_probes, get_probe
from sibyl.doctor.probe import Severity, SkipProbe
from sibyl.doctor.probes.units import CommandResult

REPO_ROOT = Path(__file__).resolve().parents[3]

# Sunday 2026-10-04 20:00 EDT, the Sunday run.
NOW = datetime(2026, 10, 5, 0, 0, 0, tzinfo=UTC)

# VERBATIM from gmk (systemd 257), 2026-09-30T15:56:02Z, for the weather round's timer.
# The fixture is the source's own bytes: an invented `@epoch` fixture once passed while
# the real `show` output never parsed (the first draft of this probe).
GMK_LIST_TIMERS_JSON = (
    '[{"next":1791182991841985,"left":1791182991841985,"last":1790578271871506,'
    '"passed":3836717209107,"unit":"sibyl-tournament-round@weather.timer",'
    '"activates":"sibyl-tournament-round@weather.service"}]\n'
)
# `systemctl --user show … --timestamp=unix -p …` on the same host, same minute: the
# human form, whatever --timestamp says, and `show -P` likewise.
GMK_SHOW = "NextElapseUSecRealtime=Mon 2026-10-05 02:49:51 EDT\nLastTriggerUSec=Mon 2026-09-28 02:51:11 EDT\n"
NEXT = datetime(2026, 10, 5, 6, 49, 51, 841985, tzinfo=UTC)
LAST = datetime(2026, 9, 28, 6, 51, 11, 871506, tzinfo=UTC)


def _usec(v: datetime) -> int:
    return int((v - datetime(1970, 1, 1, tzinfo=UTC)) / timedelta(microseconds=1))


def _gmk_systemctl(argv: list[str], timeout_seconds: float) -> CommandResult:
    """Answers each systemctl form the way gmk did: `list-timers -o json` with the
    verbatim capture, and `show` with the human form."""
    if "list-timers" in argv and "json" in argv:
        return CommandResult(0, GMK_LIST_TIMERS_JSON)
    if "show" in argv:
        return CommandResult(0, GMK_SHOW)
    return CommandResult(1, "", f"unexpected systemctl call: {argv}")


def _timer(next_fire: datetime | None = NEXT, last_fire: datetime | None = LAST, rc: int = 0):
    """A list-timers answer in gmk's shape for the given instants (0 = none)."""
    entry = {
        "next": _usec(next_fire) if next_fire else 0,
        "left": _usec(next_fire) if next_fire else 0,
        "last": _usec(last_fire) if last_fire else 0,
        "passed": 0,
        "unit": "sibyl-tournament-round@weather.timer",
        "activates": "sibyl-tournament-round@weather.service",
    }
    stdout = json.dumps([entry])
    calls: list[list[str]] = []

    def runner(argv: list[str], timeout_seconds: float) -> CommandResult:
        calls.append(argv)
        return CommandResult(rc, stdout if rc == 0 else "", "" if rc == 0 else "Failed")

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def _row(event: str, leg: str, settled: datetime | None, *, predicted=None, prob=0.4):
    target = event.split(":")[2]
    return {
        "event_ticker": event,
        "contract_id": leg,
        "predicted_at": predicted or datetime.fromisoformat(f"{target}T12:00:00+00:00"),
        "predicted_prob": prob,
        "settled_at": settled,
    }


class FakeDB:
    """Records every statement; answers the table check, the clock, and the rows."""

    def __init__(self, rows=(), *, table_present=True, raises=None, now=NOW):
        self.rows = list(rows)
        self.table_present = table_present
        self.raises = raises
        self.now = now
        self.queries: list[str] = []
        self.params: list[tuple] = []

    def fetch_all_dicts(self, query, params=None):
        self.queries.append(query)
        self.params.append(tuple(params or ()))
        if self.raises is not None:
            raise self.raises
        if "to_regclass" in query:
            return [{"table_present": self.table_present}]
        if "now() AS db_now" in query:
            return [{"db_now": self.now}]
        return list(self.rows)


def _probe(rows=(), **kw):
    from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe

    runner = kw.pop("runner", None) or _timer()
    db = kw.pop("db", None) or FakeDB(rows, **kw)
    return WeatherStraddleProbe(db, runner=runner), db


def _by_severity(findings):
    return {f.severity: f for f in findings}


PARTIAL = [
    _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
    _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-T74", None),
]  # fmt: skip
SPLIT = [
    _row("WX:DAILY_HIGH:2026-09-26:MIA", "KXHIGHMIA-26SEP26-B88.5", datetime(2026, 9, 27, 12, tzinfo=UTC)),
    _row("WX:DAILY_HIGH:2026-09-26:MIA", "KXHIGHMIA-26SEP26-T90", datetime(2026, 9, 28, 12, tzinfo=UTC)),
]  # fmt: skip
CLEAN = [
    _row("WX:DAILY_HIGH:2026-10-02:CHI", "KXHIGHCHI-26OCT02-B60.5", datetime(2026, 10, 3, 13, tzinfo=UTC)),
    _row("WX:DAILY_HIGH:2026-10-02:CHI", "KXHIGHCHI-26OCT02-T62", datetime(2026, 10, 3, 13, 5, tzinfo=UTC)),
]  # fmt: skip


# ── RED on main ───────────────────────────────────────────────────────────────────────


def test_the_straddle_probe_is_registered():
    """``sibyl doctor run --probe weather_straddle`` resolves, and the daily digest runs it."""
    assert get_probe("weather_straddle").name == "weather_straddle"
    assert "weather_straddle" in {p.name for p in all_probes()}


def test_a_partially_settled_event_is_critical_naming_it_and_the_hours_left():
    probe, _ = _probe(PARTIAL + CLEAN)
    f = _by_severity(probe.run())[Severity.CRITICAL]
    assert f.measured["events_partial"] == 1
    assert f.measured["hours_to_as_of"] == pytest.approx(6.83, abs=0.005)
    assert f.measured["as_of_earliest"] == NEXT.isoformat()
    (event,) = f.measured["partial_events"]
    assert event["event"] == "WX:DAILY_HIGH:2026-10-03:NY"
    assert event["unsettled_legs"] == ["KXHIGHNY-26OCT03-T74"]
    assert event["legs_settled"] == 1
    assert "6.8 h" in f.headline and "WX:DAILY_HIGH:2026-10-03:NY" in f.headline


def test_an_event_settled_across_the_last_fire_is_warn_naming_it():
    """The post-hoc half: the round that already ran shares this event with the next."""
    probe, _ = _probe(SPLIT + CLEAN)
    findings = _by_severity(probe.run())
    assert Severity.CRITICAL not in findings
    f = findings[Severity.WARN]
    assert f.measured["events_split"] == 1
    assert f.measured["last_as_of"] == LAST.isoformat()
    (event,) = f.measured["split_events"]
    assert event["event"] == "WX:DAILY_HIGH:2026-09-26:MIA"


def test_the_sunday_rehearsal_event_is_named_both_ways():
    """sibyl-12's rehearsal (#2436): Sep 24 MIA, legs settled 2026-09-25 11:47Z to
    2026-09-26 13:46Z. Moved onto this week, one leg before the last fire and one still
    open, it is both split (WARN) and partial (CRITICAL)."""
    rows = [
        _row("WX:DAILY_HIGH:2026-09-27:MIA", "KXHIGHMIA-26SEP27-B88.5", LAST - timedelta(hours=19)),
        _row("WX:DAILY_HIGH:2026-09-27:MIA", "KXHIGHMIA-26SEP27-B90.5", LAST + timedelta(hours=7)),
        _row("WX:DAILY_HIGH:2026-09-27:MIA", "KXHIGHMIA-26SEP27-T92", None),
    ]  # fmt: skip
    probe, _ = _probe(rows)
    findings = _by_severity(probe.run())
    assert findings[Severity.CRITICAL].measured["events_partial"] == 1
    assert findings[Severity.WARN].measured["events_split"] == 1


# ── CONTROLS: pass on main's behaviour (nothing fires) and here ─────────────────────────


def test_control_a_clean_ledger_is_ok_naming_the_count_and_the_as_of():
    probe, _ = _probe(CLEAN)
    (f,) = probe.run()
    assert f.severity is Severity.OK
    assert f.measured["events_checked"] == 1
    assert f.measured["events_partial"] == 0 and f.measured["events_split"] == 0
    assert f.measured["as_of_earliest"] == NEXT.isoformat()
    assert f.measured["as_of_source"] == "timer"
    assert NEXT.isoformat() in f.headline


def test_control_an_event_fully_settled_a_minute_ago_is_not_partial():
    rows = [
        _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-B70.5", NOW - timedelta(minutes=2)),
        _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-T74", NOW - timedelta(minutes=1)),
    ]  # fmt: skip
    probe, _ = _probe(rows)
    (f,) = probe.run()
    assert f.severity is Severity.OK


def test_control_an_unsettled_leg_after_the_forecast_cutoff_does_not_count():
    """The round drops a row predicted at or after the event's forecast cutoff (10:00
    local; NY on 2026-10-03 is 14:00Z), so its open leg cannot straddle anything."""
    rows = [
        _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
        _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-T74", None,
             predicted=datetime(2026, 10, 3, 14, 0, tzinfo=UTC)),
    ]  # fmt: skip
    probe, _ = _probe(rows)
    (f,) = probe.run()
    assert f.severity is Severity.OK, f


def test_control_an_open_leg_one_second_before_the_cutoff_does_count():
    """The same row one second earlier is in the round's population: pins the ``>=``."""
    rows = [
        _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
        _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-T74", None,
             predicted=datetime(2026, 10, 3, 13, 59, 59, tzinfo=UTC)),
    ]  # fmt: skip
    probe, _ = _probe(rows)
    assert Severity.CRITICAL in _by_severity(probe.run())


@pytest.mark.parametrize(
    "prob", [None, 1.5, -0.1, True], ids=["null", "above-1", "negative", "bool"]
)
def test_control_an_open_leg_with_a_probability_the_round_drops_does_not_count(prob):
    rows = [
        _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
        _row("WX:DAILY_HIGH:2026-10-03:NY", "KXHIGHNY-26OCT03-T74", None, prob=prob),
    ]  # fmt: skip
    probe, _ = _probe(rows)
    (f,) = probe.run()
    assert f.severity is Severity.OK


def test_control_an_unparseable_or_stationless_event_does_not_count():
    rows = [
        _row("WX:DAILY_HIGH:2026-10-03:AUS", "KXHIGHAUS-26OCT03-B80.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
        _row("WX:DAILY_HIGH:2026-10-03:AUS", "KXHIGHAUS-26OCT03-T82", None),
    ]  # fmt: skip
    probe, _ = _probe(rows)
    (f,) = probe.run()
    assert f.severity is Severity.OK and f.measured["events_checked"] == 0


# ── the boundary: the round's window is [as_of - 7d, as_of) ──────────────────────────────


@pytest.mark.parametrize(
    ("first", "last", "split"),
    [
        (LAST - timedelta(microseconds=1), LAST, True),  # one leg in each round
        (LAST, LAST + timedelta(seconds=1), False),  # both in the newer round
        (LAST - timedelta(seconds=2), LAST - timedelta(seconds=1), False),  # both in the older
    ],
    ids=["across", "at-and-after", "both-before"],
)
def test_the_split_boundary_is_the_windows_half_open_edge(first, last, split):
    rows = [
        _row("WX:DAILY_HIGH:2026-09-26:MIA", "KXHIGHMIA-26SEP26-B88.5", first),
        _row("WX:DAILY_HIGH:2026-09-26:MIA", "KXHIGHMIA-26SEP26-T90", last),
    ]  # fmt: skip
    probe, _ = _probe(rows)
    assert (Severity.WARN in _by_severity(probe.run())) is split


# ── where the as_of comes from ───────────────────────────────────────────────────────────


def test_gmk_s_real_systemctl_answer_gives_the_timer_s_own_instants_not_the_calendar():
    """RED on 8df0082b6: that head asked `systemctl show … --timestamp=unix`, which on
    gmk prints the human form, so every run fell back to the calendar. Against a
    systemctl answering exactly as gmk did, the probe must take the TIMER's instants,
    to the microsecond."""
    probe, _ = _probe(CLEAN, runner=_gmk_systemctl)
    (f,) = probe.run()
    assert f.measured["as_of_source"] == "timer"
    assert f.measured["as_of_earliest"] == "2026-10-05T06:49:51.841985+00:00"
    assert f.measured["last_as_of"] == "2026-09-28T06:51:11.871506+00:00"


def test_the_as_of_is_the_round_timers_own_list_timers_json_read_read_only():
    runner = _timer()
    probe, _ = _probe(PARTIAL, runner=runner)
    probe.run()
    (argv,) = runner.calls
    assert argv == [
        "systemctl", "--user", "list-timers", "--all", "-o", "json",
        "sibyl-tournament-round@weather.timer",
    ]  # fmt: skip


def test_the_entry_is_the_round_timer_s_own_even_when_another_is_listed_first():
    other = json.loads(GMK_LIST_TIMERS_JSON)[0] | {
        "unit": "sibyl-tournament-round@crypto.timer", "next": 1, "last": 1,
    }  # fmt: skip
    answer = json.dumps([other, *json.loads(GMK_LIST_TIMERS_JSON)])
    probe, _ = _probe(CLEAN, runner=lambda argv, t: CommandResult(0, answer))
    (f,) = probe.run()
    assert f.measured["as_of_earliest"] == NEXT.isoformat()
    assert f.measured["last_as_of"] == LAST.isoformat()


@pytest.mark.parametrize(
    ("now", "next_start", "last_start"),
    [
        # EDT: Monday 02:30 America/New_York is 06:30Z.
        (NOW, datetime(2026, 10, 5, 6, 30, tzinfo=UTC), datetime(2026, 9, 28, 6, 30, tzinfo=UTC)),
        # EST after 2026-11-01: 07:30Z; the previous Monday (Nov 2) is already EST.
        (
            datetime(2026, 11, 8, 1, 0, tzinfo=UTC),
            datetime(2026, 11, 9, 7, 30, tzinfo=UTC),
            datetime(2026, 11, 2, 7, 30, tzinfo=UTC),
        ),
        # Monday 02:00 EST, before that day's fire: next is today's, last is a week back.
        (
            datetime(2026, 11, 9, 7, 0, tzinfo=UTC),
            datetime(2026, 11, 9, 7, 30, tzinfo=UTC),
            datetime(2026, 11, 2, 7, 30, tzinfo=UTC),
        ),
        # Exactly at the window's start: that fire is under way, so it is the LAST one.
        (
            datetime(2026, 11, 9, 7, 30, tzinfo=UTC),
            datetime(2026, 11, 16, 7, 30, tzinfo=UTC),
            datetime(2026, 11, 9, 7, 30, tzinfo=UTC),
        ),
    ],
    ids=["edt", "est", "monday-before-the-fire", "at-the-window-start"],
)
def test_an_unreadable_timer_falls_back_to_the_calendar_window_and_says_so(
    now, next_start, last_start
):
    probe, _ = _probe(CLEAN, runner=_timer(rc=1), now=now)
    (f,) = probe.run()
    assert f.severity is Severity.OK
    assert f.measured["as_of_source"].startswith("calendar")
    assert f.measured["as_of_earliest"] == next_start.isoformat()
    assert f.measured["as_of_latest"] == (next_start + timedelta(minutes=35)).isoformat()
    assert f.measured["last_as_of"] == last_start.isoformat()


@pytest.mark.parametrize(
    "answer",
    [
        GMK_SHOW,  # a `show`-shaped answer is not the JSON this reads
        "[]",  # the timer is not loaded
        json.dumps([json.loads(GMK_LIST_TIMERS_JSON)[0] | {"next": 0}]),  # nothing scheduled
        json.dumps([json.loads(GMK_LIST_TIMERS_JSON)[0] | {"next": None}]),
        json.dumps([json.loads(GMK_LIST_TIMERS_JSON)[0] | {"next": "1791182991841985"}]),
        json.dumps({"unit": "sibyl-tournament-round@weather.timer"}),  # not a list
    ],
    ids=["show-shaped", "not-listed", "next-zero", "next-null", "next-string", "not-a-list"],
)
def test_a_timer_answer_it_cannot_read_falls_back_to_the_calendar(answer):
    probe, _ = _probe(CLEAN, runner=lambda argv, t: CommandResult(0, answer))
    (f,) = probe.run()
    assert f.measured["as_of_source"].startswith("calendar")


def test_a_timer_that_never_fired_keeps_its_next_and_takes_the_calendar_s_last():
    answer = json.dumps([json.loads(GMK_LIST_TIMERS_JSON)[0] | {"last": 0}])
    probe, _ = _probe(CLEAN, runner=lambda argv, t: CommandResult(0, answer))
    (f,) = probe.run()
    assert f.measured["as_of_source"] == "timer"
    assert f.measured["as_of_earliest"] == NEXT.isoformat()
    assert f.measured["last_as_of"] == datetime(2026, 9, 28, 6, 30, tzinfo=UTC).isoformat()


def test_the_as_of_window_is_the_elapse_plus_five_minutes():
    probe, _ = _probe(CLEAN)
    (f,) = probe.run()
    assert f.measured["as_of_latest"] == (NEXT + timedelta(minutes=5)).isoformat()


# ── it can run here, or it says why not ─────────────────────────────────────────────────


def test_an_unreachable_database_is_a_skip():
    probe, _ = _probe(raises=ConnectionError("refused"))
    with pytest.raises(SkipProbe, match="unreachable"):
        probe.run()


def test_a_database_without_the_ledger_is_a_skip():
    probe, _ = _probe(table_present=False)
    with pytest.raises(SkipProbe, match="alpha_event_ledger"):
        probe.run()


def test_it_only_reads():
    probe, db = _probe(PARTIAL + SPLIT + CLEAN)
    probe.run()
    for q in db.queries:
        assert re.match(r"\s*(SELECT|WITH)\b", q, re.I), q
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|DROP|TRUNCATE)\b", q, re.I), q


# ── the population is the round's own ─────────────────────────────────────────────────


def _filter_lines(sql: str) -> set[str]:
    lines = {ln.strip() for ln in sql.splitlines()}
    return {ln for ln in lines if ln.startswith(("WHERE ", "AND "))}


def test_the_population_filters_are_the_rounds_cohort_filters():
    """Every filter of the round's ``_COHORT_SQL`` except its settled-at window is in the
    probe's query, verbatim, bound to the round's own strategy and epoch."""
    from sibyl.doctor.probes import weather_straddle as ws
    from sibyl.research import weather_fitness as wf

    window = {"AND settled_at IS NOT NULL", "AND settled_at >= %s", "AND settled_at < %s"}
    cohort = _filter_lines(wf._COHORT_SQL) - window
    assert cohort and cohort <= _filter_lines(ws._EVENTS_SQL), cohort - _filter_lines(
        ws._EVENTS_SQL
    )
    probe, db = _probe(CLEAN)
    probe.run()
    (params,) = [p for q, p in zip(db.queries, db.params, strict=True) if q == ws._EVENTS_SQL]
    assert params[0] == wf.COHORT_STRATEGY and params[1] == wf.WEATHER_FITNESS_EPOCH_UTC
    # The event bound: an event is read whole when a leg is open or settled at or after
    # the LAST as_of; neither a partial nor a split event can fall outside it.
    assert "WHERE settled_at IS NULL OR settled_at >= %s" in ws._EVENTS_SQL
    assert params[2] == LAST


def test_the_digest_expects_every_registered_probe():
    """The daily digest NAMES an expected probe that did not report; a registered probe
    missing from its list could vanish from the digest unnoticed."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_doctor_digest_for_straddle", REPO_ROOT / "scripts" / "doctor_digest.py"
    )
    assert spec is not None and spec.loader is not None
    digest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(digest)
    assert set(digest.EXPECTED_PROBES) == {p.name for p in all_probes()}


def test_the_calendar_fallback_matches_the_round_timer_file():
    """If the round timer's schedule moves, the fallback must move with it."""
    from sibyl.doctor.probes import weather_straddle as ws

    timer = (REPO_ROOT / "deploy/systemd-user/sibyl-tournament-round@.timer").read_text()
    (cal,) = re.findall(r"^OnCalendar=(.+)$", timer, re.M)
    (delay,) = re.findall(r"^RandomizedDelaySec=(\d+)$", timer, re.M)
    assert cal == f"Mon *-*-* {ws.ROUND_LOCAL_TIME:%H:%M:%S} {ws.ROUND_TZ}"
    assert timedelta(seconds=int(delay)) == ws.ROUND_RANDOMIZED_DELAY


def test_the_module_imports_nothing_heavy_at_import_time():
    """``sibyl doctor`` is on the CLI's import path: the probe module stays stdlib at
    import, and reads the research constants only inside ``run``."""
    import subprocess
    import sys

    code = (
        "import sys; import sibyl.doctor.probes.weather_straddle; "
        "bad = [m for m in ('sibyl.research.weather_fitness', 'psycopg2', 'pandas', 'numpy') "
        "if m in sys.modules]; print(bad)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True,
        env={"PYTHONPATH": str(REPO_ROOT / "src"), "PATH": "/usr/bin:/bin"},
    ).stdout.strip()  # fmt: skip
    assert out == "[]"
