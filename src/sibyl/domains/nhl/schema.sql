-- NOTE: Schema changes should be made via Alembic migrations in migrations/versions/
-- This file is the reference schema; run `alembic -c migrations/alembic.ini upgrade head` to apply.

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
);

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
);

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
);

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
);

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
);

CREATE INDEX IF NOT EXISTS idx_nhl_games_season ON nhl_games(season);
CREATE INDEX IF NOT EXISTS idx_nhl_games_date ON nhl_games(game_date);
CREATE INDEX IF NOT EXISTS idx_nhl_games_teams ON nhl_games(home_team, away_team);
CREATE INDEX IF NOT EXISTS idx_nhl_goalie_team ON nhl_goalie_stats(season, team);
CREATE INDEX IF NOT EXISTS idx_nhl_skater_team ON nhl_skater_stats(season, team);
CREATE INDEX IF NOT EXISTS idx_nhl_skater_team_season ON nhl_skater_stats(team, season);
CREATE INDEX IF NOT EXISTS idx_nhl_skater_player ON nhl_skater_stats(player_id);
CREATE INDEX IF NOT EXISTS idx_nhl_goalie_player ON nhl_goalie_stats(player_id);
CREATE INDEX IF NOT EXISTS idx_nhl_rosters_position ON nhl_rosters(position);
