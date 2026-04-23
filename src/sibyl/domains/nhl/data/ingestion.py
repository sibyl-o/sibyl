"""NHL data ingestion pipeline.

Orchestrates fetching from the NHL Stats API and bulk-inserting into
PostgreSQL. Uses the delete-season-then-insert pattern for idempotent
reloads: each call to ``ingest_season`` first deletes all rows for
that season from each table, then re-inserts from the API.

Usage:
    from sibyl.domains.nhl.data.ingestion import NHLIngestion

    ingestion = NHLIngestion(db=nhl_database)
    counts = ingestion.ingest_season(2026)
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from sibyl.domains.nhl.data.fetcher import TEAM_MAP, NHLFetcher
from sibyl.domains.nhl.db import NHLDatabase

logger = logging.getLogger(__name__)


class NHLIngestion:
    """Orchestrates NHL data ingestion from API to PostgreSQL.

    Args:
        db: An open ``NHLDatabase`` instance.
        fetcher: Optional ``NHLFetcher``. One is created automatically
            if not supplied.
    """

    def __init__(
        self,
        db: NHLDatabase,
        fetcher: NHLFetcher | None = None,
    ) -> None:
        self._db = db
        self._fetcher = fetcher or NHLFetcher()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def ingest_season(self, season: int) -> dict[str, int]:
        """Ingest all data for a season.

        Steps (in order):
            1. nhl_games — schedule + scores (iterate dates Oct-June)
            2. nhl_standings — current standings snapshot
            3. nhl_rosters — all 32 team rosters
            4. nhl_goalie_stats — per-team goalie aggregates
            5. nhl_skater_stats — per-team skater aggregates

        Args:
            season: Season end year (e.g. 2026 for the 2025-2026 season).

        Returns:
            Dict mapping table_name -> rows inserted.
        """
        counts: dict[str, int] = {}

        counts["nhl_games"] = self._ingest_games(season)
        counts["nhl_standings"] = self._ingest_standings(season)
        counts["nhl_rosters"] = self._ingest_rosters(season)
        counts["nhl_goalie_stats"] = self._ingest_goalie_stats(season)
        counts["nhl_skater_stats"] = self._ingest_skater_stats(season)

        logger.info(
            "Season %d ingestion complete: %s",
            season,
            ", ".join(f"{t}={n}" for t, n in counts.items()),
        )
        return counts

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    _ALLOWED_TABLES = frozenset(
        {
            "nhl_games",
            "nhl_standings",
            "nhl_rosters",
            "nhl_goalie_stats",
            "nhl_skater_stats",
        }
    )

    def _delete_season(self, table: str, season: int) -> None:
        """Delete all rows for *season* from *table* (idempotent reload).

        Raises:
            ValueError: If *table* is not in the whitelist.
        """
        if table not in self._ALLOWED_TABLES:
            raise ValueError(f"Table {table!r} not in allowed list: {sorted(self._ALLOWED_TABLES)}")
        self._db.execute(f"DELETE FROM {table} WHERE season = %s", (season,))
        logger.debug("Deleted season %d from %s", season, table)

    # ------------------------------------------------------------------
    # Per-table ingest methods
    # ------------------------------------------------------------------

    def _ingest_games(self, season: int) -> int:
        """Fetch and insert game schedule and final scores.

        Iterates dates from Oct 1 (season-1) to June 30 (season),
        calling ``NHLFetcher.fetch_schedule_by_date`` for each.
        Deduplicates by ``game_id``.

        On conflict (same ``game_id``) the scores, state, and shots
        are updated so it is safe to re-run after games complete.
        """
        start = date(season - 1, 10, 1)
        end = date(season, 6, 30)
        all_games: dict[int, dict[str, Any]] = {}
        current = start

        while current <= end:
            try:
                day_games = self._fetcher.fetch_schedule_by_date(current.strftime("%Y-%m-%d"))
                for g in day_games:
                    gid = g.get("game_id")
                    if gid:
                        all_games[gid] = g
            except Exception as exc:
                logger.debug("No games or error for %s: %s", current, exc)
            current += timedelta(days=1)

        games = list(all_games.values())
        if not games:
            logger.info("No games returned for season %d", season)
            return 0

        self._delete_season("nhl_games", season)

        query = """
            INSERT INTO nhl_games (
                game_id, season, game_date, home_team, away_team,
                home_score, away_score, venue, game_type, game_state,
                period, home_starter_id, away_starter_id,
                home_shots, away_shots
            ) VALUES (
                %(game_id)s, %(season)s, %(game_date)s, %(home_team)s,
                %(away_team)s, %(home_score)s, %(away_score)s, %(venue)s,
                %(game_type)s, %(game_state)s, %(period)s,
                %(home_starter_id)s, %(away_starter_id)s,
                %(home_shots)s, %(away_shots)s
            )
            ON CONFLICT (game_id) DO UPDATE SET
                home_score  = EXCLUDED.home_score,
                away_score  = EXCLUDED.away_score,
                game_state  = EXCLUDED.game_state,
                period      = EXCLUDED.period,
                home_shots  = EXCLUDED.home_shots,
                away_shots  = EXCLUDED.away_shots
        """
        self._db.execute_many_dicts(query, games)
        logger.info("Inserted %d games for season %d", len(games), season)
        return len(games)

    def _ingest_standings(self, season: int) -> int:
        """Fetch and insert standings snapshot.

        For past seasons, fetches end-of-regular-season standings (April 15).
        For the current season, fetches today's standings.

        History retention: pre-2026-04-23 this called `_delete_season` which
        wiped ALL prior snapshots before inserting the new one — so daily
        runs left only today's data, losing the standings trajectory needed
        for backtests. Now only deletes the SAME-DAY (season, as_of_date)
        rows before re-inserting; prior days' snapshots accumulate. The
        composite PK on (season, team, as_of_date) still prevents dupes
        within a day, and the ON CONFLICT clause below makes re-runs
        within a day idempotent (second-to-last snapshot wins).
        """
        today = date.today()
        season_end = date(season, 4, 15)
        as_of = season_end if season_end < today else None
        standings = self._fetcher.fetch_standings(season, as_of=as_of)
        if not standings:
            logger.info("No standings returned for season %d", season)
            return 0

        # Narrower delete: only wipe same (season, as_of_date) rows. This
        # preserves every prior day's snapshot so standings trajectory
        # can be backtested. The `as_of_date` on the fetched rows all
        # share the same value (the fetcher's snapshot timestamp).
        snapshot_date = standings[0].get("as_of_date") if standings else None
        if snapshot_date is not None:
            self._db.execute(
                "DELETE FROM nhl_standings WHERE season = %s AND as_of_date = %s",
                (season, snapshot_date),
            )

        query = """
            INSERT INTO nhl_standings (
                season, team, as_of_date, wins, losses, ot_losses,
                points, goal_diff, division, conference,
                games_played, regulation_wins
            ) VALUES (
                %(season)s, %(team)s, %(as_of_date)s, %(wins)s,
                %(losses)s, %(ot_losses)s, %(points)s, %(goal_diff)s,
                %(division)s, %(conference)s, %(games_played)s,
                %(regulation_wins)s
            )
            ON CONFLICT (season, team, as_of_date) DO NOTHING
        """
        self._db.execute_many_dicts(query, standings)
        logger.info("Inserted %d standings rows for season %d", len(standings), season)
        return len(standings)

    def _ingest_rosters(self, season: int) -> int:
        """Fetch and insert rosters for all 32 NHL teams."""
        all_players: list[dict[str, Any]] = []
        for team in TEAM_MAP:
            try:
                players = self._fetcher.fetch_roster(team, season)
                all_players.extend(players)
            except Exception as exc:
                logger.warning("Failed to fetch roster for %s: %s", team, exc)

        if not all_players:
            logger.info("No roster data returned for season %d", season)
            return 0

        self._delete_season("nhl_rosters", season)

        query = """
            INSERT INTO nhl_rosters (
                season, team, player_id, full_name, position,
                shoots_catches, jersey_number, status
            ) VALUES (
                %(season)s, %(team)s, %(player_id)s, %(full_name)s,
                %(position)s, %(shoots_catches)s, %(jersey_number)s,
                %(status)s
            )
            ON CONFLICT (season, team, player_id) DO NOTHING
        """
        self._db.execute_many_dicts(query, all_players)
        logger.info(
            "Inserted %d roster entries for season %d",
            len(all_players),
            season,
        )
        return len(all_players)

    def _ingest_goalie_stats(self, season: int) -> int:
        """Fetch and insert goalie stats for all 32 NHL teams."""
        all_rows: list[dict[str, Any]] = []
        for team in TEAM_MAP:
            try:
                rows = self._fetcher.fetch_goalie_stats(team, season)
                all_rows.extend(rows)
            except Exception as exc:
                logger.warning("Goalie stats fetch failed for %s: %s", team, exc)

        if not all_rows:
            logger.info("No goalie stats returned for season %d", season)
            return 0

        self._delete_season("nhl_goalie_stats", season)

        query = """
            INSERT INTO nhl_goalie_stats (
                season, player_id, team, games_played, games_started,
                wins, losses, ot_losses, save_pct, gaa, shutouts,
                saves, shots_against, goals_against, toi
            ) VALUES (
                %(season)s, %(player_id)s, %(team)s, %(games_played)s,
                %(games_started)s, %(wins)s, %(losses)s, %(ot_losses)s,
                %(save_pct)s, %(gaa)s, %(shutouts)s, %(saves)s,
                %(shots_against)s, %(goals_against)s, %(toi)s
            )
            ON CONFLICT (season, player_id) DO NOTHING
        """
        self._db.execute_many_dicts(query, all_rows)
        logger.info(
            "Inserted %d goalie stat rows for season %d",
            len(all_rows),
            season,
        )
        return len(all_rows)

    def _ingest_skater_stats(self, season: int) -> int:
        """Fetch and insert skater stats for all 32 NHL teams."""
        all_rows: list[dict[str, Any]] = []
        for team in TEAM_MAP:
            try:
                rows = self._fetcher.fetch_skater_stats(team, season)
                all_rows.extend(rows)
            except Exception as exc:
                logger.warning("Skater stats fetch failed for %s: %s", team, exc)

        if not all_rows:
            logger.info("No skater stats returned for season %d", season)
            return 0

        self._delete_season("nhl_skater_stats", season)

        query = """
            INSERT INTO nhl_skater_stats (
                season, player_id, team, games_played, goals, assists,
                points, plus_minus, pim, shots, shooting_pct,
                toi_per_game, pp_goals, sh_goals
            ) VALUES (
                %(season)s, %(player_id)s, %(team)s, %(games_played)s,
                %(goals)s, %(assists)s, %(points)s, %(plus_minus)s,
                %(pim)s, %(shots)s, %(shooting_pct)s, %(toi_per_game)s,
                %(pp_goals)s, %(sh_goals)s
            )
            ON CONFLICT (season, player_id) DO NOTHING
        """
        self._db.execute_many_dicts(query, all_rows)
        logger.info(
            "Inserted %d skater stat rows for season %d",
            len(all_rows),
            season,
        )
        return len(all_rows)
