# NHL Domain

National Hockey League game-level and futures predictions on Kalshi. Full sports pipeline mirroring MLB: Stats API ingestion, 7 sub-feature extractors, XGBoost training, and Elo ratings.

## Model Performance

| Metric | Win | Puck Line | Total |
|--------|-----|-----------|-------|
| Model | XGBClassifier | XGBRegressor | XGBRegressor |
| Features | ~80+ | ~80+ | ~80+ |
| Calibration | Beta + Venn-ABERS | Normal CDF | Normal CDF |
| Puck line std | -- | 2.1 goals | -- |
| Total std | -- | -- | 1.4 goals |

- 3-way validation split: val_es (60%), val_cal (40%)
- Exponential sample decay (halflife = 1.5 seasons)
- Futures (Stanley Cup/conference/division) return 0.5 until futures model is trained

## Architecture

```
Contract ID ──▶ NHLContractParser (6 regex patterns)
                     │
        ┌────────────┴────────────┐
        ▼                         ▼
   Game-level                  Futures
   (ML/PL/total)             (Cup/conf/div)
        │                         │
        ▼                         ▼
  NHLPredictionModel          [not yet trained]
        │
        ▼
  NHLFeatureExtractor
  (7 sub-extractors)
        │
        ▼
  3 XGBoost models
```

## Feature Extractors (7)

| Extractor | Features | Description |
|-----------|----------|-------------|
| `GoaltendingFeatureExtractor` | ~22 | Starter SV%/GAA/GSAA/SO/GS, backup GAA, diffs |
| `OffenseFeatureExtractor` | ~19 | GF/game, PP%, shots, shooting%, PP goals, diffs |
| `DefenseFeatureExtractor` | ~18 | GA/game, SA/game, PK%, team +/-, diffs |
| `SituationalFeatureExtractor` | ~21 | Home ice, rest, B2B, win%, schedule, playoff hunt |
| `MomentumFeatureExtractor` | ~12 | Win streaks, goal diffs, Pythagorean win%, scoring trend |
| `MatchupFeatureExtractor` | ~17 | H2H record, division/conference flags, div/conf win% |
| `MarketFeatureExtractor` | ~20 | Opening/current line, movement, totals, implied prob |

All sub-extractors receive pre-queried DataFrames. `_safe_merge()` isolates failures.

## Contract Parser Patterns (6)

| Pattern | Type | Example |
|---------|------|---------|
| `KXNHLGAME-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}` | moneyline | `KXNHLGAME-26JAN15BOSTOR-BOS` |
| `KXNHLGAME-{YY}{MON}{DD}{AWAY}{HOME}-PL-{TEAM}-{LINE}` | puck_line | `KXNHLGAME-26JAN15BOSTOR-PL-BOS-1.5` |
| `KXNHLGAME-{YY}{MON}{DD}{AWAY}{HOME}-TOTAL-{O\|U}{LINE}` | total | `KXNHLGAME-26JAN15BOSTOR-TOTAL-O6.5` |
| `KXNHL-{YY}-{TEAM}` | stanley_cup | `KXNHL-26-BOS` |
| `KXNHL-{YY}-CONF-{E\|W}-{TEAM}` | conference | `KXNHL-26-CONF-E-BOS` |
| `KXNHL-{YY}-DIV-{DIV}-{TEAM}` | division | `KXNHL-26-DIV-ATL-BOS` |

Futures patterns checked in specificity order: conference > division > Stanley Cup (avoids false match on `KXNHL-26-BOS`).

## Database Schema (5 tables)

PostgreSQL on localhost:5433/sibyl (docker `sibyl-db-1`, override via `DB_PORT`/`DB_NAME`), ingested via Python (NHL Stats API).

| Table | Source | Key Columns |
|-------|--------|-------------|
| `nhl_games` | NHL Stats API | game_id, season, game_date, home_team, scores, OT flag |
| `nhl_skater_stats` | NHL Stats API | player_id, team, season, goals, assists, +/-, TOI |
| `nhl_goalie_stats` | NHL Stats API | player_id, team, season, SV%, GAA, GP, wins |
| `nhl_standings` | NHL Stats API | team, season, points, wins, regulation_wins |
| `nhl_rosters` | NHL Stats API | player_id, team, position, status |

API: `api-web.nhle.com` (no authentication required). Ingestion: delete-season-then-insert.

## Elo Ratings

| Parameter | Value |
|-----------|-------|
| K-factor | 8 (82-game season) |
| Home ice advantage | 30 Elo points (~55% home win rate) |
| Regression to mean | 1/4 toward 1500 at season boundaries |
| OT/SO loss credit | 0.4 (team earned a standings point) |

## Component Table

| File | Purpose |
|------|---------|
| `plugin.py` | `NHLDomainPlugin` -- 6 feature health groups |
| `parser.py` | `NHLContractParser` -- 6 regex patterns, specificity-ordered |
| `model.py` | `NHLPredictionModel` -- 3 XGBoost models, context-driven features |
| `trainer.py` | `NHLModelTrainer` -- temporal split, 3-model training, 6 artifacts |
| `db.py` | `NHLDatabase` -- psycopg2 threaded connection pool |
| `ratings.py` | `NHLEloRatings` -- K=8, HFA=30, OT partial credit |
| `features/extractor.py` | `NHLFeatureExtractor` -- orchestrates 7 sub-extractors |
| `features/goaltending.py` | Starter + backup goalie stats |
| `features/offense.py` | Goals, power play, shots, shooting% |
| `features/defense.py` | Goals against, penalty kill, shots against |
| `features/situational.py` | Home ice, rest, back-to-back, schedule |
| `features/momentum.py` | Streaks, goal diffs, Pythagorean |
| `features/matchup.py` | H2H record, division/conference context |
| `features/market.py` | Lines, movement, implied probs |
| `data/fetcher.py` | `NHLFetcher` -- NHL Stats API client (32 teams mapped) |
| `data/ingestion.py` | Ingestion pipeline (delete-season-then-insert) |
| `market_scanner.py` | `NHLMarketScanner` -- discovers KXNHLGAME/KXNHL contracts on Kalshi |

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
