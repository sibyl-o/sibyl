# MLB Domain

Major League Baseball game-level and futures predictions on Kalshi. Full sports pipeline: Stats API ingestion, 6 sub-feature extractors, XGBoost training, and Elo ratings.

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

## Feature Extractors (6)

| Extractor | Features | Description |
|-----------|----------|-------------|
| `PitchingFeatureExtractor` | ~20 | Starter ERA/WHIP/K9/BB9/FIP/IP, bullpen ERA, diffs, Statcast |
| `BattingFeatureExtractor` | ~20 | Team OPS/SLG/OBP/AVG/HR/BB/SO rates, ISO, diffs, xwOBA |
| `SituationalFeatureExtractor` | ~15 | Home field, day/night, DH, interleague, win%, schedule |
| `MomentumFeatureExtractor` | ~12 | Win streaks, run diffs, Pythagorean win%, scoring trend |
| `InjuryFeatureExtractor` | ~5 | IL counts, starter health, IL diff |
| `MarketFeatureExtractor` | ~8 | Opening/current line, movement, totals, implied prob |

All sub-extractors receive pre-queried DataFrames (not per-game DB queries). `_safe_merge()` isolates failures -- NaN features instead of crash.

## Contract Parser Patterns (6)

| Pattern | Type | Example |
|---------|------|---------|
| `KXMLB-{YY}-WIN-{TEAM}` | win | `KXMLB-26-WIN-NYY` |
| `KXMLB-{YY}-SPREAD-{TEAM}-{LINE}` | spread | `KXMLB-26-SPREAD-NYY-1.5` |
| `KXMLB-{YY}-TOTAL-{O\|U}{LINE}` | total | `KXMLB-26-TOTAL-O8.5` |
| `KXMLB-{YY}-WS-{TEAM}` | world_series | `KXMLB-26-WS-NYY` |
| `KXMLB-{YY}-PENNANT-{AL\|NL}-{TEAM}` | pennant | `KXMLB-26-PENNANT-AL-NYY` |
| `KXMLB-{YY}-DIV-{DIV}-{TEAM}` | division | `KXMLB-26-DIV-ALE-NYY` |

## Database Schema (6 tables)

PostgreSQL on localhost:5544/devdb01, ingested via Python (MLB Stats API + pybaseball Statcast).

| Table | Source | Key Columns |
|-------|--------|-------------|
| `mlb_games` | MLB Stats API | game_id, season, game_date, home_team, scores |
| `mlb_pitching` | MLB Stats API | player_id, team, season, ERA, WHIP, K9 |
| `mlb_batting` | MLB Stats API | player_id, team, season, OPS, SLG, OBP |
| `mlb_standings` | MLB Stats API | team, season, wins, losses, pct |
| `mlb_rosters` | MLB Stats API | player_id, team, position, status |
| `mlb_statcast` | pybaseball | pitch-level Statcast data |

Ingestion pattern: delete-season-then-insert (idempotent).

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
| `features/extractor.py` | `MLBFeatureExtractor` -- orchestrates 6 sub-extractors |
| `features/pitching.py` | Starter + bullpen stats |
| `features/batting.py` | Team hitting stats + Statcast |
| `features/situational.py` | Home/away, day/night, schedule |
| `features/momentum.py` | Streaks, run diffs, Pythagorean |
| `features/injuries.py` | IL counts, health |
| `features/market.py` | Lines, movement, implied probs |
| `data/fetcher.py` | `MLBFetcher` -- MLB Stats API client (30 teams mapped) |
| `data/ingestion.py` | Ingestion pipeline (delete-season-then-insert) |
| `data/statcast.py` | pybaseball Statcast wrapper |
| `market_scanner.py` | `MLBMarketScanner` -- discovers KXMLB contracts on Kalshi |
