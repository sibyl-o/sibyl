# Equities Domain

Cross-sectional equity ranking over the S&P 500 — the **canonical primary production strategy** for Sibyl. A LightGBM LambdaRank ranker scores the universe each week; the [Festina](festina/) operating discipline turns those scores into a conviction-gated portfolio (HOLD/WATCH/TRIM/EXIT) with a shadow book. Signals route to equities brokers (Public.com, Alpaca, IBKR) rather than Kalshi binary contracts.

## Model Performance

| Metric | v7 (production) |
|--------|:---------------:|
| Rank IC | **0.0474** (ADR-028 rebaseline; 0.139 retired) |
| IR | **1.331** |
| Challenger gate bar | 0.0563 / IR 1.88 (v7's recipe retrained on shared-calendar cross-sections) |
| Horizon | 252d |
| Total features | 434 |
| Surviving features | 97 |
| Model | LightGBM LambdaRank |
| Status | **Production (frozen)** |

> **Version policy.** v7 is frozen — `LiveTrader(mode='production')` reads only v7. There is NO usable shadow: the `equities_v8_use_meta_features_2026-05-31` label is label VOID (2026-09-01; artifact lost, retired-basis metrics — see `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`) (v8c was demoted 2026-05-31). The v8 alpha levers' "empirically degrade" result was pre-ADR-028 and is INVALIDATED — defaults stay `False` as a pending-retest policy, retested one lever at a time via the pre-registration above. Full policy text: [`docs/OPERATING_CONTEXT.md`](../../../../docs/OPERATING_CONTEXT.md) → *Equities model version policy* (moved out of `CLAUDE.md` 2026-09-09; `CLAUDE.md` keeps only the GATE-BAR-vs-reported rule).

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
| `draw_series.py` | The append-only equities draw-series contract — ONE definition, TWO writers (`scripts/harvest_equities_draws.py` back-fills from disk; `EquitiesModelTrainer` appends live via `append_live_row`). `read_artifact` fail-closes on `metrics.basis` and records every refusal with a reason in a sibling `.skipped.jsonl`; `draw_id_for` is content-derived and path-independent so archiving or re-harvesting an artifact cannot mint a second row, and `replicate_group_for` (identity minus `trained_at`) is what a consumer **must collapse on before taking any moment** — counting VS-10 determinism replicates twice biases the sd NARROW, and TODOS VS-20 derives a halt floor as `reference − k·sd`, so narrower RAISES the floor and halts a healthy book. Each row also carries `code_build_sha` / `code_build_sha_source` (`resolve_code_build`, read back by `code_regime_of`): the git sha of the code that computed the features, recorded **beside** `basis` and deliberately **outside** the identity digest — a build stamp inside an identity hash forks the replicate groups on every deploy and an append-only series then never accumulates. Three distinguishable states: key absent = a row predating the field, key null = build asked for and unavailable, else the sha. Never defaulted to the reader's own build. |
| `paired_lever_trial.py` | VS-10 decision module for a pre-registered two-arm lever retrain: reads each arm-seed's `rank_ic_per_period.json` sidecar, pairs per-date ΔIC by seed, applies pinned `TrialThresholds` (a mechanical feasibility gate on the baseline seeds' scatter with one pre-registered K-extension, then KILL / HOLD / PROCEED on the paired ΔIC with sign-consistency across seeds; PROCEED also needs the strict 0.0563 bar; identity/cohort mismatches and a series that disagrees with the ICs recomputed from the predictions are INVALID) and simulates its own null through the same `classify` path. Decision-support only — never promotes or registers. Driver: `scripts/run_equities_paired_retrain.py`; pre-reg `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`. |
| `draw_series.py` | The equities draw-series contract — ONE row definition + `draw_id` / `replicate_group` identity, shared by its TWO writers (`EquitiesModelTrainer` appends live; `scripts/harvest_equities_draws.py` back-fills from artifacts) so a live row and a later harvest of the same artifact collapse to one. A drifted identity hash would SPLIT one observation into two and bias the dispersion NARROW; the VS-20 consumer derives its halt floor as `reference − k·sd`, so narrower means a higher floor and a healthy book halted, silently and permanently (the series is append-only). Pure stdlib; `CURRENT_BASIS` restates `trainer.SAMPLING_BASIS`, pinned by `tests/unit/domains/equities/test_draw_series_live_hook.py::test_the_trainer_basis_constant_matches_the_series_gate` rather than by import. |

## Operating Mode

Equities runs under **Festina** (ADR-002): weekly cadence, conviction composite, shadow portfolio, and a HOLD/WATCH/TRIM/EXIT gate. The futures overlay (ADR-003) sits as a parallel layer above the equity book, allocated by `PortfolioOrchestrator` at a configurable `futures_share` (default 0.30) alongside Festina at `equity_share` (default 0.70).
