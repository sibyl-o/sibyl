-- ============================================================
-- NFL DATABASE SCHEMA
-- Complete schema for nflverse data ingestion
-- Compatible with R/nflreadr and Python APIs
-- ============================================================

-- Enable TimescaleDB extension for time-series optimization
CREATE EXTENSION IF NOT EXISTS timescaledb;

-- ============================================================
-- CORE TABLES
-- ============================================================

-- GAMES TABLE (schedule, scores, betting lines)
CREATE TABLE IF NOT EXISTS games (
  game_id          TEXT PRIMARY KEY,
  season           INTEGER NOT NULL,
  week             INTEGER NOT NULL,
  home_team        TEXT NOT NULL,
  away_team        TEXT NOT NULL,
  kickoff          TIMESTAMPTZ,

  -- Venue
  stadium          TEXT,
  stadium_id       TEXT,
  roof             TEXT,
  surface          TEXT,

  -- Betting lines (closing)
  spread_close     REAL,
  total_close      REAL,
  home_moneyline   REAL,
  away_moneyline   REAL,
  home_spread_odds REAL,
  away_spread_odds REAL,
  over_odds        REAL,
  under_odds       REAL,

  -- Scores
  home_score       INTEGER,
  away_score       INTEGER,

  -- Team context
  away_rest        INTEGER,
  home_rest        INTEGER,
  away_qb_id       TEXT,
  home_qb_id       TEXT,
  away_qb_name     TEXT,
  home_qb_name     TEXT,
  away_coach       TEXT,
  home_coach       TEXT,
  referee          TEXT,

  -- Game metadata
  game_type        TEXT,
  overtime         INTEGER,

  -- Game statistics (calculated from plays)
  home_turnovers   INTEGER,
  away_turnovers   INTEGER,
  home_penalties   INTEGER,
  away_penalties   INTEGER,
  home_penalty_yards INTEGER,
  away_penalty_yards INTEGER,

  -- Timestamps
  created_at       TIMESTAMPTZ DEFAULT NOW(),
  updated_at       TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS games_season_week_idx ON games(season, week);
CREATE INDEX IF NOT EXISTS games_home_team_idx ON games(home_team);
CREATE INDEX IF NOT EXISTS games_away_team_idx ON games(away_team);
CREATE INDEX IF NOT EXISTS games_kickoff_idx ON games(kickoff);

COMMENT ON TABLE games IS 'NFL games — schedule, scores, betting lines (source: nflreadr load_schedules)';

-- PLAYS TABLE (play-by-play from nflfastR)
CREATE TABLE IF NOT EXISTS plays (
  game_id          TEXT NOT NULL,
  play_id          INTEGER NOT NULL,

  -- Teams
  posteam          TEXT,
  defteam          TEXT,

  -- Situation
  quarter          INTEGER,
  time_seconds     INTEGER,
  down             INTEGER,
  ydstogo          INTEGER,
  yardline_100     INTEGER,

  -- Play outcome
  play_type        TEXT,
  yards_gained     INTEGER,
  first_down       INTEGER,

  -- Play categories
  pass             INTEGER,
  rush             INTEGER,
  special          INTEGER,

  -- Scoring
  touchdown        INTEGER,
  pass_touchdown   INTEGER,
  rush_touchdown   INTEGER,
  return_touchdown INTEGER,
  extra_point_attempt INTEGER,
  two_point_attempt INTEGER,
  field_goal_attempt INTEGER,
  kickoff_attempt  INTEGER,
  punt_attempt     INTEGER,

  -- Turnovers
  fumble           INTEGER,
  interception     INTEGER,
  fumble_lost      INTEGER,

  -- Other events
  timeout          INTEGER,
  penalty          INTEGER,
  penalty_yards    INTEGER,
  penalty_team     TEXT,
  qb_spike         INTEGER,
  qb_kneel         INTEGER,

  -- Advanced metrics
  epa              REAL,
  wp               REAL,
  wpa              REAL,
  vegas_wp         REAL,
  vegas_wpa        REAL,
  success          INTEGER,

  -- Passing metrics
  air_yards        INTEGER,
  yards_after_catch INTEGER,
  cpoe             REAL,
  comp_air_epa     REAL,
  comp_yac_epa     REAL,
  complete_pass    INTEGER,
  incomplete_pass  INTEGER,
  pass_length      TEXT,
  pass_location    TEXT,
  qb_hit           INTEGER,
  qb_scramble      INTEGER,

  -- Rushing metrics
  run_location     TEXT,
  run_gap          TEXT,

  -- Players
  passer_player_id TEXT,
  passer_player_name TEXT,
  rusher_player_id TEXT,
  rusher_player_name TEXT,
  receiver_player_id TEXT,
  receiver_player_name TEXT,

  -- Play style
  sack             INTEGER,
  shotgun          INTEGER,
  no_huddle        INTEGER,
  qb_dropback      INTEGER,

  -- Score tracking
  posteam_score    INTEGER,
  defteam_score    INTEGER,
  score_differential INTEGER,
  posteam_score_post INTEGER,
  defteam_score_post INTEGER,

  -- Drive tracking
  drive            INTEGER,

  PRIMARY KEY (game_id, play_id),
  FOREIGN KEY (game_id) REFERENCES games(game_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS plays_game_id_idx ON plays(game_id);
CREATE INDEX IF NOT EXISTS plays_posteam_idx ON plays(posteam);
CREATE INDEX IF NOT EXISTS plays_quarter_idx ON plays(quarter);

COMMENT ON TABLE plays IS 'NFL play-by-play data (source: nflfastR load_pbp)';

-- ============================================================
-- NEXTGEN STATS TABLES (player tracking data, 2016+)
-- ============================================================

-- NEXTGEN PASSING (QB metrics)
CREATE TABLE IF NOT EXISTS nextgen_passing (
  player_id TEXT NOT NULL,
  player_display_name TEXT,
  player_position TEXT,
  season INT NOT NULL,
  week INT NOT NULL,

  -- Basic passing stats
  attempts INT,
  pass_yards INT,
  pass_touchdowns INT,
  interceptions INT,
  passer_rating REAL,
  completions INT,
  completion_percentage REAL,

  -- Next Gen Stats - Advanced passing metrics
  avg_time_to_throw REAL,
  avg_completed_air_yards REAL,
  avg_intended_air_yards REAL,
  avg_air_yards_differential REAL,
  aggressiveness REAL,
  max_completed_air_distance REAL,
  avg_air_yards_to_sticks REAL,
  completion_percentage_above_expectation REAL,  -- CPOE
  expected_completion_percentage REAL,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (player_id, season, week)
);

CREATE INDEX IF NOT EXISTS idx_nextgen_passing_season_week ON nextgen_passing(season, week);
CREATE INDEX IF NOT EXISTS idx_nextgen_passing_player ON nextgen_passing(player_id);

COMMENT ON TABLE nextgen_passing IS 'NFL Next Gen Stats — QB passing metrics (source: nflreadr load_nextgen_stats)';

-- NEXTGEN RUSHING (RB/QB rush metrics)
CREATE TABLE IF NOT EXISTS nextgen_rushing (
  player_id TEXT NOT NULL,
  player_display_name TEXT,
  player_position TEXT,
  season INT NOT NULL,
  week INT NOT NULL,

  -- Basic rushing stats
  carries INT,
  rush_yards INT,
  rush_touchdowns INT,
  rush_first_downs INT,
  rush_fumbles INT,

  -- Next Gen Stats - Advanced rushing metrics
  efficiency REAL,
  percent_attempts_gte_eight_defenders REAL,
  avg_time_to_los REAL,
  rush_yards_over_expected REAL,
  avg_rush_yards REAL,
  rush_yards_over_expected_per_att REAL,
  rush_pct_over_expected REAL,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (player_id, season, week)
);

CREATE INDEX IF NOT EXISTS idx_nextgen_rushing_season_week ON nextgen_rushing(season, week);
CREATE INDEX IF NOT EXISTS idx_nextgen_rushing_player ON nextgen_rushing(player_id);

COMMENT ON TABLE nextgen_rushing IS 'NFL Next Gen Stats — RB/QB rushing metrics (source: nflreadr load_nextgen_stats)';

-- NEXTGEN RECEIVING (WR/TE/RB receiving)
CREATE TABLE IF NOT EXISTS nextgen_receiving (
  player_id TEXT NOT NULL,
  player_display_name TEXT,
  player_position TEXT,
  season INT NOT NULL,
  week INT NOT NULL,

  -- Basic receiving stats
  targets INT,
  receptions INT,
  receiving_yards INT,
  receiving_touchdowns INT,
  receiving_fumbles INT,
  receiving_air_yards INT,
  receiving_yards_after_catch INT,
  receiving_first_downs INT,

  -- Next Gen Stats - Advanced receiving metrics
  avg_cushion REAL,
  avg_separation REAL,
  avg_intended_air_yards REAL,
  percent_share_of_intended_air_yards REAL,
  catch_percentage REAL,
  avg_yac REAL,
  avg_expected_yac REAL,
  avg_yac_above_expectation REAL,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (player_id, season, week)
);

CREATE INDEX IF NOT EXISTS idx_nextgen_receiving_season_week ON nextgen_receiving(season, week);
CREATE INDEX IF NOT EXISTS idx_nextgen_receiving_player ON nextgen_receiving(player_id);

COMMENT ON TABLE nextgen_receiving IS 'NFL Next Gen Stats — WR/TE/RB receiving metrics (source: nflreadr load_nextgen_stats)';

-- ============================================================
-- ESPN QBR TABLE (QB ratings, 2006+)
-- ============================================================

CREATE TABLE IF NOT EXISTS espn_qbr (
  player_id TEXT NOT NULL,
  season INT NOT NULL,
  game_week INT NOT NULL,
  season_type TEXT,

  -- Identity
  name_display TEXT,
  team_abb TEXT,

  -- QBR Metrics
  qbr_total REAL,
  qbr_raw REAL,
  rank INT,
  qualified BOOLEAN,

  -- Component Metrics
  pts_added REAL,
  epa_total REAL,
  qb_plays INT,

  -- Split Metrics
  pass REAL,
  run REAL,
  sack REAL,
  penalty REAL,
  exp_sack REAL,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (player_id, season, game_week, season_type)
);

CREATE INDEX IF NOT EXISTS idx_espn_qbr_season_week ON espn_qbr(season, game_week);
CREATE INDEX IF NOT EXISTS idx_espn_qbr_player ON espn_qbr(player_id);

COMMENT ON TABLE espn_qbr IS 'ESPN Total QBR — Weekly QB performance ratings (source: nflreadr load_espn_qbr)';

-- ============================================================
-- ODDS HISTORY (betting lines over time)
-- ============================================================

CREATE TABLE IF NOT EXISTS odds_history (
  captured_at      TIMESTAMPTZ NOT NULL,
  game_id          TEXT NOT NULL,
  bookmaker        TEXT NOT NULL,
  market_type      TEXT NOT NULL,

  -- Spread market
  home_spread      REAL,
  away_spread      REAL,
  home_spread_price INTEGER,
  away_spread_price INTEGER,

  -- Totals market
  over_under       REAL,
  over_price       INTEGER,
  under_price      INTEGER,

  -- Moneyline market
  home_moneyline   INTEGER,
  away_moneyline   INTEGER,

  -- Metadata
  last_update      TIMESTAMPTZ,

  PRIMARY KEY (captured_at, game_id, bookmaker, market_type)
);

-- Convert odds_history to hypertable (time-series optimization)
SELECT create_hypertable('odds_history', by_range('captured_at'), if_not_exists => TRUE);

CREATE INDEX IF NOT EXISTS odds_history_game_idx ON odds_history(game_id, captured_at DESC);
CREATE INDEX IF NOT EXISTS odds_history_bookmaker_idx ON odds_history(bookmaker);

-- Set chunk interval to 1 day
SELECT set_chunk_time_interval('odds_history', INTERVAL '1 day');

COMMENT ON TABLE odds_history IS 'Betting lines over time — TimescaleDB hypertable (source: The Odds API)';

-- ============================================================
-- COACHING STAFF (coaching continuity)
-- ============================================================

CREATE TABLE IF NOT EXISTS coaching_staff (
  id SERIAL PRIMARY KEY,
  team TEXT NOT NULL,
  season INT NOT NULL,
  week INT,  -- NULL = full season, INT = mid-season change

  head_coach TEXT,
  offensive_coordinator TEXT,
  defensive_coordinator TEXT,
  special_teams_coordinator TEXT,

  updated_at TIMESTAMPTZ DEFAULT NOW(),

  CHECK (season >= 2009 AND season <= 2030),
  CHECK (week IS NULL OR (week >= 1 AND week <= 18))
);

-- Unique constraints via partial indexes
CREATE UNIQUE INDEX idx_coaching_staff_team_season_full
  ON coaching_staff(team, season)
  WHERE week IS NULL;

CREATE UNIQUE INDEX idx_coaching_staff_team_season_week
  ON coaching_staff(team, season, week)
  WHERE week IS NOT NULL;

CREATE INDEX idx_coaching_staff_team_season ON coaching_staff(team, season);

COMMENT ON TABLE coaching_staff IS 'NFL coaching staff assignments by team-season (supports mid-season changes)';

-- ============================================================
-- TEAM INJURY LOAD (aggregated injury metrics)
-- ============================================================

CREATE TABLE IF NOT EXISTS team_injury_load (
  season INT,
  week INT,
  team TEXT,

  total_injuries INT,
  players_out INT,
  players_questionable INT,
  players_doubtful INT,
  key_position_out BOOLEAN,
  qb_out BOOLEAN,
  oline_injuries INT,
  injury_severity_index REAL,

  PRIMARY KEY (season, week, team)
);

CREATE INDEX idx_injury_team_season ON team_injury_load(team, season);
CREATE INDEX idx_injury_season_week ON team_injury_load(season, week);

COMMENT ON TABLE team_injury_load IS 'Weekly injury load metrics from official NFL injury reports';
COMMENT ON COLUMN team_injury_load.injury_severity_index IS 'Weighted sum: Out/IR=3, Doubtful=2, Questionable=1';

-- ============================================================
-- SEMANTIC NEWS (for LLM features)
-- ============================================================

CREATE TABLE IF NOT EXISTS semantic_news (
  id SERIAL PRIMARY KEY,
  game_id TEXT,
  team TEXT,
  season INT,
  week INT,
  headline TEXT,
  body TEXT,
  source TEXT,
  published_at TIMESTAMPTZ,
  sentiment_score REAL,
  injury_mentions INT,
  created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX idx_semantic_news_game ON semantic_news(game_id);
CREATE INDEX idx_semantic_news_team_week ON semantic_news(team, season, week);
CREATE INDEX idx_semantic_news_published ON semantic_news(published_at DESC);

COMMENT ON TABLE semantic_news IS 'News articles for LLM-based sentiment features (source: ESPN API + web scraping)';

-- ============================================================
-- INJURIES TABLE (player-level injury reports)
-- ============================================================

CREATE TABLE IF NOT EXISTS injuries (
  season INTEGER NOT NULL,
  game_type VARCHAR(10) NOT NULL,
  team VARCHAR(3) NOT NULL,
  week INTEGER NOT NULL,
  gsis_id VARCHAR(20) NOT NULL,

  position VARCHAR(10),
  full_name VARCHAR(100),
  first_name VARCHAR(50),
  last_name VARCHAR(50),

  report_primary_injury TEXT,
  report_secondary_injury TEXT,
  report_status VARCHAR(50),
  practice_primary_injury TEXT,
  practice_secondary_injury TEXT,
  practice_status VARCHAR(50),

  date_modified TIMESTAMPTZ,

  PRIMARY KEY (season, game_type, team, week, gsis_id)
);

CREATE INDEX IF NOT EXISTS idx_injuries_season_week ON injuries(season, week);
CREATE INDEX IF NOT EXISTS idx_injuries_gsis_id ON injuries(gsis_id);
CREATE INDEX IF NOT EXISTS idx_injuries_team_week ON injuries(team, week, season);

COMMENT ON TABLE injuries IS 'Player-level NFL injury reports (source: nflreadr load_injuries)';

-- ============================================================
-- ROSTERS TABLE (weekly player roster data)
-- ============================================================

CREATE TABLE IF NOT EXISTS rosters_weekly (
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  team TEXT NOT NULL,
  gsis_id TEXT NOT NULL,

  -- Player info
  position TEXT,
  depth_chart_position TEXT,
  jersey_number INTEGER,
  status TEXT,
  full_name TEXT,
  first_name TEXT,
  last_name TEXT,
  birth_date DATE,
  height TEXT,
  weight INTEGER,
  college TEXT,

  -- IDs across platforms
  espn_id TEXT,
  sportradar_id TEXT,
  yahoo_id TEXT,
  rotowire_id TEXT,
  pff_id TEXT,
  pfr_id TEXT,
  fantasy_data_id TEXT,
  sleeper_id TEXT,

  -- Career info
  years_exp INTEGER,
  headshot_url TEXT,
  ngs_position TEXT,
  entry_year INTEGER,
  rookie_year INTEGER,
  draft_club TEXT,
  draft_number INTEGER,
  game_type TEXT,

  PRIMARY KEY (season, week, team, gsis_id)
);

CREATE INDEX IF NOT EXISTS rosters_season_idx ON rosters_weekly(season);
CREATE INDEX IF NOT EXISTS rosters_team_idx ON rosters_weekly(team);
CREATE INDEX IF NOT EXISTS rosters_gsis_id_idx ON rosters_weekly(gsis_id);

COMMENT ON TABLE rosters_weekly IS 'Weekly NFL rosters (source: nflreadr load_rosters)';

-- ============================================================
-- ROSTERS VIEW (tracking_features.py expects 'rosters' with player_id)
-- gsis_id IS the player_id used by nextgen stats tables
-- ============================================================

CREATE OR REPLACE VIEW rosters AS
SELECT
  season,
  week,
  team,
  gsis_id AS player_id,
  position,
  depth_chart_position,
  jersey_number,
  status,
  full_name,
  first_name,
  last_name,
  years_exp,
  ngs_position,
  game_type
FROM rosters_weekly;

-- ============================================================
-- SNAP COUNTS TABLE (weekly player snap counts, 2012+)
-- ============================================================

CREATE TABLE IF NOT EXISTS snap_counts (
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  game_id TEXT,
  team TEXT NOT NULL,
  player TEXT,
  position TEXT,
  pfr_player_id TEXT,

  -- Snap count metrics
  offense_snaps INTEGER,
  offense_pct REAL,
  defense_snaps INTEGER,
  defense_pct REAL,
  st_snaps INTEGER,
  st_pct REAL,

  PRIMARY KEY (season, week, team, pfr_player_id)
);

CREATE INDEX IF NOT EXISTS idx_snap_counts_season ON snap_counts(season);
CREATE INDEX IF NOT EXISTS idx_snap_counts_team ON snap_counts(team);

COMMENT ON TABLE snap_counts IS 'Weekly player snap counts (source: nflreadr load_snap_counts)';

-- ============================================================
-- PFR ADVANCED PASSING TABLE (2018+)
-- ============================================================

CREATE TABLE IF NOT EXISTS pfr_passing (
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  team TEXT,
  player TEXT,
  pfr_player_id TEXT NOT NULL,

  -- Passing metrics
  pass_attempts INTEGER,
  throwaways INTEGER,
  spikes INTEGER,
  drops INTEGER,
  drop_pct REAL,
  bad_throws INTEGER,
  bad_throw_pct REAL,
  pocket_time REAL,
  times_blitzed INTEGER,
  times_hurried INTEGER,
  times_hit INTEGER,
  times_pressured INTEGER,
  times_pressured_pct REAL,
  batted_balls INTEGER,
  on_tgt_throws INTEGER,
  on_tgt_pct REAL,
  rpo_plays INTEGER,
  rpo_yards INTEGER,
  rpo_pass_att INTEGER,
  rpo_pass_yards INTEGER,
  rpo_rush_att INTEGER,
  rpo_rush_yards INTEGER,
  pa_pass_att INTEGER,
  pa_pass_yards INTEGER,

  PRIMARY KEY (season, week, pfr_player_id)
);

CREATE INDEX IF NOT EXISTS idx_pfr_passing_season ON pfr_passing(season);
CREATE INDEX IF NOT EXISTS idx_pfr_passing_team ON pfr_passing(team);

COMMENT ON TABLE pfr_passing IS 'PFR advanced passing stats (source: nflreadr load_pfr_advstats pass)';

-- ============================================================
-- PFR ADVANCED DEFENSE TABLE (2018+)
-- ============================================================

CREATE TABLE IF NOT EXISTS pfr_defense (
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  team TEXT,
  player TEXT,
  pfr_player_id TEXT NOT NULL,

  -- Defense metrics
  def_targets INTEGER,
  def_completions_allowed INTEGER,
  def_completion_pct REAL,
  def_yards_allowed INTEGER,
  def_yards_allowed_per_cmp REAL,
  def_yards_allowed_per_tgt REAL,
  def_receiving_td_allowed INTEGER,
  def_passer_rating_allowed REAL,
  def_adot REAL,
  def_air_yards_completed REAL,
  def_yards_after_catch REAL,
  def_blitzes INTEGER,
  def_hurries INTEGER,
  def_qbkd INTEGER,
  def_sacks REAL,
  def_pressures INTEGER,
  def_tackles_combined INTEGER,
  def_missed_tackles INTEGER,
  def_missed_tackle_pct REAL,
  def_interceptions INTEGER,
  def_pass_breakups INTEGER,

  PRIMARY KEY (season, week, pfr_player_id)
);

CREATE INDEX IF NOT EXISTS idx_pfr_defense_season ON pfr_defense(season);
CREATE INDEX IF NOT EXISTS idx_pfr_defense_team ON pfr_defense(team);

COMMENT ON TABLE pfr_defense IS 'PFR advanced defense stats (source: nflreadr load_pfr_advstats def)';

-- ============================================================
-- NFL COMBINE TABLE (2000+)
-- ============================================================

CREATE TABLE IF NOT EXISTS combine (
  season INTEGER NOT NULL,
  pfr_id TEXT,
  cfb_id TEXT,
  player_name TEXT,
  pos TEXT,
  school TEXT,
  ht TEXT,
  wt REAL,
  forty REAL,
  bench REAL,
  vertical REAL,
  broad_jump REAL,
  cone REAL,
  shuttle REAL,
  draft_ovr INTEGER,
  draft_round INTEGER,
  draft_pick INTEGER,
  draft_team TEXT,

  PRIMARY KEY (season, COALESCE(pfr_id, player_name || pos))
);

CREATE INDEX IF NOT EXISTS idx_combine_season ON combine(season);
CREATE INDEX IF NOT EXISTS idx_combine_pfr_id ON combine(pfr_id);

COMMENT ON TABLE combine IS 'NFL Scouting Combine results (source: nflreadr load_combine)';

-- ============================================================
-- DEPTH CHARTS TABLE (2018+)
-- ============================================================

CREATE TABLE IF NOT EXISTS depth_charts (
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  club_code TEXT NOT NULL,
  position TEXT,
  depth_team INTEGER,
  full_name TEXT,
  gsis_id TEXT,
  jersey_number INTEGER,
  formation TEXT,

  PRIMARY KEY (season, week, club_code, position, COALESCE(gsis_id, full_name))
);

CREATE INDEX IF NOT EXISTS idx_depth_charts_season ON depth_charts(season);
CREATE INDEX IF NOT EXISTS idx_depth_charts_team ON depth_charts(club_code);

COMMENT ON TABLE depth_charts IS 'Weekly NFL depth charts (source: nflreadr load_depth_charts)';

-- ============================================================
-- FTN CHARTING TABLE (2022+)
-- ============================================================

CREATE TABLE IF NOT EXISTS ftn_charting (
  nflverse_game_id TEXT NOT NULL,
  nflverse_play_id INTEGER NOT NULL,
  season INTEGER,
  week INTEGER,
  game_id TEXT,
  is_no_huddle BOOLEAN,
  is_motion BOOLEAN,
  is_play_action BOOLEAN,
  is_screen BOOLEAN,
  is_rpo BOOLEAN,
  is_trick_play BOOLEAN,
  n_pass_rushers INTEGER,
  is_qb_out_of_pocket BOOLEAN,
  is_interception_worthy BOOLEAN,
  is_throw_away BOOLEAN,
  is_catchable BOOLEAN,
  is_contested_ball BOOLEAN,
  is_created_reception BOOLEAN,
  is_drop BOOLEAN,
  is_turnover_worthy BOOLEAN,
  is_qb_sneak BOOLEAN,

  PRIMARY KEY (nflverse_game_id, nflverse_play_id)
);

CREATE INDEX IF NOT EXISTS idx_ftn_charting_season ON ftn_charting(season);
CREATE INDEX IF NOT EXISTS idx_ftn_charting_game ON ftn_charting(game_id);

COMMENT ON TABLE ftn_charting IS 'FTN Charting play-level data (source: nflreadr load_ftn_charting)';

-- ============================================================
-- PARTICIPATION TABLE (play-level player participation, 2016+)
-- ============================================================

CREATE TABLE IF NOT EXISTS participation (
  nflverse_game_id TEXT NOT NULL,
  play_id INTEGER NOT NULL,
  possession_team TEXT,
  offense_formation TEXT,
  offense_personnel TEXT,
  defenders_in_box INTEGER,
  defense_personnel TEXT,
  number_of_pass_rushers INTEGER,
  offense_players TEXT,   -- Semicolon-separated list of gsis_ids
  defense_players TEXT,   -- Semicolon-separated list of gsis_ids
  n_offense INTEGER,
  n_defense INTEGER,

  PRIMARY KEY (nflverse_game_id, play_id)
);

CREATE INDEX IF NOT EXISTS idx_participation_game ON participation(nflverse_game_id);

COMMENT ON TABLE participation IS 'Play-level player participation (source: nflreadr load_participation)';

-- ============================================================
-- SUMMARY
-- ============================================================

-- Verify tables created
SELECT
  schemaname,
  tablename,
  (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = schemaname AND table_name = tablename) as column_count
FROM pg_tables
WHERE schemaname IN ('public')
  AND tablename IN ('games', 'plays', 'nextgen_passing', 'nextgen_rushing', 'nextgen_receiving',
                    'espn_qbr', 'odds_history', 'coaching_staff', 'team_injury_load',
                    'semantic_news', 'injuries', 'rosters_weekly',
                    'snap_counts', 'pfr_passing', 'pfr_defense', 'combine',
                    'depth_charts', 'ftn_charting', 'participation')
ORDER BY tablename;

-- Success message
DO $$
BEGIN
  RAISE NOTICE '';
  RAISE NOTICE '✅ NFL Database Schema Initialized';
  RAISE NOTICE '=========================================';
  RAISE NOTICE 'Core Tables: games, plays, injuries, rosters_weekly (+rosters view)';
  RAISE NOTICE 'NextGen Stats: nextgen_passing, nextgen_rushing, nextgen_receiving';
  RAISE NOTICE 'Advanced: espn_qbr, odds_history, coaching_staff';
  RAISE NOTICE 'PFR Stats: pfr_passing, pfr_defense, snap_counts';
  RAISE NOTICE 'Scouting: combine, depth_charts, ftn_charting, participation';
  RAISE NOTICE 'Features: team_injury_load, semantic_news';
  RAISE NOTICE 'TimescaleDB: Hypertable on odds_history';
  RAISE NOTICE '';
END $$;
