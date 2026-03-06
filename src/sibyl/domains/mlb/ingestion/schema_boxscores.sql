-- Per-game player box score tables for MLB domain.
-- These complement the season-level mlb_batting_stats / mlb_pitching_stats tables
-- with game-granularity player lines.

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
);

CREATE INDEX IF NOT EXISTS idx_mlb_game_pitching_season ON mlb_game_pitching(season);
CREATE INDEX IF NOT EXISTS idx_mlb_game_pitching_date ON mlb_game_pitching(game_date);
CREATE INDEX IF NOT EXISTS idx_mlb_game_pitching_team ON mlb_game_pitching(team);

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
);

CREATE INDEX IF NOT EXISTS idx_mlb_game_batting_season ON mlb_game_batting(season);
CREATE INDEX IF NOT EXISTS idx_mlb_game_batting_date ON mlb_game_batting(game_date);
CREATE INDEX IF NOT EXISTS idx_mlb_game_batting_team ON mlb_game_batting(team);
