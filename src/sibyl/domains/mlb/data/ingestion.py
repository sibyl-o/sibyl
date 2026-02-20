"""MLB data ingestion pipeline.

Orchestrates fetching from MLB Stats API + optional Statcast data,
transforms into DataFrame format, and bulk-inserts into PostgreSQL.

Uses the delete-season-then-insert pattern for idempotent reloads:
each call to ``ingest_season`` first deletes all rows for that season
from each table, then re-inserts from the API.  Re-running the same
season is therefore safe and produces identical results.

Usage:
    from sibyl.domains.mlb.data.ingestion import MLBIngestion

    ingestion = MLBIngestion(db=mlb_database)
    counts = ingestion.ingest_season(2025)
    # {'mlb_games': 2430, 'mlb_standings': 30, 'mlb_rosters': 1200,
    #  'mlb_batting_stats': 0, 'mlb_pitching_stats': 0}

    counts = ingestion.ingest_season(2025, include_statcast=True)
    # same as above but also populates mlb_batting_stats + mlb_pitching_stats
    # via pybaseball (requires: pip install sibyl[mlb])
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.mlb.data.fetcher import TEAM_MAP, MLBFetcher
from sibyl.domains.mlb.db import MLBDatabase

logger = logging.getLogger(__name__)


class MLBIngestion:
    """Orchestrates MLB data ingestion from API to PostgreSQL.

    Args:
        db: An open ``MLBDatabase`` instance.
        fetcher: Optional ``MLBFetcher``.  One is created automatically
            if not supplied.
    """

    def __init__(
        self,
        db: MLBDatabase,
        fetcher: MLBFetcher | None = None,
    ) -> None:
        self._db = db
        self._fetcher = fetcher or MLBFetcher()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def ingest_season(
        self,
        season: int,
        *,
        include_statcast: bool = False,
    ) -> dict[str, int]:
        """Ingest all data for a season.

        Runs each ingestion step in order.  Each step deletes existing
        rows for the season before inserting fresh data so the method is
        idempotent.

        Args:
            season: MLB season year (e.g. 2025).
            include_statcast: When ``True``, also ingest advanced
                batting and pitching stats via pybaseball/FanGraphs.
                Requires the optional ``pybaseball`` dependency.

        Returns:
            A dict mapping table name → number of rows inserted.
        """
        counts: dict[str, int] = {}

        counts["mlb_games"] = self._ingest_games(season)
        counts["mlb_standings"] = self._ingest_standings(season)
        counts["mlb_rosters"] = self._ingest_rosters(season)
        counts["mlb_batting_stats"] = self._ingest_batting_stats(season)
        counts["mlb_pitching_stats"] = self._ingest_pitching_stats(season)

        if include_statcast:
            try:
                counts["mlb_statcast"] = self._ingest_statcast(season)
            except ImportError:
                logger.warning(
                    "pybaseball not installed — skipping Statcast ingestion. "
                    "Install with: pip install 'sibyl[mlb]'"
                )
                counts["mlb_statcast"] = 0

        logger.info(
            "Season %d ingestion complete: %s",
            season,
            ", ".join(f"{t}={n}" for t, n in counts.items()),
        )
        return counts

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _delete_season(self, table: str, season: int) -> None:
        """Delete all rows for *season* from *table* (idempotent reload).

        Args:
            table: Table name (hardcoded caller string — not user input).
            season: Season year to delete.
        """
        self._db.execute(f"DELETE FROM {table} WHERE season = %s", (season,))
        logger.debug("Deleted season %d from %s", season, table)

    # ------------------------------------------------------------------
    # Per-table ingest methods
    # ------------------------------------------------------------------

    def _ingest_games(self, season: int) -> int:
        """Fetch and insert game schedule and final scores.

        Calls ``MLBFetcher.fetch_schedule`` and bulk-inserts the
        resulting rows into ``mlb_games``.  Completed games include
        scores; future games have ``NULL`` scores.

        On conflict (same ``game_id``) the scores and status are
        updated — this lets you safely re-run after games are played.

        Args:
            season: MLB season year.

        Returns:
            Number of rows inserted.
        """
        games = self._fetcher.fetch_schedule(season)
        if not games:
            logger.info("No games returned for season %d", season)
            return 0

        self._delete_season("mlb_games", season)

        query = """
            INSERT INTO mlb_games (
                game_id, season, game_date, home_team, away_team,
                home_score, away_score, venue, day_night,
                home_starter_id, away_starter_id, doubleheader,
                game_number, status, series_game_number, series_length
            ) VALUES (
                %(game_id)s, %(season)s, %(game_date)s, %(home_team)s, %(away_team)s,
                %(home_score)s, %(away_score)s, %(venue)s, %(day_night)s,
                %(home_starter_id)s, %(away_starter_id)s, %(doubleheader)s,
                %(game_number)s, %(status)s, %(series_game_number)s, %(series_length)s
            )
            ON CONFLICT (game_id) DO UPDATE SET
                home_score = EXCLUDED.home_score,
                away_score = EXCLUDED.away_score,
                status     = EXCLUDED.status
        """
        self._db.execute_many_dicts(query, games)
        logger.info("Inserted %d games for season %d", len(games), season)
        return len(games)

    def _ingest_standings(self, season: int) -> int:
        """Fetch and insert end-of-season standings snapshot.

        Calls ``MLBFetcher.fetch_standings`` (no ``as_of`` — defaults to
        today, giving the current standings) and bulk-inserts into
        ``mlb_standings``.

        Args:
            season: MLB season year.

        Returns:
            Number of rows inserted.
        """
        standings = self._fetcher.fetch_standings(season)
        if not standings:
            logger.info("No standings returned for season %d", season)
            return 0

        self._delete_season("mlb_standings", season)

        query = """
            INSERT INTO mlb_standings (
                season, team, as_of_date, wins, losses, run_diff,
                division, league, games_back
            ) VALUES (
                %(season)s, %(team)s, %(as_of_date)s, %(wins)s, %(losses)s,
                %(run_diff)s, %(division)s, %(league)s, %(games_back)s
            )
            ON CONFLICT (season, team, as_of_date) DO NOTHING
        """
        self._db.execute_many_dicts(query, standings)
        logger.info("Inserted %d standings rows for season %d", len(standings), season)
        return len(standings)

    def _ingest_rosters(self, season: int) -> int:
        """Fetch and insert 40-man rosters for all 30 MLB teams.

        Iterates over every team in ``TEAM_MAP``, calling
        ``MLBFetcher.fetch_roster`` for each.  Failures for individual
        teams are logged and skipped so a single bad response does not
        abort the entire run.

        Args:
            season: MLB season year.

        Returns:
            Total number of roster rows inserted across all 30 teams.
        """
        all_rosters: list[dict[str, Any]] = []
        for team_id, abbrev in TEAM_MAP.items():
            try:
                roster = self._fetcher.fetch_roster(team_id, season)
                all_rosters.extend(roster)
            except Exception as exc:
                logger.warning(
                    "Failed to fetch roster for %s (team_id=%d): %s",
                    abbrev,
                    team_id,
                    exc,
                )

        if not all_rosters:
            logger.info("No roster data returned for season %d", season)
            return 0

        self._delete_season("mlb_rosters", season)

        query = """
            INSERT INTO mlb_rosters (
                season, team, player_id, full_name, position, bats, throws, status
            ) VALUES (
                %(season)s, %(team)s, %(player_id)s, %(full_name)s,
                %(position)s, %(bats)s, %(throws)s, %(status)s
            )
            ON CONFLICT (season, team, player_id) DO NOTHING
        """
        self._db.execute_many_dicts(query, all_rosters)
        logger.info("Inserted %d roster entries for season %d", len(all_rosters), season)
        return len(all_rosters)

    def _ingest_batting_stats(self, season: int) -> int:
        """Stub: batting stats are ingested via pybaseball in _ingest_statcast.

        Standard season-level batting stats (AVG/OBP/SLG/OPS etc.) are
        available through the MLB Stats API on a per-player basis, but
        fetching them for every roster player requires hundreds of HTTP
        calls.  The preferred path is ``_ingest_statcast`` which uses
        pybaseball's bulk FanGraphs download.

        Args:
            season: MLB season year (unused in stub).

        Returns:
            Always 0 — no rows inserted by this stub.
        """
        logger.debug(
            "Batting stats bulk ingestion deferred to pybaseball (_ingest_statcast). "
            "Pass include_statcast=True to ingest_season() to populate mlb_batting_stats."
        )
        return 0

    def _ingest_pitching_stats(self, season: int) -> int:
        """Stub: pitching stats are ingested via pybaseball in _ingest_statcast.

        See ``_ingest_batting_stats`` for rationale.

        Args:
            season: MLB season year (unused in stub).

        Returns:
            Always 0 — no rows inserted by this stub.
        """
        logger.debug(
            "Pitching stats bulk ingestion deferred to pybaseball (_ingest_statcast). "
            "Pass include_statcast=True to ingest_season() to populate mlb_pitching_stats."
        )
        return 0

    def _ingest_statcast(self, season: int) -> int:
        """Fetch and insert advanced batting + pitching stats via pybaseball.

        Downloads the FanGraphs season leaderboards using
        ``StatcastFetcher.fetch_batting_advanced`` and
        ``StatcastFetcher.fetch_pitching_advanced``, maps the FanGraphs
        column names to the ``mlb_batting_stats`` / ``mlb_pitching_stats``
        schema, and bulk-inserts the rows.

        Args:
            season: MLB season year.

        Returns:
            Total number of rows inserted (batting + pitching combined).

        Raises:
            ImportError: If pybaseball is not installed.  The caller
                (``ingest_season``) catches this and logs a warning.
        """
        from sibyl.domains.mlb.data.statcast import StatcastFetcher  # deferred

        sc = StatcastFetcher()
        total = 0

        # ---- Batting ----
        batting_df = sc.fetch_batting_advanced(season)
        if batting_df is not None and len(batting_df) > 0:
            batting_rows = self._transform_batting(batting_df, season)
            if batting_rows:
                self._delete_season("mlb_batting_stats", season)
                query = """
                    INSERT INTO mlb_batting_stats (
                        season, player_id, team, games, pa, ab, hits,
                        doubles, triples, hr, rbi, bb, so, sb,
                        avg, obp, slg, ops
                    ) VALUES (
                        %(season)s, %(player_id)s, %(team)s, %(games)s,
                        %(pa)s, %(ab)s, %(hits)s, %(doubles)s, %(triples)s,
                        %(hr)s, %(rbi)s, %(bb)s, %(so)s, %(sb)s,
                        %(avg)s, %(obp)s, %(slg)s, %(ops)s
                    )
                    ON CONFLICT (season, player_id) DO NOTHING
                """
                self._db.execute_many_dicts(query, batting_rows)
                logger.info(
                    "Inserted %d batting stats for season %d", len(batting_rows), season
                )
                total += len(batting_rows)

        # ---- Pitching ----
        pitching_df = sc.fetch_pitching_advanced(season)
        if pitching_df is not None and len(pitching_df) > 0:
            pitching_rows = self._transform_pitching(pitching_df, season)
            if pitching_rows:
                self._delete_season("mlb_pitching_stats", season)
                query = """
                    INSERT INTO mlb_pitching_stats (
                        season, player_id, team, games, gs, ip,
                        wins, losses, era, whip, k9, bb9, hr9, fip
                    ) VALUES (
                        %(season)s, %(player_id)s, %(team)s, %(games)s,
                        %(gs)s, %(ip)s, %(wins)s, %(losses)s,
                        %(era)s, %(whip)s, %(k9)s, %(bb9)s, %(hr9)s, %(fip)s
                    )
                    ON CONFLICT (season, player_id) DO NOTHING
                """
                self._db.execute_many_dicts(query, pitching_rows)
                logger.info(
                    "Inserted %d pitching stats for season %d", len(pitching_rows), season
                )
                total += len(pitching_rows)

        return total

    # ------------------------------------------------------------------
    # FanGraphs column name → schema mapping helpers
    # ------------------------------------------------------------------

    # FanGraphs batting leaderboard column → mlb_batting_stats column.
    # Source: pybaseball batting_stats() returns FanGraphs column names.
    _BATTING_COL_MAP: dict[str, str] = {
        "IDfg": "player_id",
        "Team": "team",
        "G": "games",
        "PA": "pa",
        "AB": "ab",
        "H": "hits",
        "2B": "doubles",
        "3B": "triples",
        "HR": "hr",
        "RBI": "rbi",
        "BB": "bb",
        "SO": "so",
        "SB": "sb",
        "AVG": "avg",
        "OBP": "obp",
        "SLG": "slg",
        "OPS": "ops",
    }

    # FanGraphs pitching leaderboard column → mlb_pitching_stats column.
    _PITCHING_COL_MAP: dict[str, str] = {
        "IDfg": "player_id",
        "Team": "team",
        "G": "games",
        "GS": "gs",
        "IP": "ip",
        "W": "wins",
        "L": "losses",
        "ERA": "era",
        "WHIP": "whip",
        "K/9": "k9",
        "BB/9": "bb9",
        "HR/9": "hr9",
        "FIP": "fip",
    }

    def _transform_batting(
        self, df: Any, season: int
    ) -> list[dict[str, Any]]:
        """Map FanGraphs batting DataFrame to ``mlb_batting_stats`` rows.

        Args:
            df: pandas DataFrame from ``StatcastFetcher.fetch_batting_advanced``.
            season: Season year to attach to each row.

        Returns:
            List of dicts ready for parameterised insert.
        """
        rows: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            record: dict[str, Any] = {"season": season}
            for fg_col, db_col in self._BATTING_COL_MAP.items():
                val = row.get(fg_col) if hasattr(row, "get") else None
                if val is None and fg_col in row.index:
                    val = row[fg_col]
                # Coerce NaN → None so psycopg2 writes NULL.
                try:
                    import math

                    if val is not None and isinstance(val, float) and math.isnan(val):
                        val = None
                except (TypeError, ValueError):
                    pass
                record[db_col] = val
            # Ensure all required keys are present.
            record.setdefault("player_id", None)
            if record["player_id"] is None:
                continue
            rows.append(record)
        return rows

    def _transform_pitching(
        self, df: Any, season: int
    ) -> list[dict[str, Any]]:
        """Map FanGraphs pitching DataFrame to ``mlb_pitching_stats`` rows.

        Args:
            df: pandas DataFrame from ``StatcastFetcher.fetch_pitching_advanced``.
            season: Season year to attach to each row.

        Returns:
            List of dicts ready for parameterised insert.
        """
        rows: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            record: dict[str, Any] = {"season": season}
            for fg_col, db_col in self._PITCHING_COL_MAP.items():
                val = row.get(fg_col) if hasattr(row, "get") else None
                if val is None and fg_col in row.index:
                    val = row[fg_col]
                try:
                    import math

                    if val is not None and isinstance(val, float) and math.isnan(val):
                        val = None
                except (TypeError, ValueError):
                    pass
                record[db_col] = val
            record.setdefault("player_id", None)
            if record["player_id"] is None:
                continue
            rows.append(record)
        return rows
