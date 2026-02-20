# MLB Domain Design

## Overview

Add MLB as the 4th domain plugin in Sibyl. MLB provides the highest-EV sports betting opportunity due to:
- 2,430 games/season (massive sample size vs NFL's 272)
- Rich public data (MLB Stats API, Statcast, FanGraphs via pybaseball)
- Season runs April-October, complementing NFL (Sep-Feb) for year-round coverage

## Architecture

NFL-parallel architecture: PostgreSQL storage, game-based samples, multi-model trainer.

### Directory Structure

```
src/sibyl/domains/mlb/
├── __init__.py           # Exports MLBDomainPlugin, MLBContractParser, MLBPredictionModel
├── plugin.py             # MLBDomainPlugin(DomainPlugin)
├── parser.py             # MLBContractParser(ContractParser) — KXMLB-* tickers
├── model.py              # MLBPredictionModel(PredictionModel) — XGBoost (win, spread, total)
├── trainer.py            # MLBModelTrainer — temporal CV by season
├── db.py                 # MLBDatabase — psycopg2 pool, schema setup, queries
├── schema.sql            # PostgreSQL table definitions
├── data/
│   ├── __init__.py
│   ├── fetcher.py        # MLB Stats API client (statsapi.mlb.com/api/v1/*)
│   ├── statcast.py       # pybaseball wrapper for Statcast data
│   └── ingestion.py      # Orchestrator: fetch -> transform -> insert
└── features/
    ├── __init__.py
    ├── extractor.py      # MLBFeatureExtractor orchestrator (6 sub-extractors)
    ├── pitching.py       # PitchingFeatureExtractor (~20 features)
    ├── batting.py        # BattingFeatureExtractor (~20 features)
    ├── situational.py    # SituationalFeatureExtractor (~15 features)
    ├── momentum.py       # MomentumFeatureExtractor (~12 features)
    ├── injuries.py       # InjuryFeatureExtractor (~5 features)
    └── market.py         # MarketFeatureExtractor (~8 features)
```

## Contract Parser

Prefix: `KXMLB`

| Pattern | Example | contract_type | extra fields |
|---------|---------|---------------|-------------|
| `KXMLB-YY-WIN-{TEAM}` | `KXMLB-26-WIN-NYY` | `win` | team, season |
| `KXMLB-YY-SPREAD-{TEAM}-{LINE}` | `KXMLB-26-SPREAD-NYY-1.5` | `spread` | team, season, line, direction |
| `KXMLB-YY-TOTAL-{DIR}{LINE}` | `KXMLB-26-TOTAL-O8.5` | `total` | season, line, direction |
| `KXMLB-YY-WS-{TEAM}` | `KXMLB-26-WS-NYY` | `world_series` | team, season |
| `KXMLB-YY-PENNANT-{LEAGUE}-{TEAM}` | `KXMLB-26-PENNANT-AL-NYY` | `pennant` | team, league, season |
| `KXMLB-YY-DIV-{DIV}-{TEAM}` | `KXMLB-26-DIV-ALE-NYY` | `division` | team, division, season |

Team abbreviations: 30 MLB teams (NYY, BOS, LAD, etc.)

## Database Schema

```sql
CREATE TABLE IF NOT EXISTS mlb_games (
    game_id         INTEGER PRIMARY KEY,
    season          SMALLINT NOT NULL,
    game_date       DATE NOT NULL,
    home_team       VARCHAR(3) NOT NULL,
    away_team       VARCHAR(3) NOT NULL,
    home_score      SMALLINT,
    away_score      SMALLINT,
    venue           TEXT,
    day_night       VARCHAR(1),          -- 'D' or 'N'
    home_starter_id INTEGER,
    away_starter_id INTEGER,
    doubleheader    VARCHAR(1),          -- 'Y', 'N', or 'S' (split)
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
    division    VARCHAR(4) NOT NULL,    -- 'ALE', 'ALC', 'ALW', 'NLE', 'NLC', 'NLW'
    league      VARCHAR(2) NOT NULL,    -- 'AL', 'NL'
    games_back  REAL,
    PRIMARY KEY (season, team, as_of_date)
);

CREATE TABLE IF NOT EXISTS mlb_rosters (
    season      SMALLINT NOT NULL,
    team        VARCHAR(3) NOT NULL,
    player_id   INTEGER NOT NULL,
    full_name   TEXT NOT NULL,
    position    VARCHAR(3),
    bats        VARCHAR(1),             -- 'R', 'L', 'S'
    throws      VARCHAR(1),             -- 'R', 'L'
    status      VARCHAR(20),            -- 'Active', '10-Day IL', '60-Day IL'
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

CREATE INDEX idx_mlb_games_season ON mlb_games(season);
CREATE INDEX idx_mlb_games_date ON mlb_games(game_date);
CREATE INDEX idx_mlb_games_teams ON mlb_games(home_team, away_team);
```

## Data Sources

### MLB Stats API (fetcher.py)
- Base: `https://statsapi.mlb.com/api/v1/`
- Free, no auth, JSON responses
- Endpoints: `/schedule`, `/game/{id}/boxscore`, `/standings`, `/teams/{id}/roster`, `/people/{id}/stats`

### pybaseball (statcast.py)
- Python package wrapping Statcast/Baseball Savant
- `statcast(start_dt, end_dt)` for raw Statcast data
- `batting_stats(season)`, `pitching_stats(season)` for FanGraphs
- Rate-limited wrapper to avoid scraping bans
- Optional dependency: `sibyl[mlb]`

### Ingestion Pipeline (ingestion.py)
- `ingest_season(season)` — orchestrates all fetchers
- Delete-season-then-insert pattern (idempotent)
- CLI: `sibyl ingest mlb --seasons 2020,2021,2022,2023,2024,2025`

## Feature Extractors (~80 features)

### PitchingFeatureExtractor (~20)
- Starter: ERA, WHIP, K/9, BB/9, FIP, xFIP, IP/start, days_rest
- Bullpen: team bullpen ERA, recent usage (7d), save%
- Quality: starter WAR rank, quality start %
- Matchup: L/R splits (starter handedness vs lineup)
- Recent form: starter ERA last 3 starts, K/9 last 3 starts

### BattingFeatureExtractor (~20)
- Team: wOBA, OPS, ISO, K%, BB%, BABIP, wRC+
- Lineup quality: average wRC+ of starting lineup
- Recent form: 7-game and 14-game rolling averages
- Platoon: team split advantage vs starter handedness
- Power: team HR rate, ISO vs league avg

### SituationalFeatureExtractor (~15)
- Rest: days_rest_starter, bullpen_usage_7d, consecutive_games
- Travel: travel_distance between venues
- Context: day_night, interleague, doubleheader, games_into_series
- Venue: altitude (Coors), home_field_advantage (season H win%)
- Calendar: games_into_season, days_to_deadline, roster_expansion
- Streaks: home_streak, away_streak

### MomentumFeatureExtractor (~12)
- Streaks: win_streak (signed), home_form_10g, away_form_10g
- Run differential: run_diff_7g, run_diff_14g, run_diff_30g
- Pythagorean: pythagorean_wpct, pythagorean_luck
- Trends: scoring_trend_7g, runs_allowed_trend_7g
- Indicators: one_run_game_pct, comeback_rate, blowout_rate

### InjuryFeatureExtractor (~5)
- il_war_lost: total WAR on injured list
- starter_healthy: binary
- position_weighted_impact: SP=4x, C=2x, IF=1.5x, OF=1x
- key_player_absent: top-3 WAR player on IL
- il_count: raw IL count

### MarketFeatureExtractor (~8)
- Lines: opening_line, current_line, line_movement, line_movement_pct
- Total: total_movement
- Sharp: reverse_line_movement, consensus_pct, sharp_indicator
- Optional odds data — returns NaN if unavailable (XGBoost handles NaN)

## Model

Three XGBoost models (same as NFL):
- `win_prob_model.json` — XGBClassifier, P(home wins)
- `spread_model.json` — XGBRegressor, predicted home run margin
- `total_model.json` — XGBRegressor, predicted total runs

Prediction dispatch by contract_type:
- `win` → classifier probability
- `spread` → regressor + normal CDF (using `math.erfc`)
- `total` → regressor + normal CDF
- Futures (`world_series`, `pennant`, `division`) → return 0.5 / confidence 0.0 (stub for later)

## Trainer

Mirrors NFL trainer:
- Query `mlb_games` for completed games with scores
- Extract features per game via MLBFeatureExtractor
- Labels: `home_won`, `home_spread`, `total_runs`
- Temporal split by season (train on seasons < val_year)
- Exponential decay weighting (halflife=1.5 seasons)
- Feature pruning at min_feature_importance threshold
- Hyperparameter grid search (expanding-window temporal CV)
- Early stopping at 15 rounds
- Platt calibration on validation set
- Auto-registers model in registry

## Testing

```
tests/unit/domains/mlb/
├── test_parser.py      # 6 contract types + edge cases + can_handle
├── test_plugin.py      # Plugin construction, model/parser access
├── test_model.py       # Load/predict, contract type dispatch
├── test_fetcher.py     # MLB Stats API mocking
├── test_statcast.py    # pybaseball mock
├── test_pitching.py    # Feature extraction from mock data
├── test_batting.py     # Feature extraction from mock data
├── test_situational.py # Situational features
├── test_momentum.py    # Momentum features
├── test_injuries.py    # Injury features
├── test_market.py      # Market features (optional data)
├── test_extractor.py   # Orchestrator, safe_merge
├── test_trainer.py     # Sample gen, temporal split (mocked XGB)
└── test_db.py          # Schema, insert/query (integration)
```

Estimate: ~60-80 unit tests

## Factory Wiring

- Add `elif domain == "mlb"` in `factory.py:create_domain_plugin()`
- MLB plugin receives DB connection config from TOML `[domains.mlb]`
- CLI: `sibyl train mlb --output models/mlb_v1 --tune`
- CLI: `sibyl ingest mlb --seasons 2020,2021,...,2025`

## Dependencies

New optional dependency group:
```toml
[project.optional-dependencies]
mlb = ["pybaseball>=2.3"]
```

Core MLB functionality (parser, model, trainer) uses only existing deps (httpx, pandas, xgboost).
pybaseball is only needed for Statcast data ingestion.
