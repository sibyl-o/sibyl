# v17 crypto cohort — model-viability triage

**Date:** 2026-07-17 (rev. 2 — panel-hardened methodology + causal mini-retrain)
**Status:** Design (rev. 2 pending re-approval)
**Author:** operator + Claude
**Related:** `docs/runbooks/jul20-checkpoint-2026.md` §2 (P0-1); `project_v17_signal_viability_2026-07-12`; ADR-005 §5; ADR-021.

## Purpose

The v17 crypto cohort — 5 record-only DL experts (`crypto_{tft,mamba,itransformer,kan,wavenet}_v17`) that forecast per-strike `P(price > K)` for scalar-bracket event ladders — produces an honest but **degenerate** measurement stream: near-flat in strike (near-spot brackets record `P` ≈ 0.0; only far tails carry mass), with mamba skipped by the production flat-sweep tripwire every cycle (spread exactly `0.00e+00`).

A prior investigation established the cause is **not** a serving bug. The deployed models were **trained** on strikes ±5% of spot at 1/7/30-day expiries via cross-sectional sliding windows that **interleave** different (strike, expiry) grid cells across timesteps — which teaches the nets to ignore strike — but **served** on clean per-boundary sequences at tails 13–45% out with minutes-to-hours TTE (out-of-distribution on both axes).

This triage produces the evidence to choose between **candidate 1** (serve-parity retrain of the same architectures — switch training to the clean per-boundary `build_contract_sequence` construction used at serve, with real ladder strikes + hourly horizons), **candidate 4** (a new event-level shared-sequence + distributional head), or **shelve**.

An expert-panel review of the first design found the observational-only probe could give the **wrong** retrain-vs-rearchitect answer, for two reasons that this revision fixes:
1. **Construction confound.** A clean constant-strike sweep is off the *interleaved* training manifold, so a model that learned strike only in interleaved context goes flat under a clean sweep — a *one-sided* bias toward "structurally_flat / candidate 4." Fixed by a **dual probe** (clean vs interleaved).
2. **No causal proof.** "Discriminates in-dist, flat OOD" is suggestive, not proof that retraining fixes it. Fixed by **Phase 2**, a minimal serve-parity mini-retrain of one architecture as a causal positive control.

The deliverable is a **decision instrument** with two phases: Phase 1 (read-only observational, upgraded per the panel) and Phase 2 (a scoped, throwaway causal retrain probe).

---

## Phase 1 — enhanced observational diagnostic (read-only)

For each of the 5 models, two probes.

### Probe A — strike discrimination, dual construction × two regimes × isolated axes

Hold price-derived features fixed from a **real OHLCV window** (multiple windows per asset for robustness — see Aggregation), and vary the strike, in **two input constructions**:

- **clean** — a constant strike across the whole sequence (the input the model gets at *serve*; flat here = the observed problem).
- **interleaved** — vary (strike, expiry) across timesteps to mimic the *training* frame, injecting the evaluated strike at the final timestep (tests whether the model *can* represent strike at all, in the construction it was trained on).

…across **two regimes**, with the two OOD axes **separated** so a flat OOD result attributes to the right cause:

- **in-distribution** — strikes near the trained ±5% band, at trained TTEs (1/7/30 d).
- **serving-OOD, strike axis** — serving strikes (13–45% out), TTE held at an in-dist value (isolates strike extrapolation).
- **serving-OOD, TTE axis** — strike near spot, TTE swept to 5 min / 1 h (isolates temporal extrapolation).

**Grid: dense + reference-normalized.** ≥7 strike points per regime (not 3 — a coarse grid can't resolve a sharp transition). For each (asset, window, regime, TTE, construction) bucket compute a **reference spread** — the spread a strike-aware baseline produces on the *same* grid, from a Black-Scholes digital-call at the window's realized vol (or the empirical `P(S>K)` frequency). The model's discrimination is judged by **`model_spread / reference_spread`**, and buckets where the reference itself is near-flat (uninformative — deep-tail saturation) are **excluded** from the discrimination decision. This replaces the arbitrary absolute `0.05` threshold; the fear "in-dist P is saturated → false flat" is handled because a symmetric grid's reference spread is large (endpoints hit opposite tails), and buckets where it is not are dropped.

**Sensitivity metric: magnitude AND shape.** Per bucket report:
- `spread = max − min` of `P` over the strike axis;
- `spearman` = ρ(strike, `P`) — a digital call must be monotone decreasing (ρ ≈ −1); a high-spread *non-monotone* model is garbage, not discrimination;
- `mono_violation_rate` = fraction of adjacent strike pairs moving the wrong way.
A bucket counts as **discriminating** iff `spread/reference ≥ rel_threshold` (default 0.30) **AND** `spearman ≤ −0.7`. Raw values are always recorded.

**Aggregation: robust, not MAX.** Per (model, construction, regime): the model discriminates iff a **majority** (≥ ⌈n/2⌉, and ≥ 2) of *informative* buckets discriminate — across assets × windows × TTEs. MAX ("best showing") is reported as a secondary signal only; it never gates the verdict. This kills the multiple-comparisons inflation where one lucky bucket flips the call.

### The observational verdict (per model)

From the dual-construction result. The **verdict's "serving-OOD" column is the STRIKE-axis OOD regime** (strike-discrimination is the core question); the TTE-axis OOD result is reported to *attribute the cause* (does the model break on far strikes, on short horizons, or both?) but does not change the retrain-vs-rearchitect class:

| clean in-dist | interleaved in-dist | serving-OOD (strike) | verdict | reading |
|---|---|---|---|---|
| discriminates | — | flat | `ood_flat` | discriminates on the input it gets, flat only from OOD strikes → retrain candidate 1 |
| flat | discriminates | flat | `construction_flat` | can represent strike, but only in interleaved context → serve-parity retrain (the clean-construction switch) is candidate 1's exact lever |
| flat | flat | flat | `structurally_flat` | flat even in the training construction → architecture is the constraint → candidate 4 |
| discriminates | — | discriminates | `viable` | already usable |

Note the new `construction_flat` class: the single most important panel finding. A model that discriminates interleaved but is flat clean is **retrain-viable** (candidate 1 switches training to the clean construction), and the old design would have mislabeled it `structurally_flat` → candidate 4. `construction_flat` counts toward `n_retrain_viable`.

### Probe B — dead-head check (for models flat in *both* constructions)

Distinguishes a collapsed/saturated net from a strike-blind one. **Guarded against harness false-positives:** compute the variance of the actual **input feature vectors** across the sweep first; only judge output variance if inputs genuinely differ (`input_feature_spread > floor`). If inputs collapse, the *probe* is broken (e.g. the strike/TTE metadata isn't reaching the features — the acknowledged TTE-key risk) — report `probe_degenerate`, never `dead`. Then:
- `output_variance < dead_var` over genuinely-distinct inputs → `dead` (decisive, architecture-agnostic);
- best-effort final-layer weight L2 / activation saturation from the loaded module — corroborating, `None` if unreachable.

### Weak band

`spread/reference` in `[0.05, rel_threshold)` (weakly sensitive) is its **own** class (`weak`), not lumped into `structurally_flat` (which biases toward candidate 4) and not counted as retrain-viable — it lands in the `mixed` recommendation bucket.

---

## Phase 2 — causal mini-retrain positive control

Phase 1 is strong evidence; Phase 2 makes the fork **causal**. Pick ONE target architecture — default the most informative Phase-1 result: a `construction_flat` or `ood_flat` model (whose Phase-1 result predicts candidate-1 success), or, if all are `structurally_flat`, one of those (to test whether the architecture "wakes up" on clean data at all).

Minimal serve-parity retrain, deliberately NOT the production seam:
1. **Data:** reuse `build_bracket_training_set` (`training/bracket_sequences.py`) to produce a SMALL serve-parity `(X, y)` slice — the same `build_contract_sequence` clean construction, with strikes sampled from the **serving** distribution (real ladder tails) and hourly horizons. Confirm/extend its strike/TTE sampling to cover the serving range (Phase-2 task 1, characterized like the original TTE probe).
2. **Train:** a throwaway loop — instantiate the target architecture's torch module, a few epochs of BCE on the slice, early-stop on a held-out split. No hyperparameter tuning, no full data, no ensemble. Save a scratch checkpoint + a minimal `train_meta.json` (feature_cols) so `SingleExpertPredictor` can load it.
3. **Re-probe:** run Phase-1 Probe A (clean construction, serving-OOD regime) on the retrained scratch model.
4. **Causal verdict:** `retrain_restores_discrimination = (post-retrain clean serving-OOD discriminates) and (pre-retrain did not)`. TRUE → candidate 1 is causally validated for that architecture. FALSE → candidate 1 would not fix it → candidate 4 (or the problem is deeper than the input construction).

**Phase 2 is NOT read-only** — it trains a throwaway model. Hard constraints: writes ONLY to a scratch dir (`data/research/triage_probe/` or a tmp dir); NEVER writes to `models/crypto_*_v17/`, NEVER registers a model (no `model_registry` row), NEVER deploys, NEVER touches the running cohort. The scratch model exists only to be re-probed and discarded.

---

## Architecture

Two committed scripts sharing the Phase-1 pure units:

- `scripts/triage_v17_cohort.py` — Phase 1 (observational). Pure units + a read-only CLI.
- `scripts/triage_v17_retrain_probe.py` — Phase 2 (causal). Imports Phase-1 probe units; adds the data-slice + throwaway-train + re-probe.

Phase-1 pure, torch-free units:
```
enumerate_cohort(config)            → [CohortMember]
build_probe_grid(spot, cfg)         → [ProbePoint(strike, tte_days, regime, construction)]   (pure)
reference_spread(grid, spot, vol)   → {bucket: float}          (pure: BS-digital or empirical)
sequence_for(point, prices, ...)    → np.ndarray | None        (reuses serve-time build_contract_sequence; clean AND interleaved)
strike_stats(probs, grid)           → {bucket: {spread, spearman, mono_violation}}   (pure)
aggregate(stats, reference, cfg)    → {construction: {regime: DiscResult}}           (pure: majority-of-informative-buckets)
deadhead_probe(predict, seqs, ...)  → DeadHeadStats            (input-guarded)
classify(agg, deadhead, thr)        → Verdict                  (pure: the dual-construction table)
summarize(verdicts)                 → {..., recommendation}    (pure)
```
Phase-2 units (script 2): `build_serveparity_slice(...)`, `train_probe_model(arch, X, y, out_dir)`, `causal_verdict(pre, post)`.

- **Reuse, not re-implement, the serve path.** Both constructions build via the real `build_contract_sequence` (`sequence_builder.py:47`); boundary metadata replicates `cohort_shadow_daemon.py::_boundary_metadata`. A "flat" result cannot be a harness artifact.
- **Models load via `SingleExpertPredictor(model_id=..., models_root=..., architecture=...)`** — exposes `.predict(seq) → SingleExpertPrediction.probability`, `.lookback`, `.feature_cols`.
- **Price data** from `CryptoPriceService.get_prices(asset, lookback_bars)` (the daemon's source); `CryptoDataStore(data_dir)` + `CryptoFeatureExtractor(interval)` mirror `run_crypto_v17_cohort_shadow.py:89-96`.

## Output schema

`data/research/v17_cohort_triage_<ts>.json` (Phase 1) records, per model: per-bucket `{spread, spread_over_reference, spearman, mono_violation}` for each (construction, regime, asset, window, tte); `deadhead`; and the `verdict` ∈ {`viable`, `ood_flat`, `construction_flat`, `structurally_flat`, `weak`, `dead`, `probe_degenerate`}. Plus `summary` with `n_retrain_viable` (= viable + ood_flat + construction_flat), the class lists, and `recommendation` ∈ {`candidate_1`, `candidate_4`, `mixed`, `shelve`}. Phase 2 appends `causal: {target, retrain_restores_discrimination, pre_spread, post_spread}` to a companion `..._causal.json`.

Recommendation rule (advisory; raw evidence + the Phase-2 causal result are the deliverable). Panel-converged to fix an asymmetry — candidate_4 is the more radical intervention (new architecture, breaks v17 continuity), so a single-architecture (TFT) causal *failure* must NOT redirect the whole cohort to a rewrite when the observational count is healthy; and TFT's causal result licenses the data-fix **mechanism** (serve-parity construction is architecture-agnostic), not per-architecture success. Evaluated in precedence order:

1. `n_retrain_viable == 0` and `n_structurally_flat < 3` → **shelve**. (The `n_structurally_flat < 3` guard is load-bearing: structurally-flat models are never retrain-viable, so a cohort with ≥3 structurally-flat models has `n_retrain_viable == 0` by construction — an unconditional rule 1 would pre-empt rule 4 and make **candidate_4** unreachable. Structural flatness is the positive signal *for* rearchitecting, so it must defer to rule 4, not to shelve.)
2. `n_retrain_viable ≥ 3` and `n_dead ≤ 1` and (`retrain_restores_discrimination == TRUE` **or** TFT ∉ retrain-viable) → **candidate_1**. (If TFT itself is not retrain-viable, its causal outcome says little about the promising architectures, so the count governs.)
3. `n_retrain_viable ≥ 3` and `n_dead ≤ 1` and `retrain_restores_discrimination == FALSE` and TFT ∈ retrain-viable → **mixed** — "observational supports targeted retrain, but the TFT causal test failed; a cohort-wide retrain is not licensed on one architecture's failure — consider a second-architecture causal spot-check (≈+1 Phase-2 run)".
4. `n_structurally_flat ≥ 3` and `retrain_restores_discrimination != TRUE` → **candidate_4**.
5. `n_structurally_flat ≥ 3` and `retrain_restores_discrimination == TRUE` → **mixed** — "observational says structural but the causal fix worked; the observational probe may be over-classifying — reconcile before rearchitecting".
6. else → **mixed**.

Every headline carries a scope tag: *single-architecture (TFT) causal result; the other four are observationally scored — the causal result validates the data-fix mechanism, not per-architecture success. Full per-arch certainty needs causal runs on the other four (≈5× Phase-2 cost).*

## Thresholds (defaults; `--config`-tunable; raw values always reported)

- `rel_threshold = 0.30` — a discriminating bucket must reach 30% of its reference spread.
- `spearman_max = -0.7` — monotonicity gate for "discriminates".
- `weak_rel_band = [0.05, 0.30)` — the `weak` class.
- `reference_floor` — a bucket is *informative* only if its reference spread exceeds this (else excluded).
- `input_feature_floor` — dead-head input-distinctness guard.
- `dead_var = 1e-6` — output-variance dead threshold.

## Constraints & non-goals

- **Phase 1 read-only** — forward passes only; writes exactly one research JSON; never a model/serving-path/measurement row; no shared-module edits (`event_ladder`, `bracket_scan`, `crypto_bracket_fields`, `sequence_builder`, `single_expert_predictor`, the daemon).
- **Phase 2 trains a throwaway model** — scratch dir only; never `models/crypto_*_v17/`, never the registry, never deployed. It reuses `build_bracket_training_set` and instantiates an architecture module directly; it does NOT implement the production `train_on_sequences` seam (that is candidate 1 proper).
- **Not the fix.** Neither phase ships a production model, a serving change, or a new cohort identity. The retrain-or-rearchitect build is the NEXT, separately-planned deliverable, chosen by this one's output.
- **Runs where artifacts + price data live** (gmk primary). Phase 1 is re-runnable post-(real)-retrain as the acceptance test.

## Testing

Phase-1 pure units, torch-free (inject fake predictor / fake prices / fake sequence-builder):
- `build_probe_grid` — dense strike grid, both constructions, in-dist + both isolated OOD axes present.
- `reference_spread` — a BS-digital reference is large on a symmetric near-money grid, near-0 on a deep-saturated bucket (→ excluded).
- `strike_stats` — monotone-decreasing probs → large spread + ρ≈−1 + 0 violations; a non-monotone spike → large spread but ρ≉−1 + high violations (→ NOT discriminating); constant → 0 spread.
- `aggregate` — majority-of-informative rule: one lucky bucket does NOT flip to "discriminates"; ≥⌈n/2⌉ needed; uninformative buckets excluded.
- `classify` — the full dual-construction table incl. the new `construction_flat` row and `weak`.
- `deadhead_probe` — input-guard: identical inputs → `probe_degenerate` (not `dead`); genuinely-distinct constant-output → `dead`; varying-output → alive.
- `summarize` — recommendation branches incl. the Phase-2-causal override.
- one fixture-driven end-to-end Phase-1 run (fake predictor + fake prices), torch-free.

Phase-2 units: `build_serveparity_slice` shape/coverage (fake store); `causal_verdict` truth table (pure). The throwaway `train_probe_model` gets one tiny smoke test (2 samples, 1 epoch, CPU) asserting it produces a loadable checkpoint — the only test that touches torch, marked/skippable if torch is absent.

Live: Phase 1 on gmk against the 5 real models (confirm mamba `dead`/`probe_degenerate`, populated verdicts); Phase 2 on gmk for the one target arch (confirm the causal verdict renders). Neither is a CI test.

## Live Phase-1 result (2026-07-17, gmk, 5 real models, BTC+ETH, read-only)

Result below is the **final run**, with the whole-branch-review fixes in place — in particular the dead-head input-distinctness guard now treats a non-finite `input_feature_spread` as `probe_degenerate` instead of silently asserting `dead`/`structurally_flat`. (A first run, before that fix, reported mamba `dead` and itransformer/wavenet `structurally_flat`; those labels were exactly the over-claiming the guard now prevents, because the inputs are NaN-unverifiable — see below.)

| Model | Verdict | clean/in-dist best_rel | Note |
|---|---|---|---|
| crypto_kan_v17 | construction_flat | clean 0/6, interleaved 4/6 | learned strike only in the training frame — the one salvageable model; BTC-dominant (per-asset clean best_rel 0.72 BTC vs 0.23 ETH); not both-flat, so the dead-head probe didn't run |
| crypto_tft_v17 | probe_degenerate (weak) | 0.18 | both-flat; dead-head can't verify input distinctness (NaN spread). Output variance 5.8e-4 recorded |
| crypto_mamba_v17 | probe_degenerate | 0.00 | both-flat; output variance 1.2e-35 (recorded) — very likely a genuinely dead head, but unprovable while inputs are NaN |
| crypto_itransformer_v17 | probe_degenerate | 0.007 | both-flat; output variance 1.5e-6 recorded |
| crypto_wavenet_v17 | probe_degenerate | 0.024 | both-flat; output variance 1.5e-5 recorded |

Recommendation: **`mixed`** (1 retrain-viable, 0 structural, 0 dead; **4 probe_degenerate**). Per the rule, no causal result can move this (candidate_1 needs ≥3 retrain-viable; candidate_4 needs ≥3 structurally-flat).

**Data-quality finding (load-bearing) — and why 4 of 5 read `probe_degenerate`:** the dead-head probe's `input_feature_spread` is **NaN for all 5 models** — the crypto feature set carries a large NaN family (CEX order-book block, NaN until the capture daemon's first enable), so the models are served heavily-NaN sequences. This is a *separate, upstream* candidate cause of strike-blindness, and it **confounds** any construction-only causal test: kan's construction_flat signature cannot be cleanly attributed to the construction bug vs. which features happen to be non-NaN in each frame. The tool's honest response is `probe_degenerate` for every both-flat model — it refuses to grade a model it cannot cleanly measure. The output variances are still recorded (so mamba's 1.2e-35 dead-head signal is not lost); they just don't earn a `dead` label while inputs are unverifiable.

**Decision (backed by a 6-model expert panel, 2026-07-17): defer Phase 2.** The reusable half (`build_serveparity_slice`) is genuine candidate_1 infrastructure, but building the causal probe now would yield an uninterpretable result. The real performance lever is upstream.

**Forward plan:**
1. Fix the CEX order-book capture so that feature block populates (kill the NaN).
2. Re-run this Phase-1 triage on clean data; confirm `input_feature_spread` is real.
3. If kan still shows `construction_flat` on clean inputs, pursue a targeted kan serve-parity retrain (candidate_1), reusing `build_serveparity_slice`.
4. mamba's output variance (1.2e-35) is dead-head-like and robust to the data fix, but its formal verdict stays `probe_degenerate` until inputs are clean — retire it if desired, but the tool won't assert `dead` on unverifiable inputs.
