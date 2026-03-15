"""Initial schema — MLB and NHL tables.

Revision ID: 001
Revises: None
Create Date: 2026-03-15

All tables use IF NOT EXISTS so this migration is safe to run against
an existing database that was created from the raw schema.sql files.
"""
from __future__ import annotations

from alembic import op

revision: str = "001"
down_revision: str | None = None
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # ── MLB tables ──────────────────────────────────────────────────────

    op.execute("""
        CREATE TABLE IF NOT EXISTS mlb_games (
            game_id         INTEGER PRIMARY KEY,
            season          SMALLINT NOT NULL,
            game_date       DATE NOT NULL,
            home_team       VARCHAR(3) NOT NULL,
            away_team       VARCHAR(3) NOT NULL,
            home_score      SMALLINT,
            away_score      SMALLINT,
            venue           TEXT,
            day_night       VARCHAR(1),
            home_starter_id INTEGER,
            away_starter_id INTEGER,
            doubleheader    VARCHAR(1),
            game_number     SMALLINT DEFAULT 1,
            status          VARCHAR(20) DEFAULT 'Final',
            series_game_number SMALLINT,
            series_length   SMALLINT
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS mlb_standings (
            season      SMALLINT NOT NULL,
            team        VARCHAR(3) NOT NULL,
            as_of_date  DATE NOT NULL,
            wins        SMALLINT NOT NULL,
            losses      SMALLINT NOT NULL,
            run_diff    INTEGER NOT NULL,
            division    VARCHAR(4) NOT NULL,
            league      VARCHAR(2) NOT NULL,
            games_back  REAL,
            PRIMARY KEY (season, team, as_of_date)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS mlb_rosters (
            season      SMALLINT NOT NULL,
            team        VARCHAR(3) NOT NULL,
            player_id   INTEGER NOT NULL,
            full_name   TEXT NOT NULL,
            position    VARCHAR(3),
            bats        VARCHAR(1),
            throws      VARCHAR(1),
            status      VARCHAR(30),
            PRIMARY KEY (season, team, player_id)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS mlb_batting_stats (
            season      SMALLINT NOT NULL,
            player_id   INTEGER NOT NULL,
            team        VARCHAR(3) NOT NULL,
            games       SMALLINT,
            pa          SMALLINT,
            ab          SMALLINT,
            hits        SMALLINT,
            doubles     SMALLINT,
            triples     SMALLINT,
            hr          SMALLINT,
            rbi         SMALLINT,
            bb          SMALLINT,
            so          SMALLINT,
            sb          SMALLINT,
            avg         REAL,
            obp         REAL,
            slg         REAL,
            ops         REAL,
            PRIMARY KEY (season, player_id)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS mlb_pitching_stats (
            season      SMALLINT NOT NULL,
            player_id   INTEGER NOT NULL,
            team        VARCHAR(3) NOT NULL,
            games       SMALLINT,
            gs          SMALLINT,
            ip          REAL,
            wins        SMALLINT,
            losses      SMALLINT,
            era         REAL,
            whip        REAL,
            k9          REAL,
            bb9         REAL,
            hr9         REAL,
            fip         REAL,
            PRIMARY KEY (season, player_id)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS mlb_statcast (
            season              SMALLINT NOT NULL,
            player_id           INTEGER NOT NULL,
            exit_velocity_avg   REAL,
            barrel_pct          REAL,
            hard_hit_pct        REAL,
            xba                 REAL,
            xslg                REAL,
            xwoba               REAL,
            launch_angle_avg    REAL,
            sprint_speed        REAL,
            whiff_pct           REAL,
            chase_pct           REAL,
            PRIMARY KEY (season, player_id)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS mlb_game_pitching (
            game_id         INTEGER NOT NULL,
            season          SMALLINT NOT NULL,
            game_date       DATE NOT NULL,
            player_id       INTEGER NOT NULL,
            team            VARCHAR(3) NOT NULL,
            is_starter      BOOLEAN,
            ip              REAL,
            hits_allowed    SMALLINT,
            runs_allowed    SMALLINT,
            earned_runs     SMALLINT,
            walks           SMALLINT,
            strikeouts      SMALLINT,
            hr_allowed      SMALLINT,
            pitches_thrown   SMALLINT,
            PRIMARY KEY (game_id, player_id)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS mlb_game_batting (
            game_id         INTEGER NOT NULL,
            season          SMALLINT NOT NULL,
            game_date       DATE NOT NULL,
            player_id       INTEGER NOT NULL,
            team            VARCHAR(3) NOT NULL,
            ab              SMALLINT,
            hits            SMALLINT,
            hr              SMALLINT,
            rbi             SMALLINT,
            bb              SMALLINT,
            so              SMALLINT,
            pa              SMALLINT,
            PRIMARY KEY (game_id, player_id)
        )
    """)

    # MLB indexes
    op.execute("CREATE INDEX IF NOT EXISTS idx_mlb_games_season ON mlb_games(season)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_mlb_games_date ON mlb_games(game_date)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_mlb_games_teams ON mlb_games(home_team, away_team)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_batting_player ON mlb_batting_stats(player_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_pitching_player ON mlb_pitching_stats(player_id)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_mlb_statcast_player ON mlb_statcast(player_id)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_game_pitching_season ON mlb_game_pitching(season)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_game_pitching_date ON mlb_game_pitching(game_date)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_game_pitching_team ON mlb_game_pitching(team)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_game_batting_season ON mlb_game_batting(season)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mlb_game_batting_date ON mlb_game_batting(game_date)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_mlb_game_batting_team ON mlb_game_batting(team)")

    # ── NHL tables ──────────────────────────────────────────────────────

    op.execute("""
        CREATE TABLE IF NOT EXISTS nhl_games (
            game_id         BIGINT PRIMARY KEY,
            season          SMALLINT NOT NULL,
            game_date       DATE NOT NULL,
            home_team       VARCHAR(3) NOT NULL,
            away_team       VARCHAR(3) NOT NULL,
            home_score      SMALLINT,
            away_score      SMALLINT,
            venue           TEXT,
            game_type       VARCHAR(2) DEFAULT 'R',
            game_state      VARCHAR(20) DEFAULT 'OFF',
            period          SMALLINT,
            home_starter_id INTEGER,
            away_starter_id INTEGER,
            home_shots      SMALLINT,
            away_shots      SMALLINT
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS nhl_standings (
            season          SMALLINT NOT NULL,
            team            VARCHAR(3) NOT NULL,
            as_of_date      DATE NOT NULL,
            wins            SMALLINT NOT NULL,
            losses          SMALLINT NOT NULL,
            ot_losses       SMALLINT NOT NULL DEFAULT 0,
            points          SMALLINT NOT NULL,
            goal_diff       INTEGER NOT NULL DEFAULT 0,
            division        VARCHAR(20) NOT NULL,
            conference      VARCHAR(4) NOT NULL,
            games_played    SMALLINT NOT NULL DEFAULT 0,
            regulation_wins SMALLINT NOT NULL DEFAULT 0,
            PRIMARY KEY (season, team, as_of_date)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS nhl_rosters (
            season          SMALLINT NOT NULL,
            team            VARCHAR(3) NOT NULL,
            player_id       INTEGER NOT NULL,
            full_name       TEXT NOT NULL,
            position        VARCHAR(2),
            shoots_catches  VARCHAR(1),
            jersey_number   SMALLINT,
            status          VARCHAR(20) DEFAULT 'Active',
            PRIMARY KEY (season, team, player_id)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS nhl_skater_stats (
            season          SMALLINT NOT NULL,
            player_id       INTEGER NOT NULL,
            team            VARCHAR(3) NOT NULL,
            games_played    SMALLINT,
            goals           SMALLINT,
            assists         SMALLINT,
            points          SMALLINT,
            plus_minus      SMALLINT,
            pim             SMALLINT,
            shots           SMALLINT,
            shooting_pct    REAL,
            toi_per_game    REAL,
            pp_goals        SMALLINT,
            sh_goals        SMALLINT,
            PRIMARY KEY (season, player_id)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS nhl_goalie_stats (
            season          SMALLINT NOT NULL,
            player_id       INTEGER NOT NULL,
            team            VARCHAR(3) NOT NULL,
            games_played    SMALLINT,
            games_started   SMALLINT,
            wins            SMALLINT,
            losses          SMALLINT,
            ot_losses       SMALLINT,
            save_pct        REAL,
            gaa             REAL,
            shutouts        SMALLINT,
            saves           INTEGER,
            shots_against   INTEGER,
            goals_against   INTEGER,
            toi             INTEGER,
            PRIMARY KEY (season, player_id)
        )
    """)

    # NHL indexes
    op.execute("CREATE INDEX IF NOT EXISTS idx_nhl_games_season ON nhl_games(season)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_nhl_games_date ON nhl_games(game_date)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_nhl_games_teams ON nhl_games(home_team, away_team)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_nhl_goalie_team ON nhl_goalie_stats(season, team)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_nhl_skater_team ON nhl_skater_stats(season, team)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_nhl_skater_player ON nhl_skater_stats(player_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_nhl_goalie_player ON nhl_goalie_stats(player_id)")


def downgrade() -> None:
    # Drop in reverse order (children before parents, though no FK constraints)
    # NHL
    op.execute("DROP TABLE IF EXISTS nhl_goalie_stats")
    op.execute("DROP TABLE IF EXISTS nhl_skater_stats")
    op.execute("DROP TABLE IF EXISTS nhl_rosters")
    op.execute("DROP TABLE IF EXISTS nhl_standings")
    op.execute("DROP TABLE IF EXISTS nhl_games")

    # MLB
    op.execute("DROP TABLE IF EXISTS mlb_game_batting")
    op.execute("DROP TABLE IF EXISTS mlb_game_pitching")
    op.execute("DROP TABLE IF EXISTS mlb_statcast")
    op.execute("DROP TABLE IF EXISTS mlb_pitching_stats")
    op.execute("DROP TABLE IF EXISTS mlb_batting_stats")
    op.execute("DROP TABLE IF EXISTS mlb_rosters")
    op.execute("DROP TABLE IF EXISTS mlb_standings")
    op.execute("DROP TABLE IF EXISTS mlb_games")
