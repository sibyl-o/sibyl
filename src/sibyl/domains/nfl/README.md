# NFL Domain

First and reference domain implementation. Covers game-level predictions (win/spread/total) and futures (Super Bowl, conference, division, MVP, win totals) on Kalshi.

## Model Performance (v3)

| Metric | Win | Spread | Total |
|--------|-----|--------|-------|
| Accuracy | 61.8% | -- | -- |
| AUC | 0.661 | -- | -- |
| Features | 418 | 418 | 418 |
| Model | XGBClassifier | XGBRegressor | XGBRegressor |
| Calibration | Beta + Venn-ABERS | Normal CDF | Normal CDF |

- 5-seed ensemble for win probability (epistemic uncertainty via std)
- Spread/total: point estimate -> P(covers) via normal CDF (`math.erfc`, no scipy)
- **Spread sign:** `games.spread_close` is nflverse `spread_line`, the expected HOME margin,
  positive when home is favored (2018_01_BUF_BAL = 7.5, BAL -7.5). Home covers when
  `margin - spread_close > 0`. Grade through `spread_convention.py`; the sportsbook rule
  (adding the line) graded v2's 2025 regular season 73.9% ATS instead of 48.3% until
  2026-10-25, and `scripts/check_spread_sign_convention.py` now rejects its shipped
  spellings, and their reversed and comparison forms, in NFL code.
- Futures: Elo ratings + 10K Monte Carlo simulations

## Architecture

```
Contract ID ──▶ NFLContractParser (10 regex patterns)
                     │
        ┌────────────┼───────────────────────┐
        ▼            ▼                        ▼
   Game-level    Win Total               Futures
   (win/spread/  (over/under)          (SB/AFC/NFC/
    total)                              DIV/MVP)
        │                                     │
        ▼                                     ▼
  NFLPredictionModel              NFLFuturesModel
        │                              │
        ▼                              ├── EloRatings
  NFLFeatureExtractor                  └── SeasonSimulator
  (8 sub-extractors)                       (10K MC sims)
        │
        ▼
  3 XGBoost models
  (spread/total/win_prob)
```

## Feature Extractors (8)

| Extractor | Prefix | Features | Level | Source |
|-----------|--------|----------|-------|--------|
| `PlayFeatureExtractor` | `off_`, `def_`, `to_` | ~80 | Team + Matchup | plays table (EPA, success rate, playcalling) |
| `TrackingFeatureExtractor` | `ngs_` | ~20 | Team | NextGen Stats (passing/rushing/receiving) |
| `QBRFeatureExtractor` | `qbr_` | ~10 | Team | ESPN QBR API |
| `OpponentFeatureExtractor` | `opp_adj_` | ~38 | Matchup | Opponent-adjusted splits |
| `SituationalFeatureExtractor` | `rest_`, `pt_` | ~15 | Matchup | Schedule, primetime, rest days |
| `MarketFeatureExtractor` | `opening_` | 5 | Matchup | `odds_history` opening rows only: consensus and dispersion of the home spread and the total, and the book count (closing-derived features removed as leakage 2026-07-10) |
| `SyntheticFeatureExtractor` | `syn_`, `mom_`, `res_` | ~20 | Derived | Momentum, residuals (no DB) |
| `SemanticFeatureExtractor` | `sem_` | ~20 | Matchup | LLM inference (Ollama/MLX) |

All sub-extractors use `_safe_merge()` -- a failed extractor produces NaN features, not a crash.

## Contract Parser Patterns (10)

| Pattern | Type | Example |
|---------|------|---------|
| `KXNFL-{YY}-WIN-{TEAM}` | win | `KXNFL-26-WIN-KC` |
| `KXNFL-{YY}-SPREAD-{HOME}-{AWAY}-{LINE}` | spread | `KXNFL-26-SPREAD-KC-BUF-3.5` |
| `KXNFL-{YY}-TOTAL-{HOME}-{AWAY}-{LINE}` | total | `KXNFL-26-TOTAL-KC-BUF-49.5` |
| `KXNFL-{YY}-WINTOTAL-{TEAM}-{O\|U}{LINE}` | win_total | `KXNFL-26-WINTOTAL-KC-O11.5` |
| `KXSB-{YY}-{TEAM}` | super_bowl | `KXSB-26-KC` |
| `KXAFC-{YY}-{TEAM}` | afc_championship | `KXAFC-26-KC` |
| `KXNFC-{YY}-{TEAM}` | nfc_championship | `KXNFC-26-PHI` |
| `KXNFLDIV-{YY}-{DIV}-{TEAM}` | division | `KXNFLDIV-26-AFCWEST-KC` |
| `KXNFLMVP-{YY}-{SLUG}` | mvp | `KXNFLMVP-26-PATRICK-MAHOMES` |

## Database Schema (19 tables + 1 view)

PostgreSQL on localhost:5433/sibyl (docker `sibyl-db-1`, override via `DB_PORT`/`DB_NAME`), ingested via R scripts (nflfastR/nflreadr).

| Table | Source | Key Columns |
|-------|--------|-------------|
| `games` | nflreadr schedules | game_id, season, week, home_team, scores, lines |
| `plays` | nflreadr play-by-play | game_id, play_id, EPA, WPA, down, ydstogo |
| `injuries` | nflreadr injuries | gsis_id, team, report_status |
| `team_injury_load` | derived | team, season, week, starter_injuries |
| `espn_qbr` | nflreadr ESPN QBR | player_id, qbr_total, epa_per_play |
| `nextgen_passing` | NextGen Stats | player_id, xCOMP%, avg_air_yards |
| `nextgen_rushing` | NextGen Stats | player_id, rush_yards_over_expected |
| `nextgen_receiving` | NextGen Stats | player_id, avg_separation |
| `coaching_staff` | nflreadr | team, season, head_coach |
| `rosters_weekly` | nflreadr | gsis_id, team, position, week |
| `snap_counts` | nflreadr | player_id, offense_pct |
| `pfr_passing` | Pro Football Ref | player_id, passing stats |
| `pfr_defense` | Pro Football Ref | player_id, defensive stats |
| `combine` | nflreadr | player_id, forty, vertical |
| `depth_charts` | nflreadr | team, position, depth_order |
| `ftn_charting` | nflreadr FTN | play-level charting |
| `participation` | nflreadr | play_id, player_id |
| `odds_snapshots` | Odds API | game_id, bookmaker, spread, total |
| `odds_markets` | Odds API | game_id, market_type, odds |
| `rosters` (VIEW) | aliases gsis_id -> player_id | -- |

## R Ingestion Pipeline (8 scripts)

| Script | Tables | Source |
|--------|--------|--------|
| `ingest_pbp.R` | games, plays | nflreadr play-by-play |
| `ingest_current_season.R` | games | nflreadr schedules |
| `ingest_tracking.R` | nextgen_passing/rushing/receiving | NextGen Stats |
| `ingest_injuries.R` | injuries, team_injury_load | nflreadr |
| `ingest_coaching.R` | coaching_staff | nflreadr |
| `ingest_qbr.R` | espn_qbr | nflreadr |
| `ingest_bulk.R` | rosters_weekly, snap_counts, pfr_*, combine, depth_charts, ftn, participation | nflreadr bulk |

All scripts use delete-season-then-insert for idempotent loads.

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `NFLDomainPlugin` -- bundles parser + model, 12 feature health groups |
| `parser.py` | `NFLContractParser` -- 10 regex patterns for Kalshi NFL tickers |
| `model.py` | `NFLPredictionModel` -- 3 XGBoost models, 5-seed ensemble, beta+Venn-ABERS |
| `db.py` | `NFLDatabase` -- psycopg2 threaded connection pool |
| `trainer.py` | `NFLModelTrainer` -- temporal split, 3-model training, nested CV pruning |
| `backtest.py` | `NFLBacktester` -- walk-forward train/predict/evaluate, Kelly ROI. Grades spreads through `spread_convention.py`; every ATS/edge/Kelly figure it computed before 2026-10-25 used the sportsbook sign and is wrong. Checks every test season's lines against the moneyline favorite before the first fold trains |
| `spread_convention.py` | The nflverse spread sign in one place: `home_covered` (None on a push), `model_edge`, `home_cover_probability`, `book_home_line`, and `check_nflverse_convention` (the line's sign against the moneyline favorite: 284 of 284 decided 2025 games). Pinned to real games in `tests/unit/domains/nfl/test_spread_convention.py`; `scripts/check_spread_sign_convention.py` fails pre-push and CI on the spellings of the sportsbook rule that have shipped and their reversed and comparison forms |
| `teams.py` | Team name normalization lookup |
| `season_week.py` | `resolve_season_week` -- the schedule address `(season, week)` + the schedule's OWN team spelling, looked up from `games` by the ticker's civil date. Replaces three text-derived guesses: `week or 1` (the Elo cut `week < %s` selected zero current-season games), a season taken from the CALENDAR year (January playoff games claimed a season `games` does not key), and the ticker's team vocabulary (LAR/JAC/WSH vs the trained LA/JAX/WAS, so three franchises served an Elo that was never stored). Converts before it casts -- `(kickoff AT TIME ZONE 'America/New_York')::date` -- because 55 of 272 ingested 2026 games have a different ET day than UTC day (ADR-029). Refuses rather than guessing when the schedule has no answer |
| `market_scanner.py` | `NFLMarketScanner` -- discovers NFL markets across 7 Kalshi series |
| `features/extractor.py` | `NFLFeatureExtractor` -- orchestrates 8 sub-extractors |
| `features/play_features.py` | EPA, success rate, playcalling, possession, turnover luck |
| `features/tracking_features.py` | NextGen Stats (passing/rushing/receiving) |
| `features/qbr_features.py` | ESPN QBR metrics |
| `features/opponent_features.py` | Opponent-adjusted stat splits |
| `features/situational_features.py` | Rest days, primetime, strength of victory |
| `features/market_features.py` | Opening-line consensus, dispersion and book count from `odds_history` (`market_type = 'opening'`); the closing and line-movement features were removed as leakage on 2026-07-10 |
| `features/synthetic_features.py` | Derived: momentum, residuals, trends (no DB) |
| `features/semantic_features.py` | LLM-based narrative features (Ollama/MLX) |
| `futures/ratings.py` | `EloRatings` -- K=20, HFA=48, MOV multiplier |
| `futures/simulator.py` | `SeasonSimulator` -- MC sim (32 teams, 8 divisions, playoffs) |
| `futures/model.py` | `NFLFuturesModel` -- Elo + MC -> futures probabilities |
| `ingestion/schema.sql` | Full PostgreSQL schema (19 tables + 1 view) |
| `ingestion/ingest_*.R` | 7 R scripts for nflreadr data ingestion |
| `ingestion/backfill_odds.py` | Historical odds data backfill |
| `ingestion/odds_ingest.py` | Live odds ingestion from Odds API |
| `ingestion/qbr_ingest.py` | ESPN QBR data ingestion |
| `ingestion/scores_ingest.py` | Score updates ingestion |
| `ingestion/scrape_coaching.py` | Coaching staff scraper |
| `ingestion/ingest_news.py` | ESPN RSS news into `semantic_news`, run every 2 h by `sibyl-ingest-news.timer` (`--backfill`). An article is stored under (season, week) only if it was published by that week's last kickoff (`backfill` picks the week from the schedule and skips the rest). The window bounds the week, not each team's game: news after an early-week kickoff still lands under that week until `semantic_features` reads as of kickoff. Team matching is still a raw substring test (both open, see `docs/MODULE_NOTES.md`) |
| `models/` | Model artifact directory (game_outcome_v2 -- **do not deploy**, see its `DO_NOT_DEPLOY.md`: 48.9% ATS and MAE 11.05 vs 9.67 for the line on 2025) |
