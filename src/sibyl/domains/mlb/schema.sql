-- NOTE: Schema changes should be made via Alembic migrations in migrations/versions/
-- This file is the reference schema; run `alembic -c migrations/alembic.ini upgrade head` to apply.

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
);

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
);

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
);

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
);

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
);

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
);

CREATE INDEX IF NOT EXISTS idx_mlb_games_season ON mlb_games(season);
CREATE INDEX IF NOT EXISTS idx_mlb_games_date ON mlb_games(game_date);
CREATE INDEX IF NOT EXISTS idx_mlb_games_teams ON mlb_games(home_team, away_team);
CREATE INDEX IF NOT EXISTS idx_mlb_batting_player ON mlb_batting_stats(player_id);
CREATE INDEX IF NOT EXISTS idx_mlb_pitching_player ON mlb_pitching_stats(player_id);
CREATE INDEX IF NOT EXISTS idx_mlb_statcast_player ON mlb_statcast(player_id);
CREATE INDEX IF NOT EXISTS idx_mlb_standings_season_league ON mlb_standings(season, league);
CREATE INDEX IF NOT EXISTS idx_mlb_rosters_position ON mlb_rosters(position);

-- Per-game player box score tables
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
