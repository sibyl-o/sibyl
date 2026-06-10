# Equities challenger training (feature_additions keystone)

**Status (2026-06-10):** slice 1 shipped — `src/sibyl/domains/equities/challenger_trainer.py`. Slices 2–3 deferred (below).

## Problem

A tournament `ChallengerSpec` (`src/sibyl/research/tournament.py`) can propose:

- `feature_subset` — a *restriction* of the parent model's features. **Handled** by
  score-time ablation: `ValueScorer.predict_features(allowed_features=...)`
  (`src/sibyl/domains/equities/backtest.py`) feeds non-subset features as NaN, so
  subset challengers score differently (#835).
- `feature_additions` — features *beyond* the parent's set. **Was unhandled.**
  Ablation can only restrict to features the model already knows, so an additions
  challenger had no trained model and scored byte-identically to its parent
  (flywheel audit #3 / re-audit 2026-06-10). The tournament couldn't tell it apart.

The keystone: train a real, *cheap* model on `parent features ∪ additions`, written
to `models/<challenger>/`, so the tournament scores it as a genuinely different model.

## Design

The full equities trainer (`EquitiesModelTrainer.train()`, `domains/equities/trainer.py`)
already writes `models/<id>/{model.json,feature_names.json,metadata.json,…}` and
supports a **feature allowlist file** (`feature_allowlist_file`, one feature/line —
it keeps only matrix columns in the list). We reuse it with cheap knobs.

**Cheap is deliberate.** The tournament needs a *differentiated ranking signal* to
compare challengers, not a production model. A winner still goes through the full
ADR-005 promotion gate (proper retrain + 6-metric validation) and operator sign-off
before any live capital — challenger training never auto-promotes.

### Slice 1 — `challenger_trainer.py` (shipped)

- `build_challenger_trainer_config(parent_model_dir, feature_additions, output_dir, …)`
  — **pure** assembly: reads parent `feature_names.json`, builds the allowlist
  `parent ∪ additions`, writes `<output_dir>/feature_allowlist.txt`, returns an
  abbreviated config: `model_type=lambdarank`, `target_horizon_days=252` (v7-faithful),
  small `n_estimators` (60), `use_boruta/compute_pbo/multi_horizon=False`, and the v8
  alpha levers OFF (they degrade vs v7 — CLAUDE.md). Fully unit-tested, no data access.
- `train_challenger_model(spec, parent_model_dir, output_dir, …)` — thin wrapper:
  build the config, run `EquitiesModelTrainer`. Data-dependent (needs the equities
  store), so it's exercised by integration/operator runs, not the unit suite.

### Slice 2 — train-on-demand wiring (deferred)

In `scripts/tournament_round.py` (`process_ticket`), when a challenger has
`feature_additions` and `models/<challenger>/` does not exist yet, call
`train_challenger_model` before its first round (it currently only *scores*, never
trains). Guard cost: only equities, only additions challengers, only once per
challenger; log + skip if the data store is unavailable so a round never hard-fails.

### Slice 3 — addition materializability guard (deferred)

The allowlist only *keeps* columns the `EquitiesFeatureExtractor` actually produces,
so an addition the extractor doesn't emit is silently dropped — the model then equals
the parent again. Each new addition must be a named feature the extractor can compute
(often a fetcher + signal dict). Add a guard that warns (or fails the round with a
clear note) when a declared addition is absent from the assembled feature matrix, so
a "trained" challenger that secretly equals its parent is visible rather than silent.
