"""Weather events whose legs settle across a Monday round's as_of (#2436).

The weekly weather round scores the ``weather_baseline`` cohort by ROW ``settled_at``
in ``[as_of - 7d, as_of)`` (``weather_fitness._COHORT_SQL``). An event's legs are
separate rows, so an event whose legs settle on both sides of a round's as_of is in
two consecutive rounds' paired records. The paired gate's F1 rule then skips the older
round ("a passing round sharing any event with ANY counted round is skipped"), and under
bar v3 (three rounds) the earliest flip slides a week. Nothing in the round says so.

This probe asks, before the round, the question the round cannot:

* **CRITICAL: an event partially settled now** (at least one leg settled, at least one
  not). Unless its remaining legs settle before the next as_of, it straddles it.
* **WARN: an event whose settled legs already span the LAST as_of.** The round that
  just ran and the next one share it, so F1 skips one of them. Named the day it is
  lost, not three weeks later.

THE AS_OF IS NOT A FIXED INSTANT. ``tournament_round.py`` takes ``as_of`` from the
clock when it starts, and the round's timer fires at ``Mon 02:30 America/New_York``
plus up to ``RandomizedDelaySec=1800``. The probe reads the timer's own next elapse
(systemd's instant, delay included) and last trigger from
``systemctl --user list-timers --all -o json``, in microseconds since the epoch, and
treats the as_of as ``[elapse, elapse + 5 min]`` (the 2026-09-28 run started 80 s after
its elapse). Not ``systemctl show``: on gmk's systemd 257 its timer properties print only
as ``Mon 2026-10-05 02:49:51 EDT``, whatever ``--timestamp=`` says (measured
2026-09-30T15:56Z). If the timer cannot be read it falls back to the whole calendar window
and says so.

THE POPULATION IS THE ROUND'S. The query carries every filter of ``_COHORT_SQL`` but its
settled-at window (pinned by a test), and pass 1's per-row drops are applied here as the
round applies them: a probability outside [0, 1], an event key that does not parse, an
event with no station timezone, a row predicted at or after the forecast cutoff. Later
round passes (one pass per event, the venue's verdict) can only drop more events, so a
straddle this probe misses the round cannot see either; one it names may still be
dropped by them. That is the conservative direction for a tripwire.

Read-only: SELECTs and ``systemctl list-timers``. It feeds no gate; it lives outside
``src/sibyl/research`` on purpose, and imports the round's constants lazily, inside
:meth:`WeatherStraddleProbe.run`, so ``sibyl doctor`` stays cheap to start.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sibyl.doctor.probe import Finding, Severity, SkipProbe
from sibyl.doctor.probes.ledger import _LEDGER_TABLE, _TABLE_PRESENT_SQL, _resolve_db
from sibyl.doctor.probes.units import CommandResult, Runner, _default_runner

#: The weather round's timer, and the schedule its fallback assumes (pinned to the
#: unit file by a test, so a schedule change moves both).
ROUND_TIMER = "sibyl-tournament-round@weather.timer"
ROUND_LOCAL_TIME = time(2, 30)
ROUND_TZ = "America/New_York"
ROUND_RANDOMIZED_DELAY = timedelta(seconds=1800)
#: How long after the timer's elapse the round takes its as_of: startup before
#: ``tournament_round.py`` reads the clock. Observed 80 s on 2026-09-28.
AS_OF_SLACK = timedelta(minutes=5)

#: How many events a finding names; the count is always whole.
_NAMED = 10

_NOW_SQL = "SELECT now() AS db_now"

# The round's cohort filters, verbatim from weather_fitness._COHORT_SQL without its
# settled-at window, and only for events still in play: one with a leg open, or with a
# leg settled at or after the last as_of. A leg settled long ago still counts for such
# an event (F1 compares with ANY counted round), so the age bound is on the EVENT.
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


@dataclass(frozen=True)
class RoundFires:
    """The next as_of window and the last as_of boundary, and where they came from."""

    as_of_earliest: datetime
    as_of_latest: datetime
    last_as_of: datetime
    source: str


@dataclass
class EventLegs:
    """One event's legs in the round's population."""

    event: str
    settled: list[datetime] = field(default_factory=list)
    unsettled: set[str] = field(default_factory=set)

    def summary(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "legs_settled": len(self.settled),
            "unsettled_legs": sorted(self.unsettled),
            "first_settled_at": min(self.settled).isoformat() if self.settled else None,
            "last_settled_at": max(self.settled).isoformat() if self.settled else None,
        }


def _instant_usec(value: Any) -> datetime | None:
    """A ``list-timers -o json`` instant: microseconds since the epoch, exactly (integer
    arithmetic; a float loses the last microsecond at this size). ``None`` for an absent
    or zero value: no elapse scheduled, or never triggered."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    seconds, micros = divmod(value, 1_000_000)
    return datetime.fromtimestamp(seconds, tz=UTC) + timedelta(microseconds=micros)


def calendar_fires(now: datetime, reason: str) -> RoundFires:
    """The round's schedule from the calendar alone: the next Monday 02:30 local strictly
    after ``now``, as late as the randomized delay allows, and the previous one's START
    as the last boundary (the earliest it could have been; a split measured against it
    can over-warn by up to the delay, never under-warn a leg settled before it)."""
    from zoneinfo import ZoneInfo

    # Wall-clock arithmetic in the round's own zone: an aware datetime plus a timedelta
    # moves the WALL time and keeps the zone, and ZoneInfo derives each result's offset
    # from its wall time, so a Monday across a DST change is still 02:30 local.
    local = now.astimezone(ZoneInfo(ROUND_TZ))
    start = (local + timedelta(days=(0 - local.weekday()) % 7)).replace(
        hour=ROUND_LOCAL_TIME.hour, minute=ROUND_LOCAL_TIME.minute, second=0, microsecond=0
    )  # this week's Monday, at the round's wall time
    if start <= local:
        start += timedelta(days=7)
    previous = start - timedelta(days=7)
    earliest = start.astimezone(UTC)
    return RoundFires(
        as_of_earliest=earliest,
        as_of_latest=earliest + ROUND_RANDOMIZED_DELAY + AS_OF_SLACK,
        last_as_of=previous.astimezone(UTC),
        source=f"calendar ({reason})",
    )


def read_round_fires(runner: Runner, timeout_seconds: float, now: datetime) -> RoundFires:
    """The round timer's own next elapse and last trigger, or the calendar if unreadable.

    ``list-timers -o json`` answers ``[{"next": <us>, "left": <us>, "last": <us>,
    "passed": <us>, "unit": ..., "activates": ...}]``. ``left`` is not used: on gmk it
    equals ``next`` (2026-09-30), so it is not a duration there."""
    result: CommandResult = runner(
        ["systemctl", "--user", "list-timers", "--all", "-o", "json", ROUND_TIMER],
        timeout_seconds,
    )
    if result.returncode != 0:
        why = (result.stderr or "").strip()[:120] or f"rc {result.returncode}"
        return calendar_fires(now, f"systemctl: {why}")
    try:
        entries = json.loads(result.stdout)
    except ValueError:
        return calendar_fires(now, f"list-timers answered no JSON: {result.stdout[:60]!r}")
    entry = (
        next(
            (e for e in entries if isinstance(e, dict) and e.get("unit") == ROUND_TIMER),
            None,
        )
        if isinstance(entries, list)
        else None
    )
    if entry is None:
        return calendar_fires(now, f"{ROUND_TIMER} is not listed")
    next_fire = _instant_usec(entry.get("next"))
    if next_fire is None:
        return calendar_fires(now, f"{ROUND_TIMER} has no next elapse ({entry.get('next')!r})")
    last = _instant_usec(entry.get("last"))
    if last is None:
        last = calendar_fires(now, "no last trigger").last_as_of
    return RoundFires(
        as_of_earliest=next_fire,
        as_of_latest=next_fire + AS_OF_SLACK,
        last_as_of=last,
        source="timer",
    )


def _in_round_population(row: dict[str, Any], cutoff_for: Any) -> bool:
    """Pass 1 of ``weather_fitness.load_weather_fitness_rows``, row by row."""
    p = row.get("predicted_prob")
    if isinstance(p, bool) or not isinstance(p, int | float) or not 0.0 <= float(p) <= 1.0:
        return False
    cutoff = cutoff_for(str(row.get("event_ticker") or ""))
    return cutoff is not None and row["predicted_at"] < cutoff


def collect_events(rows: list[dict[str, Any]]) -> dict[str, EventLegs]:
    """Group the round's population by event: settled instants and open legs."""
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
        event = str(row["event_ticker"])
        legs = events.setdefault(event, EventLegs(event))
        if row.get("settled_at") is None:
            legs.unsettled.add(str(row["contract_id"]))
        else:
            legs.settled.append(row["settled_at"])
    return events


def is_partial(legs: EventLegs) -> bool:
    return bool(legs.settled) and bool(legs.unsettled)


def is_split(legs: EventLegs, boundary: datetime) -> bool:
    """Settled legs on both sides of ``boundary``, the half-open window's edge: a leg at
    exactly the as_of belongs to the NEWER round (``settled_at < as_of`` is the older)."""
    return bool(legs.settled) and min(legs.settled) < boundary <= max(legs.settled)


class WeatherStraddleProbe:
    """Will the next weather round score an event it shares with another round?"""

    name = "weather_straddle"
    summary = "weather events whose legs settle across a Monday round's as_of (#2436)"

    def __init__(
        self,
        db: Any | None = None,
        *,
        runner: Runner | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._db = db
        self._runner = runner or _default_runner
        self._timeout = timeout_seconds

    def run(self) -> list[Finding]:
        db = _resolve_db(self._db)
        try:
            present = db.fetch_all_dicts(_TABLE_PRESENT_SQL, (_LEDGER_TABLE,))
        except Exception as exc:  # noqa: BLE001 - an unreachable DB is a location
            raise SkipProbe(f"database unreachable ({type(exc).__name__}: {exc})") from exc
        if not present or not present[0].get("table_present"):
            raise SkipProbe(f"{_LEDGER_TABLE} does not exist in this database")

        from sibyl.research.weather_fitness import COHORT_STRATEGY, WEATHER_FITNESS_EPOCH_UTC

        now = db.fetch_all_dicts(_NOW_SQL)[0]["db_now"]
        fires = read_round_fires(self._runner, self._timeout, now)
        rows = db.fetch_all_dicts(
            _EVENTS_SQL, (COHORT_STRATEGY, WEATHER_FITNESS_EPOCH_UTC, fires.last_as_of)
        )
        events = collect_events(list(rows))
        partial = sorted((e for e in events.values() if is_partial(e)), key=lambda e: e.event)
        split = sorted(
            (e for e in events.values() if is_split(e, fires.last_as_of)), key=lambda e: e.event
        )
        hours = (fires.as_of_earliest - now).total_seconds() / 3600.0
        base = {
            "events_checked": len(events),
            "events_partial": len(partial),
            "events_split": len(split),
            "hours_to_as_of": round(hours, 2),
            "as_of_earliest": fires.as_of_earliest.isoformat(),
            "as_of_latest": fires.as_of_latest.isoformat(),
            "last_as_of": fires.last_as_of.isoformat(),
            "as_of_source": fires.source,
            "db_now": now.isoformat(),
        }

        findings: list[Finding] = []
        if partial:
            findings.append(self._partial_finding(partial, base, hours))
        if split:
            findings.append(self._split_finding(split, base))
        if not findings:
            findings.append(
                Finding(
                    probe=self.name,
                    severity=Severity.OK,
                    headline=(
                        f"no weather event straddles the next round: {len(events)} event(s) "
                        f"checked against its as_of {fires.as_of_earliest.isoformat()} "
                        f"({fires.source}), none split across the last "
                        f"({fires.last_as_of.isoformat()})"
                    ),
                    measured=base,
                )
            )
        return findings

    def _partial_finding(
        self, partial: list[EventLegs], base: dict[str, Any], hours: float
    ) -> Finding:
        named = ", ".join(e.event for e in partial[:_NAMED])
        more = f" and {len(partial) - _NAMED} more" if len(partial) > _NAMED else ""
        return Finding(
            probe=self.name,
            severity=Severity.CRITICAL,
            headline=(
                f"{len(partial)} weather event(s) partially settled {hours:.1f} h before the "
                f"round's as_of ({base['as_of_earliest']}): {named}{more}"
            ),
            measured={**base, "partial_events": [e.summary() for e in partial[:_NAMED]]},
            inferred=(
                "Each is scored in two rounds unless its remaining legs settle before the "
                "as_of: the round's window is [as_of - 7d, as_of) by row settled_at, and F1 "
                "skips a passing round that shares an event with any counted round. Under "
                "bar v3 (three rounds) that slides the earliest flip a week."
            ),
            remedy=_RUNBOOK,
        )

    def _split_finding(self, split: list[EventLegs], base: dict[str, Any]) -> Finding:
        named = ", ".join(e.event for e in split[:_NAMED])
        more = f" and {len(split) - _NAMED} more" if len(split) > _NAMED else ""
        return Finding(
            probe=self.name,
            severity=Severity.WARN,
            headline=(
                f"{len(split)} weather event(s) settled across the last round's as_of "
                f"({base['last_as_of']}): {named}{more}"
            ),
            measured={**base, "split_events": [e.summary() for e in split[:_NAMED]]},
            inferred=(
                "The round that ran then and the next one both hold these events, so F1 "
                "skips the older of the two passing rounds that share one: a week of the "
                "streak is lost. Measured against the timer's last trigger (or the "
                "calendar window's start), so a leg settled in the minutes before the "
                "round read its clock can over-warn; it cannot under-warn."
            ),
            remedy=(
                "Nothing restores the lost round. Record it where the streak is read, so a "
                "'paired streak k of 3' is not taken for an ordinary accumulation; whether a "
                "straddling event should be scored once is the gate question #2436 leaves "
                "for a ruling."
            ),
        )


_RUNBOOK = (
    "For each named event, read the venue's record of its open legs (read-only): "
    "SELECT requested_ticker, venue_status, venue_result, fetched_at, fetch_error "
    "FROM venue_determination WHERE requested_ticker = ANY(<the unsettled_legs>) "
    "ORDER BY fetched_at DESC. "
    "If the venue is FINAL, the paper-weather daemons settle the leg on their own sweep "
    "(execution/live_trader.py writes settled_at); check sibyl-paper-weather and "
    "sibyl-paper-weather-ensemble are running and their settle sweep is not erroring. "
    "There is NO command that settles named weather legs on demand: "
    "scripts/run_settlement_reconciler.py acts only on AGED-open rows and can QUARANTINE "
    "them, which changes the round's cohort; do not run it for this. If the venue is not "
    "final, nothing before the round helps: expect the lost week and note it. Never move "
    "or skip the round's timer."
)
