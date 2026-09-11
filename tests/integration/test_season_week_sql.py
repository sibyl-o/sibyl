"""The schedule lookup, executed against a real PostgreSQL.

The unit suite drives ``resolve_season_week`` through a ``MagicMock``, which
returns canned rows regardless of the statement. Mutation testing proved what
that hides: ``LIMIT 2`` → ``LIMIT 1``, swapping ``home_team``/``away_team`` in the
WHERE clause, and swapping the ``season``/``week`` columns in the SELECT list all
left the unit suite green while breaking the query in production. The unit suite
now asserts the statement's structure, but structure assertions are still a proxy.
This file is the real thing: the actual SQL, executed by PostgreSQL, against rows
whose timestamps make the basis question decidable.

A ``CREATE TEMP TABLE games`` shadows the real table for this session only, so
these tests never read or write production data.

The rows are chosen so a wrong statement produces a wrong answer here:

* ``DEN@KC`` kicks off 2026-09-15T00:15Z — that is **2026-09-14** in ET and
  **2026-09-15** in UTC. On the live schedule 55 of 272 games have this property.
  A statement that resolves the day in UTC, or that binds the comparand as a
  timestamp so the session zone decides, returns nothing for the ticker's date.
* ``CIN@HOU`` sits on an unambiguous afternoon, so it isolates the other rules.
"""

from __future__ import annotations

import datetime as dt
import os
from typing import Any

import pytest

from sibyl.domains.nfl.season_week import ScheduleAddress, Unresolved, resolve_season_week

pytestmark = pytest.mark.integration

psycopg2 = pytest.importorskip("psycopg2")


class _Db:
    """The two-method surface ``resolve_season_week`` uses, over a real cursor."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def fetch_all(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())


# The session zones this lane runs every case under. Panel round 4 (Kimi): a lane
# pinned to a single session zone cannot see a statement that has become
# session-DEPENDENT again, because the pinned zone is the one under which the
# defect is value-identical. The named mutant is
#
#     ((kickoff AT TIME ZONE 'America/New_York') AT TIME ZONE 'UTC')::date
#
# which mentions the right zone, keeps `kickoff::date` out of the text, and is
# accepted by `scripts/check_civil_day_basis.py` — yet hands the cast a
# `timestamptz` again, so `::date` resolves in the session. Under `UTC` it returns
# the same day as the compliant form and nothing here would notice. `Asia/Tokyo` is
# +9, so it moves the DEN@KC boundary row (2026-09-14 20:15 ET) onto the 15th and
# the exact-day assertions below fail. Session-independence is the property this
# module exists to hold; running the same cases at two sessions is what ASSERTS it
# rather than assuming it.
_SESSION_ZONES = ("UTC", "Asia/Tokyo")


@pytest.fixture(params=_SESSION_ZONES, ids=lambda z: f"session={z}")
def db(request: Any) -> Any:
    dsn = {
        "host": os.getenv("DB_HOST", "localhost"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "dbname": os.getenv("DB_NAME", "sibyl"),
        "user": os.getenv("DB_USER", "sibyl"),
        "password": os.getenv("DB_PASSWORD", ""),
        "connect_timeout": 5,
    }
    try:
        conn = psycopg2.connect(**dsn)
    except Exception as exc:  # noqa: BLE001 — an absent DB skips, it does not fail
        pytest.skip(f"no PostgreSQL for the integration lane: {type(exc).__name__}: {exc}")

    conn.autocommit = False
    with conn.cursor() as cur:
        # UTC is the deployment's real setting, and the one under which a statement
        # that leans on the session gets the ET day wrong. The second zone is what
        # keeps a statement that leans on the session from hiding BEHIND that
        # setting — see `_SESSION_ZONES`.
        cur.execute(f"SET TIME ZONE '{request.param}'")
        cur.execute(
            """
            CREATE TEMP TABLE games (
                game_id   TEXT PRIMARY KEY,
                season    INTEGER,
                week      INTEGER,
                home_team TEXT,
                away_team TEXT,
                kickoff   TIMESTAMPTZ
            ) ON COMMIT DROP
            """
        )
        cur.executemany(
            "INSERT INTO games (game_id, season, week, home_team, away_team, kickoff)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            [
                # ET 2026-09-14 20:15, i.e. UTC 2026-09-15 00:15 — the boundary case
                ("g_den_kc", 2026, 1, "KC", "DEN", "2026-09-15T00:15:00+00:00"),
                # a plain afternoon game, ET day == UTC day
                ("g_cin_hou", 2026, 2, "HOU", "CIN", "2026-09-20T17:00:00+00:00"),
                # the same pair meeting again, far outside the reschedule window
                ("g_cin_hou_2", 2026, 12, "HOU", "CIN", "2026-11-29T18:00:00+00:00"),
                # reversed orientation, for the neutral-site probe
                ("g_rev", 2026, 4, "SF", "LA", "2026-10-11T20:00:00+00:00"),
            ],
        )
    try:
        yield _Db(conn)
    finally:
        conn.rollback()
        conn.close()


class TestTheBasisSurvivesRealSql:
    def test_an_evening_game_resolves_on_its_ET_day_not_its_UTC_day(self, db):
        """The ticker says SEP14. In UTC that kickoff is the 15th."""
        got = resolve_season_week(db, home_team="KC", away_team="DEN", game_date="2026-09-14")
        assert isinstance(got, ScheduleAddress), got
        assert (got.season, got.week) == (2026, 1)
        assert got.resolved_by == "exact_day"

    def test_only_the_ET_date_hits_the_EXACT_day_query(self, db):
        """The falsifiable form, and the first version of this test was not it.

        Asserting that the UTC date resolves to NOTHING is unfalsifiable here,
        because the reschedule window is +/-3 days and would catch a one-day
        shift either way. What separates an ET statement from a UTC one is
        WHICH query answers: on an ET statement the ticker's ET date is an
        exact-day hit and the UTC date is only a window hit. A UTC statement
        inverts exactly that.
        """
        et = resolve_season_week(db, home_team="KC", away_team="DEN", game_date="2026-09-14")
        utc = resolve_season_week(db, home_team="KC", away_team="DEN", game_date="2026-09-15")
        assert isinstance(et, ScheduleAddress) and isinstance(utc, ScheduleAddress)
        assert et.resolved_by == "exact_day", "the ET date must be an exact-day hit"
        assert utc.resolved_by == "window", (
            "the UTC date resolved on the exact-day query, so the statement is "
            "resolving the kickoff in UTC rather than in America/New_York"
        )

    def test_a_tz_aware_datetime_is_reduced_on_the_same_ET_basis_as_the_statement(self, db):
        """psycopg2 would send a raw datetime as timestamptz and let the SESSION
        zone decide, so the reduction is done in Python. Panel round 2: the first
        version of this test reduced it in **UTC** and asserted a window hit,
        which put the Python half of this module one day away from the SQL half
        for exactly the evening games the SQL half exists to place — and pinned
        that as intended. This instant IS the DEN@KC kickoff; in ET it is the
        14th, the day the ticker names, so it must be an **exact-day** hit."""
        got = resolve_season_week(
            db,
            home_team="KC",
            away_team="DEN",
            game_date=dt.datetime(2026, 9, 15, 0, 15, tzinfo=dt.UTC),
        )
        assert isinstance(got, ScheduleAddress)
        assert got.resolved_by == "exact_day", (
            "the kickoff instant reduced to its UTC day (the 15th) rather than its "
            "ET day (the 14th), so only the reschedule window caught it"
        )
        assert (got.season, got.week) == (2026, 1)


class TestTheRulesHoldAgainstRealRows:
    def test_a_rescheduled_game_resolves_through_the_window(self, db):
        """One day off the real kickoff — the flex/postponement case."""
        got = resolve_season_week(db, home_team="HOU", away_team="CIN", game_date="2026-09-21")
        assert isinstance(got, ScheduleAddress)
        assert (got.season, got.week, got.resolved_by) == (2026, 2, "window")

    def test_the_second_meeting_of_a_pair_is_outside_the_window(self, db):
        """Division rivals meet twice. The window must not reach the other one."""
        got = resolve_season_week(db, home_team="HOU", away_team="CIN", game_date="2026-11-29")
        assert isinstance(got, ScheduleAddress)
        assert got.week == 12, "the window must not have pulled in the September meeting"

    def test_a_reversed_orientation_is_named_not_scored(self, db):
        got = resolve_season_week(db, home_team="LA", away_team="SF", game_date="2026-10-11")
        assert got is Unresolved.ORIENTATION_MISMATCH

    def test_identical_duplicate_rows_still_resolve(self, db):
        """The schema constrains only game_id, so a replayed ingestion leaves two
        identical rows. SELECT DISTINCT makes that one unambiguous address rather
        than a conflict that would take the book dark."""
        db.fetch_all(
            "INSERT INTO games (game_id, season, week, home_team, away_team, kickoff)"
            " VALUES ('g_cin_hou_dup', 2026, 2, 'HOU', 'CIN', '2026-09-20T17:00:00+00:00')"
            " RETURNING game_id",
            (),
        )
        got = resolve_season_week(db, home_team="HOU", away_team="CIN", game_date="2026-09-20")
        assert isinstance(got, ScheduleAddress) and got.week == 2

    def test_conflicting_rows_refuse(self, db):
        """Two rows that disagree about the week is real ambiguity, and LIMIT 2 is
        what makes the second one visible."""
        db.fetch_all(
            "INSERT INTO games (game_id, season, week, home_team, away_team, kickoff)"
            " VALUES ('g_conflict', 2026, 3, 'HOU', 'CIN', '2026-09-20T21:00:00+00:00')"
            " RETURNING game_id",
            (),
        )
        got = resolve_season_week(db, home_team="HOU", away_team="CIN", game_date="2026-09-20")
        assert got is Unresolved.AMBIGUOUS

    def test_the_ticker_spelling_is_translated_and_the_schedule_spelling_returned(self, db):
        """LAR is the ticker's Rams; the schedule holds LA, and the trainer
        extracted on LA."""
        got = resolve_season_week(db, home_team="SF", away_team="LA", game_date="2026-10-11")
        assert isinstance(got, ScheduleAddress)
        assert got.home_team == "SF" and got.away_team == "LA"
        by_ticker = resolve_season_week(db, home_team="SF", away_team="LAR", game_date="2026-10-11")
        assert isinstance(by_ticker, ScheduleAddress), "LAR must map to LA before the query"
        assert by_ticker.away_team == "LA"
