"""NHL EDGE puck/skater tracking tables — Wedge 1 of 2026-04-30 alpha-discovery push.

Revision ID: 012
Revises: 011
Create Date: 2026-04-30

NHL EDGE has been publicly available since 2022-23 but Sibyl ingested
zero of it — single biggest ingestion gap in the codebase per the
2026-04-30 audit. Three tables:

* ``nhl_edge_skater_season`` — season aggregates per skater (top speed,
  shot-zone splits, distance). Mirrors ``nhl_skater_stats`` granularity.
* ``nhl_edge_skater_tracking`` — per-game per-skater positioning
  (zone time, miles skated, possession). Game-level granularity opens
  the door to in-game momentum / shift-level features.
* ``nhl_edge_puck_tracking`` — per-game team-level puck movement
  (avg shot distance, danger zones, pre-shot movement, rush %).
  Two rows per game (home + away).

All three columns are nullable past the natural keys because EDGE
backfills lag the schedule by ~24h; we want to ingest games before all
metrics are ready and update later. Same delete-then-insert idempotency
pattern as the rest of NHL.

Indexes prioritize the read patterns expected by the EDGE feature
extractor: per-team-season rollups (skater_season), per-game rollups
(skater_tracking, puck_tracking), and player career trend lookups.
"""

from __future__ import annotations

from alembic import op

revision: str = "012"
down_revision: str | None = "011"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS nhl_edge_skater_season (
            season                       SMALLINT NOT NULL,
            player_id                    INTEGER NOT NULL,
            team                         VARCHAR(3),
            games_played                 SMALLINT,
            top_skating_speed            REAL,
            top_shot_speed               REAL,
            skating_distance_miles       REAL,
            skating_speed_22mph_plus_pct REAL,
            shots_on_goal                SMALLINT,
            midrange_shot_pct            REAL,
            long_range_shot_pct          REAL,
            high_danger_shot_pct         REAL,
            off_zone_time_pct            REAL,
            neutral_zone_time_pct        REAL,
            def_zone_time_pct            REAL,
            PRIMARY KEY (season, player_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS nhl_edge_skater_tracking (
            game_id                  BIGINT NOT NULL,
            player_id                INTEGER NOT NULL,
            team                     VARCHAR(3),
            toi_seconds              INTEGER,
            miles_skated             REAL,
            top_speed_mph            REAL,
            avg_speed_mph            REAL,
            shifts                   SMALLINT,
            off_zone_time_pct        REAL,
            neutral_zone_time_pct    REAL,
            def_zone_time_pct        REAL,
            puck_possession_seconds  INTEGER,
            shots_on_goal            SMALLINT,
            high_danger_shots        SMALLINT,
            PRIMARY KEY (game_id, player_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS nhl_edge_puck_tracking (
            game_id                BIGINT NOT NULL,
            team                   VARCHAR(3) NOT NULL,
            shots_on_goal          SMALLINT,
            high_danger_shots      SMALLINT,
            midrange_shots         SMALLINT,
            long_range_shots       SMALLINT,
            avg_shot_distance_ft   REAL,
            avg_shot_speed_mph     REAL,
            max_shot_speed_mph     REAL,
            off_zone_time_pct      REAL,
            neutral_zone_time_pct  REAL,
            def_zone_time_pct      REAL,
            pre_shot_movement_pct  REAL,
            rush_shot_pct          REAL,
            PRIMARY KEY (game_id, team)
        )
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_nhl_edge_skater_season_team
            ON nhl_edge_skater_season (season, team)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_nhl_edge_skater_season_player
            ON nhl_edge_skater_season (player_id, season DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_nhl_edge_skater_tracking_player
            ON nhl_edge_skater_tracking (player_id, game_id DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_nhl_edge_skater_tracking_team
            ON nhl_edge_skater_tracking (team, game_id DESC)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_nhl_edge_puck_tracking_team
            ON nhl_edge_puck_tracking (team, game_id DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS nhl_edge_puck_tracking CASCADE")
    op.execute("DROP TABLE IF EXISTS nhl_edge_skater_tracking CASCADE")
    op.execute("DROP TABLE IF EXISTS nhl_edge_skater_season CASCADE")
