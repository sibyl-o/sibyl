# 03 — Feature extraction

Per-domain extractor catalog. Feature count claimed (CLAUDE.md / registry) vs counted heuristically from `feature_names()` body.

## Source-of-truth heuristic

The audit container can't import each extractor (xgboost/pandas/sklearn not installed under uv constraint), so feature counts are approximated by:
1. Reading `domains/<d>/extractor.py` (or `features/extractor.py`) directly.
2. Locating the `feature_names(self)` method.
3. Regex-counting unique `'feature_key'`-shaped string literals in the file.

True authority: the model's `metadata.json` `n_features` field (`models/<id>/metadata.json`). This is what production loads.

## Per-domain inventory

| Domain | Extractor class | File:line | LOC | Heuristic keys | Production model `n_features` |
|---|---|---|---|---|---|
| equities | `EquitiesFeatureExtractor` | `domains/equities/extractor.py:791` (feature_names) | 3,873 | ~123 in main file (subextractors contribute the rest) | **97** (`equities_v7`) |
| crypto | `CryptoFeatureExtractor` | `domains/crypto/features/extractor.py:484` | 2,889 | ~112 | **53** (`crypto_v16b` post-PR #72 NaN sweep) |
| weather | `WeatherFeatureExtractor` | `domains/weather/feature_extractor.py` | 517 | inline | **34** (`weather_v2`) |
| economics | `EconomicsFeatureExtractor` | `domains/economics/features.py:142` | 1,097 | ~75 | **15** (`economics_bayesian_v3` — see T1 in `04-model-training.md`) |
| mlb | `MLBFeatureExtractor` | `domains/mlb/features/extractor.py:219` | 300 (orchestrator) + 6 subextractors | inline | **53** (`mlb_v1`) |
| nhl | `NHLFeatureExtractor` | `domains/nhl/features/extractor.py:190` | 265 + 7 subextractors | inline | **54** (`nhl_v1`) |
| nfl | `NFLFeatureExtractor` | `domains/nfl/features/extractor.py` | 218 (orchestrator) + 8 subextractors in `features/` | inline | **418** (`nfl_v3`) |

The gap between "heuristic keys in main file" and "production n_features" is because:
- **Equities**: heuristic 123 vs prod 97 — `equities_v7` uses a curated allowlist (`configs/equities_feature_allowlist_v1.txt`) of 97 features pruned from ~479 emitted by the full extractor (CLAUDE.md "Equities feature catalog 445 → 479 (+34) post-2026-05-09").
- **Crypto**: heuristic 112 vs prod 53 — Boruta-SHAP selected 53 features for `crypto_v16b` from 138-keyed extractor output (per CLAUDE.md "NaN: 138/214 → 130/214 (+8) → 20/53 → 0/53" from 2026-05-10 session).
- **NFL**: 418 prod features come from 8 subextractors in `domains/nfl/features/` — `play_features.py` (40k LOC), `opponent_features.py` (48k LOC), `synthetic_features.py`, `qbr_features.py`, `situational_features.py`, `market_features.py`, `semantic_features.py`.

## Feature allowlists / configs

| File | Purpose | Used by |
|---|---|---|
| `configs/equities_feature_allowlist_v1.txt` | 97 features for equities_v7 production | `EquitiesModelTrainer` `feature_allowlist_file` param |
| `configs/equities_feature_allowlist_v2.txt` | extended allowlist for v8 experiments | research configs |
| `configs/equities_value_features.txt` | value-side allowlist for ValuePortfolioBuilder | `equities/value_portfolio.py` |
| `configs/equities_universe_liquid_v1.txt` / `v2.txt` | ticker universes | trainer + scanner |
| `configs/equities_watchlist.toml` | non-Russell-3000 names to track | `equities/scanner.py` |
| `configs/festina_universe.txt` | NVDA / MSFT / AAPL / MU / AVGO / AMD / ORCL / INTC / CRM / LRCX (+more) — Festina-eligible | `cli/festina_cli.py` |

## Subextractor structure (where heuristic counts undercount)

### Equities

Beyond `extractor.py` itself, equities feeds:
- `macro_features.py` (9k LOC) — VIX / yield curve / DXY / FOMC / cross-domain regime
- `regime_features.py` (14k LOC) — credit spread / breakeven / fed funds / HY / ICSA
- `sector_extractor.py` (22k LOC) — sector relative strength + rotation
- `technical_indicators.py` — SMA/RSI/MACD/Bollinger/ATR/OBV/Stoch/Williams
- `ownership_signals.py` + `dark_pool_signals.py` + `factor_timing.py` — alternative
- `dl_factor_alpha.py` + `dl_stacker.py` — DL stacker stage
- `llm_analyst.py` — Claude scores: management / moat / risk / catalysts / conviction
- 22 other per-signal modules (insider / earnings / quality / growth / etc)

CLAUDE.md says "434 features (technical+fundamental+LLM+macro+SOTA value)" for equities. Reality: 479 emit-able post-2026-05-09; 97 selected for production.

### Crypto

`features/extractor.py:484` orchestrates:
- `liquidity_features.py` (5k LOC)
- `lob_features.py` (6k LOC)
- `microstructure_features.py` (14k LOC) — Kyle lambda / Hawkes intensity / trade imbalance / order flow toxicity
- `options_features.py` (3k LOC)
- + 200+ feature keys defined in main extractor

CryptoFeatureExtractor receives `coinmetrics_data` / `exchange_flow_data` / `defi_data` / `onchain_data` from the plugin's `get_prediction_context` (PR `ee5187de` 2026-05-10). Pre-PR these arrived as `None` and silently NaN'd 8 features.

### NFL

`domains/nfl/features/` has 8 submodules (play_features through synthetic_features). Each builds its own feature batch from PG queries. Orchestrator `extractor.py:218` calls them sequentially and merges.

### MLB

`domains/mlb/features/extractor.py` orchestrates 12 sub-extractors via `_safe_merge` (per CLAUDE.md "~151 features incl. Glicko-2/weather/platoon").

### NHL

`domains/nhl/features/extractor.py:190` orchestrates 7 sub-extractors (goaltending / offense / defense / situational / momentum / matchup / market).

## NaN profile (last training run, from `metadata.json`)

Each domain's last training run records NaN proportions per-feature. Quick samples:

| Domain | Last train | Notable NaN stats |
|---|---|---|
| crypto_v16b | 2026-05-10 | 0/53 NaN post-PR `cce4442d` (on-chain features used literal day counts) |
| equities_v7 | 2026-04-12 | n_features_original prior to allowlist filter — see `models/equities_v7/metadata.json` |
| nfl_v3 | 2026-05-10 | 418 features survived pruning |

`crypto_v16b/metadata.json` further records `va_width_median: 0.006` (Venn-Abers calibration width) and `decay_halflife_days: 90` per CLAUDE.md.

## Feature versioning & schema

`domains/base.py:_validate_feature_schema` enforces feature-name consistency between trainer + predictor. Mismatched schemas → trainer fails to load.

No formal `feature_schema.json` per-domain yet. Phase B item #16: emit a `feature_schema.json` alongside `metadata.json` and validate at predict-time. Catches the "trainer expected 97 features, predictor got 96" silent failures of the type that hit crypto pre-PR `ee5187de`.

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| F1 | WARN | No single CLI to print feature counts per domain. Operator can't quickly answer "did equities lose a feature between v7 and v8c?" without diffing two metadata.json. Phase B: `sibyl equities feature-count --model equities_v7` returns 97 + names. | `cli/equities_cli.py` |
| F2 | WARN | Heuristic key counts (regex match on quoted lowercase identifiers) don't capture features built dynamically via f-strings (e.g. `f"sector_rs_{sector}"`). True count needs an `import + call` test in CI. | aggregate |
| F3 | INFO | Each domain produces a `metadata.json` with `features`, `n_features`, and metrics — the right shape for a `feature_schema.json` consolidator in Phase B. | `models/<id>/metadata.json` |
| F4 | INFO | Equities v8 levers (`residualize_target` + `rank_normalize` + `use_meta_features`) **empirically degrade** (rank_ic 0.1094, −21% vs v7 per CLAUDE.md). Forensic at `data/equities_v8_levers_forensic.md`. Defaults stay False. Ablate one at a time, not stacked. | `data/equities_v8_levers_forensic.md` |
| F5 | INFO | Crypto's 8-extractor wide footprint (extractor + 4 features/ + onchain_llm + chart_vision + RAG retriever + 12-expert stacker) makes this the most surface-exposed domain. Per-extractor NaN attribution exists; PR `cce4442d` fixed the on-chain literal-day-count bug. | `domains/crypto/features/*` |
