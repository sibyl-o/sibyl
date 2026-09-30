"""Weather events the weekly round would score in two rounds (#2436).

The weekly weather round scores the ``weather_baseline`` cohort by ROW ``settled_at`` in
``[as_of - 7d, as_of)`` and records, per round, the keys of the events it scored (the
paired record). The paired gate's F1 rule walks the rounds newest first and skips a
passing round that shares ANY event key with ANY round already counted
(``weather_paired_gate.paired_streak``: ``counted_keys`` is the union over every counted
round). So one event scored in two rounds costs the OLDER round: under bar v3 (three
rounds) the earliest flip slides a week, and the round says nothing about it.

An event's legs are separate rows. It is scored in a round only if every leg the round
knows of has a settleable venue verdict at the round's window end (the round's pass 3,
``event_undecided``). So the question is not "do its legs straddle an as_of" but "would a
round score it on part of its legs while the rest land in another round". This probe asks
it with the round's own code:

* **CRITICAL, avoidable.** The events the round WOULD SCORE if it ran now over its own
  window (``weather_fitness.load_weather_fitness_rows``, called here: passes 1-3 and the
  venue verdicts, nothing re-implemented) that still have open pre-cutoff rows. Unless
  those rows settle before the as_of, the next round scores the event again. The ledger
  lags the venue store: settling in time avoids it.
* **WARN, locked.** An event already in a RECORDED round's paired record (the weather
  state file, F1's own input) that is scored now or still has open rows: two rounds will
  hold it whatever happens. Nothing an operator does helps, so it is not CRITICAL.
* **WARN, lost.** An event key in the newest recorded round's paired record and in an
  earlier one's: F1 skips the older round if both pass. Named the day it is lost.
* **NOTE, pending.** A partially settled event the round would EXCLUDE now (not every leg
  has a settleable verdict in the store): no double count while that holds. Not paged.

THE AS_OF. ``tournament_round.py`` takes it from the clock when it starts; the round's
timer fires at ``Mon 02:30 America/New_York`` plus up to ``RandomizedDelaySec=1800``.
The earliest as_of is therefore the calendar's 02:30 local, whatever the timer's current
draw (``systemctl --user list-timers -o json``'s ``next``) says: that draw is re-rolled on
every user daemon-reload, so it is reported only as "currently scheduled". The window is
``[02:30, 03:00]`` local plus ``AS_OF_SLACK``, a margin: the 2026-09-28 round read its clock
0.83 s after its timer triggered. Not ``systemctl show``: on gmk's systemd 257 its timer
properties print only as ``Mon 2026-10-05 02:49:51 EDT``, whatever ``--timestamp=`` says.

THE RECORDED ROUNDS come from the weather state file the round writes, anchored to the
repository root, not to the caller's working directory. A missing or unreadable file is
never "no rounds": the locked/lost checks then fall back to an interval inference on the
ledger against the timer's last trigger (a split is flagged when a leg settled before
``last + AS_OF_SLACK`` and another settled at or after ``last``, or is open), and every
finding says which basis it used. A readable file with no rounds (bar v3 before its
first round) means nothing is recorded, so nothing can be shared yet; it says that too.

Read-only: every query runs in ONE ``SET TRANSACTION READ ONLY`` transaction on one
borrowed connection, the round's loader included, so the database refuses a write for
the probe only (the page's incident record, written elsewhere in the process, is not
affected). It feeds no gate, lives outside ``src/sibyl/research``, and imports the
round's code only inside :meth:`WeatherStraddleProbe.run`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

from sibyl.doctor.probe import Finding, Severity, SkipProbe
from sibyl.doctor.probes.ledger import _LEDGER_TABLE, _TABLE_PRESENT_SQL, _resolve_db
from sibyl.doctor.probes.units import CommandResult, Runner, _default_runner

#: The weather round's timer, and the schedule the as_of window assumes (pinned to the
#: unit file by a test, so a schedule change moves both).
ROUND_TIMER = "sibyl-tournament-round@weather.timer"
ROUND_LOCAL_TIME = time(2, 30)
ROUND_TZ = "America/New_York"
ROUND_RANDOMIZED_DELAY = timedelta(seconds=1800)
#: The round's ``--window-days``: the weather drop-in's ExecStart passes 7, and the
#: registry hands it to the weather scorer (pinned to the unit file by a test).
ROUND_WINDOW_DAYS = 7
#: A MARGIN after the latest fire for the round to read its clock. Measured 0.83 s from
#: trigger to as_of on 2026-09-28; five minutes is headroom, not a measurement.
AS_OF_SLACK = timedelta(minutes=5)

#: How many events a finding names; the count is always whole.
_NAMED = 10
_REPO_ROOT = Path(__file__).resolve().parents[4]

_READ_ONLY_SQL = "SET TRANSACTION READ ONLY"
_NOW_SQL = "SELECT now() AS db_now"

# The round's cohort filters, verbatim from weather_fitness._COHORT_SQL without its
# settled-at window (pinned by a test), for events still in play: one with a row open,
# or settled at or after the bound. Such an event is read WHOLE: a leg settled long ago
# still matters, since F1 compares with every counted round.
_EVENTS_SQL = """
    WITH cohort AS (
        SELECT event_ticker, contract_id, predicted_at, predicted_prob, settled_at
          FROM alpha_event_ledger
         WHERE domain = 'weather'
           AND strategy = %s
           AND record_only
           AND NOT COALESCE(quarantined, FALSE)
           AND NOT is_backtest
           AND predicted_at >= %s
    ), live AS (
        SELECT DISTINCT event_ticker
          FROM cohort
         WHERE settled_at IS NULL OR settled_at >= %s
    )
    SELECT c.event_ticker, c.contract_id, c.predicted_at, c.predicted_prob, c.settled_at
      FROM cohort c
      JOIN live l ON l.event_ticker = c.event_ticker
"""


# ── the round's clock ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RoundClock:
    """When the next round can read its clock, and where the last one's boundary is."""

    as_of_earliest: datetime
    as_of_latest: datetime
    scheduled: datetime | None  # the timer's current draw; re-rolled on daemon-reload
    last_trigger: datetime
    source: str  # where ``scheduled`` and ``last_trigger`` came from


def calendar_window(now: datetime) -> tuple[datetime, datetime]:
    """``(next_start, previous_start)``: the next Monday 02:30 local strictly after
    ``now``, and the one a week before it. Wall-clock arithmetic in the round's own zone:
    an aware datetime plus a timedelta moves the WALL time and keeps the zone, and
    ZoneInfo derives each result's offset from its wall time, so a Monday across a DST
    change is still 02:30 local. A ``now`` inside a Monday's firing window already counts
    that Monday as the previous one; no probe firing is scheduled between 02:30 and 03:05
    local."""
    from zoneinfo import ZoneInfo

    local = now.astimezone(ZoneInfo(ROUND_TZ))
    start = (local + timedelta(days=(0 - local.weekday()) % 7)).replace(
        hour=ROUND_LOCAL_TIME.hour, minute=ROUND_LOCAL_TIME.minute, second=0, microsecond=0
    )  # this week's Monday, at the round's wall time
    if start <= local:
        start += timedelta(days=7)
    return start.astimezone(UTC), (start - timedelta(days=7)).astimezone(UTC)


def _instant_usec(value: Any) -> datetime | None:
    """A ``list-timers -o json`` instant: microseconds since the epoch, exactly (integer
    arithmetic; a float loses the last microsecond at this size). ``None`` for an absent
    or zero value: no elapse scheduled, or never triggered."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    seconds, micros = divmod(value, 1_000_000)
    return datetime.fromtimestamp(seconds, tz=UTC) + timedelta(microseconds=micros)


def read_round_clock(runner: Runner, timeout_seconds: float, now: datetime) -> RoundClock:
    """The as_of window from the calendar, and the timer's current draw and last trigger
    from ``list-timers -o json`` (``[{"next": <us>, "left": <us>, "last": <us>, …}]``;
    ``left`` is not used, on gmk it equals ``next``). An unreadable timer leaves the
    window unchanged and takes the previous calendar start as the last boundary."""
    earliest, previous = calendar_window(now)
    latest = earliest + ROUND_RANDOMIZED_DELAY + AS_OF_SLACK

    def fallback(why: str) -> RoundClock:
        return RoundClock(earliest, latest, None, previous, f"calendar ({why})")

    result: CommandResult = runner(
        ["systemctl", "--user", "list-timers", "--all", "-o", "json", ROUND_TIMER],
        timeout_seconds,
    )
    if result.returncode != 0:
        why = (result.stderr or "").strip()[:120] or f"rc {result.returncode}"
        return fallback(f"systemctl: {why}")
    try:
        entries = json.loads(result.stdout)
    except ValueError:
        return fallback(f"list-timers answered no JSON: {result.stdout[:60]!r}")
    entry = (
        next((e for e in entries if isinstance(e, dict) and e.get("unit") == ROUND_TIMER), None)
        if isinstance(entries, list)
        else None
    )
    if entry is None:
        return fallback(f"{ROUND_TIMER} is not listed")
    scheduled = _instant_usec(entry.get("next"))
    last = _instant_usec(entry.get("last"))
    if last is None:
        return RoundClock(
            earliest, latest, scheduled, previous, "timer (no last trigger: calendar)"
        )
    return RoundClock(earliest, latest, scheduled, last, "timer")


# ── the recorded rounds (F1's own input) ─────────────────────────────────────────────────


@dataclass(frozen=True)
class RecordedRounds:
    """Each recorded round's paired event keys, by its UTC ``round_at``; or why they could
    not be read (``keys_by_round`` is then None, never empty)."""

    keys_by_round: dict[str, frozenset[str]] | None
    source: str


def default_state_path() -> Path:
    """The weather state file the round writes, anchored to the repository root."""
    from sibyl.research.tournament import WEATHER_VENUE_STATE_PATH

    path = Path(WEATHER_VENUE_STATE_PATH)
    return path if path.is_absolute() else _REPO_ROOT / path


def read_recorded_rounds(path: Path) -> RecordedRounds:
    """The paired keys of every recorded round, parsed by the gate's own parser. A round
    whose paired record is absent or malformed contributes no keys (F1's walk ends at such
    a round). A missing or unreadable file is reported as such, never as zero rounds."""
    from sibyl.research.tournament import _utc_round_at
    from sibyl.research.weather_paired_gate import parse_paired

    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return RecordedRounds(None, f"state file missing: {path}")
    except (OSError, ValueError) as exc:
        return RecordedRounds(None, f"state file unreadable: {path} ({type(exc).__name__})")
    rounds = raw.get("rounds") if isinstance(raw, dict) else None
    if not isinstance(rounds, list):
        return RecordedRounds(None, f"state file has no rounds list: {path}")
    keys: dict[str, set[str]] = {}
    for r in rounds:
        if not isinstance(r, dict):
            continue
        at = _utc_round_at(r.get("round_at"))
        events = parse_paired(r.get("paired"))
        if at is None or events is None:
            continue
        keys.setdefault(at, set()).update(e.key for e in events)
    frozen = {at: frozenset(k) for at, k in keys.items()}
    return RecordedRounds(frozen, f"state file: {len(frozen)} recorded round(s) in {path}")


# ── the ledger ──────────────────────────────────────────────────────────────────────────


@dataclass
class EventLegs:
    """One event's legs in the round's pass-1 population: settled instants and open
    legs, both by DISTINCT leg (the ledger holds one row per pass per leg)."""

    event: str
    settled: dict[str, datetime] = field(default_factory=dict)
    open_legs: set[str] = field(default_factory=set)

    def summary(self) -> dict[str, Any]:
        times = sorted(self.settled.values())
        return {
            "event": self.event,
            "legs_settled": len(self.settled),
            "open_legs": sorted(self.open_legs),
            "first_settled_at": times[0].isoformat() if times else None,
            "last_settled_at": times[-1].isoformat() if times else None,
        }


def _in_round_population(row: dict[str, Any], cutoff_for: Callable[[str], Any]) -> bool:
    """Pass 1 of ``weather_fitness.load_weather_fitness_rows``, row by row."""
    p = row.get("predicted_prob")
    if isinstance(p, bool) or not isinstance(p, int | float) or not 0.0 <= float(p) <= 1.0:
        return False
    cutoff = cutoff_for(str(row.get("event_ticker") or ""))
    return cutoff is not None and row["predicted_at"] < cutoff


def collect_events(rows: list[dict[str, Any]]) -> dict[str, EventLegs]:
    """Group the round's pass-1 population by event. A leg with any open row is open (a
    row settling later lands in a later round); otherwise its settled instant is its
    latest row's."""
    from sibyl.research.weather_fitness import _parse_event_key, forecast_cutoff_utc

    cutoffs: dict[str, datetime | None] = {}

    def cutoff_for(event: str) -> datetime | None:
        if event not in cutoffs:
            parsed = _parse_event_key(event)
            cutoffs[event] = forecast_cutoff_utc(*parsed) if parsed is not None else None
        return cutoffs[event]

    events: dict[str, EventLegs] = {}
    for row in rows:
        if not _in_round_population(row, cutoff_for):
            continue
        event, leg = str(row["event_ticker"]), str(row["contract_id"])
        legs = events.setdefault(event, EventLegs(event))
        at = row.get("settled_at")
        if at is None:
            legs.open_legs.add(leg)
        elif leg not in legs.settled or at > legs.settled[leg]:
            legs.settled[leg] = at
    for legs in events.values():
        for leg in legs.open_legs:
            legs.settled.pop(leg, None)
    return events


def inferred_split(legs: EventLegs, last: datetime) -> bool:
    """The fallback's interval rule: the last round's real as_of lies in
    ``[last, last + AS_OF_SLACK]``, so a leg settled before its end may be in that round,
    and a leg settled at or after its start, or still open, in a later one."""
    if not legs.settled:
        return False
    times = legs.settled.values()
    return min(times) < last + AS_OF_SLACK and (max(times) >= last or bool(legs.open_legs))


# ── the probe ──────────────────────────────────────────────────────────────────────────


class _ReadOnly:
    """The probe's handle: ``fetch_all_dicts`` on one cursor inside its read-only
    transaction. The round's loader and its venue-verdict lookup go through it too."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        self._cur.execute(query, params)
        return [dict(r) for r in self._cur.fetchall()]


PopulationLoader = Callable[..., Any]


class WeatherStraddleProbe:
    """Will the next weather round score an event that another round also scores?"""

    name = "weather_straddle"
    summary = "weather events the weekly round would score in two rounds (#2436)"

    def __init__(
        self,
        db: Any | None = None,
        *,
        runner: Runner | None = None,
        timeout_seconds: float = 10.0,
        state_path: Path | None = None,
        load_population: PopulationLoader | None = None,
    ) -> None:
        self._db = db
        self._runner = runner or _default_runner
        self._timeout = timeout_seconds
        self._state_path = state_path
        self._load_population = load_population

    @contextmanager
    def _read_only(self) -> Iterator[Any]:
        """One read-only transaction on one borrowed connection, rolled back on exit. An
        injected handle with no ``get_connection`` (a test's fake) is used as it is."""
        db = _resolve_db(self._db)
        if not hasattr(db, "get_connection"):
            yield db
            return
        try:
            borrowed = db.get_connection()
            conn = borrowed.__enter__()
        except Exception as exc:  # noqa: BLE001 - an unreachable DB is a location
            raise SkipProbe(f"database unreachable ({type(exc).__name__}: {exc})") from exc
        try:
            import psycopg2.extras

            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(_READ_ONLY_SQL)
                yield _ReadOnly(cur)
        finally:
            borrowed.__exit__(None, None, None)

    def run(self) -> list[Finding]:
        with self._read_only() as ro:
            return self._run(ro)

    def _run(self, db: Any) -> list[Finding]:
        try:
            present = db.fetch_all_dicts(_TABLE_PRESENT_SQL, (_LEDGER_TABLE,))
        except Exception as exc:  # noqa: BLE001 - an unreachable DB is a location
            raise SkipProbe(f"database unreachable ({type(exc).__name__}: {exc})") from exc
        if not present or not present[0].get("table_present"):
            raise SkipProbe(f"{_LEDGER_TABLE} does not exist in this database")

        from sibyl.research import weather_fitness as wf

        now = db.fetch_all_dicts(_NOW_SQL)[0]["db_now"]
        clock = read_round_clock(self._runner, self._timeout, now)
        window_start = clock.as_of_earliest - timedelta(days=ROUND_WINDOW_DAYS)

        load = self._load_population or wf.load_weather_fitness_rows
        pop = load(db, window_start=window_start, window_end=now)
        if pop.lookup_failed:
            raise RuntimeError(
                "the round's venue-verdict lookup failed: which events it would score "
                "cannot be told, and 'none' would read as all clear"
            )
        scored_now = {r.event_key for r in pop.rows}

        bound = min(window_start, clock.last_trigger)
        rows = db.fetch_all_dicts(
            _EVENTS_SQL, (wf.COHORT_STRATEGY, wf.WEATHER_FITNESS_EPOCH_UTC, bound)
        )
        events = collect_events(list(rows))
        with_open = {e for e, legs in events.items() if legs.open_legs}
        partial = {e for e, legs in events.items() if legs.open_legs and legs.settled}

        recorded = read_recorded_rounds(self._state_path or default_state_path())
        locked: set[str] = set()
        lost: set[str] = set()
        inferred: set[str] = set()
        if recorded.keys_by_round is not None:
            in_rounds = frozenset().union(*recorded.keys_by_round.values())
            locked = set(in_rounds & (scored_now | with_open))
            ordered = sorted(recorded.keys_by_round)
            if len(ordered) >= 2:
                earlier = frozenset().union(*(recorded.keys_by_round[a] for a in ordered[:-1]))
                lost = set(recorded.keys_by_round[ordered[-1]] & earlier)
            basis = recorded.source
        else:
            inferred = {e for e, legs in events.items() if inferred_split(legs, clock.last_trigger)}
            basis = (
                f"{recorded.source}; ledger inference against the last trigger "
                f"{clock.last_trigger.isoformat()} ({clock.source})"
            )
        avoidable = (scored_now & with_open) - locked
        pending = partial - scored_now - locked - inferred

        hours = (clock.as_of_earliest - now).total_seconds() / 3600.0
        base: dict[str, Any] = {
            "events_checked": len(events),
            "events_scored_now": len(scored_now),
            "events_with_open_legs": len(with_open),
            "events_avoidable": len(avoidable),
            "events_locked": len(locked),
            "events_lost": len(lost),
            "events_inferred_split": len(inferred),
            "events_pending": len(pending),
            "hours_to_as_of": round(hours, 2),
            "as_of_earliest": clock.as_of_earliest.isoformat(),
            "as_of_latest": clock.as_of_latest.isoformat(),
            "scheduled_as_of": clock.scheduled.isoformat() if clock.scheduled else None,
            "last_trigger": clock.last_trigger.isoformat(),
            "clock_source": clock.source,
            "rounds_basis": basis,
            "recorded_rounds": (
                len(recorded.keys_by_round) if recorded.keys_by_round is not None else None
            ),
            "window_start": window_start.isoformat(),
            "db_now": now.isoformat(),
        }

        def detail(keys: set[str]) -> list[dict[str, Any]]:
            return [
                events[k].summary() if k in events else {"event": k} for k in sorted(keys)[:_NAMED]
            ]

        def named(keys: set[str]) -> str:
            head = ", ".join(sorted(keys)[:_NAMED])
            return head + (f" and {len(keys) - _NAMED} more" if len(keys) > _NAMED else "")

        findings: list[Finding] = []
        if avoidable:
            findings.append(
                Finding(
                    probe=self.name,
                    severity=Severity.CRITICAL,
                    headline=(
                        f"{len(avoidable)} weather event(s) the round would score on part of "
                        f"their legs, {hours:.1f} h before its earliest as_of "
                        f"({base['as_of_earliest']}): {named(avoidable)}"
                    ),
                    measured={**base, "avoidable_events": detail(avoidable)},
                    inferred=(
                        "Scored now on the legs settled so far (the round's own loader: every "
                        "known leg has a settleable verdict in the store), with open rows "
                        "left. Unless they settle before the as_of, those rows land in a "
                        "later round, which scores the event again; F1 then skips the older "
                        "round if both pass."
                    ),
                    remedy=RUNBOOK_AVOIDABLE,
                )
            )
        if locked or lost or inferred:
            groups = [
                (locked, "already in a recorded round and will be scored in another"),
                (lost, "in the newest recorded round and an earlier one"),
                (inferred, "settled across the last trigger (inferred: the state is unreadable)"),
            ]
            parts = [f"{len(k)} {what}: {named(k)}" for k, what in groups if k]
            findings.append(
                Finding(
                    probe=self.name,
                    severity=Severity.WARN,
                    headline="weather events held by two rounds; " + "; ".join(parts),
                    measured={
                        **base,
                        "locked_events": detail(locked),
                        "lost_events": detail(lost),
                        "inferred_split_events": detail(inferred),
                    },
                    inferred=(
                        "F1 skips the older of two passing rounds that share an event key, a "
                        "week of the streak. Locked and lost are read from the recorded "
                        "rounds' paired records, F1's own input; an inferred split is an "
                        "interval rule on the ledger, used only while the state file cannot "
                        "be read, and may err either way."
                    ),
                    remedy=RUNBOOK_SHARED,
                )
            )
        if pending:
            findings.append(
                Finding(
                    probe=self.name,
                    severity=Severity.NOTE,
                    headline=(
                        f"{len(pending)} partially settled weather event(s) the round would "
                        f"exclude now (a leg has no settleable verdict in the store): "
                        f"{named(pending)}"
                    ),
                    measured={**base, "pending_events": detail(pending)},
                    inferred=(
                        "The round's pass 3 excludes an event with any leg not settleable at "
                        "its window end (event_undecided): no double count while that holds. "
                        "If the store catches up and the ledger lags past the as_of, the next "
                        "run reports it as avoidable."
                    ),
                    remedy=RUNBOOK_PENDING,
                )
            )
        if not findings:
            findings.append(
                Finding(
                    probe=self.name,
                    severity=Severity.OK,
                    headline=(
                        f"no weather event is scored in two rounds: {len(events)} event(s) "
                        f"checked, {len(scored_now)} scored now, the next round's as_of from "
                        f"{base['as_of_earliest']} ({basis})"
                    ),
                    measured=base,
                )
            )
        return findings


#: The one path a restart recovers until #2395's fix is deployed: a record-only row the
#: settler gave up on after the 24 h wait is dead-lettered and dropped from capture until
#: a restart clears the in-process set (live_trader.py:5393-5396; the log line is
#: live_trader.py's "signal settle: dead-lettered <ticker> …"). Drop the restart step once
#: #2395 is deployed. The 2026-09-23/26 multi-day spread was a different cause, fixed by
#: #2351 and #2356 and deployed 2026-09-26 13:32:56Z: not something a restart cured.
_SETTLE_PATH = (
    "Diagnose the settle path FIRST: `journalctl --user -u 'sibyl-paper-weather*' --since -2d "
    "| grep 'signal settle: dead-lettered'`. Only if that path fired (#2395: a record-only "
    "row given up on after the 24 h wait is dropped from capture until a restart clears the "
    "in-process set), restart: `systemctl --user restart sibyl-paper-weather "
    "sibyl-paper-weather-ensemble`, and only when `systemctl --user is-active "
    "sibyl-tournament-round@weather.service` is not active and never between Mon 02:30 and "
    "03:10 America/New_York. If it did not fire, do not restart: check both daemons run and "
    "their settle sweep logs no error. (Drop the restart step once #2395's fix is deployed.)"
)

RUNBOOK_AVOIDABLE = (
    "The store holds the venue's verdict for every leg; the LEDGER has not settled some of "
    "them. For each named event, read its legs, open and settled alike (read-only): "
    "SELECT requested_ticker, venue_status, venue_result, fetched_at FROM "
    "venue_determination WHERE requested_ticker LIKE '<venue event>-%' ORDER BY "
    "requested_ticker, fetched_at DESC. " + _SETTLE_PATH + " Then re-run `sibyl doctor run "
    "--probe weather_straddle`. There is NO command that settles named weather legs on "
    "demand: scripts/run_settlement_reconciler.py acts only on AGED-open rows and can "
    "QUARANTINE them, which changes the round's cohort; do not run it for this."
)
RUNBOOK_SHARED = (
    "Nothing restores it: the round that holds the event cannot be re-run. Note it where "
    "the streak is read, so a 'paired streak k of 3' is not taken for an ordinary "
    "accumulation. Whether a straddling event should be scored once is the gate question "
    "#2436 leaves for a ruling. If legs are still open, check the settle path as for an "
    "avoidable event (#2395)."
)
RUNBOOK_PENDING = (
    "No double count while a leg has no settleable verdict: the round excludes the event. "
    "If a SIBLING leg of the same event is finalized in venue_determination, the venue has "
    "ruled and our capture is not asking about this leg. " + _SETTLE_PATH
)
