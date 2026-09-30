"""The pre-round straddle tripwire (#2436): a weather event scored in two rounds costs
the older round (the paired gate's F1), and the round says nothing.

The probe asks with the round's own code: the round's loader (``load_weather_fitness_rows``,
passes 1-3 and the venue verdicts) decides what the round would score at its earliest and
latest as_of, and the state file's recorded paired records (F1's input, read per θ, the
last record of each round_at) decide what is already held. These tests inject a loader
that returns chosen events and records the window it was asked for; the real loader
against real Postgres is ``tests/integration/test_weather_straddle_pg.py``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.doctor import all_probes, get_probe
from sibyl.doctor.probe import Severity, SkipProbe, run_probes
from sibyl.doctor.probes.units import CommandResult

REPO_ROOT = Path(__file__).resolve().parents[3]

# Sunday 2026-10-04 20:00 EDT, the Sunday run.
NOW = datetime(2026, 10, 5, 0, 0, 0, tzinfo=UTC)
# The next round's earliest as_of: Mon 2026-10-05 02:30 EDT; its window starts a week
# before (the round's [as_of - 7d, as_of)).
A = datetime(2026, 10, 5, 6, 30, tzinfo=UTC)
WINDOW_START = A - timedelta(days=7)

# VERBATIM from gmk (systemd 257), 2026-09-30T15:56:02Z, for the weather round's timer.
# The fixture is the source's own bytes: an invented `@epoch` fixture once passed while
# the real `show` output never parsed (the first draft of this probe).
GMK_LIST_TIMERS_JSON = (
    '[{"next":1791182991841985,"left":1791182991841985,"last":1790578271871506,'
    '"passed":3836717209107,"unit":"sibyl-tournament-round@weather.timer",'
    '"activates":"sibyl-tournament-round@weather.service"}]\n'
)
# `systemctl --user show … --timestamp=unix -p …` on the same host, same minute: the
# human form, whatever --timestamp says.
GMK_SHOW = (
    "NextElapseUSecRealtime=Mon 2026-10-05 02:49:51 EDT\n"
    "LastTriggerUSec=Mon 2026-09-28 02:51:11 EDT\n"
)
SCHEDULED = datetime(2026, 10, 5, 6, 49, 51, 841985, tzinfo=UTC)
LAST = datetime(2026, 9, 28, 6, 51, 11, 871506, tzinfo=UTC)


def _usec(v: datetime) -> int:
    return int((v - datetime(1970, 1, 1, tzinfo=UTC)) / timedelta(microseconds=1))


def _gmk_systemctl(argv: list[str], timeout_seconds: float) -> CommandResult:
    """Answers each systemctl form the way gmk did: `list-timers -o json` with the
    verbatim capture, the round service's `show -p ActiveState --value` with its state,
    and a timer's `show` with the human form."""
    if "list-timers" in argv and "json" in argv:
        return CommandResult(0, GMK_LIST_TIMERS_JSON)
    if "show" in argv and "ActiveState" in argv:
        return CommandResult(0, "inactive\n")
    if "show" in argv:
        return CommandResult(0, GMK_SHOW)
    return CommandResult(1, "", f"unexpected systemctl call: {argv}")


def _timer(next_fire: Any = SCHEDULED, last_fire: Any = LAST, rc: int = 0, service="inactive"):
    """A list-timers answer in gmk's shape (a datetime, or a raw JSON value), and the
    round service's ActiveState (None: that read fails)."""

    def raw(v: Any) -> Any:
        return _usec(v) if isinstance(v, datetime) else v

    entry = {
        "next": raw(next_fire),
        "left": raw(next_fire),
        "last": raw(last_fire),
        "passed": 0,
        "unit": "sibyl-tournament-round@weather.timer",
        "activates": "sibyl-tournament-round@weather.service",
    }
    stdout = json.dumps([entry])
    calls: list[list[str]] = []

    def runner(argv: list[str], timeout_seconds: float) -> CommandResult:
        calls.append(argv)
        if "show" in argv:
            if service is None:
                return CommandResult(1, "", "Failed to connect to bus")
            return CommandResult(0, f"{service}\n")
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
    """Records every statement; answers the table check, the clock and the ledger read.
    The round's loader is injected separately (see ``Loader``)."""

    def __init__(
        self, rows=(), *, table_present=True, raises=None, now=NOW, captured=(), legs_of=()
    ):
        self.rows = list(rows)
        self.table_present = table_present
        self.raises = raises
        self.now = now
        self.captured = list(captured)  # venue_determination tickers of the in-play events
        self.legs_of = list(legs_of)  # {event_ticker, leg} for events no longer in play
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
        if "FROM venue_determination" in query:
            return [{"ticker": t} for t in self.captured]
        if "min(contract_id) AS leg" in query:
            return list(self.legs_of)
        return list(self.rows)


@dataclass
class _Row:
    event_key: str


@dataclass
class _Pop:
    rows: list[_Row] = field(default_factory=list)
    lookup_failed: bool = False


class Loader:
    """Stands in for the round's loader: the events it would score, and the window and
    handle it was asked with. ``fn(window_start, window_end)`` models a window-dependent
    answer."""

    def __init__(self, scored=(), *, late=(), fn=None, lookup_failed=False):
        self.scored = list(scored)
        self.late = list(late)  # scored only at a window end after the earliest as_of A
        self.fn = fn
        self.lookup_failed = lookup_failed
        self.calls: list[dict[str, Any]] = []

    def __call__(self, db, *, window_start, window_end):
        self.calls.append({"db": db, "window_start": window_start, "window_end": window_end})
        keys = self.scored + (self.late if window_end > A else [])
        if self.fn is not None:
            keys = keys + list(self.fn(window_start, window_end))
        return _Pop([_Row(k) for k in keys], self.lookup_failed)


@dataclass
class _Verdicts:
    unfinalized: dict[str, datetime] = field(default_factory=dict)
    lookup_failed: bool = False


class Verdicts:
    """Stands in for determination_store.venue_verdicts: the determined-only verdicts'
    first captures, and the tickers it was asked about."""

    def __init__(self, unfinalized=None, *, lookup_failed=False):
        self.answer = _Verdicts(dict(unfinalized or {}), lookup_failed)
        self.asked: list[list[str]] = []

    def __call__(self, tickers, *, domain, db):
        assert domain == "weather"
        self.asked.append(list(tickers))
        return self.answer


def _state(tmp_path: Path, rounds: dict[str, Any] | None = None, extra=()) -> Path:
    """A weather state file: ``{round_at: [event keys]}`` (one challenger, wx_theta_a) or
    ``{round_at: {challenger: [event keys]}}``; each round also carries a baseline record
    with no paired record, as the round writes them. ``extra`` appends raw records."""
    records: list[Any] = []
    for at, keys in (rounds or {}).items():
        records.append({"challenger_name": "weather_v2_baseline", "round_at": at, "ic": 0.8})
        by_theta = keys if isinstance(keys, dict) else {"wx_theta_a": keys}
        for theta, theta_keys in by_theta.items():
            records.append(
                {
                    "challenger_name": theta,
                    "round_at": at,
                    "ic": 0.81,
                    "paired": {"events": [[k, 0.2, 0.19, 3] for k in theta_keys]},
                }
            )
    records.extend(extra)
    path = tmp_path / "tournament_state_weather_venue_v3.json"
    path.write_text(json.dumps({"challengers": {}, "rounds": records, "schema_version": 1}))
    return path


def _probe(tmp_path, rows=(), *, scored=(), rounds=None, state=None, runner=None, **kw):
    from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe

    loader = kw.pop("loader", None) or Loader(scored)
    verdicts = kw.pop("verdicts", None) or Verdicts()
    extra = kw.pop("extra_records", ())
    db = kw.pop("db", None) or FakeDB(rows, **kw)
    probe = WeatherStraddleProbe(
        db,
        runner=runner or _timer(),
        state_path=state if state is not None else _state(tmp_path, rounds, extra),
        load_population=loader,
        load_verdicts=verdicts,
    )
    return probe, db, loader


class _Findings(dict):
    """Findings by severity; an absent one fails as an assertion, not a KeyError."""

    def __missing__(self, severity):
        raise AssertionError(f"no {severity.label} finding; got {[s.label for s in self]}")


def _by_severity(findings):
    return _Findings({f.severity: f for f in findings})


NY = "WX:DAILY_HIGH:2026-10-03:NY"
MIA = "WX:DAILY_HIGH:2026-09-26:MIA"
CHI = "WX:DAILY_HIGH:2026-10-02:CHI"
# One pass per leg unless a test says otherwise; settled inside the next round's window.
PARTIAL_NY = [
    _row(NY, "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
    _row(NY, "KXHIGHNY-26OCT03-T74", None),
]
CLEAN_CHI = [
    _row(CHI, "KXHIGHCHI-26OCT02-B60.5", datetime(2026, 10, 3, 13, tzinfo=UTC)),
    _row(CHI, "KXHIGHCHI-26OCT02-T62", datetime(2026, 10, 3, 13, 5, tzinfo=UTC)),
]


# ── RED on main: no such probe ──────────────────────────────────────────────────────────


def test_the_straddle_probe_is_registered():
    """``sibyl doctor run --probe weather_straddle`` resolves, and the daily digest runs it."""
    assert get_probe("weather_straddle").name == "weather_straddle"
    assert "weather_straddle" in {p.name for p in all_probes()}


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


# ── CRITICAL: avoidable (the round would score it on part of its legs) ─────────────────


def test_an_event_the_round_would_score_with_an_open_leg_is_critical(tmp_path):
    probe, _, _ = _probe(tmp_path, PARTIAL_NY + CLEAN_CHI, scored=[NY, CHI])
    findings = _by_severity(probe.run())
    f = findings[Severity.CRITICAL]
    assert f.measured["events_avoidable"] == 1
    assert f.measured["hours_to_as_of"] == 6.5  # to the calendar's 02:30 EDT, not the draw
    assert f.measured["as_of_earliest"] == A.isoformat()
    (event,) = f.measured["avoidable_events"]
    assert event["event"] == NY and event["open_legs"] == ["KXHIGHNY-26OCT03-T74"]
    assert event["legs_settled"] == 1
    assert event["venue_prefix"] == "KXHIGHNY-26OCT03"  # the runbook's LIKE 'VENUE_PREFIX-%'
    assert "only_if_the_round_draws_late" not in event  # scored at the earliest as_of
    assert f.measured["events_scored_only_if_late"] == 0
    assert "6.5 h" in f.headline and NY in f.headline
    assert Severity.WARN not in findings and Severity.NOTE not in findings


def test_an_event_scored_only_at_the_latest_as_of_is_avoidable_and_marked(tmp_path):
    """A determined-only verdict whose 24 h cap expires inside the timer's random delay is
    settleable only if the round draws late: still paged, marked so, and not also pending."""
    probe, _, _ = _probe(tmp_path, PARTIAL_NY, loader=Loader([], late=[NY]))
    findings = _by_severity(probe.run())
    f = findings[Severity.CRITICAL]
    (event,) = f.measured["avoidable_events"]
    assert event["event"] == NY and event.get("only_if_the_round_draws_late") is True
    assert f.measured["events_scored_only_if_late"] == 1
    assert f.measured["events_scored_at_as_of"] == 1
    assert Severity.NOTE not in findings


def test_legs_open_on_their_latest_pass_are_open_on_the_readable_path(tmp_path):
    """gmk's commonest shape: EVERY leg settled on an older pass and open on its latest.
    The round's loader may score the event on the settled rows, and every leg is open, so
    it has no settled leg of its own: avoidable when the round would score it, and locked
    once a recorded round holds it even if the next round would not score it."""
    rows = [
        _row(CHI, leg, datetime(2026, 10, 3, 13, tzinfo=UTC),
             predicted=datetime(2026, 10, 2, 9, tzinfo=UTC))
        for leg in ("KXHIGHCHI-26OCT02-B60.5", "KXHIGHCHI-26OCT02-T62")
    ] + [_row(CHI, leg, None) for leg in ("KXHIGHCHI-26OCT02-B60.5", "KXHIGHCHI-26OCT02-T62")]  # fmt: skip
    probe, _, _ = _probe(tmp_path, rows, scored=[CHI])
    findings = _by_severity(probe.run())
    (event,) = findings[Severity.CRITICAL].measured["avoidable_events"]
    assert event["open_legs"] == ["KXHIGHCHI-26OCT02-B60.5", "KXHIGHCHI-26OCT02-T62"]
    assert event["legs_settled"] == 0
    assert Severity.WARN not in findings and Severity.NOTE not in findings
    probe, _, _ = _probe(tmp_path, rows, scored=[], rounds={LAST.isoformat(): [CHI]})
    findings = _by_severity(probe.run())
    assert findings[Severity.WARN].measured["events_locked"] == 1
    assert Severity.CRITICAL not in findings


def test_control_an_event_the_round_would_score_with_every_leg_settled_is_ok(tmp_path):
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI])
    (f,) = probe.run()
    assert f.severity is Severity.OK
    assert f.measured["events_checked"] == 1 and f.measured["events_scored_at_as_of"] == 1
    # The count is over every as_of the round can draw, and the headline says so.
    window = f"{A.isoformat()} to {(A + timedelta(minutes=35)).isoformat()}"
    assert f"1 scored at an as_of the round can draw ({window}; state file" in f.headline


def test_an_event_scored_now_with_several_open_legs_names_each(tmp_path):
    rows = [
        _row(NY, "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
        _row(NY, "KXHIGHNY-26OCT03-B72.5", None),
        _row(NY, "KXHIGHNY-26OCT03-T74", None),
    ]
    probe, _, _ = _probe(tmp_path, rows, scored=[NY])
    f = _by_severity(probe.run())[Severity.CRITICAL]
    assert f.measured["avoidable_events"][0]["open_legs"] == [
        "KXHIGHNY-26OCT03-B72.5", "KXHIGHNY-26OCT03-T74",
    ]  # fmt: skip


# ── NOTE: pending (the round would not score it in this window) ────────────────────────


def test_a_partial_event_the_round_would_exclude_is_a_note_never_critical(tmp_path):
    """The round's pass 3 excludes an event with a leg not settleable at its window end
    (event_undecided): no double count while that holds (#2436's review: 0 of 10 such
    events in the 09-24/26 episode were scored twice)."""
    probe, _, _ = _probe(tmp_path, PARTIAL_NY, scored=[])
    (f,) = probe.run()
    assert f.severity is Severity.NOTE
    assert f.measured["events_pending"] == 1 and f.measured["events_avoidable"] == 0
    assert f.measured["pending_events"][0]["event"] == NY


def test_control_an_event_with_every_leg_open_is_neither_partial_nor_pending(tmp_path):
    rows = [_row(NY, "KXHIGHNY-26OCT03-B70.5", None), _row(NY, "KXHIGHNY-26OCT03-T74", None)]
    probe, _, _ = _probe(tmp_path, rows, scored=[])
    (f,) = probe.run()
    assert f.severity is Severity.OK
    assert f.measured["events_checked"] == 1 and f.measured["events_with_open_legs"] == 1
    assert f.measured["events_pending"] == 0


# ── WARN: locked and lost, from the recorded rounds (F1's input, per θ) ────────────────


def test_an_event_a_recorded_round_holds_with_an_open_leg_is_locked_warn_not_critical(tmp_path):
    """Two legs settled before the last round, recorded in its paired record, one leg
    still open: two rounds will hold it whatever happens, and no action helps."""
    rows = [
        _row(MIA, "KXHIGHMIA-26SEP26-B88.5", datetime(2026, 9, 27, 12, tzinfo=UTC)),
        _row(MIA, "KXHIGHMIA-26SEP26-B90.5", datetime(2026, 9, 27, 13, tzinfo=UTC)),
        _row(MIA, "KXHIGHMIA-26SEP26-T92", None),
    ]
    probe, _, _ = _probe(tmp_path, rows, scored=[], rounds={LAST.isoformat(): [MIA]})
    findings = _by_severity(probe.run())
    assert Severity.CRITICAL not in findings and Severity.NOTE not in findings
    f = findings[Severity.WARN]
    assert f.measured["events_locked"] == 1
    assert f.measured["locked_events"][0]["event"] == MIA
    assert "held by a recorded round" in f.headline


def test_an_event_a_recorded_round_holds_that_the_round_would_score_again_is_locked(tmp_path):
    """The Persistent catch-up case: a late last round's window overlaps the next one, so
    an event wholly settled in the overlap is in both."""
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], rounds={LAST.isoformat(): [CHI]})
    f = _by_severity(probe.run())[Severity.WARN]
    assert f.measured["events_locked"] == 1 and f.measured["events_avoidable"] == 0


def test_control_a_recorded_event_neither_open_nor_scored_now_is_not_locked(tmp_path):
    rows = [_row(MIA, "KXHIGHMIA-26SEP26-B88.5", datetime(2026, 9, 27, 12, tzinfo=UTC))]
    probe, _, _ = _probe(tmp_path, rows, scored=[], rounds={LAST.isoformat(): [MIA]})
    (f,) = probe.run()
    assert f.severity is Severity.OK and f.measured["events_locked"] == 0


MIA20 = "WX:DAILY_HIGH:2026-09-20:MIA"  # its legs settled across the 09-21 round
NY13 = "WX:DAILY_HIGH:2026-09-13:NY"  # its legs settled across the 09-14 round
SEP14, SEP21 = "2026-09-14T06:40:00+00:00", "2026-09-21T06:41:00+00:00"


def test_a_pair_is_paged_until_its_challenger_writes_again_then_a_note(tmp_path):
    """A key two of one θ's rounds hold, one of them the round that θ wrote last, is a
    loss that write made: WARN, paged at every run until θ's next round is written. An
    older pair is an unpaged NOTE, however old (F1's walk is unbounded)."""
    old = "WX:DAILY_HIGH:2026-08-08:NY"
    rounds = {
        "2026-08-10T06:40:00+00:00": [old],  # 56 days before NOW: still compared
        "2026-08-17T06:40:00+00:00": [old],
        SEP14: [NY13],
        SEP21: [NY13, MIA20],
        LAST.isoformat(): [MIA20, "WX:DAILY_HIGH:2026-09-27:CHI"],
    }
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds)
    findings = _by_severity(probe.run())
    warn, note = findings[Severity.WARN], findings[Severity.NOTE]
    assert {e["event"]: e["rounds"] for e in warn.measured["lost_events"]} == {
        MIA20: [SEP21, LAST.isoformat()]
    }
    assert warn.measured["events_lost"] == 1 and warn.measured["events_lost_earlier"] == 2
    assert MIA20 in warn.headline and NY13 not in warn.headline and old not in warn.headline
    assert {e["event"]: e["rounds"] for e in note.measured["lost_earlier_events"]} == {
        NY13: [SEP14, SEP21],
        old: ["2026-08-10T06:40:00+00:00", "2026-08-17T06:40:00+00:00"],
    }
    assert NY13 in note.headline and old in note.headline
    assert warn.measured["recorded_rounds"] == 5
    assert warn.measured["rounds_basis"].startswith("state file: 5 recorded round(s) in ")


def test_an_older_round_re_run_last_pages_the_pair_it_makes(tmp_path):
    """An --as-of re-run of an older round is the record written last: the pair it makes
    with an even older round is a loss made today, paged, though neither is the newest."""
    rerun = {
        "challenger_name": "wx_theta_a", "round_at": SEP21, "ic": 0.8,
        "paired": {"events": [[NY13, 0.2, 0.19, 3]]},
    }  # fmt: skip
    rounds = {SEP14: [NY13], SEP21: [MIA20], LAST.isoformat(): [MIA]}
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds, extra_records=[rerun])
    f = _by_severity(probe.run())[Severity.WARN]
    assert {e["event"]: e["rounds"] for e in f.measured["lost_events"]} == {NY13: [SEP14, SEP21]}
    assert f.measured["events_lost_earlier"] == 0


def test_a_key_two_challengers_hold_in_different_rounds_is_not_lost(tmp_path):
    """F1 runs per challenger: θa holding MIA in one round and θb in another shares
    nothing within either θ's streak."""
    rounds = {
        "2026-09-21T06:41:00+00:00": {"wx_theta_a": [MIA], "wx_theta_b": [CHI]},
        LAST.isoformat(): {"wx_theta_a": [CHI], "wx_theta_b": [MIA]},
    }
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds)
    (f,) = probe.run()
    assert f.severity is Severity.OK and f.measured["events_lost"] == 0


def test_the_last_record_of_a_challengers_round_is_the_one_read(tmp_path):
    """A re-recorded round replaces the earlier record, as F1's reader keeps the last."""
    rerecorded = {
        "challenger_name": "wx_theta_a", "round_at": LAST.isoformat(), "ic": 0.8,
        "paired": {"events": [[CHI, 0.2, 0.19, 3]]},
    }  # fmt: skip
    rounds = {"2026-09-21T06:41:00+00:00": [MIA], LAST.isoformat(): [MIA]}
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds, extra_records=[rerecorded])
    (f,) = probe.run()
    assert f.measured["events_lost"] == 0


def test_a_key_one_challenger_lost_today_is_not_also_an_earlier_loss(tmp_path):
    """θa's pair includes the round θa wrote last (a loss today, paged); θb holds the same
    pair but wrote a later round since. The key is paged once, as lost, not also NOTEd."""
    rounds = {
        SEP14: {"wx_theta_a": [NY13], "wx_theta_b": [NY13]},
        SEP21: {"wx_theta_a": [NY13], "wx_theta_b": [NY13]},
        LAST.isoformat(): {"wx_theta_b": ["WX:DAILY_HIGH:2026-09-27:CHI"]},
    }
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds)
    findings = _by_severity(probe.run())
    lost = findings[Severity.WARN].measured["lost_events"]
    assert {e["event"]: e["rounds"] for e in lost} == {NY13: [SEP14, SEP21]}
    assert Severity.NOTE not in findings


def test_a_round_re_recorded_without_a_paired_record_holds_no_keys(tmp_path):
    """The last record of a (θ, round_at) wins even with no paired record: that round then
    contributes no keys (F1's walk ends at such a round), so nothing it held is lost."""
    rerecorded = {
        "challenger_name": "wx_theta_a", "round_at": LAST.isoformat(), "ic": 0.8, "paired": {},
    }  # fmt: skip
    rounds = {SEP21: [MIA], LAST.isoformat(): [MIA]}
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds, extra_records=[rerecorded])
    (f,) = probe.run()
    assert f.severity is Severity.OK and f.measured["events_lost"] == 0
    assert f.measured["recorded_rounds"] == 1


def test_a_locked_event_the_round_would_score_with_an_open_leg_is_also_avoidable(tmp_path):
    """The review's critic: a recorded round holds it (one round is lost), and the next
    round would score it on part of its legs. Settling its open legs in time still keeps
    a THIRD round from holding it, so it pages CRITICAL too, marked as held."""
    probe, _, _ = _probe(tmp_path, PARTIAL_NY, scored=[NY], rounds={LAST.isoformat(): [NY]})
    findings = _by_severity(probe.run())
    (event,) = findings[Severity.CRITICAL].measured["avoidable_events"]
    assert event["event"] == NY and event.get("held_by_a_recorded_round") is True
    assert findings[Severity.WARN].measured["events_locked"] == 1


def test_an_event_held_only_by_an_older_recorded_round_is_locked(tmp_path):
    rows = [_row(MIA, "KXHIGHMIA-26SEP26-B88.5", datetime(2026, 9, 20, 12, tzinfo=UTC)),
            _row(MIA, "KXHIGHMIA-26SEP26-T92", None)]  # fmt: skip
    rounds = {"2026-09-21T06:41:00+00:00": [MIA], LAST.isoformat(): [CHI]}
    probe, _, _ = _probe(tmp_path, rows, scored=[], rounds=rounds)
    f = _by_severity(probe.run())[Severity.WARN]
    assert [e["event"] for e in f.measured["locked_events"]] == [MIA]


def test_two_recorded_rounds_sharing_a_key_is_lost(tmp_path):
    """The smallest shape: exactly two recorded rounds."""
    rounds = {"2026-09-21T06:41:00+00:00": [MIA], LAST.isoformat(): [MIA]}
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds)
    f = _by_severity(probe.run())[Severity.WARN]
    assert f.measured["events_lost"] == 1 and f.measured["recorded_rounds"] == 2


def test_control_a_readable_state_with_no_rounds_never_falls_back_to_the_inference(tmp_path):
    """No recorded round means nothing can be shared YET, not "unreadable": the interval
    rule, which WOULD flag these legs across the last trigger, must not run."""
    rows = [
        _row(MIA, "KXHIGHMIA-26SEP26-B88.5", LAST - timedelta(hours=19)),
        _row(MIA, "KXHIGHMIA-26SEP26-T90", LAST + timedelta(hours=7)),
    ]
    probe, _, _ = _probe(tmp_path, rows, scored=[])
    (f,) = probe.run()
    assert f.severity is Severity.OK
    assert "ledger inference" not in f.measured["rounds_basis"]


def test_the_runbook_diagnoses_and_escalates_and_never_restarts():
    """#2395 is fixed by #2449 (the settler asks for a late verdict up to
    VENUE_SETTLEMENT_BOUND), so no runbook prescribes a restart; the known residual is
    #2447. The log lines it greps are the settler's own."""
    from sibyl.doctor.probes import weather_straddle as ws

    settler = (REPO_ROOT / "src/sibyl/cli/factory.py").read_text()
    assert '"weather settle: venue verdict lookup failed' in settler
    assert '"VENUE_SETTLEMENT_BOUND (%s after its target day ended)' in settler
    for runbook in (ws.RUNBOOK_AVOIDABLE, ws.RUNBOOK_PENDING, ws.RUNBOOK_SHARED, ws.RUNBOOK_STATE):
        assert "restart sibyl" not in runbook and "systemctl --user restart" not in runbook
    for runbook in (ws.RUNBOOK_AVOIDABLE, ws.RUNBOOK_PENDING):
        assert "never restart a daemon" in runbook
        assert "grep 'weather settle:'" in runbook
        assert "'venue verdict lookup failed'" in runbook
        assert "'past VENUE_SETTLEMENT_BOUND'" in runbook
        # The residual is named where the capture diagnosis is, and escalated there too.
        capture = "a SIBLING leg is finalized is our capture not asking about it, "
        assert capture + "the known residual #2447" in runbook
        assert "(the capture tail on #2447)" in runbook
    assert "run_settlement_reconciler.py" in ws.RUNBOOK_AVOIDABLE
    # The page's message carries no names; the runbook points at its details, whose
    # venue_prefix fills the query's LIKE.
    assert "named in the page's details" in ws.RUNBOOK_AVOIDABLE
    assert "LIKE 'VENUE_PREFIX-%'" in ws.RUNBOOK_AVOIDABLE
    # Slack renders <...> as a link or control sequence: no angle-bracket placeholders.
    for runbook in (ws.RUNBOOK_AVOIDABLE, ws.RUNBOOK_PENDING, ws.RUNBOOK_SHARED, ws.RUNBOOK_STATE):
        assert "<" not in runbook and ">" not in runbook


def test_control_a_readable_state_with_no_rounds_shares_nothing_and_says_so(tmp_path):
    """Bar v3 before its first round (gmk's state on 2026-09-30: `rounds: []`)."""
    probe, _, _ = _probe(tmp_path, PARTIAL_NY, scored=[])
    (f,) = probe.run()
    assert f.measured["recorded_rounds"] == 0
    assert f.measured["rounds_basis"].startswith("state file: 0 recorded round(s)")
    assert f.measured["events_inferred_split"] == 0


def test_a_state_whose_every_paired_record_is_unparseable_is_unreadable_never_ok(tmp_path):
    """A schema change makes every record unparseable: that is an instrument failure
    (ERROR), not "0 recorded rounds"."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"rounds": [
        {"challenger_name": "wx_theta_a", "round_at": LAST.isoformat(),
         "paired": {"events": [[MIA, 1.5, 0.2, 3]]}},  # a Brier outside [0, 1]
        {"challenger_name": "weather_v2_baseline", "round_at": LAST.isoformat()},
    ]}))  # fmt: skip
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[MIA], state=path)
    findings = _by_severity(probe.run())
    f = findings[Severity.ERROR]
    assert "none of its 1 paired record(s) parses" in f.measured["rounds_basis"]
    assert f.measured["recorded_rounds"] is None and f.measured["kind"] == "state"
    assert Severity.OK not in findings


def test_one_unparseable_paired_record_among_readable_ones_holds_no_keys_and_is_counted(
    tmp_path,
):
    bad = {
        "challenger_name": "wx_theta_b", "round_at": LAST.isoformat(),
        "paired": {"events": [[MIA, 1.5, 0.2, 3]]},
    }  # fmt: skip
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds={LAST.isoformat(): [CHI]},
                         extra_records=[bad])  # fmt: skip
    (f,) = probe.run()
    assert f.severity is Severity.OK and f.measured["recorded_rounds"] == 1
    assert "1 paired record(s) the gate cannot parse hold no keys" in f.measured["rounds_basis"]


def test_a_state_of_unscored_records_only_is_zero_rounds_not_unreadable(tmp_path):
    """Records with no paired record at all (unscored rounds) are no schema change."""
    unscored = [{"challenger_name": "wx_theta_a", "round_at": LAST.isoformat(), "ic": None}]
    probe, _, _ = _probe(tmp_path, [], scored=[], extra_records=unscored)
    (f,) = probe.run()
    assert f.severity is Severity.OK and f.measured["recorded_rounds"] == 0


def test_round_at_spellings_of_one_instant_are_one_round(tmp_path):
    """Grouped by the tournament's own UTC normalisation, as F1 compares them."""
    rounds = {
        "2026-09-28T02:51:11.871506-04:00": [MIA],
        LAST.isoformat(): [CHI],
    }
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds)
    (f,) = probe.run()
    assert f.measured["recorded_rounds"] == 1 and f.measured["events_lost"] == 0


# ── the fallback: the state file cannot be read ───────────────────────────────────────


def _write(path: Path, text: str) -> Path:
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    ("make", "why"),
    [
        (lambda p: p / "missing.json", "state file missing"),
        (lambda p: _write(p / "bad.json", "{not json"), "unreadable"),
        (lambda p: _write(p / "list.json", "[]"), "no rounds list"),
        (lambda p: _write(p / "r.json", '{"rounds": 5}'), "no rounds list"),
    ],
    ids=["missing", "not-json", "not-a-mapping", "rounds-not-a-list"],
)
def test_an_unreadable_state_file_falls_back_to_the_ledger_inference_and_says_so(
    tmp_path, make, why
):
    """Never "no rounds, all clear": an ERROR names why, and the interval rule runs as a
    labelled diagnostic."""
    rows = [
        _row(MIA, "KXHIGHMIA-26SEP26-B88.5", LAST - timedelta(hours=19)),
        _row(MIA, "KXHIGHMIA-26SEP26-T90", LAST + timedelta(hours=7)),
    ]
    probe, _, _ = _probe(tmp_path, rows, scored=[], state=make(tmp_path))
    findings = _by_severity(probe.run())
    assert why in findings[Severity.ERROR].headline
    assert [e["event"] for e in findings[Severity.ERROR].measured["inferred_split_events"]] == [MIA]
    f = findings[Severity.WARN]
    assert why in f.measured["rounds_basis"] and "ledger inference" in f.measured["rounds_basis"]
    assert f.measured["recorded_rounds"] is None
    assert f.measured["events_inferred_split"] == 1
    assert "1 settled across the last trigger (inferred" in f.headline and MIA in f.headline


@pytest.mark.parametrize(
    ("legs", "split"),
    [
        # tau's gap case: a leg inside [trigger, trigger + AS_OF_SLACK], which the band
        # counts as possibly before the as_of (the measured gap is 0.83 s), and one after.
        ((LAST + timedelta(seconds=80), LAST + timedelta(hours=5)), True),
        ((LAST - timedelta(seconds=1), LAST), True),  # across the trigger itself
        ((LAST - timedelta(hours=2), None), True),  # the locked shape: one before, one open
        ((LAST + timedelta(minutes=5), LAST + timedelta(hours=1)), False),  # after the band
        ((LAST - timedelta(hours=2), LAST - timedelta(hours=1)), False),  # both before
    ],
    ids=["in-the-band", "across", "before-and-open", "both-after-the-band", "both-before"],
)
def test_the_fallback_interval_rule(tmp_path, legs, split):
    first, second = legs
    rows = [
        _row(MIA, "KXHIGHMIA-26SEP26-B88.5", first),
        _row(MIA, "KXHIGHMIA-26SEP26-T90", second),
    ]
    probe, _, _ = _probe(tmp_path, rows, scored=[], state=tmp_path / "missing.json")
    findings = _by_severity(probe.run())
    got = Severity.WARN in findings and findings[Severity.WARN].measured["events_inferred_split"]
    assert bool(got) is split


def test_the_state_path_is_anchored_to_the_repository_not_the_cwd(tmp_path, monkeypatch):
    from sibyl.doctor.probes.weather_straddle import default_state_path
    from sibyl.research.tournament import WEATHER_VENUE_STATE_PATH

    monkeypatch.chdir(tmp_path)
    assert default_state_path() == REPO_ROOT / WEATHER_VENUE_STATE_PATH
    assert default_state_path().is_absolute()


# ── the round's own code and parameters ────────────────────────────────────────────────


def test_the_default_loader_is_the_rounds_own(tmp_path, monkeypatch):
    from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe
    from sibyl.research import weather_fitness as wf

    loader = Loader([CHI])
    monkeypatch.setattr(wf, "load_weather_fitness_rows", loader)
    probe = WeatherStraddleProbe(
        FakeDB(CLEAN_CHI), runner=_timer(), state_path=_state(tmp_path), load_verdicts=Verdicts()
    )
    probe.run()
    assert len(loader.calls) == 2  # the earliest and the latest as_of: nothing between


def test_every_loader_call_uses_the_rounds_own_window_for_its_as_of(tmp_path, monkeypatch):
    """Each call's window is what the round's _round_population computes for that as_of:
    [t - 7d, t), start AND end, never a start shared across as_ofs."""
    from sibyl.research import weather_fitness as wf

    seen: list[dict[str, Any]] = []

    def capture(db, *, window_start, window_end):
        seen.append({"start": window_start, "end": window_end})
        return wf.FitnessPopulation()

    monkeypatch.setattr(wf, "load_weather_fitness_rows", capture)
    wf._round_population(A.isoformat(), 7, db=object())
    probe, _, loader = _probe(tmp_path, CLEAN_CHI, scored=[CHI])
    probe.run()
    first, second = loader.calls
    assert first["window_start"] == seen[0]["start"] == WINDOW_START
    assert first["window_end"] == seen[0]["end"] == A
    assert second["window_end"] == A + timedelta(minutes=35)
    assert second["window_start"] == A + timedelta(minutes=35) - timedelta(days=7)


def test_round_window_days_is_the_round_units_own():
    """Pinned to the weather drop-in's ExecStart, which is what runs the round."""
    from sibyl.doctor.probes.weather_straddle import ROUND_WINDOW_DAYS

    dropin = REPO_ROOT / "deploy/systemd-user/sibyl-tournament-round@weather.service.d"
    (conf,) = dropin.glob("*.conf")
    (exec_start,) = [ln for ln in conf.read_text().splitlines() if ln.startswith("ExecStart=/")]
    (days,) = re.findall(r"--window-days (\d+)", exec_start)
    assert int(days) == ROUND_WINDOW_DAYS


def test_a_weather_round_records_round_at_as_the_as_of_its_window_ends_at(monkeypatch):
    """tau's check: round_at IS the as_of the cohort query used, not a write stamp. Built
    through the registry's weather scorer, as the round builds it."""
    from sibyl.research import tournament_registry as tr
    from sibyl.research import weather_fitness as wf
    from sibyl.research.tournament import _utc_round_at

    seen: list[dict[str, Any]] = []

    def capture(db, *, window_start, window_end):
        seen.append({"start": window_start, "end": window_end})
        return wf.FitnessPopulation()

    monkeypatch.setattr(wf, "load_weather_fitness_rows", capture)
    monkeypatch.setattr("sibyl.db.SibylDatabase.from_env", classmethod(lambda cls: object()))
    as_of = "2026-10-05T06:49:52.672491+00:00"
    result = tr._weather_venue_scorer(
        {"challenger_name": "weather_v2_baseline", "role": "baseline", "window_days": 7}, as_of
    )
    (window,) = seen
    assert result.round_at == as_of
    assert window["end"] == datetime.fromisoformat(as_of)
    assert window["start"] == datetime.fromisoformat(as_of) - timedelta(days=7)
    assert _utc_round_at(result.round_at) == datetime.fromisoformat(as_of).isoformat()


def test_a_failed_verdict_lookup_is_an_error_never_all_clear(tmp_path):
    probe, _, _ = _probe(tmp_path, PARTIAL_NY, loader=Loader([], lookup_failed=True))
    (result,) = run_probes([probe])
    assert result.severity is Severity.ERROR and "lookup failed" in (result.error or "")


# ── pass 1, row by row, as the round applies it ───────────────────────────────────────


def test_control_an_open_leg_after_the_forecast_cutoff_does_not_count(tmp_path):
    """NY on 2026-10-03: the 10:00 local cutoff is 14:00Z; a row predicted then is out."""
    rows = [
        PARTIAL_NY[0],
        _row(NY, "KXHIGHNY-26OCT03-T74", None, predicted=datetime(2026, 10, 3, 14, 0, tzinfo=UTC)),
    ]
    probe, _, _ = _probe(tmp_path, rows, scored=[NY])
    (f,) = probe.run()
    assert f.severity is Severity.OK, f


def test_an_open_leg_one_second_before_the_cutoff_does_count(tmp_path):
    rows = [
        PARTIAL_NY[0],
        _row(NY, "KXHIGHNY-26OCT03-T74", None,
             predicted=datetime(2026, 10, 3, 13, 59, 59, tzinfo=UTC)),
    ]  # fmt: skip
    probe, _, _ = _probe(tmp_path, rows, scored=[NY])
    assert Severity.CRITICAL in _by_severity(probe.run())


@pytest.mark.parametrize(
    "prob", [None, 1.5, -0.1, True], ids=["null", "above-1", "negative", "bool"]
)
def test_control_an_open_leg_with_a_probability_the_round_drops_does_not_count(tmp_path, prob):
    rows = [PARTIAL_NY[0], _row(NY, "KXHIGHNY-26OCT03-T74", None, prob=prob)]
    probe, _, _ = _probe(tmp_path, rows, scored=[NY])
    (f,) = probe.run()
    assert f.severity is Severity.OK


@pytest.mark.parametrize("prob", [0.0, 1.0, 0], ids=["zero", "one", "int-zero"])
def test_an_open_leg_at_a_probability_endpoint_does_count(tmp_path, prob):
    rows = [PARTIAL_NY[0], _row(NY, "KXHIGHNY-26OCT03-T74", None, prob=prob)]
    probe, _, _ = _probe(tmp_path, rows, scored=[NY])
    assert Severity.CRITICAL in _by_severity(probe.run())


def test_control_an_event_with_no_station_timezone_does_not_count(tmp_path):
    rows = [
        _row("WX:DAILY_HIGH:2026-10-03:AUS", "KXHIGHAUS-26OCT03-B80.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
        _row("WX:DAILY_HIGH:2026-10-03:AUS", "KXHIGHAUS-26OCT03-T82", None),
    ]  # fmt: skip
    probe, _, _ = _probe(tmp_path, rows, scored=[])
    (f,) = probe.run()
    assert f.severity is Severity.OK and f.measured["events_checked"] == 0


def test_legs_are_counted_distinctly_across_passes(tmp_path):
    """gmk holds one row per pass per leg; a leg is counted once, its settled instant is
    its latest row's, and a leg with ANY open row is open."""
    rows = [
        _row(NY, "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
        _row(NY, "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 13, 2, tzinfo=UTC),
             predicted=datetime(2026, 10, 3, 9, tzinfo=UTC)),
        _row(NY, "KXHIGHNY-26OCT03-T74", datetime(2026, 10, 4, 13, 1, tzinfo=UTC)),
        _row(NY, "KXHIGHNY-26OCT03-T74", None, predicted=datetime(2026, 10, 3, 9, tzinfo=UTC)),
    ]  # fmt: skip
    probe, _, _ = _probe(tmp_path, rows, scored=[NY])
    (event,) = _by_severity(probe.run())[Severity.CRITICAL].measured["avoidable_events"]
    assert event["legs_settled"] == 1 and event["open_legs"] == ["KXHIGHNY-26OCT03-T74"]
    assert (
        event["first_settled_at"]
        == event["last_settled_at"]
        == datetime(2026, 10, 4, 13, 2, tzinfo=UTC).isoformat()
    )


def test_the_summary_orders_first_and_last_settled(tmp_path):
    rows = [
        _row(NY, "KXHIGHNY-26OCT03-B70.5", datetime(2026, 10, 4, 15, tzinfo=UTC)),
        _row(NY, "KXHIGHNY-26OCT03-B72.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
        _row(NY, "KXHIGHNY-26OCT03-T74", None),
    ]
    probe, _, _ = _probe(tmp_path, rows, scored=[NY])
    (event,) = _by_severity(probe.run())[Severity.CRITICAL].measured["avoidable_events"]
    assert event["first_settled_at"] == datetime(2026, 10, 4, 13, tzinfo=UTC).isoformat()
    assert event["last_settled_at"] == datetime(2026, 10, 4, 15, tzinfo=UTC).isoformat()


def test_a_finding_with_exactly_ten_events_names_them_all(tmp_path):
    rows, keys = [], []
    for d in range(1, 11):
        key = f"WX:DAILY_HIGH:2026-10-{d:02d}:NY"
        keys.append(key)
        rows += [
            _row(key, f"KXHIGHNY-26OCT{d:02d}-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
            _row(key, f"KXHIGHNY-26OCT{d:02d}-T74", None),
        ]
    probe, _, _ = _probe(tmp_path, rows, scored=keys)
    f = _by_severity(probe.run())[Severity.CRITICAL]
    assert len(f.measured["avoidable_events"]) == 10
    assert f.headline.endswith(keys[-1]) and "more" not in f.headline


def test_a_finding_names_ten_events_and_counts_the_rest(tmp_path):
    rows, keys = [], []
    for d in range(1, 13):
        key = f"WX:DAILY_HIGH:2026-10-{d:02d}:NY"
        keys.append(key)
        rows += [
            _row(key, f"KXHIGHNY-26OCT{d:02d}-B70.5", datetime(2026, 10, 4, 13, tzinfo=UTC)),
            _row(key, f"KXHIGHNY-26OCT{d:02d}-T74", None),
        ]
    probe, _, _ = _probe(tmp_path, rows, scored=keys)
    f = _by_severity(probe.run())[Severity.CRITICAL]
    assert f.measured["events_avoidable"] == 12
    assert len(f.measured["avoidable_events"]) == 10
    assert f.headline.endswith("and 2 more")


# ── the clock ──────────────────────────────────────────────────────────────────────────


def test_gmk_s_real_systemctl_answer_gives_the_timer_s_draw_and_last_trigger(tmp_path):
    """RED on 8df0082b6 (it asked `systemctl show`, which on gmk never gives an instant)."""
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], runner=_gmk_systemctl)
    (f,) = probe.run()
    assert f.measured["clock_source"] == "timer"
    assert f.measured["scheduled_as_of"] == "2026-10-05T06:49:51.841985+00:00"
    assert f.measured["last_trigger"] == "2026-09-28T06:51:11.871506+00:00"


def test_the_hours_left_come_from_the_calendar_not_the_timers_draw(tmp_path):
    """The draw is re-rolled on every user daemon-reload; 02:30 local is the earliest the
    round can read its clock whatever the draw."""
    probe, _, _ = _probe(tmp_path, PARTIAL_NY, scored=[NY], runner=_gmk_systemctl)
    f = _by_severity(probe.run())[Severity.CRITICAL]
    assert f.measured["as_of_earliest"] == A.isoformat()
    assert f.measured["as_of_latest"] == (A + timedelta(minutes=35)).isoformat()
    assert f.measured["hours_to_as_of"] == 6.5


def test_the_clock_is_read_from_list_timers_json_and_the_service_state_read_only(tmp_path):
    runner = _timer()
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], runner=runner)
    probe.run()
    assert runner.calls == [
        ["systemctl", "--user", "list-timers", "--all", "-o", "json",
         "sibyl-tournament-round@weather.timer"],
        ["systemctl", "--user", "show", "-p", "ActiveState", "--value",
         "sibyl-tournament-round@weather.service"],
    ]  # fmt: skip


def test_an_entry_that_is_not_a_mapping_is_passed_over(tmp_path):
    answer = json.dumps(["not an entry", 7, *json.loads(GMK_LIST_TIMERS_JSON)])
    probe, _, _ = _probe(
        tmp_path, CLEAN_CHI, scored=[CHI], runner=lambda argv, t: CommandResult(0, answer)
    )
    (f,) = probe.run()
    assert f.measured["clock_source"] == "timer"
    assert f.measured["scheduled_as_of"] == SCHEDULED.isoformat()


def test_the_entry_is_the_round_timer_s_own_even_when_another_is_listed_first(tmp_path):
    other = json.loads(GMK_LIST_TIMERS_JSON)[0] | {
        "unit": "sibyl-tournament-round@crypto.timer", "next": 1, "last": 1,
    }  # fmt: skip
    answer = json.dumps([other, *json.loads(GMK_LIST_TIMERS_JSON)])
    probe, _, _ = _probe(
        tmp_path, CLEAN_CHI, scored=[CHI], runner=lambda argv, t: CommandResult(0, answer)
    )
    (f,) = probe.run()
    assert f.measured["scheduled_as_of"] == SCHEDULED.isoformat()
    assert f.measured["last_trigger"] == LAST.isoformat()


@pytest.mark.parametrize(
    "answer",
    [
        GMK_SHOW,  # a `show`-shaped answer is not the JSON this reads
        "[]",  # the timer is not loaded
        "5",  # JSON, but not a list
        json.dumps({"unit": "sibyl-tournament-round@weather.timer"}),  # a mapping
    ],
    ids=["show-shaped", "not-listed", "a-scalar", "a-mapping"],
)
def test_a_timer_answer_it_cannot_read_falls_back_to_the_calendar_and_warns(tmp_path, answer):
    """Sunday 20:00 (pre-round): answered by the calendar, with the clock WARN, never an
    OK; the last trigger is UNKNOWN, never a stand-in instant."""
    probe, _, _ = _probe(
        tmp_path, CLEAN_CHI, scored=[CHI], runner=lambda argv, t: CommandResult(0, answer)
    )
    (f,) = probe.run()
    assert f.severity is Severity.WARN and f.measured["kind"] == "clock"
    assert f.measured["clock_source"].startswith("calendar")
    assert f.measured["last_trigger"] is None and f.measured["scheduled_as_of"] is None


def test_a_silent_failing_systemctl_is_named_by_its_return_code(tmp_path):
    probe, _, _ = _probe(
        tmp_path, CLEAN_CHI, scored=[CHI], runner=lambda argv, t: CommandResult(3, "", "")
    )
    (f,) = probe.run()
    assert f.measured["clock_source"] == "calendar (systemctl: rc 3)"


def test_a_failing_systemctl_falls_back_to_the_calendar_naming_it(tmp_path):
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], runner=_timer(rc=1))
    (f,) = probe.run()  # the clock WARN only: no "no next elapse" NOTE on the calendar path
    assert f.severity is Severity.WARN and f.measured["kind"] == "clock"
    assert f.measured["clock_source"] == "calendar (systemctl: Failed)"


@pytest.mark.parametrize(
    "value", [0, None, "1790578271871506", True], ids=["zero", "null", "string", "bool"]
)
def test_a_last_trigger_it_cannot_read_is_unknown_and_warns_before_the_round(tmp_path, value):
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], runner=_timer(last_fire=value))
    (f,) = probe.run()
    assert f.severity is Severity.WARN and f.measured["kind"] == "clock"
    assert f.measured["clock_source"] == "timer (never triggered)"
    assert f.measured["last_trigger"] is None
    assert f.measured["scheduled_as_of"] == SCHEDULED.isoformat()


@pytest.mark.parametrize("value", [0, None, True], ids=["zero", "null", "bool"])
def test_a_next_it_cannot_read_is_no_scheduled_draw_and_a_note(tmp_path, value):
    """A timer with no next elapse may never fire (disabled): said, not paged."""
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], runner=_timer(next_fire=value))
    (f,) = probe.run()
    assert f.severity is Severity.NOTE and "has no next elapse" in f.headline
    assert f.measured["scheduled_as_of"] is None and f.measured["clock_source"] == "timer"


@pytest.mark.parametrize(
    ("now", "next_start", "last_start"),
    [
        (NOW, A, WINDOW_START),  # EDT: Monday 02:30 America/New_York is 06:30Z
        # EST after 2026-11-01: 07:30Z; the previous Monday (Nov 2) is already EST.
        (
            datetime(2026, 11, 8, 1, 0, tzinfo=UTC),
            datetime(2026, 11, 9, 7, 30, tzinfo=UTC),
            datetime(2026, 11, 2, 7, 30, tzinfo=UTC),
        ),
        # Monday 02:00 EST, before that day's fire: next is today's, last a week back.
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
        # DST ends Sun 2026-11-01: the Monday after is 07:30Z, the one before 06:30Z.
        (
            datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
            datetime(2026, 11, 2, 7, 30, tzinfo=UTC),
            datetime(2026, 10, 26, 6, 30, tzinfo=UTC),
        ),
    ],
    ids=["edt", "est", "monday-before-the-fire", "at-the-window-start", "across-dst"],
)
def test_the_calendar_window(now, next_start, last_start):
    from sibyl.doctor.probes.weather_straddle import calendar_window

    assert calendar_window(now) == (next_start, last_start)


def test_the_calendar_window_starts_on_the_minute_whatever_the_seconds_of_now():
    from sibyl.doctor.probes.weather_straddle import calendar_window

    assert calendar_window(NOW.replace(second=17, microsecond=123456)) == (A, WINDOW_START)


def test_the_calendar_window_matches_the_round_timer_file():
    """If the round timer's schedule moves, the window must move with it."""
    from sibyl.doctor.probes import weather_straddle as ws

    timer = (REPO_ROOT / "deploy/systemd-user/sibyl-tournament-round@.timer").read_text()
    (cal,) = re.findall(r"^OnCalendar=(.+)$", timer, re.M)
    (delay,) = re.findall(r"^RandomizedDelaySec=(\d+)$", timer, re.M)
    assert cal == f"Mon *-*-* {ws.ROUND_LOCAL_TIME:%H:%M:%S} {ws.ROUND_TZ}"
    assert timedelta(seconds=int(delay)) == ws.ROUND_RANDOMIZED_DELAY


# ── it can run here, read-only, or it says why not ─────────────────────────────────────


def test_an_unreachable_database_is_a_skip(tmp_path):
    probe, _, _ = _probe(tmp_path, raises=ConnectionError("refused"))
    with pytest.raises(SkipProbe, match="unreachable"):
        probe.run()


class _NoAnswerDB(FakeDB):
    def fetch_all_dicts(self, query, params=None):
        return [] if "to_regclass" in query else super().fetch_all_dicts(query, params)


def test_an_empty_table_check_answer_is_a_skip(tmp_path):
    probe, _, _ = _probe(tmp_path, db=_NoAnswerDB())
    with pytest.raises(SkipProbe, match="alpha_event_ledger"):
        probe.run()


def test_a_database_without_the_ledger_is_a_skip(tmp_path):
    probe, _, _ = _probe(tmp_path, table_present=False)
    with pytest.raises(SkipProbe, match="alpha_event_ledger"):
        probe.run()


class _Cursor:
    def __init__(self, log: list[str], answer):
        self.log, self.answer, self._last = log, answer, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append(sql)
        self._last = sql

    def fetchall(self):
        return self.answer(self._last)


class _PooledDB:
    """A pooled handle: one connection, whose cursor answers like FakeDB."""

    def __init__(self, rows, *, connect_raises=None):
        self.log: list[str] = []
        self.fake = FakeDB(rows)
        self.connect_raises = connect_raises
        self.released = 0

    def get_connection(self):
        from contextlib import contextmanager

        @contextmanager
        def borrowed():
            if self.connect_raises:
                raise self.connect_raises
            try:
                yield self
            finally:
                self.released += 1

        return borrowed()

    def cursor(self, cursor_factory=None):
        return _Cursor(self.log, lambda sql: self.fake.fetch_all_dicts(sql) if sql else [])


def test_every_read_runs_in_one_read_only_transaction_the_loader_included(tmp_path):
    from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe

    db = _PooledDB(CLEAN_CHI)
    loader = Loader([CHI])
    probe = WeatherStraddleProbe(
        db, runner=_timer(), state_path=_state(tmp_path), load_population=loader
    )
    probe.run()
    assert db.log[0] == "SET TRANSACTION READ ONLY"
    assert db.log[1] == "SET LOCAL statement_timeout = 30000"  # this transaction only
    handle = loader.calls[0]["db"]
    before = len(db.log)
    handle.fetch_all_dicts("SELECT 1")
    assert db.log[before:] == ["SELECT 1"], "the loader's handle is the read-only cursor"
    assert db.released == 1


def test_an_unconnectable_pool_is_a_skip(tmp_path):
    from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe

    db = _PooledDB([], connect_raises=OSError("no route"))
    probe = WeatherStraddleProbe(db, runner=_timer(), state_path=_state(tmp_path))
    with pytest.raises(SkipProbe, match="unreachable"):
        probe.run()


def test_it_only_reads(tmp_path):
    probe, db, _ = _probe(tmp_path, PARTIAL_NY + CLEAN_CHI, scored=[NY])
    probe.run()
    for q in db.queries:
        assert re.match(r"\s*(SELECT|WITH)\b", q, re.I), q
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|DROP|TRUNCATE)\b", q, re.I), q


# ── the ledger read is the round's population ─────────────────────────────────────────


def _filter_lines(sql: str) -> set[str]:
    lines = {ln.strip() for ln in sql.splitlines()}
    return {ln for ln in lines if ln.startswith(("WHERE ", "AND "))}


def test_the_ledger_read_carries_the_rounds_cohort_filters(tmp_path):
    """Every filter of the round's ``_COHORT_SQL`` except its settled-at window is in the
    probe's query, verbatim, bound to the round's own strategy and epoch."""
    from sibyl.doctor.probes import weather_straddle as ws
    from sibyl.research import weather_fitness as wf

    window = {"AND settled_at IS NOT NULL", "AND settled_at >= %s", "AND settled_at < %s"}
    cohort = _filter_lines(wf._COHORT_SQL) - window
    ours = _filter_lines(ws._EVENTS_SQL)
    assert cohort and cohort <= ours, cohort - ours
    probe, db, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI])
    probe.run()
    (params,) = [p for q, p in zip(db.queries, db.params, strict=True) if q == ws._EVENTS_SQL]
    assert params[0] == wf.COHORT_STRATEGY and params[1] == wf.WEATHER_FITNESS_EPOCH_UTC
    # The event bound: an event is read whole when a leg is open or settled at or after
    # the next window's start (a missed week is refused, never read).
    assert "WHERE settled_at IS NULL OR settled_at >= %s" in ws._EVENTS_SQL
    assert "JOIN live l ON l.event_ticker = c.event_ticker\n" in ws._EVENTS_SQL
    assert params[2] == WINDOW_START


def test_the_module_imports_nothing_heavy_at_import_time():
    """``sibyl doctor`` is on the CLI's import path: this probe module stays stdlib at
    import, and reads the round's code only inside ``run``."""
    import subprocess
    import sys

    code = (
        "import sys; import sibyl.doctor.probes.weather_straddle; "
        "bad = [m for m in ('sibyl.research.weather_fitness', 'sibyl.research.tournament', "
        "'psycopg2', 'pandas', 'numpy') if m in sys.modules]; print(bad)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True,
        env={"PYTHONPATH": str(REPO_ROOT / "src"), "PATH": "/usr/bin:/bin"},
    ).stdout.strip()  # fmt: skip
    assert out == "[]"


# -- the second review's pins -----------------------------------------------------------


def test_malformed_records_contribute_nothing_and_raise_nothing(tmp_path):
    extra = [
        "not a mapping",
        {"challenger_name": "wx_theta_a", "round_at": "not a date",
         "paired": {"events": [[CHI, 0.2, 0.19, 3]]}},
    ]  # fmt: skip
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds={LAST.isoformat(): [MIA]},
                         extra_records=extra)  # fmt: skip
    (f,) = probe.run()
    assert f.severity is Severity.OK and f.measured["recorded_rounds"] == 1


def test_the_fallback_infers_nothing_on_events_with_no_settled_leg(tmp_path):
    """gmk's commonest shape: every leg open, or open on its latest pass only. The
    unreadable state is still an ERROR, never an OK."""
    rows = [
        _row(NY, "KXHIGHNY-26OCT03-B70.5", None),
        _row(NY, "KXHIGHNY-26OCT03-T74", None),
        _row(CHI, "KXHIGHCHI-26OCT02-B60.5", datetime(2026, 10, 3, 13, tzinfo=UTC),
             predicted=datetime(2026, 10, 2, 9, tzinfo=UTC)),
        _row(CHI, "KXHIGHCHI-26OCT02-B60.5", None),
        _row(CHI, "KXHIGHCHI-26OCT02-T62", datetime(2026, 10, 3, 13, tzinfo=UTC),
             predicted=datetime(2026, 10, 2, 9, tzinfo=UTC)),
        _row(CHI, "KXHIGHCHI-26OCT02-T62", None),
    ]  # fmt: skip
    probe, _, _ = _probe(tmp_path, rows, scored=[], state=tmp_path / "missing.json")
    (f,) = probe.run()
    assert f.severity is Severity.ERROR and f.measured["events_inferred_split"] == 0
    assert f.measured["events_with_open_legs"] == 2


def test_an_inferred_split_is_not_also_pending(tmp_path):
    """On the fallback path a partial event split across the last trigger is named once,
    as inferred (WARN), not again as a pending NOTE."""
    rows = [
        _row(MIA, "KXHIGHMIA-26SEP26-B88.5", LAST - timedelta(hours=2)),
        _row(MIA, "KXHIGHMIA-26SEP26-T90", None),
    ]
    probe, _, _ = _probe(tmp_path, rows, scored=[], state=tmp_path / "missing.json")
    findings = _by_severity(probe.run())
    assert findings[Severity.WARN].measured["events_inferred_split"] == 1
    assert "settled across the last trigger" in findings[Severity.WARN].headline
    assert Severity.NOTE not in findings


@pytest.mark.parametrize(
    ("last_fire", "skips"),
    [
        (WINDOW_START - timedelta(microseconds=1), True),  # the last fire is last week's
        (WINDOW_START - timedelta(days=7), True),  # two weeks: a whole week missed
        (WINDOW_START, False),  # this week's, at its earliest instant
        (LAST, False),  # gmk's 2026-09-28 fire
    ],
    ids=["a-microsecond-before", "a-week-missed", "at-the-start", "gmk"],
)
def test_a_week_whose_round_has_not_fired_is_a_skip_never_next_weeks_answer(
    tmp_path, last_fire, skips
):
    """The timer's last trigger before this week's 02:30 means this week's round has not
    fired (host down, timer stopped): the calendar would answer about next week's round,
    a wrong-week all-clear. Pinned at the instant."""
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], runner=_timer(last_fire=last_fire))
    if skips:
        with pytest.raises(SkipProbe, match="this week's weather round has not fired"):
            probe.run()
    else:
        assert probe.run()[0].severity is Severity.OK


@pytest.mark.parametrize(
    ("now", "last_fire", "refuses"),
    [
        (datetime(2026, 10, 5, 6, 30, tzinfo=UTC), LAST, True),  # Mon 02:30 EDT, it opens
        (datetime(2026, 10, 5, 6, 35, tzinfo=UTC), LAST, True),  # 02:35: may be firing
        (datetime(2026, 10, 5, 7, 4, 59, tzinfo=UTC), LAST, True),  # 03:04:59: still inside
        # 03:05: the window has closed, and this week's round fired at 02:49.
        (datetime(2026, 10, 5, 7, 5, tzinfo=UTC), A + timedelta(minutes=19), False),
        (datetime(2026, 10, 5, 6, 29, 59, tzinfo=UTC), LAST, False),  # 02:29:59: before it
    ],
    ids=["opens", "inside", "last-second", "closed", "before"],
)
def test_inside_the_firing_window_the_probe_refuses(tmp_path, now, last_fire, refuses):
    """The calendar would answer about NEXT week's round while this week's may be firing.
    Refused as the firing window, never as a missed fire (the round has not fired YET)."""
    probe, _, _ = _probe(
        tmp_path, CLEAN_CHI, scored=[CHI], now=now, runner=_timer(last_fire=last_fire)
    )
    if refuses:
        with pytest.raises(SkipProbe, match="firing window is open"):
            probe.run()
    else:
        assert probe.run()


def test_an_old_holder_past_any_horizon_still_makes_a_loss(tmp_path):
    """F1 walks a θ's rounds until three are counted, skipping any number that are shared
    or unspaced, so a holder 60 days back can still cost a round. With three rounds
    between (skipped here or not), the pair with θ's last write is still paged."""
    key = "WX:DAILY_HIGH:2026-07-30:NY"
    rounds = {
        "2026-08-03T06:40:00+00:00": [key],  # 62 days before NOW
        "2026-08-10T06:40:00+00:00": ["WX:DAILY_HIGH:2026-08-08:NY"],
        "2026-08-17T06:40:00+00:00": ["WX:DAILY_HIGH:2026-08-15:NY"],
        "2026-08-24T06:40:00+00:00": ["WX:DAILY_HIGH:2026-08-22:NY"],
        LAST.isoformat(): [key, MIA],
    }
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds)
    f = _by_severity(probe.run())[Severity.WARN]
    assert {e["event"]: e["rounds"] for e in f.measured["lost_events"]} == {
        key: ["2026-08-03T06:40:00+00:00", LAST.isoformat()]
    }


def test_a_key_three_rounds_of_one_challenger_hold_is_lost_naming_all_three(tmp_path):
    rounds = {SEP14: [NY13], SEP21: [NY13], LAST.isoformat(): [NY13]}
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds)
    f = _by_severity(probe.run())[Severity.WARN]
    assert {e["event"]: e["rounds"] for e in f.measured["lost_events"]} == {
        NY13: [SEP14, SEP21, LAST.isoformat()]
    }


@pytest.mark.parametrize(
    "newest",
    [
        {"paired": {"events": [[MIA, 1.5, 0.2, 3]]}},  # a Brier the gate refuses
        {},  # unscored: no paired record at all
    ],
    ids=["malformed", "unscored"],
)
def test_a_newest_record_the_gate_cannot_read_still_counts_as_the_last_write(tmp_path, newest):
    """An older pair must not look newly lost because θ's newest record holds no keys:
    that record is still θ's last write, so the older pair is a NOTE, never paged."""
    rounds = {SEP14: [NY13], SEP21: [NY13]}
    record = {"challenger_name": "wx_theta_a", "round_at": LAST.isoformat(), "ic": 0.8}
    probe, _, _ = _probe(tmp_path, [], scored=[], rounds=rounds, extra_records=[record | newest])
    findings = _by_severity(probe.run())
    assert Severity.WARN not in findings
    lost_earlier = findings[Severity.NOTE].measured["lost_earlier_events"]
    assert [e["event"] for e in lost_earlier] == [NY13]


def test_an_event_no_longer_in_play_is_named_with_its_venue_prefix_from_the_ledger(tmp_path):
    """A lost key whose legs have all left the live read still gets its venue prefix,
    from one of its own legs in the ledger: the venue's spelling, never built."""
    rounds = {SEP14: [NY13], LAST.isoformat(): [NY13]}
    legs_of = [{"event_ticker": NY13, "leg": "KXHIGHNY-26SEP13-B70.5"}]
    probe, db, _ = _probe(tmp_path, [], scored=[], rounds=rounds, legs_of=legs_of)
    (event,) = _by_severity(probe.run())[Severity.WARN].measured["lost_events"]
    assert event["venue_prefix"] == "KXHIGHNY-26SEP13"
    (asked,) = [p for q, p in zip(db.queries, db.params, strict=True) if "AS leg" in q]
    assert asked == ([NY13],)


def test_no_prefix_lookup_is_made_when_every_named_event_is_in_play(tmp_path):
    probe, db, _ = _probe(tmp_path, PARTIAL_NY, scored=[NY], rounds={LAST.isoformat(): [NY]})
    probe.run()
    assert not [q for q in db.queries if "AS leg" in q]


# -- the round-2 panel's fold (T1-T9) --------------------------------------------------

MON_0400 = datetime(2026, 10, 5, 8, 0, tzinfo=UTC)  # Mon 04:00 EDT, the post-round run


@pytest.mark.parametrize(
    "runner",
    [
        _timer(last_fire=0),  # listed, never triggered
        _timer(rc=1),  # systemctl failed
        lambda argv, t: CommandResult(0, "[]"),  # the timer is not listed
    ],
    ids=["never-fired", "systemctl-failed", "not-listed"],
)
def test_an_unknown_last_trigger_after_the_slot_is_refused(tmp_path, runner):
    """After Monday's slot, with no firing evidence, the calendar would give a confident
    answer about NEXT week's round: refused, never an OK."""
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], now=MON_0400, runner=runner)
    with pytest.raises(SkipProbe, match="last trigger is unknown"):
        probe.run()


@pytest.mark.parametrize(
    ("now", "refuses"),
    [
        (A - timedelta(hours=12), False),  # the lead's first instant: answered, with the WARN
        (A - timedelta(hours=12, microseconds=1), True),  # a microsecond before it
    ],
    ids=["at-the-lead", "just-before"],
)
def test_the_pre_round_lead_is_pinned_at_the_instant(tmp_path, now, refuses):
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], now=now, runner=_timer(last_fire=0))
    if refuses:
        with pytest.raises(SkipProbe, match="last trigger is unknown"):
            probe.run()
    else:
        assert probe.run()[0].measured["kind"] == "clock"


def test_the_pre_round_runs_answer_and_the_post_round_run_refuses_an_unknown_trigger():
    """PRE_ROUND_LEAD covers the straddle timer's pre-round fires (Sun 20:00, Mon 01:30)
    and not its post-round one (Mon 04:00), whose next round is a week out."""
    from zoneinfo import ZoneInfo

    from sibyl.doctor.probes.weather_straddle import PRE_ROUND_LEAD, calendar_window

    timer = (REPO_ROOT / "deploy/systemd-user/sibyl-weather-straddle.timer").read_text()
    specs = re.findall(r"^OnCalendar=(\w{3}) \*-\*-\* (\d\d):(\d\d):00 (\S+)$", timer, re.M)
    assert len(specs) == 3
    day = {"Sun": datetime(2026, 10, 4), "Mon": datetime(2026, 10, 5)}
    answered = []
    for dow, hh, mm, tz in specs:
        fire = day[dow].replace(hour=int(hh), minute=int(mm), tzinfo=ZoneInfo(tz))
        next_start, _ = calendar_window(fire.astimezone(UTC))
        answered.append(fire.astimezone(UTC) >= next_start - PRE_ROUND_LEAD)
    assert answered == [True, True, False]


def test_a_calendar_clock_is_never_a_clean_ok(tmp_path):
    """Any calendar-sourced clock carries the clock WARN, even when nothing else is found."""
    probe, _, _ = _probe(tmp_path, [], scored=[], runner=_timer(rc=1))
    findings = probe.run()
    assert [f.severity for f in findings] == [Severity.WARN]
    assert "answering about the round at" in findings[0].headline


@pytest.mark.parametrize("state", ["active", "activating", "deactivating", "reloading"])
def test_a_running_round_is_refused(tmp_path, state):
    """Its recorded round may land after the firing window closes."""
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], runner=_timer(service=state))
    with pytest.raises(SkipProbe, match=f"is {state}"):
        probe.run()


@pytest.mark.parametrize(
    "state", ["inactive", "failed", None], ids=["inactive", "failed", "unread"]
)
def test_a_round_that_is_not_running_is_answered(tmp_path, state):
    probe, _, _ = _probe(tmp_path, CLEAN_CHI, scored=[CHI], runner=_timer(service=state))
    assert probe.run()[0].severity is Severity.OK


# A head-band event: its legs settled in the first minutes of the round's earliest window,
# so they LEAVE it inside the as_of window (OpenAI's A/B/C). Its target day is the day
# before the window opens.
HB = "WX:DAILY_HIGH:2026-09-27:NY"
B_AT = WINDOW_START + timedelta(minutes=5)  # an uncaptured leg: the event is undecided
A_AT = WINDOW_START + timedelta(minutes=20)  # the settled leg the round would score on
HEAD_BAND = [
    _row(HB, "KXHIGHNY-26SEP27-B70.5", B_AT, predicted=datetime(2026, 9, 27, 9, tzinfo=UTC)),
    _row(HB, "KXHIGHNY-26SEP27-B72.5", A_AT, predicted=datetime(2026, 9, 27, 9, tzinfo=UTC)),
    _row(HB, "KXHIGHNY-26SEP27-T74", None, predicted=datetime(2026, 9, 27, 9, tzinfo=UTC)),
]
EPS = timedelta(microseconds=1)
DAY7 = timedelta(days=7)


def test_an_event_scored_only_between_two_leg_exits_is_caught(tmp_path):
    """B leaves the window at +5 min (the event becomes decidable), A at +20 min (it has no
    row left): scored ONLY in between. Evaluating at the two ends alone misses it."""
    loader = Loader(fn=lambda ws, we: [HB] if B_AT < ws <= A_AT else [])
    probe, _, _ = _probe(tmp_path, HEAD_BAND, loader=loader)
    findings = _by_severity(probe.run())
    (event,) = findings[Severity.CRITICAL].measured["avoidable_events"]
    assert event["event"] == HB and event.get("only_if_the_round_draws_late") is True
    assert [c["window_end"] for c in loader.calls] == [
        A,
        B_AT + DAY7 + EPS,
        A_AT + DAY7 + EPS,
        A + timedelta(minutes=35),
    ]
    assert all(c["window_start"] == c["window_end"] - DAY7 for c in loader.calls)


def test_a_verdict_ripening_mid_window_is_a_breakpoint(tmp_path):
    """A determined-only verdict first captured 23 h 50 min before A becomes settleable at
    A + 10 min; with A's leg leaving at +20 min, the event is scored only in between."""
    rows = [HEAD_BAND[1], HEAD_BAND[2]]
    ripe = A + timedelta(minutes=10)
    verdicts = Verdicts({"KXHIGHNY-26SEP27-T74": ripe - timedelta(hours=24)})
    loader = Loader(fn=lambda ws, we: [HB] if we >= ripe and ws <= A_AT else [])
    probe, _, _ = _probe(tmp_path, rows, loader=loader, verdicts=verdicts)
    (event,) = _by_severity(probe.run())[Severity.CRITICAL].measured["avoidable_events"]
    assert event.get("only_if_the_round_draws_late") is True
    assert ripe in [c["window_end"] for c in loader.calls]


def test_the_verdict_lookup_asks_for_priced_and_captured_legs(tmp_path):
    """A leg the venue captured but the cohort never priced still decides its event."""
    verdicts = Verdicts()
    probe, _, _ = _probe(
        tmp_path, PARTIAL_NY, scored=[], verdicts=verdicts, captured=["KXHIGHNY-26OCT03-B72.5"]
    )
    probe.run()
    (asked,) = verdicts.asked
    assert asked == ["KXHIGHNY-26OCT03-B70.5", "KXHIGHNY-26OCT03-B72.5", "KXHIGHNY-26OCT03-T74"]


def test_a_failed_verdict_lookup_for_the_breakpoints_is_an_error_never_all_clear(tmp_path):
    probe, _, _ = _probe(tmp_path, PARTIAL_NY, verdicts=Verdicts(lookup_failed=True))
    (result,) = run_probes([probe])
    assert result.severity is Severity.ERROR and "lookup failed" in (result.error or "")


@pytest.mark.parametrize(
    ("settled", "ripe", "inside"),
    [
        # The ends are always evaluated, so each edge is pinned a microsecond inside and
        # a microsecond outside [earliest, latest].
        (A + timedelta(minutes=35) - DAY7 - 2 * EPS, None, A + timedelta(minutes=35) - EPS),
        (A + timedelta(minutes=35) - DAY7, None, None),  # leaves a µs after the latest
        (A - DAY7 - 2 * EPS, None, None),  # gone a µs before the earliest
        (A - DAY7, None, A + EPS),  # in at the earliest (its start is inclusive), gone after
        (None, A + EPS, A + EPS),  # ripening a µs after the earliest
        (None, A - EPS, None),  # ripe before it: the earliest already judges it
        (None, A + timedelta(minutes=35) - EPS, A + timedelta(minutes=35) - EPS),
        (None, A + timedelta(minutes=35) + EPS, None),  # after the latest
    ],
    ids=["exit-inside-latest", "exit-after-latest", "exit-before-earliest",
         "exit-inside-earliest", "ripe-inside-earliest", "ripe-before-earliest",
         "ripe-inside-latest", "ripe-after-latest"],
)  # fmt: skip
def test_the_breakpoints_are_pinned_at_their_edges(settled, ripe, inside):
    from sibyl.doctor.probes.weather_straddle import RoundClock, as_of_breakpoints

    hi = A + timedelta(minutes=35)
    clock = RoundClock(A, hi, WINDOW_START, None, LAST, "timer")
    points = as_of_breakpoints(
        clock,
        [settled] if settled else [],
        [ripe - timedelta(hours=24)] if ripe else [],
        max_wait=timedelta(hours=24),
    )
    assert points == sorted({A, hi} | ({inside} if inside else set()))


def test_the_state_error_still_reports_an_avoidable_event(tmp_path):
    """The avoidable half does not depend on the state file: it still pages CRITICAL."""
    probe, _, _ = _probe(tmp_path, PARTIAL_NY, scored=[NY], state=tmp_path / "missing.json")
    findings = _by_severity(probe.run())
    assert findings[Severity.CRITICAL].measured["events_avoidable"] == 1
    assert findings[Severity.ERROR].measured["kind"] == "state"


def test_a_locked_partial_event_is_not_also_pending(tmp_path):
    rows = [_row(MIA, "KXHIGHMIA-26SEP26-B88.5", datetime(2026, 9, 27, 12, tzinfo=UTC)),
            _row(MIA, "KXHIGHMIA-26SEP26-T92", None)]  # fmt: skip
    probe, _, _ = _probe(tmp_path, rows, scored=[], rounds={LAST.isoformat(): [MIA]})
    findings = _by_severity(probe.run())
    assert findings[Severity.WARN].measured["events_locked"] == 1
    assert Severity.NOTE not in findings


class _RecordingCm:
    """A borrowed connection whose exit records what it was handed."""

    def __init__(self, conn):
        self.conn, self.exits = conn, []

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        self.exits.append(exc)
        return False


def test_the_borrowed_connection_exits_with_what_the_body_raised(tmp_path):
    from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe

    db = _PooledDB(CLEAN_CHI)
    cm = _RecordingCm(db)
    db.get_connection = lambda: cm  # type: ignore[method-assign]
    boom = Loader([CHI])
    boom.fn = lambda ws, we: (_ for _ in ()).throw(ValueError("loader broke"))
    probe = WeatherStraddleProbe(
        db, runner=_timer(), state_path=_state(tmp_path), load_population=boom,
        load_verdicts=Verdicts(),
    )  # fmt: skip
    with pytest.raises(ValueError, match="loader broke"):
        probe.run()
    ((exc_type, exc, _tb),) = cm.exits
    assert exc_type is ValueError and str(exc) == "loader broke"
