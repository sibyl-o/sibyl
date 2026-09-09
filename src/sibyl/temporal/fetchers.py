"""The impure half of `event_coverage`: where each domain's schedule actually lives.

`EventCoverageProvider` is pure and takes a ``fetch(domain, as_of) ->
ScheduleWindow``. This module supplies the real ones:

* **nhl / mlb / nfl** — the schedule tables Sibyl already ingests
  (`nhl_games`, `mlb_games`, `games`). Measured 2026-09-07 they carry 1,336 /
  277 / 272 FUTURE rows, to 2027-04-11 / 2026-09-27 / 2027-01-10. No hand-
  maintained calendar and no network call: the monitoring path reads the same
  Postgres the books already depend on.
* **economics** — the FOMC/CPI/jobs/GDP release tables in
  `domains/shared/calendar.py` (all four extend into late 2027).

BASIS. A late-evening ET game — 20:00 EDT or 19:00 EST and later — is already
the NEXT civil day in UTC (19:00 EDT is 23:00 UTC the same date; the offset is
4 h in summer, 5 h in winter). Every timestamptz column is converted with
``AT TIME ZONE 'America/New_York'`` BEFORE taking the date, so "the day a game
is scheduled" means the day the book, the venue and the operator all mean.
Doing ``::date`` on the raw UTC stamp would put every late game on tomorrow —
the exact class of basis defect this week's timezone sweep was about.
`mlb_games.game_date` is already a civil date.

HORIZON. ``ScheduleWindow.horizon`` is the last day the source knows ABOUT AT
ALL — ``max()`` over the whole table, not the query window — because that is
the forward-coverage evidence the provider's QUIET rule requires. For
economics it is the EARLIEST last-date across the four series: once any one
table is blind, coverage is partially exhausted, and UNKNOWN is the honest
reading even though three of four still know the future.

Every fetcher may raise (a DB outage is a real event). The provider turns that
into an UNKNOWN reading; nothing here catches, so the exception's type reaches
the reason string intact.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from sibyl.temporal.event_coverage import FetchFn, ScheduleWindow


class _DbLike(Protocol):
    def fetch_all_dicts(self, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]: ...


#: NHL `game_type` values that count as scheduled activity. `PR` (preseason,
#: 392 rows in the table) is INCLUDED — panel review (PR #2145, 6 of 6 legs)
#: reversed the first draft's exclusion, and the severity model says why:
#:
#:   exclude PR, Kalshi lists it, book prices it  -> QUIET-with-rows = FALSE_QUIET,
#:                                                   the STOP direction; and in the
#:                                                   live loop the empty-cycle
#:                                                   warning on a dead book would
#:                                                   read "expected: quiet"
#:   include PR, Kalshi does not list it          -> ACTIVE-with-zero-rows = FALSE_DEAD,
#:                                                   reported, never gates
#:
#: Every default in this layer must err toward FALSE_DEAD. "Pending evidence"
#: is not evidence, and the first preseason puck drops in ~3 weeks. Narrow to
#: ("R", "P") only after a replay over listed Kalshi contracts shows preseason
#: is not listed.
NHL_GAME_TYPES: tuple[str, ...] = ("PR", "R", "P")

#: NFL `game_type` values in `games`: REG, WC, DIV, CON, SB — all real games.
NFL_GAME_TYPES: tuple[str, ...] = ("REG", "WC", "DIV", "CON", "SB")

#: Civil days loaded into ``event_days`` around ``as_of``. The provider's ACTIVE
#: test looks AHEAD by `event_coverage.ACTIVE_LOOKAHEAD_DAYS` (a book prices its
#: slate before the event), so the forward reach must exceed that or the slate
#: is invisible and every pre-event day reads QUIET — the replay-1 defect. Two
#: days back covers the ET/UTC edge for events already under way.
_EVENT_WINDOW_BACK = 2
_EVENT_WINDOW_FWD = 16  # >= ACTIVE_LOOKAHEAD_DAYS (14) + ET/UTC slack

_ET_DATE = "({col} AT TIME ZONE 'America/New_York')::date"


def _utc_bounds(as_of: date) -> tuple[datetime, datetime]:
    """A UTC [start, end) that safely contains every ET instant in the window."""
    start = datetime.combine(as_of - timedelta(days=_EVENT_WINDOW_BACK), datetime.min.time(), UTC)
    end = datetime.combine(as_of + timedelta(days=_EVENT_WINDOW_FWD + 1), datetime.min.time(), UTC)
    return start, end


def _tz_table_fetch(
    db: _DbLike, *, table: str, ts_col: str, type_col: str | None, types: tuple[str, ...]
) -> FetchFn:
    """Fetcher for a table keyed on a timestamptz column (NHL, NFL)."""
    day = _ET_DATE.format(col=ts_col)
    type_clause = f" AND {type_col} = ANY(%s)" if type_col else ""

    def fetch(domain: str, as_of: date) -> ScheduleWindow:
        start, end = _utc_bounds(as_of)
        params_days: list[Any] = [start, end] + ([list(types)] if type_col else [])
        days = db.fetch_all_dicts(
            f"SELECT DISTINCT {day} AS d FROM {table} "
            f"WHERE {ts_col} >= %s AND {ts_col} < %s{type_clause}",
            params_days,
        )
        params_h: list[Any] = [list(types)] if type_col else []
        horizon = db.fetch_all_dicts(
            f"SELECT max({day}) AS h FROM {table}"
            + (f" WHERE {type_col} = ANY(%s)" if type_col else ""),
            params_h,
        )
        h = horizon[0]["h"] if horizon else None
        return ScheduleWindow(
            event_days=frozenset(r["d"] for r in days if r.get("d") is not None),
            horizon=h,
            source=table,
        )

    return fetch


def _date_table_fetch(db: _DbLike, *, table: str, date_col: str) -> FetchFn:
    """Fetcher for a table keyed on a civil-date column (MLB)."""

    def fetch(domain: str, as_of: date) -> ScheduleWindow:
        lo = as_of - timedelta(days=_EVENT_WINDOW_BACK)
        hi = as_of + timedelta(days=_EVENT_WINDOW_FWD)
        days = db.fetch_all_dicts(
            f"SELECT DISTINCT {date_col} AS d FROM {table} WHERE {date_col} BETWEEN %s AND %s",
            [lo, hi],
        )
        horizon = db.fetch_all_dicts(f"SELECT max({date_col}) AS h FROM {table}", [])
        h = horizon[0]["h"] if horizon else None
        return ScheduleWindow(
            event_days=frozenset(r["d"] for r in days if r.get("d") is not None),
            horizon=h,
            source=table,
        )

    return fetch


def calendar_schedule_fetch() -> FetchFn:
    """Economics: the four scheduled-release tables in `domains/shared/calendar`.

    Releases are 08:30/14:00 ET, so the UTC date and the ET date agree; ``.date()``
    on the stored UTC datetime is the civil release day either way.
    """
    from sibyl.domains.shared.calendar import CPI_DATES, FOMC_DATES, GDP_DATES, JOBS_DATES

    series = {"fomc": FOMC_DATES, "cpi": CPI_DATES, "jobs": JOBS_DATES, "gdp": GDP_DATES}

    def fetch(domain: str, as_of: date) -> ScheduleWindow:
        all_days: set[date] = set()
        last_per_series: list[date] = []
        for dates in series.values():
            if not dates:
                continue
            all_days.update(d.date() for d in dates)
            last_per_series.append(max(d.date() for d in dates))
        horizon = min(last_per_series) if len(last_per_series) == len(series) else None
        return ScheduleWindow(
            event_days=frozenset(all_days),
            horizon=horizon,
            source="shared.calendar(fomc,cpi,jobs,gdp)",
        )

    return fetch


def default_fetch(db: _DbLike) -> FetchFn:
    """Dispatch to the right source per domain. Unknown domains raise ``KeyError``
    — the provider renders that as an UNKNOWN reading naming the domain."""
    per_domain: dict[str, FetchFn] = {
        "nhl": _tz_table_fetch(
            db,
            table="nhl_games",
            ts_col="game_start_utc",
            type_col="game_type",
            types=NHL_GAME_TYPES,
        ),
        "nfl": _tz_table_fetch(
            db, table="games", ts_col="kickoff", type_col="game_type", types=NFL_GAME_TYPES
        ),
        "mlb": _date_table_fetch(db, table="mlb_games", date_col="game_date"),
        # economics is NO_SOURCE_YET (declared UNKNOWN: its contracts are
        # listed continuously and releases only SETTLE them, so a release
        # calendar answers print_schedule's question, not this one). The
        # provider returns before it would fetch, so a dispatch entry here
        # would be dead code that LOOKS like the replay-1 model.
        # `calendar_schedule_fetch` stays exported for a phase-2
        # print_schedule clock.
    }

    def fetch(domain: str, as_of: date) -> ScheduleWindow:
        return per_domain[domain](domain, as_of)

    return fetch


__all__ = [
    "NFL_GAME_TYPES",
    "NHL_GAME_TYPES",
    "calendar_schedule_fetch",
    "default_fetch",
]
