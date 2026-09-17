# MLB Domain

Major League Baseball game-level and futures predictions on Kalshi. Full sports pipeline: Stats API ingestion, 12 sub-feature extractors (~151 features), XGBoost training, Bayesian expert, Elo ratings, live weather fetch.

## Model Performance

| Metric | Win | Spread | Total |
|--------|-----|--------|-------|
| Model | XGBClassifier | XGBRegressor | XGBRegressor |
| Features | ~80 | ~80 | ~80 |
| Calibration | Beta + Venn-ABERS | Normal CDF | Normal CDF |
| Spread std | -- | 3.8 runs | -- |
| Total std | -- | -- | 3.2 runs |

- 3-way validation split: val_es (60%), val_cal (40%)
- Exponential sample decay (halflife = 1.5 seasons)
- Futures (World Series/pennant/division) return 0.5 until futures model is trained

## Architecture

```
Contract ID ──▶ MLBContractParser (6 regex patterns)
                     │
        ┌────────────┴────────────┐
        ▼                         ▼
   Game-level                  Futures
   (win/spread/total)         (WS/pennant/div)
        │                         │
        ▼                         ▼
  MLBPredictionModel          [not yet trained]
        │
        ▼
  MLBFeatureExtractor
  (6 sub-extractors)
        │
        ▼
  3 XGBoost models
```

## Feature Extractors (12)

| Extractor | Features | Description |
|-----------|----------|-------------|
| `PitchingFeatureExtractor` | ~20 | Starter ERA/WHIP/K9/BB9/FIP/IP, bullpen ERA, diffs, Statcast |
| `BattingFeatureExtractor` | ~20 | Team OPS/SLG/OBP/AVG/HR/BB/SO rates, ISO, diffs, xwOBA |
| `SituationalFeatureExtractor` | ~15 | Home field, day/night, DH, interleague, win%, schedule |
| `MomentumFeatureExtractor` | ~12 | Win streaks, run diffs, Pythagorean win%, scoring trend |
| `InjuryFeatureExtractor` | ~5 | IL counts, starter health, IL diff |
| `MarketFeatureExtractor` | ~8 | Opening/current line, movement, totals, implied prob |
| `RollingFeatureExtractor` | 32 | Leakage-free rolling stats from game-level boxscores (ERA/WHIP/K9/OPS/SLG over 10/30 games) |
| `GlickoExtractor` | 7 | Glicko-2 ratings, RD, volatility, head-to-head matchup |
| `WeatherFeatureExtractor` | 7 | Temperature, wind speed/HR component, humidity, precip, dome flag, interaction |
| `PlatoonExtractor` | 4 | L/R handedness splits for starter matchups |
| `RESTFeatureExtractor` | 8 | REST days, travel distance, back-to-back |
| `ParkExtractor` | 5 | Park factors (HR, H, 2B, 3B, BB) |

All sub-extractors receive pre-queried DataFrames (not per-game DB queries). `_safe_merge()` isolates failures -- NaN features instead of crash. **ADR-025 (2026-07-11): the season-cumulative pitching/batting extractors were REMOVED** — `mlb_pitching_stats`/`mlb_batting_stats` have no date column, so training rows saw the game's own row + future games (starter_era_diff was the #1 feature by importance). The honest strict-before family lives in `rolling.py` (starter_era_14g/30g, team_ops_14g/30g, ...) computed from the per-game boxscore tables (`mlb_game_pitching`, `mlb_game_batting`), refreshed daily via `--include-boxscores`.

## Contract Parser Patterns (6)

| Pattern | Type | Example |
|---------|------|---------|
| `KXMLB-{YY}-WIN-{TEAM}` | win | `KXMLB-26-WIN-NYY` |
| `KXMLB-{YY}-SPREAD-{TEAM}-{LINE}` | spread | `KXMLB-26-SPREAD-NYY-1.5` |
| `KXMLB-{YY}-TOTAL-{O\|U}{LINE}` | total | `KXMLB-26-TOTAL-O8.5` |
| `KXMLB-{YY}-WS-{TEAM}` | world_series | `KXMLB-26-WS-NYY` |
| `KXMLB-{YY}-PENNANT-{AL\|NL}-{TEAM}` | pennant | `KXMLB-26-PENNANT-AL-NYY` |
| `KXMLB-{YY}-DIV-{DIV}-{TEAM}` | division | `KXMLB-26-DIV-ALE-NYY` |

## Database Schema (8 tables)

PostgreSQL on localhost:5544/devdb01, ingested via Python (MLB Stats API + pybaseball Statcast).

| Table | Source | Key Columns |
|-------|--------|-------------|
| `mlb_games` | MLB Stats API | game_id, season, game_date, home_team, scores |
| `mlb_pitching_stats` | MLB Stats API | player_id, team, season, ERA, WHIP, K9 |
| `mlb_batting_stats` | MLB Stats API | player_id, team, season, OPS, SLG, OBP |
| `mlb_standings` | MLB Stats API | team, season, wins, losses, pct |
| `mlb_rosters` | MLB Stats API | player_id, team, position, status |
| `mlb_statcast` | pybaseball | pitch-level Statcast data |
| `mlb_game_pitching` | MLB Stats API | game_id, player_id, team, season, IP, ER, SO (per-game boxscore) |
| `mlb_game_batting` | MLB Stats API | game_id, player_id, team, season, AB, H, HR (per-game boxscore) |

Ingestion pattern: delete-season-then-insert (idempotent). Use `--include-boxscores` flag to ingest game-level tables.

## Elo Ratings

| Parameter | Value |
|-----------|-------|
| K-factor | 4 (162-game season) |
| Home advantage | 24 Elo points (~54% home win rate) |
| Regression to mean | 1/3 toward 1500 at season boundaries |
| Ties | None (baseball always has a winner) |

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `MLBDomainPlugin` -- 5 feature health groups |
| `parser.py` | `MLBContractParser` -- 6 regex patterns |
| `model.py` | `MLBPredictionModel` -- 3 XGBoost models, context-driven features |
| `trainer.py` | `MLBModelTrainer` -- temporal split, 3-model training, 6 artifacts |
| `db.py` | `MLBDatabase` -- psycopg2 threaded connection pool |
| `ratings.py` | `MLBEloRatings` -- K=4, HFA=24, no ties |
| `features/extractor.py` | `MLBFeatureExtractor` -- orchestrates 12 sub-extractors |
| `features/pitching.py` | Starter + bullpen stats |
| `features/batting.py` | Team hitting stats + Statcast |
| `features/situational.py` | Home/away, day/night, schedule |
| `features/momentum.py` | Streaks, run diffs, Pythagorean |
| `features/injuries.py` | IL counts, health |
| `features/market.py` | Lines, movement, implied probs |
| `features/rolling.py` | Leakage-free rolling stats from game-level boxscores |
| `features/glicko.py` | Glicko-2 ratings + matchup features |
| `features/weather.py` | Weather features + live forecast fetch (Open-Meteo) |
| `features/platoon.py` | L/R handedness splits |
| `data/fetcher.py` | `MLBFetcher` -- MLB Stats API client (30 teams mapped) |
| `data/ingestion.py` | Ingestion pipeline (delete-season-then-insert) |
| `data/statcast.py` | pybaseball Statcast wrapper |
| `market_scanner.py` | `MLBMarketScanner` -- discovers KXMLB contracts on Kalshi |

### Static predictor admission

XGBoost serving preserves the saved static score, beta calibration and VA
intervals. Sibling Bayesian and domain-global adaptive calibration cannot change
these predictions; adaptive trackers collect observations only. See the
[sports admission audit](../../../../docs/audits/2026-09-17-sports-static-admission.md).

## Native extraction admission

New three-head XGBoost bundles carry a version2 native extraction profile captured
before training workers run. Serving checks the actual loaded extraction code,
fixed resources and effective constructor settings against that profile. Legacy
static bundles remain explicitly `unverified_legacy`; new promotion candidates
require native evidence. MLB profiles bundle their immutable park lookup bytes.
This does not certify historical input availability or atomic bundle publication.
See [native provenance audit](../../../../docs/audits/2026-09-17-sports-native-provenance.md).
