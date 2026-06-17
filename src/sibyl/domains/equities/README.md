# Equities Domain

Cross-sectional equity ranking over the S&P 500 — the **canonical primary production strategy** for Sibyl. A LightGBM LambdaRank ranker scores the universe each week; the [Festina](festina/) operating discipline turns those scores into a conviction-gated portfolio (HOLD/WATCH/TRIM/EXIT) with a shadow book. Signals route to equities brokers (Public.com, Alpaca, IBKR) rather than Kalshi binary contracts.

## Model Performance

| Metric | v7 (production) | v8c (shadow soak) |
|--------|:---------------:|:-----------------:|
| Rank IC | **0.139** | 0.112 |
| IR | **1.056** | — |
| Horizon | 252d | 252d |
| Total features | 434 | 434 |
| Surviving features | 97 | 102 |
| Model | LightGBM LambdaRank | LightGBM LambdaRank |
| Status | **Production (frozen)** | 4-week paper soak vs v7 |

> **Version policy.** v7 is frozen — `LiveTrader(mode='production')` reads only v7. v8c is a shadow challenger and cannot auto-promote to live without operator approval plus the full gate (IC, IR, hit, corr-vs-v7, DSR, PBO). The v8 alpha levers (`residualize_target` + `rank_normalize` + `use_meta_features`) **empirically degrade** vs v7 when stacked — keep their defaults `False` and ablate one at a time. See [`CLAUDE.md`](../../../../CLAUDE.md) → *Equities model version policy*.

### Prediction Pipeline

```
S&P 500 universe ──▶ Feature assembly (434 features)
                          │
        ┌─────────────┬───┴────────┬──────────────┬──────────────┐
        ▼             ▼            ▼              ▼              ▼
    Technical     Fundamental    Value         Macro        Claude LLM
    indicators    momentum /     factors       features      analyst
                  quality        (gkx_*)                     (zero-shot)
        │             │            │              │              │
        └─────────────┴────────────┴──────────────┴──────────────┘
                          ▼
              LightGBM LambdaRank (cross-sectional, 252d)
                          │
                          ▼
              ConvictionComposite (Festina)
                          │
                          ▼
              ConvictionAllocator (SLSQP) ──▶ HOLD / WATCH / TRIM / EXIT
                          │
                          ▼
              Shadow portfolio ──▶ broker (Public/Alpaca/IBKR)
```

## Data Sources

| Source | Provides |
|--------|----------|
| Polygon | Price / volume bars |
| FMP | Fundamentals, estimates, ownership |
| SEC EDGAR | Filings (filing analyzer) |
| Unusual Whales (UW) | Options flow, dark-pool, alt-data |

Raw data lands in Parquet (`data/`); features are assembled by `equity_feature_assembly.py` / `extractor.py`.

## Key Modules

| Module | Purpose |
|--------|---------|
| `listwise_ranker.py` | LightGBM LambdaRank cross-sectional ranker (the v7 model) |
| `model.py` / `plugin.py` / `parser.py` | `EquitiesPredictionModel` + domain plugin + ticker routing |
| `trainer.py` / `pretrainer.py` / `labeling.py` | Walk-forward training + label construction |
| `backtest.py` | Walk-forward backtester |
| `festina/` | Festina operating-mode subpackage (conviction composite, allocator, shadow book) |
| `value_portfolio.py` | `ValuePortfolioBuilder` |
| `factor_timing.py` / `ownership_signals.py` / `sector_rotation.py` | Factor-timing, ownership, sector overlays |
| `llm_analyst.py` / `llm_zero_shot.py` | Claude LLM analyst features |
| `bayesian_expert.py` | `EquitiesBayesianExpert` (sector-regime Stan posterior → prior) |
| `feature_catalog.py` | Computable-feature oracle: `equities_feature_catalog()` = extractor names ∪ v7's trained names (~351); `under_used_features()` = the ~254 extractor columns v7 pruned. Grounds the synthesizer prompt, validates hypotheses at emission, seeds the deterministic proposer. |
| `challenger_trainer.py` | Cheap abbreviated LightGBM trainer for tournament `feature_additions` challengers — the "synthesizer emits computable features" closure (the synthesizer/proposer emit catalog-grounded additions; this trains a differentiated variant the tournament can score on merit). Never auto-promotes. |

## Operating Mode

Equities runs under **Festina** (ADR-002): weekly cadence, conviction composite, shadow portfolio, and a HOLD/WATCH/TRIM/EXIT gate. The futures overlay (ADR-003) sits as a parallel layer above the equity book, allocated by `PortfolioOrchestrator` at a configurable `futures_share` (default 0.30) alongside Festina at `equity_share` (default 0.70).
