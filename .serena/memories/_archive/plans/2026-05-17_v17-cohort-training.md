# Plan — Train the v17 crypto cohort (TFT/Mamba/iTransformer/KAN/WaveNet)

## Context

PR #158 shipped the **substrate** for differentiated v17 challengers:
`ChallengerSpec.model_id_filter`, the binary scorer's per-challenger
filter, `ValidatorOutcomeRecorder` lifting `model_id` from
`signal.metadata`, and `scripts/seed_crypto_v17_cohort.py` registering
5 specs into the crypto tournament. Each spec carries its expected
`model_id` (`crypto_tft_v17`, `crypto_mamba_v17`, …).

**Today** each cohort challenger shows `n=0 (insufficient)` on the
leaderboard because no signal has been written with
`metadata["model_id"] = "crypto_tft_v17"` (or any of the other four).
That requires three things this plan delivers:

1. A trained model per architecture, registered under its expected
   `model_id` in `models/registry.json`.
2. A single-expert inference path that loads only that architecture and
   emits a signal whose `metadata["model_id"]` matches the trained
   model's id. The existing `CryptoPredictionModel` loads the same five
   architectures as **sub-experts of an ensemble** parent — that path
   tags signals with the ensemble's id, not the sub-expert's, so it
   can't differentiate v17 cohort members on the leaderboard. A new
   thin wrapper is the smallest change.
3. Wiring that runs all five wrappers alongside production so each
   architecture's predictions accumulate in `validator_outcomes.jsonl`
   tagged with the right `model_id`.

## What does NOT block this plan

- **Production routing**. The v17 cohort is **shadow only** — its
  signals enter the validator-outcome ledger for tournament scoring but
  never reach `LiveTrader`'s execution path. The 4-week paper-soak
  gate (ADR-004 §7) + auto-promote criteria (PR #158's
  `is_auto_promotable`) gate any later promotion to shadow_production.
- **Training the 5 models simultaneously**. Each is independent — see
  the parallel-clumping section below. Mac M4 ROCm GPU has limited
  VRAM for concurrent runs; gmk's NucBox CPU is the practical fallback
  for any pair that can't co-resident.

---

## What ships in this plan

### Phase 1 · Trainer + registry contract (1-2 days)

Each of `{tft,mamba,itransformer,kan,wavenet}_trainer.py` exposes a
`.train(df, feature_cols, label_col, ...) -> Model` method whose output
has a `.save(path)` method. None of them register into the model
registry today.

Add (in one PR per architecture, or one bundle since they're disjoint):

| Surface | Change |
|---|---|
| `src/sibyl/domains/crypto/<arch>_trainer.py` | Add `Trainer.train_and_register(*, sample_df, feature_cols, model_id, output_root, registry, **train_kwargs)` that calls `.train(...)` then registers `model_id` in `registry` with `path = output_root/<arch>/`. Default `model_id = "crypto_<arch>_v17"`. |
| `src/sibyl/models/registry.py` (verify only) | Confirm `register_model(model_id, path, status="experimental", domain="crypto", **meta)` accepts the new ids. (Already supports this — no code change expected.) |
| `scripts/train_crypto_v17_cohort.py` (new) | One-shot training driver. Reads sample DataFrame via existing `sample_generation.py`, dispatches to per-arch `train_and_register`, writes a summary JSON line for routine consumption. CLI: `--arch tft mamba ...`, `--epochs N`, `--lookback K`, `--gpu`, `--dry-run`. |

**Why the new driver instead of bare trainer calls**: the existing
`CryptoModelTrainer` is the XGBoost / ensemble trainer and produces a
parent `crypto_vN` model. The v17 cohort needs 5 separate models, so
calling the existing trainer with `--arch tft` semantics would
overload it. A focused script keeps the parent trainer untouched and
each architecture's args explicit.

### Phase 2 · Single-expert inference wrapper (1 day)

A new `src/sibyl/domains/crypto/single_expert_predictor.py` (or a flag
on `CryptoPredictionModel`) that:

- Loads exactly one of the five architectures from
  `models/<model_id>/<arch>/` (subdir matches `_ExpertSpec.subdir`).
- Runs only that expert's `predict(...)` and returns the raw
  probability — no ensemble aggregation, no Bayesian/stacker layer.
- Wraps the raw probability in a Signal whose `metadata["model_id"]`
  equals the loaded model_id.

The 5 architectures already exist in `_EXPERT_SPECS`
(`crypto/model.py:80–155`), so the wrapper reuses the load helpers and
the `_load_expert(spec)` path. The only new code is the routing
("just this one expert") and the `metadata["model_id"]` stamp.

Calibration: the v17 raw outputs are uncalibrated DL probabilities; a
Platt or Beta calibrator fit on a small held-out crypto outcomes
window mirrors what the production ensemble already does. Cohort
challengers don't strictly need calibration to score on Brier-skill
(it's scoring vs realized outcomes, not vs market price), but
miscalibrated probabilities give worse Brier scores, so a one-shot
calibration after training is in scope.

### Phase 3 · Shadow signal production (0.5 day)

A new `sibyl-paper-crypto-v17-cohort.service` systemd user unit (or
extension to `sibyl-paper-crypto.service`) runs the 5 wrappers on the
same schedule as the production crypto paper trader. Each wrapper
records its `ClaudeValidationResult` via the existing
`record_decision()` path; `ValidatorOutcomeRecorder` joins them on
settlement and writes 5 rows per settled contract (one per wrapper)
into `validator_outcomes.jsonl` — each row carries the wrapper's
`model_id`.

Result: after ~30 settled contracts, each cohort challenger has a
non-trivial Brier-skill estimate, and the tournament leaderboard
ranks them. After ~120 settlements, the strict-gate auto-promote
criteria (`is_auto_promotable`) become reachable.

### Phase 4 · Tests + smoke verification (0.5 day)

| Surface | Test |
|---|---|
| `tests/unit/domains/crypto/test_v17_trainer_registers.py` | One test per architecture: trainer outputs a model, save path exists, registry contains the model_id with status=experimental. |
| `tests/unit/domains/crypto/test_single_expert_predictor.py` | Mock-loaded expert returns a Signal with `metadata["model_id"]` matching the load arg. |
| `tests/integration/test_v17_cohort_end_to_end.py` | (Marked `-m integration`.) Train mini-cohort against a synthetic samples DataFrame, run wrapper, settle 30 synthetic contracts, score the tournament, assert all 5 challengers have `n_observations >= 2`. |

---

## Per-architecture detail

All five share the same temporal-split sample DataFrame (from
`crypto/training/sample_generation.py`) and the same label column. Only
hyperparameters and architecture-specific configs differ. Sensible
defaults that should produce a baseline-quality model without tuning:

| Arch | Lookback | Epochs | Batch | Notes |
|---|---|---|---|---|
| TFT | 30 | 40 | 64 | GRN+multi-horizon already shipped in `tft_trainer.py`; default heads should be fine for v17 baseline. |
| Mamba | 30 | 50 | 64 | `d_model=64, d_state=16, n_layers=4` from `MambaTrainer.train` defaults. |
| iTransformer | 30 | 40 | 64 | Inverted-attention defaults; tune `d_model` after v17 baseline. |
| KAN | 30 | 50 | 64 | Edge-activation count is the lever; small grid (4/8/16) after baseline. |
| WaveNet | 60 | 30 | 32 | Dilated convs benefit from longer lookback; `n_layers=8` baseline. |

These are starting points, not tuned configurations. Re-tuning is a
follow-up after each model has 4 weekly leaderboard rounds.

---

## Compute budget

ROCm GPU (`get_device()` returns `cuda` on Mac M4 ROCm 6.4) accelerates
the four PyTorch-based trainers (TFT, Mamba, iTransformer, WaveNet) by
roughly 5–8× vs CPU. KAN's edge-activation kernels are partially
unsupported on ROCm — accept CPU fallback (`KAN_DEVICE=cpu` env hint)
to avoid the silent slowdown.

Estimated wall-clock per architecture against ~50k sample rows:

| Arch | GPU | CPU |
|---|---|---|
| TFT | ~15 min | ~90 min |
| Mamba | ~20 min | ~120 min |
| iTransformer | ~10 min | ~70 min |
| KAN | n/a (CPU only) | ~45 min |
| WaveNet | ~25 min | ~150 min |

**Memory constraint**: M4 has 16 GB unified VRAM. TFT+WaveNet
co-resident is feasible; Mamba's expanded-state SSM kernels +
WaveNet's dilated stack peak around 9 GB each, so don't co-run those
two. Safe pairs: `{TFT, KAN-on-CPU}`, `{Mamba alone}`, `{WaveNet alone}`,
`{iTransformer, KAN-on-CPU}`. Total wall-clock if pipelined sensibly:
~90 min on GPU + a ~45 min CPU run for KAN (concurrent with any GPU
run).

gmk fallback: CPU-only, but its 16-core Xeon has more parallelism than
M4 CPU. Useful for any architecture whose ROCm support is flaky
(seen historically: WaveNet's dilated-conv backward pass has
occasionally errored on ROCm; KAN is full CPU).

---

## Parallel-session clumping

The 5 trainers share zero source files outside their own trainer.py
and model.py, so distinct Claude sessions can train them concurrently
without git collisions. The single-expert wrapper + the new
training-driver script are the only shared surfaces:

```
┌──────────────────────────────────────────────────────────────────────────┐
│ Session A · Trainer+driver substrate (Phase 1) — sequential, day 1       │
│  Surface: scripts/train_crypto_v17_cohort.py (new),                      │
│           src/sibyl/domains/crypto/{tft,mamba,itransformer,kan,wavenet}_ │
│             trainer.py — add `train_and_register` methods,               │
│           src/sibyl/domains/crypto/single_expert_predictor.py (new)      │
│  Order: Substrate before any actual training. One PR.                    │
└──────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────┐
│ Sessions B-F · Per-architecture training (Phase 2-3) — parallel, day 2   │
│  Each session: cd ../sibyl-v17-<arch>; train one arch end-to-end.        │
│   * Calls scripts/train_crypto_v17_cohort.py --arch <arch>               │
│   * Registers crypto_<arch>_v17 in models/registry.json                  │
│   * Adds tests + a 1-line entry to TODOS.md                              │
│  Branch: claude/v17-<arch>-2026-05-XX                                    │
│  Disjoint output dirs: models/crypto_tft_v17/, models/crypto_mamba_v17/,│
│    etc. Disjoint registry rows. No file conflicts.                       │
└──────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────┐
│ Session G · Wire shadow paper trader for cohort (Phase 3 last mile)      │
│  Surface: deploy/systemd-user/sibyl-paper-crypto-v17-cohort.{service,    │
│             timer},                                                       │
│           configs/paper_crypto_v17_cohort.toml (new),                    │
│           src/sibyl/cli/factory.py (register cohort path)                │
│  Depends on: all 5 sessions B-F merged. Last to ship.                    │
└──────────────────────────────────────────────────────────────────────────┘
```

**Conflict-risk summary**:

| Pair | Shared file | Mitigation |
|---|---|---|
| A ↔ B-F | trainer.py files | A adds the method, B-F use it but don't edit. Order: A merges first, B-F branch from main after. |
| B ↔ F | `models/registry.json` | Each writes a different row. Conflicts at merge if both write the same registry line — keep edits to add-only blocks; let `registry.py.register_model()` do the insertion at runtime so the on-disk diff is just an append. |
| G ↔ B-F | none | G depends on B-F output (registry rows + saved models) but doesn't share source files. |

---

## Evaluation criteria

### Tournament Brier-skill targets (per leaderboard round)

Each round's Brier score = `mean((predicted_prob - actual_outcome)²)`
over the 30-day window. The Brier-skill = `1 - brier`. Baselines:

- Crypto tournament `baseline_ic = 0.75` (i.e. Brier ≤ 0.25).
- crypto_v16b production model is the reference for "production
  quality"; v17 cohort members aiming for shadow_production need to
  out-score it.

### Auto-promote gate (already shipped in `tournament.py`)

`Tournament.is_auto_promotable` requires:
1. `mean_ic >= baseline_ic + 0.02` (Brier-skill ≥ 0.77, i.e. Brier
   ≤ 0.23).
2. `consecutive_lead_rounds >= 4`.
3. `deflated_sharpe >= 0.6` (Bailey-Lopez de Prado DSR clears the
   best-of-N-trials selection bias).

A v17 cohort member that clears these is auto-promoted to
shadow_production. Promotion to **live** still requires operator
`/promote_from_shadow` (ADR-004 §7) — auto path is bounded by ADR-005.

### Cold-start expectations

- First weekly round: ~20–40 settled contracts → `n_observations` per
  challenger ≈ 20–40 (1 outcome row per challenger per contract).
- 4-week consecutive-lead streak requires ~120 settled contracts —
  roughly Q3 2026 at current crypto-paper volume.

---

## Risks + open questions

1. **Single-expert calibration drift.** The five architectures are
   currently calibrated only as ensemble inputs (the parent's stacker
   absorbs miscalibration). Standalone, miscalibrated TFT/Mamba probs
   may produce Brier-skill below baseline despite good ranking
   information. Mitigation: a one-shot Platt/Beta calibration after
   each training run (Phase 1, ~50 LOC each).

2. **ROCm flakes**. WaveNet backward pass has historically errored on
   ROCm 6.4. Mitigation: per-arch `--device cpu` override in
   `train_crypto_v17_cohort.py`, and gmk fallback for any arch that
   refuses to run on M4.

3. **Sample-generation drift between v17 training and shadow
   inference**. If the training script uses `sample_generation.py` at
   commit X but the shadow paper trader uses commit Y, feature
   misalignment leaks in silently. Mitigation: write the sample
   generator's git commit hash into each model's `config.json`;
   inference compares + warns on mismatch.

4. **Validator-outcome row volume**. Each settled contract now produces
   5 rows instead of 1 (one per cohort member). Crypto paper does
   ~5–20 settlements/day, so ~25–100 new rows/day — well within the
   JSONL ledger's scale ceiling, but worth watching for the
   `summarize()` window growing past ~10k rows / 90 days.

5. **Order-of-operations with `scripts/seed_crypto_v17_cohort.py`**.
   The seed script registers the ChallengerSpecs immediately; if it
   runs before any model is trained, the leaderboard shows 5 challengers
   with `n=0 (insufficient)` indefinitely. That's mildly noisy but
   not a bug — the message communicates the right state. Operators
   reading the dashboard should see this as a "training pending" hint,
   not a regression. Document this in the dashboard's tournament pane.

---

## Verification

After Phase 3 ships, the following pass:

- `models/registry.json` contains 5 rows: `crypto_tft_v17`,
  `crypto_mamba_v17`, `crypto_itransformer_v17`, `crypto_kan_v17`,
  `crypto_wavenet_v17` — each with status=experimental, domain=crypto,
  `path` pointing at a real directory with weights.
- `sibyl-paper-crypto-v17-cohort.service` is active on gmk.
- After 48h of shadow operation, `data/validator_outcomes.jsonl`
  contains at least 50 rows with non-null `model_id` matching one of
  the five cohort ids.
- `uv run python scripts/tournament_round.py --domain crypto` produces
  a leaderboard where all 5 cohort challengers have
  `n_observations >= 2`.
- `sibyl audit pipeline` flags no new findings.

---

## Sizing

| Phase | Effort | Owner-day estimate |
|---|---|---|
| 1 — trainer + driver | M | 1–2 days |
| 2 — single-expert wrapper | M | 1 day |
| 3 — shadow service wiring | S | 0.5 day |
| 4 — tests | S | 0.5 day |
| Per-arch training (5×) | S each | 0.25 day each (mostly waiting on GPU) |
| **Total** | **M-to-L** | **~5 days serial, ~3 days with parallel sessions** |

---

## Critical files

| File | Role |
|---|---|
| `src/sibyl/research/tournament.py` | (no edits — `ChallengerSpec.model_id_filter` already shipped in PR #158) |
| `src/sibyl/research/tournament_registry.py` | (no edits) |
| `src/sibyl/trading/validator_outcome_ledger.py` | (no edits — `model_id` passthrough already shipped) |
| `scripts/seed_crypto_v17_cohort.py` | (no edits — specs already registered) |
| `scripts/train_crypto_v17_cohort.py` | **new — Phase 1** |
| `src/sibyl/domains/crypto/single_expert_predictor.py` | **new — Phase 2** |
| `src/sibyl/domains/crypto/{tft,mamba,itransformer,kan,wavenet}_trainer.py` | **add `train_and_register` — Phase 1** |
| `deploy/systemd-user/sibyl-paper-crypto-v17-cohort.{service,timer}` | **new — Phase 3** |
| `configs/paper_crypto_v17_cohort.toml` | **new — Phase 3** |
| `tests/unit/domains/crypto/test_v17_*.py` | **new — Phase 4** |
| `tests/integration/test_v17_cohort_end_to_end.py` | **new — Phase 4 (-m integration)** |
