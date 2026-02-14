# Design: Flesh Out NFL Domain Module

**Date:** 2026-02-13
**Status:** Approved
**Scope:** Make sibyl's NFL module self-contained with full feature extraction, model inference, and data ingestion.

## Context

Sibyl's NFL domain module currently has 3 files: a contract parser, a stub prediction model (returns 0.5), and a thin plugin wrapper. Meanwhile, the original nfl-analytics codebase has a production-grade system: 386 features across 60 extractors, 3 XGBoost models, PostgreSQL with 7K games and 1.25M plays, and R-based ingestion pipelines.

The goal is to make sibyl fully self-contained for NFL trading — it becomes the single system, with nfl-analytics becoming legacy for data warehouse and research.

**Critical lesson from 2025 season:** The model produced garbage predictions because QBR, NextGen, and semantic features went stale. The FeatureHealthChecker would have blocked those trades but wasn't properly wired up. This migration fixes that by making feature health first-class.

## Approach: Consolidated Rewrite

Instead of copying 60 organic extractors from nfl-analytics, consolidate them into ~8 clean modules grouped by data source. Keep R for data ingestion (where nflverse excels), use Python for everything else.

## Architecture

```
┌─────────────────────────────────────────────────┐
│  domains/nfl/                                    │
│                                                  │
│  ┌──────────┐  ┌──────────┐  ┌───────────────┐  │
│  │ Ingestion│→ │ Features │→ │    Model      │  │
│  │ (R + Py) │  │(8 modules)│  │  (XGBoost)    │  │
│  └──────────┘  └──────────┘  └───────────────┘  │
│       ↓              ↓              ↓            │
│  ┌──────────────────────────────────────────┐   │
│  │   PostgreSQL (localhost:5544/devdb01)     │   │
│  └──────────────────────────────────────────┘   │
│                                                  │
│  plugin.py ← wires everything together           │
│  parser.py ← contract ID routing (existing)      │
└─────────────────────────────────────────────────┘
```

**Layer 1 — Ingestion:** R scripts (nflverse) for play-by-play, schedules, injuries, tracking. Python for The Odds API and ESPN live scores/QBR.

**Layer 2 — Features:** 8 consolidated modules replacing 60 extractors. Shared DB connection pool. 386 features per game.

**Layer 3 — Model:** XGBoost ensemble (spread, total, win_prob). Ships with pre-trained artifacts (~1.1MB). Training method included.

**Layer 4 — Database:** Connection pool, shared across all layers. Config via sibyl.toml.

## Feature Modules

| Module | Features | Source Tables | Replaces |
|--------|----------|---------------|----------|
| `play_features.py` | ~120 | `plays`, `games` | TeamOffensive, TeamDefensive, PossessionValue, Playcalling, TurnoverLuck |
| `tracking_features.py` | ~28 | `nextgen_passing/rushing/receiving` | NextGenStatsFeatures |
| `qbr_features.py` | ~18 | `qbr` | QBRFeatures |
| `opponent_features.py` | ~69 | `plays`, `games` (complex joins) | OpponentAdjusted, OpponentStrength |
| `situational_features.py` | ~27 | `games`, `coaching_staff` | Primetime, OC/DC continuity, Rest days |
| `market_features.py` | ~12 | `odds_history` | LineMovement |
| `synthetic_features.py` | ~37 | Derived from other features | SyntheticInteraction, SyntheticMomentum, ResearchDriven |
| `semantic_features.py` | ~38 | `semantic_news` + LLM | SemanticFeatureExtractor (Ollama/MLX) |

**Orchestrator:** `NFLFeatureExtractor` in `extractor.py` — calls all 8 modules, merges results, validates completeness. Graceful degradation: if a module fails, it returns NaN features and logs a warning.

## Data Ingestion

### R scripts (copied + adapted from nfl-analytics)

| Script | Data Source | Tables Written |
|--------|-------------|----------------|
| `ingest_pbp.R` | `nflfastR::load_pbp()` | `plays` |
| `ingest_current_season.R` | `nflreadr` | `games`, `plays`, `rosters` |
| `ingest_injuries.R` | `nflreadr::load_injuries()` | injury tables |
| `ingest_tracking.R` | `nflreadr` NextGen | `nextgen_*` |

### Python scripts (for REST APIs)

| Module | Data Source | Tables Written |
|--------|-------------|----------------|
| `odds_ingest.py` | The Odds API | `odds_history` |
| `scores_ingest.py` | ESPN API (public) | `games` (live scores) |
| `qbr_ingest.py` | ESPN QBR API | `qbr` |

### CLI

```
sibyl ingest nfl pbp --season 2025
sibyl ingest nfl odds --season 2025 --week 12
sibyl ingest nfl scores --live
```

R scripts called via `subprocess.run(["Rscript", script_path, ...])`.

### Schema

`schema.sql` defines all NFL tables. `sibyl db init` creates them. Idempotent writes via `INSERT ... ON CONFLICT DO UPDATE`.

## Model

- Ships with pre-trained XGBoost artifacts in `domains/nfl/models/game_outcome_v2/`
- 3 models: spread (477KB), total (449KB), win_prob (205KB) + feature_names.json + metadata.json
- `predict(contract_id, home_team, away_team, season, week)` → calls feature extractor, runs inference
- `train(seasons, validation_split)` → retrains from database
- Dependency: `xgboost` (optional `[nfl]` extra)

## Database

- `NFLDatabase` class wrapping `psycopg2` connection pool
- Config via `sibyl.toml` `[database]` section with env var interpolation
- Shared pool across all feature modules and ingestion
- Same devdb01 database as nfl-analytics (no duplication)

## Team Mapping

- `normalize_team(team: str) -> str` — LAR↔LA, SD→LAC, OAK→LV
- `CANONICAL_TEAMS` (32 current), `HISTORICAL_TEAMS`
- Used by all feature extractors and contract parser

## File Structure

```
src/sibyl/domains/nfl/
├── __init__.py
├── plugin.py               # NFLDomainPlugin (wires everything)
├── parser.py               # NFLContractParser (existing)
├── model.py                # NFLPredictionModel (XGBoost)
├── db.py                   # NFLDatabase (connection pool)
├── teams.py                # Team name normalization
├── features/
│   ├── __init__.py
│   ├── extractor.py        # NFLFeatureExtractor (orchestrator)
│   ├── play_features.py    # ~120 from plays table
│   ├── tracking_features.py # ~28 NextGen
│   ├── qbr_features.py     # ~18 QBR
│   ├── opponent_features.py # ~69 opponent-adjusted
│   ├── situational_features.py # ~27 primetime/coaching/rest
│   ├── market_features.py  # ~12 line movement
│   ├── synthetic_features.py # ~37 derived
│   └── semantic_features.py # ~38 LLM-derived
├── ingestion/
│   ├── __init__.py
│   ├── schema.sql
│   ├── ingest_pbp.R
│   ├── ingest_current_season.R
│   ├── ingest_injuries.R
│   ├── ingest_tracking.R
│   ├── odds_ingest.py
│   ├── scores_ingest.py
│   └── qbr_ingest.py
└── models/
    └── game_outcome_v2/
        ├── spread_model.json
        ├── total_model.json
        ├── win_prob_model.json
        ├── feature_names.json
        └── metadata.json
```

## New Dependencies

Added to `pyproject.toml` under `[project.optional-dependencies]`:

```toml
nfl = ["xgboost", "psycopg2-binary", "numpy", "pandas"]
```

R is a runtime dependency for ingestion only (not a Python package).

## Testing Strategy

- Unit tests for each feature module with mocked DB connections
- Integration tests against real devdb01 (gated by `@pytest.mark.integration`)
- Feature parity tests: compare sibyl output vs nfl-analytics output for known games
- Model inference tests with bundled test fixtures
- Ingestion tests with temporary tables

## Success Criteria

1. `sibyl ingest nfl pbp --season 2025` populates plays table
2. `NFLFeatureExtractor.extract(home, away, season, week)` returns 386 features
3. `NFLPredictionModel.predict(contract_id)` returns calibrated probability
4. Feature health checker blocks trades when features are stale
5. All existing 595 tests still pass
6. New NFL module tests pass (~100+ new tests)
