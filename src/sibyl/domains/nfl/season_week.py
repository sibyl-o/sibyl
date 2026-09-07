"""Resolve the ``(season, week)`` address of a game from its civil date.

Kalshi addresses an NFL game by a **civil date** — ``KXNFLGAME-26SEP20CINHOU-CIN``
is the game played on 2026-09-20. Every one of the NFL plugin's 434 features is
addressed by ``(season, week)``. Something has to bridge the two, and until this
module the bridge was the literal ``1`` in ``week or 1``.

Two defects collapse into one lookup here, because both are the same mistake —
deriving a schedule fact from the ticker's own text instead of from the schedule:

* **Week.** Nothing sets a live week (no caller of ``set_week``/``set_context``
  outside ``backtest.py``; ``configs/paper_nfl.toml`` sets only ``enabled`` and
  ``model_dir``), so ``week or 1`` fired on every live prediction. The Elo
  point-in-time cut is ``season = %s AND week < %s``, so week 1 selects **zero**
  current-season games and every rating is frozen at the prior season's end.
* **Season.** ``parser.py`` sets ``season`` to the CALENDAR year, and
  ``_MONTH_MAP`` includes JAN/FEB. A January playoff game therefore claims a
  season one greater than the one ``games`` keys it under.
  ``nfl_props/parser.py::_nfl_season`` already encodes the correct rule and its
  docstring asks for ONE definition; the moneyline parser never used it. Rather
  than add a second arithmetic copy, this module reads both fields off the row
  that ``games`` already holds, which is authoritative for both.

The basis matters and is asserted by test: ``games.kickoff`` is ``TIMESTAMPTZ``,
and a 20:20 ET kickoff is the **next** day in UTC. Taking ``kickoff::date`` would
file every Sunday-night and Monday-night game under the following day and miss
its own slate. The conversion must happen before the cast —
``(kickoff AT TIME ZONE 'America/New_York')::date`` — never after it, because
casting first has already discarded the instant.

Returns ``None`` for "the schedule cannot place this game", which callers must
treat as a refusal rather than a default. That is the same rule the model already
applies to a missing opponent, and for the same reason: an unscoreable contract
answered confidently is how 6,265 opponent-less season-futures predictions were
minted into the alpha ledger on 2026-07-07/08.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.nfl.teams import team_for_db

logger = logging.getLogger(__name__)

# The ET civil day of the kickoff, not the UTC one. The zone conversion precedes
# the cast; reversing them resolves the day in the session timezone instead.
_SEASON_WEEK_SQL = """
    SELECT season, week
    FROM games
    WHERE home_team = %s
      AND away_team = %s
      AND (kickoff AT TIME ZONE 'America/New_York')::date = %s::date
    LIMIT 2
"""


def resolve_season_week(
    db: Any,
    *,
    home_team: str,
    away_team: str,
    game_date: str | None,
) -> tuple[int, int] | None:
    """``(season, week)`` for the game these teams play on this ET civil date.

    ``None`` means the schedule cannot answer, and the caller must refuse rather
    than guess. Every branch that returns ``None`` is a case where a default
    would be a fabricated address:

    * no database handle, or no ``game_date`` on the contract;
    * no row — the game is not on the ingested schedule;
    * two rows — the schedule cannot identify which game this is, so taking the
      first would be a guess wearing a lookup's clothes.

    Never raises: a schedule lookup that fails must not take down a trading
    cycle, and a swallowed error still returns ``None``, which refuses.
    """
    if db is None or not home_team or not away_team or not game_date:
        return None

    # Kalshi and nflverse disagree on three abbreviations — LAR/LA, JAC/JAX,
    # WSH/WAS — and `teams.py` exists to reconcile exactly that. Verified against
    # the live table: `games` holds LA, JAX and WAS, while the tickers the book
    # traded on 2026-09-07 carry LAR and JAC. Joining on the raw ticker code
    # would return zero rows for those franchises, and since no row means refuse,
    # the effect would be a silently dark Rams/Jaguars/Commanders book — trading
    # one defect for a quieter one.
    home_db = team_for_db(home_team)
    away_db = team_for_db(away_team)

    try:
        rows = db.fetch_all(_SEASON_WEEK_SQL, (home_db, away_db, game_date))
    except Exception:
        logger.exception(
            "season/week lookup failed for %s@%s on %s", away_team, home_team, game_date
        )
        return None

    rows = list(rows or [])
    if len(rows) != 1:
        logger.warning(
            "schedule cannot place %s@%s on %s (%d matching rows) — refusing to score",
            away_team,
            home_team,
            game_date,
            len(rows),
        )
        return None

    season, week = rows[0][0], rows[0][1]
    if season is None or week is None:
        return None
    return int(season), int(week)
