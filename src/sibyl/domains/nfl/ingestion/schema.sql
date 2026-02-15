-- ============================================================
-- NFL DATABASE SCHEMA
-- Complete schema for nflverse data ingestion
-- Compatible with R/nflreadr and Python APIs
--
-- IMPORTANT: This file reflects the ACTUAL database schema.
-- R's dbWriteTable(append=TRUE) creates columns matching raw
-- nflreadr output. Always verify against `\d tablename` if
-- you suspect drift.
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
  updated_at       TIMESTAMP WITHOUT TIME ZONE,

  -- Odds API integration
  odds_api_event_id    TEXT,
  odds_last_fetched    TIMESTAMPTZ,
  odds_snapshots_count INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS games_season_week_idx ON games(season, week);
CREATE INDEX IF NOT EXISTS games_home_team_idx ON games(home_team);
CREATE INDEX IF NOT EXISTS games_away_team_idx ON games(away_team);
CREATE INDEX IF NOT EXISTS games_kickoff_idx ON games(kickoff);

COMMENT ON TABLE games IS 'NFL games — schedule, scores, betting lines (source: nflreadr load_schedules)';

-- PLAYS TABLE (play-by-play from nflfastR)
-- NOTE: nflfastR writes R logical → PostgreSQL BOOLEAN (not INTEGER)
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
  first_down       BOOLEAN,

  -- Play categories
  pass             BOOLEAN,
  rush             BOOLEAN,
  special          BOOLEAN,

  -- Scoring
  touchdown        BOOLEAN,
  pass_touchdown   BOOLEAN,
  rush_touchdown   BOOLEAN,
  return_touchdown BOOLEAN,
  extra_point_attempt BOOLEAN,
  two_point_attempt BOOLEAN,
  field_goal_attempt BOOLEAN,
  kickoff_attempt  BOOLEAN,
  punt_attempt     BOOLEAN,

  -- Turnovers
  fumble           BOOLEAN,
  interception     BOOLEAN,
  fumble_lost      BOOLEAN,

  -- Other events
  timeout          BOOLEAN,
  penalty          BOOLEAN,
  penalty_yards    INTEGER,
  qb_spike         BOOLEAN,
  qb_kneel         BOOLEAN,

  -- Advanced metrics
  epa              REAL,
  wp               REAL,
  wpa              REAL,
  vegas_wp         REAL,
  vegas_wpa        REAL,
  success          BOOLEAN,

  -- Passing metrics
  air_yards        INTEGER,
  yards_after_catch INTEGER,
  cpoe             REAL,
  comp_air_epa     REAL,
  comp_yac_epa     REAL,
  complete_pass    BOOLEAN,
  incomplete_pass  BOOLEAN,
  pass_length      TEXT,
  pass_location    TEXT,
  qb_hit           BOOLEAN,
  qb_scramble      BOOLEAN,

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
  sack             BOOLEAN,
  shotgun          BOOLEAN,
  no_huddle        BOOLEAN,
  qb_dropback      BOOLEAN,

  -- Score tracking
  posteam_score    INTEGER,
  defteam_score    INTEGER,
  score_differential INTEGER,
  posteam_score_post INTEGER,
  defteam_score_post INTEGER,
  score_differential_post INTEGER,

  -- Time tracking
  game_seconds_remaining INTEGER,
  half_seconds_remaining INTEGER,

  -- Drive tracking
  drive            INTEGER,
  fixed_drive      INTEGER,
  fixed_drive_result TEXT,

  -- Conversion tracking
  third_down_converted BOOLEAN,
  fourth_down_converted BOOLEAN,
  extra_point_result TEXT,
  field_goal_result TEXT,
  kick_distance    INTEGER,
  td_team          TEXT,

  -- First down types
  first_down_pass  BOOLEAN,
  first_down_rush  BOOLEAN,
  goal_to_go       BOOLEAN,
  penalty_team     TEXT,

  -- Series tracking
  series           INTEGER,
  series_success   BOOLEAN,
  series_result    TEXT,

  -- Yardage breakdowns
  passing_yards    DOUBLE PRECISION,
  receiving_yards  DOUBLE PRECISION,
  rushing_yards    DOUBLE PRECISION,
  pass_attempt     BOOLEAN,
  rush_attempt     BOOLEAN,
  return_yards     DOUBLE PRECISION,

  -- Play events
  tackled_for_loss BOOLEAN,
  out_of_bounds    BOOLEAN,
  aborted_play     BOOLEAN,

  -- Drive summary
  drive_play_count INTEGER,
  drive_time_of_possession TEXT,
  drive_first_downs INTEGER,
  drive_inside20   BOOLEAN,
  drive_ended_with_score BOOLEAN,
  drive_yards_penalized INTEGER,

  -- Miscellaneous
  order_sequence   DOUBLE PRECISION,
  temp             DOUBLE PRECISION,
  wind             DOUBLE PRECISION,
  weather          TEXT,
  no_score_prob    DOUBLE PRECISION,
  def_wp           DOUBLE PRECISION,
  game_half        TEXT,

  -- QB and expected metrics
  qb_epa           DOUBLE PRECISION,
  xyac_epa         DOUBLE PRECISION,
  xyac_fd          BOOLEAN,
  xyac_mean_yardage DOUBLE PRECISION,
  xyac_median_yardage DOUBLE PRECISION,
  xyac_success     BOOLEAN,

  -- Special play results
  two_point_conv_result TEXT,
  play_type_nfl    TEXT,

  PRIMARY KEY (game_id, play_id)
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
  passer_rating DOUBLE PRECISION,
  completions INT,
  completion_percentage DOUBLE PRECISION,

  -- Next Gen Stats - Advanced passing metrics
  avg_time_to_throw DOUBLE PRECISION,
  avg_completed_air_yards DOUBLE PRECISION,
  avg_intended_air_yards DOUBLE PRECISION,
  avg_air_yards_differential DOUBLE PRECISION,
  aggressiveness DOUBLE PRECISION,
  max_completed_air_distance DOUBLE PRECISION,
  avg_air_yards_to_sticks DOUBLE PRECISION,
  completion_percentage_above_expectation DOUBLE PRECISION,  -- CPOE
  expected_completion_percentage DOUBLE PRECISION,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (player_id, season, week)
);

CREATE INDEX IF NOT EXISTS idx_nextgen_passing_season_week ON nextgen_passing(season, week);
CREATE INDEX IF NOT EXISTS idx_nextgen_passing_player ON nextgen_passing(player_id);
CREATE INDEX IF NOT EXISTS idx_nextgen_passing_cpoe ON nextgen_passing(completion_percentage_above_expectation)
  WHERE completion_percentage_above_expectation IS NOT NULL;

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
  efficiency DOUBLE PRECISION,
  percent_attempts_gte_eight_defenders DOUBLE PRECISION,
  avg_time_to_los DOUBLE PRECISION,
  rush_yards_over_expected DOUBLE PRECISION,
  avg_rush_yards DOUBLE PRECISION,
  rush_yards_over_expected_per_att DOUBLE PRECISION,
  rush_pct_over_expected DOUBLE PRECISION,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (player_id, season, week)
);

CREATE INDEX IF NOT EXISTS idx_nextgen_rushing_season_week ON nextgen_rushing(season, week);
CREATE INDEX IF NOT EXISTS idx_nextgen_rushing_player ON nextgen_rushing(player_id);
CREATE INDEX IF NOT EXISTS idx_nextgen_rushing_efficiency ON nextgen_rushing(efficiency)
  WHERE efficiency IS NOT NULL;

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
  avg_cushion DOUBLE PRECISION,
  avg_separation DOUBLE PRECISION,
  avg_intended_air_yards DOUBLE PRECISION,
  percent_share_of_intended_air_yards DOUBLE PRECISION,
  catch_percentage DOUBLE PRECISION,
  avg_yac DOUBLE PRECISION,
  avg_expected_yac DOUBLE PRECISION,
  avg_yac_above_expectation DOUBLE PRECISION,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (player_id, season, week)
);

CREATE INDEX IF NOT EXISTS idx_nextgen_receiving_season_week ON nextgen_receiving(season, week);
CREATE INDEX IF NOT EXISTS idx_nextgen_receiving_player ON nextgen_receiving(player_id);
CREATE INDEX IF NOT EXISTS idx_nextgen_receiving_separation ON nextgen_receiving(avg_separation)
  WHERE avg_separation IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_nextgen_receiving_yac_above_exp ON nextgen_receiving(avg_yac_above_expectation)
  WHERE avg_yac_above_expectation IS NOT NULL;

COMMENT ON TABLE nextgen_receiving IS 'NFL Next Gen Stats — WR/TE/RB receiving metrics (source: nflreadr load_nextgen_stats)';

-- ============================================================
-- ESPN QBR TABLE (QB ratings, 2006+)
-- ============================================================

CREATE TABLE IF NOT EXISTS espn_qbr (
  player_id TEXT NOT NULL,
  season INT NOT NULL,
  game_week INT NOT NULL,
  season_type TEXT NOT NULL,

  -- Identity
  name_display TEXT,
  team_abb TEXT,

  -- QBR Metrics
  qbr_total DOUBLE PRECISION,
  qbr_raw DOUBLE PRECISION,
  rank INT,
  qualified BOOLEAN,

  -- Component Metrics
  pts_added DOUBLE PRECISION,
  epa_total DOUBLE PRECISION,
  qb_plays INT,

  -- Split Metrics
  pass DOUBLE PRECISION,
  run DOUBLE PRECISION,
  sack DOUBLE PRECISION,
  penalty DOUBLE PRECISION,
  exp_sack DOUBLE PRECISION,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (player_id, season, game_week, season_type)
);

CREATE INDEX IF NOT EXISTS idx_espn_qbr_season_week ON espn_qbr(season, game_week);
CREATE INDEX IF NOT EXISTS idx_espn_qbr_player ON espn_qbr(player_id);
CREATE INDEX IF NOT EXISTS idx_espn_qbr_total ON espn_qbr(qbr_total)
  WHERE qbr_total IS NOT NULL;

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
CREATE INDEX IF NOT EXISTS odds_history_captured_at_idx ON odds_history(captured_at DESC);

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

  CHECK (season >= 2002 AND season <= 2030),
  CHECK (week IS NULL OR (week >= 1 AND week <= 18))
);

-- Unique constraints via partial indexes
CREATE UNIQUE INDEX IF NOT EXISTS idx_coaching_staff_team_season_full
  ON coaching_staff(team, season)
  WHERE week IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_coaching_staff_team_season_week
  ON coaching_staff(team, season, week)
  WHERE week IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_coaching_staff_team_season ON coaching_staff(team, season);

COMMENT ON TABLE coaching_staff IS 'NFL coaching staff assignments by team-season (supports mid-season changes)';

-- ============================================================
-- TEAM INJURY LOAD (aggregated injury metrics)
-- ============================================================

CREATE TABLE IF NOT EXISTS team_injury_load (
  season INT NOT NULL,
  week INT NOT NULL,
  team TEXT NOT NULL,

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

CREATE INDEX IF NOT EXISTS idx_injury_team_season ON team_injury_load(team, season);
CREATE INDEX IF NOT EXISTS idx_injury_season_week ON team_injury_load(season, week);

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

CREATE UNIQUE INDEX IF NOT EXISTS idx_semantic_news_natural_key
  ON semantic_news(team, season, week, headline);
CREATE INDEX IF NOT EXISTS idx_semantic_news_game ON semantic_news(game_id);
CREATE INDEX IF NOT EXISTS idx_semantic_news_team_week ON semantic_news(team, season, week);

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
CREATE INDEX IF NOT EXISTS idx_injuries_report_status ON injuries(report_status)
  WHERE report_status IS NOT NULL;

COMMENT ON TABLE injuries IS 'Player-level NFL injury reports (source: nflreadr load_injuries)';

-- ============================================================
-- ROSTERS TABLE (weekly player roster data)
-- ============================================================

CREATE TABLE IF NOT EXISTS rosters_weekly (
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  game_type TEXT NOT NULL,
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
  status_description_abbr TEXT,
  football_name TEXT,
  esb_id TEXT,
  gsis_it_id TEXT,
  smart_id TEXT,
  entry_year INTEGER,
  rookie_year INTEGER,
  draft_club TEXT,
  draft_number INTEGER,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (season, week, game_type, team, gsis_id)
);

CREATE INDEX IF NOT EXISTS idx_rosters_weekly_team ON rosters_weekly(team, season, week);
CREATE INDEX IF NOT EXISTS idx_rosters_weekly_player ON rosters_weekly(gsis_id);
CREATE INDEX IF NOT EXISTS idx_rosters_weekly_position ON rosters_weekly(position, team, season);

COMMENT ON TABLE rosters_weekly IS 'Weekly NFL rosters (source: nflreadr load_rosters)';

-- ============================================================
-- ROSTERS VIEW (tracking_features.py expects 'rosters' with player_id)
-- gsis_id IS the player_id used by nextgen stats tables
-- ============================================================

CREATE OR REPLACE VIEW rosters AS
SELECT
  season,
  week,
  game_type,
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
  ngs_position
FROM rosters_weekly;

-- ============================================================
-- SNAP COUNTS TABLE (weekly player snap counts, 2012+)
-- ============================================================

CREATE TABLE IF NOT EXISTS snap_counts (
  pfr_player_id TEXT NOT NULL,
  game_id TEXT NOT NULL,
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  game_type TEXT,
  player TEXT,
  position TEXT,
  team TEXT,
  opponent TEXT,

  -- Snap count metrics
  offense_snaps INTEGER,
  offense_pct DOUBLE PRECISION,
  defense_snaps INTEGER,
  defense_pct DOUBLE PRECISION,
  st_snaps INTEGER,
  st_pct DOUBLE PRECISION,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (pfr_player_id, game_id)
);

CREATE INDEX IF NOT EXISTS idx_snap_counts_season_week ON snap_counts(season, week);
CREATE INDEX IF NOT EXISTS idx_snap_counts_player ON snap_counts(pfr_player_id);
CREATE INDEX IF NOT EXISTS idx_snap_counts_team ON snap_counts(team, season, week);
CREATE INDEX IF NOT EXISTS idx_snap_counts_game ON snap_counts(game_id);

COMMENT ON TABLE snap_counts IS 'Weekly player snap counts (source: nflreadr load_snap_counts)';

-- ============================================================
-- PFR ADVANCED PASSING TABLE (weekly advstats, 2018+)
-- NOTE: These are WEEKLY stats from load_pfr_advstats("pass"),
-- not season-level stats. Column names match nflreadr output.
-- ============================================================

CREATE TABLE IF NOT EXISTS pfr_passing (
  pfr_player_id TEXT NOT NULL,
  game_id TEXT NOT NULL,
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  game_type TEXT NOT NULL,

  pfr_game_id TEXT,
  team TEXT,
  opponent TEXT,
  pfr_player_name TEXT,

  -- Weekly passing metrics (nflreadr advstats names)
  passing_drops INTEGER,
  passing_drop_pct DOUBLE PRECISION,
  receiving_drop INTEGER,
  receiving_drop_pct DOUBLE PRECISION,
  passing_bad_throws INTEGER,
  passing_bad_throw_pct DOUBLE PRECISION,
  times_sacked INTEGER,
  times_blitzed INTEGER,
  times_hurried INTEGER,
  times_hit INTEGER,
  times_pressured INTEGER,
  times_pressured_pct DOUBLE PRECISION,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (pfr_player_id, game_id)
);

CREATE INDEX IF NOT EXISTS idx_pfr_passing_season_week ON pfr_passing(season, week);
CREATE INDEX IF NOT EXISTS idx_pfr_passing_player ON pfr_passing(pfr_player_id);
CREATE INDEX IF NOT EXISTS idx_pfr_passing_team ON pfr_passing(team, season);
CREATE INDEX IF NOT EXISTS idx_pfr_passing_game ON pfr_passing(game_id);

COMMENT ON TABLE pfr_passing IS 'PFR advanced passing stats — weekly (source: nflreadr load_pfr_advstats pass)';

-- ============================================================
-- PFR ADVANCED DEFENSE TABLE (weekly advstats, 2018+)
-- NOTE: Column names match nflreadr output exactly.
-- ============================================================

CREATE TABLE IF NOT EXISTS pfr_defense (
  pfr_player_id TEXT NOT NULL,
  game_id TEXT NOT NULL,
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,
  game_type TEXT,

  pfr_player_name TEXT,
  team TEXT,
  opponent TEXT,

  -- Coverage metrics
  def_targets INTEGER,
  def_completions_allowed INTEGER,
  def_completion_pct DOUBLE PRECISION,
  def_yards_allowed INTEGER,
  def_yards_allowed_per_cmp DOUBLE PRECISION,
  def_yards_allowed_per_tgt DOUBLE PRECISION,
  def_receiving_td_allowed INTEGER,
  def_passer_rating_allowed DOUBLE PRECISION,
  def_adot DOUBLE PRECISION,
  def_air_yards_completed INTEGER,
  def_yards_after_catch INTEGER,

  -- Pass rush metrics (nflreadr names, NOT cleaned-up names)
  def_times_blitzed INTEGER,
  def_times_hurried INTEGER,
  def_times_hitqb INTEGER,
  def_sacks DOUBLE PRECISION,
  def_pressures INTEGER,

  -- Tackling metrics
  def_tackles_combined INTEGER,
  def_missed_tackles INTEGER,
  def_missed_tackle_pct DOUBLE PRECISION,
  def_ints INTEGER,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (pfr_player_id, game_id)
);

CREATE INDEX IF NOT EXISTS idx_pfr_defense_season_week ON pfr_defense(season, week);
CREATE INDEX IF NOT EXISTS idx_pfr_defense_player ON pfr_defense(pfr_player_id);
CREATE INDEX IF NOT EXISTS idx_pfr_defense_team ON pfr_defense(team, season, week);
CREATE INDEX IF NOT EXISTS idx_pfr_defense_game ON pfr_defense(game_id);

COMMENT ON TABLE pfr_defense IS 'PFR advanced defense stats — weekly (source: nflreadr load_pfr_advstats def)';

-- ============================================================
-- NFL COMBINE TABLE (2000+)
-- ============================================================

CREATE TABLE IF NOT EXISTS combine (
  combine_id SERIAL PRIMARY KEY,
  season INTEGER NOT NULL,
  draft_year INTEGER,
  draft_team TEXT,
  draft_round INTEGER,
  draft_ovr INTEGER,
  pfr_id TEXT,
  cfb_id TEXT,
  player_name TEXT NOT NULL,
  pos TEXT,
  school TEXT,
  ht TEXT,
  wt INTEGER,
  forty NUMERIC,
  bench INTEGER,
  vertical INTEGER,
  broad_jump INTEGER,
  cone NUMERIC,
  shuttle NUMERIC,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  UNIQUE (season, player_name)
);

CREATE INDEX IF NOT EXISTS idx_combine_season ON combine(season);
CREATE INDEX IF NOT EXISTS idx_combine_pfr_id ON combine(pfr_id);

COMMENT ON TABLE combine IS 'NFL Scouting Combine results (source: nflreadr load_combine)';

-- ============================================================
-- DEPTH CHARTS TABLE (2018+)
-- ============================================================

CREATE TABLE IF NOT EXISTS depth_charts (
  season INTEGER NOT NULL,
  season_type TEXT NOT NULL,
  week INTEGER NOT NULL,
  club_code TEXT NOT NULL,
  gsis_id TEXT NOT NULL,
  position TEXT NOT NULL,
  depth_team TEXT NOT NULL,
  jersey_number INTEGER,
  last_name TEXT,
  first_name TEXT,
  full_name TEXT,
  formation TEXT NOT NULL,
  depth_position INTEGER,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (gsis_id, club_code, season, season_type, week, depth_team, formation, position)
);

CREATE INDEX IF NOT EXISTS idx_depth_charts_season_week ON depth_charts(season, season_type, week);
CREATE INDEX IF NOT EXISTS idx_depth_charts_team ON depth_charts(club_code, season, week);
CREATE INDEX IF NOT EXISTS idx_depth_charts_player ON depth_charts(gsis_id);
CREATE INDEX IF NOT EXISTS idx_depth_charts_starters ON depth_charts(club_code, season, week)
  WHERE depth_position = 1;

COMMENT ON TABLE depth_charts IS 'Weekly NFL depth charts (source: nflreadr load_depth_charts)';

-- ============================================================
-- FTN CHARTING TABLE (2022+)
-- NOTE: Column names match nflreadr output (is_screen_pass not
-- is_screen, is_catchable_ball not is_catchable).
-- ============================================================

CREATE TABLE IF NOT EXISTS ftn_charting (
  nflverse_game_id TEXT NOT NULL,
  nflverse_play_id INTEGER NOT NULL,
  ftn_game_id TEXT,
  season INTEGER NOT NULL,
  week INTEGER NOT NULL,

  ftn_play_id TEXT,
  starting_hash TEXT,
  qb_location TEXT,
  n_offense_backfield INTEGER,
  n_defense_box INTEGER,

  is_no_huddle BOOLEAN,
  is_motion BOOLEAN,
  is_play_action BOOLEAN,
  is_screen_pass BOOLEAN,
  is_rpo BOOLEAN,
  is_trick_play BOOLEAN,
  is_qb_out_of_pocket BOOLEAN,
  is_interception_worthy BOOLEAN,
  is_throw_away BOOLEAN,
  read_thrown TEXT,
  is_catchable_ball BOOLEAN,
  is_contested_ball BOOLEAN,
  is_created_reception BOOLEAN,
  is_drop BOOLEAN,
  is_qb_sneak BOOLEAN,
  n_blitzers INTEGER,
  n_pass_rushers INTEGER,
  is_qb_fault_sack BOOLEAN,
  date_pulled DATE,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (nflverse_game_id, nflverse_play_id)
);

CREATE INDEX IF NOT EXISTS idx_ftn_charting_season_week ON ftn_charting(season, week);
CREATE INDEX IF NOT EXISTS idx_ftn_charting_game ON ftn_charting(nflverse_game_id);
CREATE INDEX IF NOT EXISTS idx_ftn_charting_play_action ON ftn_charting(is_play_action)
  WHERE is_play_action = true;
CREATE INDEX IF NOT EXISTS idx_ftn_charting_rpo ON ftn_charting(is_rpo)
  WHERE is_rpo = true;

COMMENT ON TABLE ftn_charting IS 'FTN Charting play-level data (source: nflreadr load_ftn_charting)';

-- ============================================================
-- PARTICIPATION TABLE (play-level player participation, 2016+)
-- ============================================================

CREATE TABLE IF NOT EXISTS participation (
  nflverse_game_id TEXT NOT NULL,
  old_game_id TEXT,
  play_id INTEGER NOT NULL,
  possession_team TEXT,
  offense_formation TEXT,
  offense_personnel TEXT,
  defenders_in_box INTEGER,
  defense_personnel TEXT,
  number_of_pass_rushers INTEGER,
  players_on_play TEXT,
  offense_players TEXT,   -- Semicolon-separated list of gsis_ids
  defense_players TEXT,   -- Semicolon-separated list of gsis_ids
  n_offense INTEGER,
  n_defense INTEGER,

  -- Next Gen Stats tracking data
  ngs_air_yards DOUBLE PRECISION,
  time_to_throw DOUBLE PRECISION,
  was_pressure BOOLEAN,
  route TEXT,

  -- Coverage scheme
  defense_man_zone_type TEXT,
  defense_coverage_type TEXT,

  -- Player name/position/number lists
  offense_names TEXT,
  defense_names TEXT,
  offense_positions TEXT,
  defense_positions TEXT,
  offense_numbers TEXT,
  defense_numbers TEXT,

  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),

  PRIMARY KEY (nflverse_game_id, play_id)
);

CREATE INDEX IF NOT EXISTS idx_participation_game ON participation(nflverse_game_id);
CREATE INDEX IF NOT EXISTS idx_participation_formation ON participation(offense_formation);
CREATE INDEX IF NOT EXISTS idx_participation_coverage ON participation(defense_coverage_type);

COMMENT ON TABLE participation IS 'Play-level player participation (source: nflreadr load_participation)';

-- ============================================================
-- FOREIGN KEYS
-- ============================================================

ALTER TABLE ONLY plays
  ADD CONSTRAINT fk_plays_games
  FOREIGN KEY (game_id) REFERENCES games(game_id) ON DELETE CASCADE;

ALTER TABLE ONLY participation
  ADD CONSTRAINT fk_participation_plays
  FOREIGN KEY (nflverse_game_id, play_id) REFERENCES plays(game_id, play_id) ON DELETE CASCADE;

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
  RAISE NOTICE 'NFL Database Schema Initialized';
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
