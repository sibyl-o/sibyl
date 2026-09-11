"""Resolve a game's schedule address — ``(season, week)`` and the canonical team
names — from the civil date its Kalshi ticker encodes.

Kalshi addresses an NFL game by a **civil date**: ``KXNFLGAME-26SEP20CINHOU-CIN``
is the game played on 2026-09-20. Every one of the NFL plugin's 434 features is
addressed by ``(season, week)``, and by the team vocabulary the TRAINER used.
Something has to bridge the two, and until this module the bridge was the literal
``1`` in ``week or 1`` plus the ticker's own team spelling.

Three defects collapse into one lookup here, because all three are the same
mistake — deriving a schedule fact from the ticker's text instead of from the
schedule:

* **Week.** Nothing sets a live week (no caller of ``set_week``/``set_context``
  outside ``backtest.py``; ``configs/paper_nfl.toml`` sets only ``enabled`` and
  ``model_dir``), so ``week or 1`` fired on every live prediction. The Elo cut is
  ``season = %s AND week < %s``, so week 1 selects **zero** current-season games.
* **Season.** ``parser.py`` sets ``season`` to the CALENDAR year and
  ``_MONTH_MAP`` includes JAN/FEB, so a January playoff game claims a season
  ``games`` does not key it under.
* **Team vocabulary.** ``trainer.py`` selects ``home_team, away_team`` FROM
  ``games`` and passes those strings straight into
  ``NFLFeatureExtractor.extract``, so the trained vocabulary is the DB form — LA,
  JAX, WAS. The ticker carries LAR, JAC, WSH. Nothing in the feature path
  normalizes, and ``EloRatings`` is keyed by whatever string it is handed, so at
  serve time those three franchises looked up a rating that was never stored.
  This module returns the schedule's own spelling so train and serve agree.

Two properties the caller depends on:

**The basis.** ``games.kickoff`` is ``TIMESTAMPTZ`` and a 20:20 ET kickoff is the
**next** day in UTC — 55 of the 272 ingested 2026 games have a different ET day
than UTC day. The conversion must precede the cast,
``(kickoff AT TIME ZONE 'America/New_York')::date``, never follow it, because
casting first has already discarded the instant. The bound parameter is
normalized to a ``datetime.date`` in Python for the same reason: a tz-aware
``datetime`` bound against a comparand the statement itself cast to a date would
be cast in the **session** timezone, which is UTC on this deployment, silently
reproducing the very defect.

**The schedule moves; the ticker does not.** A ticker is minted with the date the
game was scheduled for at the time. Flex scheduling (from Week 5) and
postponements then move kickoffs across civil days, and ``games.kickoff`` follows
while the ticker does not. Exact-date equality would refuse those games
permanently. So an exact match is tried first, and only if it misses is a
``±_RESCHEDULE_WINDOW_DAYS`` window tried, which must still resolve to exactly one
game. Two NFL teams never meet twice within that window, so the window cannot
introduce the ambiguity it is designed to survive.

A ``datetime`` reaching :func:`_as_date` is reduced through
``civil_day(value, Basis.KALSHI_ET)`` for the same reason the statement converts
in Eastern: an instant has no civil day until a calendar is named, and naming a
different one in each half would put them one day apart for exactly the evening
games this module exists to place correctly. ADR-029 is the contract; the basis
is named once here and the statement's zone literal is pinned to it by test.

Every failure is a distinct, named reason rather than a bare ``None``, because a
refusal the operator cannot tell apart from feature starvation is itself a
silencing error — and starvation and "this contract is unscoreable" have opposite
runbooks. ``DB_ERROR`` in particular is an outage, not an unscoreable contract,
and must never be read as the latter.
"""

from __future__ import annotations

import datetime as _dt
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any

from sibyl.civil import Basis, civil_day
from sibyl.domains.nfl.teams import team_for_db

logger = logging.getLogger(__name__)

# The one basis in this module (ADR-029, `sibyl.civil`). The statement resolves
# `kickoff` in this basis's zone, so every reduction of an instant to a civil day
# names the same basis — otherwise the Python half and the SQL half answer on
# different calendars for exactly the evening games this module exists to place.
#
# The statements below spell the zone out rather than interpolating
# `_BASIS.zone.key`. That is deliberate: `scripts/check_civil_day_basis.py` reads
# string LITERALS, so an f-string would split `(kickoff AT TIME ZONE ` away from
# `)::date` and the compliant, zoned form would read to the gate as a bare
# session-timezone cast. `TestTheBasisIsNamedOnce` couples the two spellings
# instead, so the zone cannot drift out from under the Python half.
_BASIS = Basis.KALSHI_ET

# Flex scheduling moves a Sunday game to Thursday or Monday; a postponement can
# push it a day or two. Three days spans those without ever spanning two meetings
# of the same pair — division rivals play twice a season, never twice in a week.
_RESCHEDULE_WINDOW_DAYS = 3


class Unresolved(Enum):
    """Why the schedule could not place a game. Each has a different runbook."""

    NO_DB = "no_db"  # the model was constructed without a database handle
    NO_DATE = "no_date"  # the contract shape carries no game date at all
    NO_MATCHUP = "no_matchup"  # one side of the matchup is missing from the contract
    NOT_ON_SCHEDULE = "not_on_schedule"  # no such game, even in the window
    AMBIGUOUS = "ambiguous"  # more than one game matched; picking would be a guess
    ORIENTATION_MISMATCH = "orientation_mismatch"  # ticker and schedule disagree on home
    DB_ERROR = "db_error"  # the lookup itself failed — an outage, not a verdict


@dataclass(frozen=True)
class ScheduleAddress:
    """Where the schedule says this game lives, in the schedule's own vocabulary."""

    season: int
    week: int
    home_team: str  # the DB spelling (LA/JAX/WAS) — what the trainer extracted on
    away_team: str
    resolved_by: str  # "exact_day" | "window"


# DISTINCT so that a duplicated ingestion row — the schema constrains only
# game_id, not (home_team, away_team, kickoff) — reads as one unambiguous game
# rather than as a conflict.
_EXACT_SQL = """
    SELECT DISTINCT season, week, home_team, away_team
    FROM games
    WHERE home_team = %s
      AND away_team = %s
      AND (kickoff AT TIME ZONE 'America/New_York')::date = %s
    LIMIT 2
"""

# The reschedule fallback, and the same statement used to probe the reversed
# orientation. Deliberately unordered: the caller refuses on `len(rows) != 1`
# rather than picking, so row order is never consumed and an ORDER BY would only
# suggest a nearest-match rule that does not exist.
_WINDOW_SQL = """
    SELECT DISTINCT season, week, home_team, away_team
    FROM games
    WHERE home_team = %s
      AND away_team = %s
      AND (kickoff AT TIME ZONE 'America/New_York')::date
          BETWEEN %s AND %s
    LIMIT 2
"""


def _reschedule_window(day: _dt.date) -> tuple[_dt.date, _dt.date]:
    """``day`` widened by the reschedule window, clamped to the calendar.

    The clamps exist so ``resolve_season_week``'s "never raises" is true rather
    than nearly true: ``date.max + timedelta(days=3)`` is an ``OverflowError``, and
    a ``date`` reaches here without passing through :func:`_as_date`'s handler
    because a ``date`` is already a civil day and is handed straight back. They
    bind only outside any representable schedule, so no real lookup moves — an
    edge date simply searches a window that stops at the end of the calendar
    instead of running off it.
    """
    span = _dt.timedelta(days=_RESCHEDULE_WINDOW_DAYS)
    lo = max(_dt.date.min, day - span) if day - _dt.date.min > span else _dt.date.min
    hi = min(_dt.date.max, day + span) if _dt.date.max - day > span else _dt.date.max
    return lo, hi


def _as_date(value: Any) -> _dt.date | None:
    """Coerce a contract's game date to a ``date``, or ``None`` if it is not one.

    Bound as a ``date``, ``%s`` compares against a ``date`` with no cast and no
    session timezone in play. Bound as a tz-aware ``datetime`` it would be sent as
    ``timestamptz`` and resolved in the session zone — UTC here — which is exactly
    the basis error this module exists to prevent.

    An *instant* has no civil day until a calendar is named, and the statement
    names ``America/New_York``. Reducing an aware ``datetime`` with a bare
    ``.date()`` would name the value's OWN zone instead — the UTC day for a
    UTC-aware kickoff, which is the NEXT day for every evening game (55 of the 272
    ingested 2026 games). That is the same one-day error the statement avoids by
    converting before it casts, committed in Python instead of in SQL, so the
    reduction names :data:`_BASIS` here too.

    **The four arms are not four spellings of one thing.** Only an aware
    ``datetime`` is an *instant*, and only it is reduced under :data:`_BASIS`. A
    ``date``, a naive ``datetime`` and a ``str`` are *lexical* civil days — labels
    that already name a day and are taken at their word. The consequence is worth
    stating because it is invisible at the call site: a stamped ISO string is NOT
    routed through the basis, so ``"2026-09-21T00:20:00+00:00"`` answers the 21st
    while the same instant as an aware ``datetime`` answers the 20th. The live
    Kalshi path passes a date-only ``"YYYY-MM-DD"`` parsed from the ticker, where
    the two agree by construction. Callers holding an instant must pass it AS an
    instant; a caller that stringifies one first has already discarded the basis,
    and no arm here can recover it.

    This function never raises; an unusable value answers ``None``, which the
    caller turns into ``Unresolved.NO_DATE``. That matters because it is called
    OUTSIDE ``resolve_season_week``'s ``try``, so anything escaping here escapes
    the caller too.
    """
    if isinstance(value, _dt.datetime):
        # Awareness is `utcoffset() is not None`, NOT `tzinfo is not None`. A
        # `tzinfo` whose `utcoffset()` returns None is NAIVE by Python's own
        # definition, and guarding on the attribute sent it down the aware arm:
        # the pre-contract code let `astimezone` assume the HOST zone there (ET in
        # production, UTC in CI — a different day per machine), and `civil_day`
        # refuses it outright.
        #
        # The cost of that correctness is that the guard CALLS the caller's code
        # where an attribute read could not: `utcoffset()` may raise, may return a
        # non-timedelta (TypeError), or an offset of a day or more (ValueError),
        # and `astimezone` overflows near `datetime.min`. A datetime that cannot be
        # placed on a civil day is an unusable game date, so it is refused, not
        # raised — `Exception` and not a tuple of the four observed types, because
        # a `tzinfo` author can raise anything, and not `BaseException`, because
        # Ctrl-C must still interrupt. The `try` spans BOTH arms: `astimezone`
        # re-invokes the caller's `utcoffset()` internally, so covering the guard
        # alone would not be enough, and the naive arm is cheap insurance against a
        # future basis whose `day_start` is not zero.
        try:
            if value.utcoffset() is not None:
                return civil_day(value, _BASIS)
            # Naive: no instant to place, so its own fields ARE the civil day.
            # Stating them as `_BASIS.zone` is what lets `civil_day` accept the
            # value at all, and it hands the same fields back: `civil_day` converts
            # into the basis zone, CPython's `astimezone` short-circuits when the
            # value already carries that exact zone object, and `day_start` is zero
            # — so nothing moves, not even for an ambiguous or nonexistent local
            # time. `day_start == 0` is the load-bearing half (a basis whose day
            # opens the previous evening, like `CME_TRADE_DATE`, would shift this
            # arm by a day), which is why `TestTheBasisIsNamedOnce` pins it.
            return civil_day(value.replace(tzinfo=_BASIS.zone), _BASIS)
        except Exception as exc:
            # Name the FAILURE, not a culprit. `datetime.min` in UTC reaches here
            # with a perfectly good zone — it is the instant that is out of range —
            # so a message blaming the tzinfo sends the next operator hunting for a
            # broken zone that does not exist.
            logger.warning(
                "cannot place game date %r on a civil day (%s: %s) — refusing to score",
                value,
                type(exc).__name__,
                exc,
            )
            return None
    if isinstance(value, _dt.date):
        return value
    if isinstance(value, str):
        try:
            return _dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def resolve_season_week(
    db: Any,
    *,
    home_team: str,
    away_team: str,
    game_date: Any,
) -> ScheduleAddress | Unresolved:
    """The schedule address of the game these teams play on (or near) this ET day.

    Returns a :class:`ScheduleAddress` or an :class:`Unresolved` reason. Never
    raises and never returns a bare ``None``: the caller must be able to tell an
    unscoreable contract from a database outage, because only one of those is
    about the contract.
    """
    if db is None:
        return Unresolved.NO_DB
    if not home_team or not away_team:
        # NOT ``NO_DATE``: the legacy ``KXNFL-{YY}-WIN-{TEAM}`` season shape
        # carries no opponent AND no date, and the two have different runbooks —
        # "the date did not parse" sends the operator at the ticker grammar,
        # while "this contract has no opponent" is a contract-shape fact no date
        # would fix. Naming them apart is the whole point of this enum.
        return Unresolved.NO_MATCHUP
    day = _as_date(game_date)
    if day is None:
        logger.warning(
            "no usable game date for %s@%s (%r) — refusing to score",
            away_team,
            home_team,
            game_date,
        )
        return Unresolved.NO_DATE

    home_db = team_for_db(home_team)
    away_db = team_for_db(away_team)

    def _query(sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]] | Unresolved:
        try:
            return list(db.fetch_all(sql, params) or [])
        except Exception:
            # An outage is not a verdict about this contract. Say so, loudly, and
            # let the caller keep the two apart.
            logger.exception(
                "schedule lookup FAILED (not 'no such game') for %s@%s on %s",
                away_team,
                home_team,
                day,
            )
            return Unresolved.DB_ERROR

    rows = _query(_EXACT_SQL, (home_db, away_db, day))
    if isinstance(rows, Unresolved):
        return rows
    resolved_by = "exact_day"

    if not rows:
        # The ticker's date is the date the game was scheduled for when it was
        # minted. Flex and postponements move the kickoff; the ticker never moves.
        lo, hi = _reschedule_window(day)
        rows = _query(_WINDOW_SQL, (home_db, away_db, lo, hi))
        if isinstance(rows, Unresolved):
            return rows
        resolved_by = "window"

    if not rows:
        # Distinguish "no such game" from "the ticker has home and away the other
        # way round", which is a different fault with a different fix. Kalshi and
        # nflverse can disagree on the designated home team for a neutral-site or
        # international game. Do NOT silently adopt the reversal: `is_home` comes
        # from the ticker and drives the probability side, so scoring a reversed
        # match would invert home-field terms and half the book with it.
        rev_lo, rev_hi = _reschedule_window(day)
        reverse = _query(_WINDOW_SQL, (away_db, home_db, rev_lo, rev_hi))
        if isinstance(reverse, Unresolved):
            return reverse
        if reverse:
            logger.warning(
                "schedule has %s@%s but the ticker says %s@%s on %s — orientation "
                "mismatch, refusing rather than inverting home field",
                home_db,
                away_db,
                away_db,
                home_db,
                day,
            )
            return Unresolved.ORIENTATION_MISMATCH
        logger.warning(
            "no scheduled game for %s@%s within %dd of %s — refusing to score",
            away_team,
            home_team,
            _RESCHEDULE_WINDOW_DAYS,
            day,
        )
        return Unresolved.NOT_ON_SCHEDULE

    if len(rows) != 1:
        logger.warning(
            "%d scheduled games match %s@%s near %s — refusing to guess which",
            len(rows),
            away_team,
            home_team,
            day,
        )
        return Unresolved.AMBIGUOUS

    season, week, row_home, row_away = rows[0][0], rows[0][1], rows[0][2], rows[0][3]
    if season is None or week is None or not row_home or not row_away:
        return Unresolved.NOT_ON_SCHEDULE
    return ScheduleAddress(
        season=int(season),
        week=int(week),
        home_team=str(row_home),
        away_team=str(row_away),
        resolved_by=resolved_by,
    )


def nfl_season_for(game_date: Any, *, default: int) -> int:
    """The NFL season a civil date belongs to.

    Jan/Feb games (playoffs, the Super Bowl) belong to the season that started the
    previous autumn, and ``games``/``rosters_weekly``/``player_game_stats`` all key
    on that. ``nfl_props/parser.py::_nfl_season`` states the same rule and asks in
    its docstring for ONE definition; the moneyline path never used it. This is
    that definition for this path — same arithmetic, deliberately not a third copy
    with its own drift.

    Falls back to ``default`` when there is no usable date, so a contract shape
    that carries none keeps whatever the caller already had.
    """
    day = _as_date(game_date)
    if day is None:
        return int(default)
    return day.year - 1 if day.month <= 2 else day.year
