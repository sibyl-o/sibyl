"""Integration tests for schema drift detection.

Validates that the real PostgreSQL schema matches what Python code expects.
Catches when R ingestion writes columns in a different type or when tables
drift from schema.sql.
"""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.db import NFLDatabase

# All 19 tables defined in schema.sql
EXPECTED_TABLES = [
    "games",
    "plays",
    "nextgen_passing",
    "nextgen_rushing",
    "nextgen_receiving",
    "espn_qbr",
    "odds_history",
    "coaching_staff",
    "team_injury_load",
    "semantic_news",
    "injuries",
    "rosters_weekly",
    "snap_counts",
    "pfr_passing",
    "pfr_defense",
    "combine",
    "depth_charts",
    "ftn_charting",
    "participation",
]

# Key boolean columns in plays that Python queries rely on (WHERE col = true)
PLAYS_BOOLEAN_COLUMNS = [
    "first_down",
    "pass",
    "rush",
    "touchdown",
    "interception",
    "fumble_lost",
    "success",
    "complete_pass",
    "sack",
    "qb_dropback",
    "qb_hit",
]


@pytest.mark.integration
class TestSchemaValidation:
    """Validate real DB schema matches Python expectations."""

    def test_all_tables_exist(self, db: NFLDatabase) -> None:
        """All 19 expected tables exist in the database."""
        rows = db.fetch_all(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_type = 'BASE TABLE'
            """,
            (),
        )
        actual_tables = {row[0] for row in rows}
        missing = set(EXPECTED_TABLES) - actual_tables
        assert not missing, f"Missing tables: {missing}"

    def test_games_columns(self, db: NFLDatabase) -> None:
        """games table has critical columns with correct types.

        Python code relies on:
        - kickoff (TIMESTAMPTZ) — NOT gameday
        - spread_close, total_close (NUMERIC) — for backtest + market features
        - home_score, away_score (INTEGER) — for training targets
        """
        rows = db.fetch_all(
            """
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_name = 'games'
              AND table_schema = 'public'
            """,
            (),
        )
        columns = {row[0]: row[1] for row in rows}

        assert "kickoff" in columns, "games.kickoff missing (Python expects this, not gameday)"
        assert columns["kickoff"] == "timestamp with time zone", (
            f"games.kickoff is {columns['kickoff']}, expected TIMESTAMPTZ"
        )
        assert "spread_close" in columns, "games.spread_close missing"
        assert "total_close" in columns, "games.total_close missing"
        assert "home_score" in columns, "games.home_score missing"
        assert "away_score" in columns, "games.away_score missing"

    def test_plays_boolean_columns(self, db: NFLDatabase) -> None:
        """plays boolean columns are BOOLEAN type, not INTEGER.

        nflfastR writes R logical → PostgreSQL boolean. If this drifts to
        integer, all `WHERE success = true` queries silently break.
        """
        rows = db.fetch_all(
            """
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_name = 'plays'
              AND table_schema = 'public'
              AND column_name = ANY(%s)
            """,
            (PLAYS_BOOLEAN_COLUMNS,),
        )
        columns = {row[0]: row[1] for row in rows}

        missing = set(PLAYS_BOOLEAN_COLUMNS) - set(columns.keys())
        assert not missing, f"Missing boolean columns in plays: {missing}"

        non_boolean = {col: dtype for col, dtype in columns.items() if dtype != "boolean"}
        assert not non_boolean, (
            f"Plays columns should be BOOLEAN but are: {non_boolean}. "
            "R logical → integer drift detected."
        )

    def test_rosters_view_exists(self, db: NFLDatabase) -> None:
        """rosters VIEW exists and aliases gsis_id → player_id.

        NextGen stats tables JOIN via player_id which must map to
        rosters_weekly.gsis_id through this view.
        """
        # Check the view exists
        result = db.fetch_one(
            """
            SELECT COUNT(*) FROM information_schema.views
            WHERE table_name = 'rosters'
              AND table_schema = 'public'
            """,
            (),
        )
        assert result is not None and result[0] == 1, "rosters VIEW does not exist"

        # Check player_id is present (aliased from gsis_id)
        rows = db.fetch_all(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'rosters'
              AND table_schema = 'public'
            """,
            (),
        )
        col_names = {row[0] for row in rows}
        assert "player_id" in col_names, (
            "rosters view missing player_id column (should alias gsis_id)"
        )

    @pytest.mark.xfail(
        reason=(
            "F8's minimal seed doesn't load Next Gen Stats — needs "
            "nextgen_passing populated. Extend ci_seed_nfl_minimal.R with "
            "nflreadr::load_nextgen_stats if NGS join-key coverage matters in CI."
        ),
        strict=False,
    )
    def test_nextgen_join_keys(self, db: NFLDatabase) -> None:
        """NextGen tables' player_id values exist in rosters_weekly.gsis_id.

        Validates the FK relationship that feature extractors depend on.
        Checks a sample — if >80% of NGS player_ids match, the join is valid.
        """
        result = db.fetch_one(
            """
            WITH ngs_players AS (
                SELECT DISTINCT player_id FROM nextgen_passing
                WHERE season = 2024
                LIMIT 50
            )
            SELECT
                COUNT(*) as total,
                COUNT(rw.gsis_id) as matched
            FROM ngs_players np
            LEFT JOIN (
                SELECT DISTINCT gsis_id FROM rosters_weekly
                WHERE season = 2024
            ) rw ON np.player_id = rw.gsis_id
            """,
            (),
        )
        assert result is not None
        total, matched = result
        assert total > 0, "No NextGen passing data for 2024"
        match_rate = matched / total
        assert match_rate > 0.8, (
            f"Only {match_rate:.0%} of NGS player_ids found in rosters_weekly. Join key mismatch."
        )
