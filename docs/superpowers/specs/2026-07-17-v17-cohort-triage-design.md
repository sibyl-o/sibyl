# v17 crypto cohort — model-viability triage

**Date:** 2026-07-17
**Status:** Design (approved for planning)
**Author:** operator + Claude
**Related:** `docs/runbooks/jul20-checkpoint-2026.md` §2 (P0-1); `project_v17_signal_viability_2026-07-12`; ADR-005 §5; ADR-021.

## Purpose

The v17 crypto cohort — 5 record-only DL experts (`crypto_{tft,mamba,itransformer,kan,wavenet}_v17`) that forecast per-strike `P(price > K)` for scalar-bracket event ladders — produces an honest but **degenerate** measurement stream: the models are near-flat in strike (all near-spot brackets record `P` ≈ 0.0; only the far tails carry model-specific mass), one member (mamba) is skipped by the flat-sweep tripwire **every** cycle (spread exactly `0.00e+00`), and another (itransformer) intermittently.

A prior investigation established the cause is **not** a serving bug (sequences build at every boundary; honest-skip has never fired live). The deployed models were **trained** on strikes ±5% of spot at 1/7/30-day expiries (`DEFAULT_STRIKE_PCTS=(0.95,1.00,1.05)`, `DEFAULT_EXPIRY_DAYS=(1,7,30)` — `scripts/train_crypto_v17_cohort.py:69-70`), but **served** at tails 13–45% out with minutes-to-hours TTE — out-of-distribution on both axes — and the cross-sectional training windows teach the nets to ignore strike.

This triage is the **first, cheap, measurement-first step** (per an expert-panel consult, unanimous: fix the measurement before chasing the ADR-005 §5 "≥5 diverse experts" count, else you certify noise). It produces the evidence to choose between:

- **Candidate 1** — serve-parity retrain of the same architectures (lower risk, keeps a structurally strike-weak per-boundary architecture);
- **Candidate 4** — a new event-level shared-sequence + distributional head (higher ceiling, breaks v17 continuity);
- **Shelve** — if too few members are viable to be worth either.

It is a **decision instrument**, not a fix. It writes no model, touches no serving path, and writes nothing to the measurement stream.

## The decisive diagnostic

Two probes per model. The first is the one that turns "we think it's OOD" into "we know", and it is what separates candidate 1 from candidate 4:

### Probe A — in-distribution vs OOD strike discrimination

Hold the ~99 price-derived features **fixed** (one real recent OHLCV window per asset) and sweep **only the boundary** across a moneyness grid, at several TTEs, in two regimes:

- **In-distribution:** strikes at ±5% of spot (the training grid), TTE ∈ {1, 7, 30} days.
- **Serving-OOD:** strikes across ±(5–45)% of spot, TTE ∈ {5 min, 1 h} (the real event distribution).

For each (model, regime, TTE) measure **strike sensitivity** = the spread of `P(S>K)` across the strike axis (`max − min`, plus `std`, reported raw). The interpretation:

| in-dist spread | OOD spread | verdict | implication |
|---|---|---|---|
| discriminates | flat | **`ood_flat`** | OOD distribution is the cause → **candidate 1** (retrain) will help |
| flat | flat | **`structurally_flat`** | architecture/weights are the constraint → **candidate 4** |
| discriminates | discriminates | **`viable`** | already usable (surprising; possible) |

"discriminates" and "flat" are threshold bands (below), but the **raw spreads are always reported** so the verdict is auditable, not threshold-brittle.

### Probe B — dead-head check (for any model flat in *both* regimes, esp. mamba)

Distinguishes a **collapsed/saturated net** (a fresh retrain of the same arch may not help — drop or re-init the member) from a merely strike-blind one:

1. **Output invariance:** feed N sequences with genuinely different moneyness; if output variance `< 1e-6` (bit-identical regardless of input), the net ignores its input entirely → `dead`.
2. **Weight/activation inspection:** final-layer weight L2 norm near zero, or terminal activations saturated to one value — corroborating evidence, reported as diagnostics, not the sole verdict.

## Architecture

A single committed script, `scripts/triage_v17_cohort.py`, decomposed into pure, independently-testable units:

```
enumerate_cohort()          → [model_id, ...]           (which v17 models exist under models/)
build_probe_grid(spot, cfg) → [ProbePoint(strike, tte, regime), ...]   (pure)
load_price_window(asset)    → pd.DataFrame              (CryptoPriceService.get_prices)
sequence_for(point, prices) → np.ndarray | None         (reuses serve-time build_contract_sequence)
run_model(predictor, seqs)  → [prob, ...]               (predictor.predict; forward-pass only)
strike_spread(probs, grid)  → SpreadStats               (pure: per-(regime,tte) max-min + std)
deadhead_probe(predictor)   → DeadHeadStats             (output-invariance + weight/activation)
classify(spread, deadhead)  → Verdict                   (pure: the table above + thresholds)
```

- **Reuse, not re-implement, the serve path.** `sequence_for` calls the *identical* `build_contract_sequence(*, extractor, prices, metadata, as_of, lookback, feature_names, ...)` (`sequence_builder.py:47`) and constructs the boundary metadata via the same `_boundary_metadata(ref_meta, boundary)` mechanism the daemon uses (`cohort_shadow_daemon.py:491` — sets `strike=boundary`, `price_above` type, so moneyness `= log(spot/boundary)`). This guarantees the probe has **zero** train/serve skew of its own; a "flat" result cannot be an artifact of the harness.
- **Models load via `SingleExpertPredictor(model_id, models_root)`** (`single_expert_predictor.py:140`), which reads `feature_cols` from `train_meta.json` (the cohort's frozen 106-name schema) and exposes `predict(feature_sequence) → SingleExpertPrediction.probability ∈ [0,1]` (`:355`) and `predict_batch` (`:415`). The feature_cols come from each model's own `train_meta.json` so the probe uses each model's real serving schema.
- **Price data** comes from `CryptoPriceService.get_prices(asset, lookback_bars)` (the same source the daemon uses — `cohort_shadow_daemon.py:366,431`), fetched once per asset (BTC, ETH) and reused across the whole grid.

## Data flow

```
# Phase 1 — collect per-(model, asset) spreads over the grid
for asset in {BTC, ETH}:
    prices = load_price_window(asset)                 # one real window, fixed
    spot   = prices.close.iloc[-1]
    grid   = build_probe_grid(spot, cfg)              # in-dist + OOD strikes × TTEs
    for model_id in enumerate_cohort():
        pred  = SingleExpertPredictor(model_id, root)
        seqs  = [sequence_for(pt, prices) for pt in grid]  # serve-time builder
        probs = run_model(pred, seqs)
        spreads[model_id][asset] = strike_spread(probs, grid)   # per (regime, tte)

# Phase 2 — classify each model ONCE, aggregating across assets
for model_id in enumerate_cohort():
    agg = aggregate_spreads(spreads[model_id])        # see aggregation rule below
    dh  = deadhead_probe(preds[model_id]) if agg.flat_everywhere else None
    verdict[model_id] = classify(agg, dh)
report = summarize(verdict, spreads)                  # per-model evidence + cohort recommendation
write_json(report, "data/research/v17_cohort_triage_<ts>.json")
```

**Aggregation rule (`aggregate_spreads`, pure).** A model gets ONE verdict, not one per asset. Aggregate conservatively toward "can this model discriminate strike at all":
- `in_dist = max` over {assets × in-dist TTEs} of the in-dist spread — the model's *best* showing in the regime it was trained for. If it can discriminate strike anywhere in-distribution, it is not architecturally dead.
- `ood = max` over {assets × OOD TTEs} of the OOD spread — flat OOD only if flat across *every* asset/TTE.
- `flat_everywhere = (in_dist < flat_spread) and (ood < flat_spread)` — the trigger for Probe B.

**Weak-band handling.** `in_dist` in the `[flat_spread, discriminates_spread)` band (e.g. itransformer's live `9.14e-04`… `~0.01`) does NOT count as "discriminates": the verdict is `structurally_flat` (a weakly-strike-sensitive model is not a clean candidate-1 win) but carries a `"weak": true` flag so it is visibly distinct from a hard-flat model and from a dead one. Only a clean `ood_flat` (`in_dist ≥ discriminates_spread` AND `ood < flat_spread`) counts toward `n_retrain_viable`.

## Output schema

`data/research/v17_cohort_triage_<ISO8601>.json` (a research artifact, gitignored like siblings; the script also prints a human summary table):

```json
{
  "generated_at": "2026-07-17T...Z",
  "spot": {"BTC": 63000.0, "ETH": 2600.0},
  "grid": {"in_dist_strike_pcts": [...], "ood_strike_pcts": [...],
           "in_dist_tte_days": [1,7,30], "ood_tte_hours": [0.083, 1.0]},
  "thresholds": {"discriminates_spread": 0.05, "flat_spread": 1e-3, "dead_var": 1e-6},
  "models": {
    "crypto_mamba_v17": {
      "per_asset": {"BTC": {"in_dist_spread": {"1d": 0.002, "7d": 0.003, "30d": 0.001},
                            "ood_spread":     {"5m": 0.0,   "1h": 0.0}},
                    "ETH": {...}},
      "deadhead": {"output_variance": 0.0, "final_layer_l2": 0.0004, "saturated": true},
      "verdict": "dead"
    },
    "...": {...}
  },
  "summary": {
    "viable": [...], "ood_flat": [...], "structurally_flat": [...], "dead": [...],
    "n_retrain_viable": 3,
    "recommendation": "candidate_1",
    "rationale": "3/5 discriminate in-distribution but flat OOD (retrain-fixable); mamba dead; ..."
  }
}
```

`recommendation` ∈ {`candidate_1`, `candidate_4`, `mixed`, `shelve`} by rule:
`candidate_1` if `n_retrain_viable ≥ 3` and no more than 1 `dead`; `candidate_4` if the majority are `structurally_flat` (retrain won't create diversity); `mixed`/`shelve` at the boundaries — but the recommendation is **advisory**; the raw per-model evidence is the deliverable, and the retrain-vs-architecture call remains an operator+panel decision made *with* this data.

## Thresholds (defaults, tunable via `--config`; raw values always reported)

- `flat_spread = 1e-3` — reuse the daemon's `FLAT_SWEEP_EPS` so "flat" here means the same thing it means in production.
- `discriminates_spread = 0.05` — a real survival function should move ≥ 5 probability points across a ±5% strike range; below `flat_spread` is flat; the 1e-3–0.05 band is reported as `weak` and flagged.
- `dead_var = 1e-6` — output variance below this across distinct-moneyness inputs = the net ignores input.

## Constraints & non-goals

- **Read-only.** Loads model artifacts and runs forward passes only. Writes exactly one research JSON under `data/research/`. Never writes a model, a calibrator sidecar, `validator_decisions.jsonl`, or any `alpha_event_ledger` row; never imports or invokes the serving/recording path.
- **No shared-module edits.** Does not touch `event_ladder`, `bracket_scan`, or `crypto_bracket_fields` (they also serve the production P1b stream + the mandatory live-confirmation gate). The triage lives entirely in the new script + its tests.
- **Not a fix.** No retrain, no serving change, no new model identity, no measurement-stream contact — those are the *next* deliverable, chosen by this one's output.
- **Runs where the artifacts + price data live.** Primary run on gmk (models under `models/`, `CryptoPriceService` reachable). Committed so it re-runs anywhere the crypto data store is populated; re-run post-retrain, it is the **acceptance test** for candidate 1 (OOD spread must become non-flat).

## Testing

Unit tests (`tests/unit/scripts/test_triage_v17_cohort.py`), all pure-unit — no gmk, no real models, no network:

- `build_probe_grid` — in-dist strikes land at ±5%, OOD strikes span the configured range, both TTE sets present; grid is deterministic.
- `strike_spread` — a synthetic monotone-in-K prob vector yields a large spread; a constant vector yields 0; per-(regime,tte) bucketing is correct.
- `classify` — the full truth table: (discriminates, flat)→`ood_flat`; (flat, flat)+dead→`dead`; (flat, flat)+not-dead→`structurally_flat`; (discriminates, discriminates)→`viable`; the `weak` band flagged.
- `deadhead_probe` — a fake predictor returning a constant → `dead` (variance 0); a fake predictor varying with input → not dead. (Model loading + `build_contract_sequence` are injected/faked so the tests never need torch or real artifacts.)
- `summarize` / `recommendation` rule — the count-based branch table.

A single fixture-driven end-to-end test wires the pure units together with a fake predictor and a fake price frame to prove the data flow, still torch-free.

Live smoke (not a CI test): run once on gmk against the 5 real models, eyeball the JSON, confirm mamba reads `dead` and the report renders.
