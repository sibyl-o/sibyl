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
- Futures: Elo ratings + 10K Monte Carlo simulations

## Saved training and serving contract

New trainers write `sports_artifact.json`, binding ordered feature names,
frozen adopted FeatureStore formulas, model/calibrator digests, and the raw
home-win score definition. NFL calibrates and serves the same arithmetic mean
of the primary classifier and seeds 43–46. Calibrated legacy seed ensembles
without a score contract require an offline refit; their calibrators are never
silently reassigned to a new score.

`sports_validation.json` records game IDs, labels and static calibrated,
clipped moneyline probabilities on rows excluded from fitting, early stopping
and calibration. Calibration uses the earlier roughly 40% of validation games;
final evaluation uses the later roughly 60%, keeping each season/week group
intact. The sports promotion gate compares identical labeled games
and recomputes metrics from this evidence. Missing legacy evidence holds the
candidate. This does not certify adaptive calibration or Bayesian overlays.
Training requires a new artifact directory and never overwrites an old bundle.

Pointwise adopted formulas are frozen into each bundle and replayed at serving
time by `domains/shared/sports_artifacts.py`; serving does not read the current
FeatureStore. Cross-game rolling DSL formulas are unsupported. A missing trained
feature name produces a zero-confidence refusal; a present nullable value retains
the model's ordinary missing-value behavior.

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
| `MarketFeatureExtractor` | `spread_`, `total_` | ~10 | Matchup | Closing lines, odds |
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
| `backtest.py` | `NFLBacktester` -- walk-forward train/predict/evaluate, Kelly ROI |
| `teams.py` | Team name normalization lookup |
| `season_week.py` | Canonical schedule-based NFL season/week resolution, including January's prior-season games; shared by serving and cohort context |
| `market_scanner.py` | `NFLMarketScanner` -- discovers NFL markets across 7 Kalshi series |
| `features/extractor.py` | `NFLFeatureExtractor` -- orchestrates 8 sub-extractors |
| `features/play_features.py` | EPA, success rate, playcalling, possession, turnover luck |
| `features/tracking_features.py` | NextGen Stats (passing/rushing/receiving) |
| `features/qbr_features.py` | ESPN QBR metrics |
| `features/opponent_features.py` | Opponent-adjusted stat splits |
| `features/situational_features.py` | Rest days, primetime, strength of victory |
| `features/market_features.py` | Closing lines, odds, line movement |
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
| `ingestion/ingest_news.py` | News ingestion |
| `models/` | Model artifact directory (game_outcome_v2) |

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
