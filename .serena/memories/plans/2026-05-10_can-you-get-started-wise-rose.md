# Stage 3 — Train 5 DL Experts on Equities + Wire DL Stacker

## Context

Equities v7 is the canonical production model (LightGBM LambdaRank, IC=0.139). Today its prediction pipeline blends only the v7 LambdaRank score with a Bayesian macro-regime expert and a horizon ensemble (`equities/model.py:472-495`). Crypto's parallel `DirichletStacker` was disabled in 2026-04-05 because production only wired 2 of 16 experts (`crypto/model.py:918-930`); the same risk applies to any equities stacker until ≥5 diverse DL experts ship.

This plan ports 5 maximally-diverse DL architectures from crypto to equities, replaces their classification objective with **MSE on 21d forward returns** (matching the trainer's primary horizon), trains them as new sibling experts under `models/equities_v8d/`, builds a rank-IC-weighted stacker that aggregates expert predicted returns + v7's LambdaRank score, and registers `equities_v8d` so the existing tournament can auto-promote it.

The infrastructure is mostly ready: `EquitiesPredictionModel._load_dl_experts` already looks for sibling dirs with `config.json` (fail-silent), and `_load_stacker` already reads `stacker.json`. We populate, we don't rebuild.

After Stage 3, the equities pipeline produces calibrated multi-expert probabilities, unblocking PPO RL execution and OCaml deep-hedger NN training (deferred to ADR-006).

### Cross-plan ordering (heads up)

- **Plan C Stream 7a regenerates `models/registry.json` via `sibyl model rescan`.** Slice D's v8d registry write **must land after Stream 7a** — or use the post-7a registry as the base — to avoid being clobbered.
- **No collision in Slices A-C.** They touch only new files in `src/sibyl/domains/equities/dl_experts/`, plus `src/sibyl/domains/equities/dl_stacker.py` (new), and a small extension to `src/sibyl/domains/equities/model.py` behind a `use_dl_stacker` flag.
- **Stage 3b (crypto v17 DL experts)** stays explicitly deferred until the parallel crypto session merges. Do not start it concurrently.

### Design decisions (already made)

- **Loss:** MSE on 21d forward return per ticker (regression head). Output is predicted forward return.
- **Stacker:** Rank-IC-weighted convex combination over (5 experts + v7) predicted/observed scores — adapts the Dirichlet posterior pattern from `learning/dirichlet_stacker.py` to a continuous-score aggregation. The output is a continuous score in v7's units; cross-sectional ranking is unchanged.
- **Sibling-dir layout** (matches existing equities convention, NOT the `<expert>.pt` flat layout in the original plan): each expert lives at `models/equities_v8d/<expert>/` with `config.json` + `model.pt`.
- **v8d as v7+DL overlay:** v8d's `model.json` (LightGBM main) is copied from v7 unchanged. Slice D writes `target_horizon_days=21` for DL experts vs v7's 252d main; the stacker handles the horizon mismatch by treating each as a separate signal source.

---

## Slice A — Scaffold + PatchTST end-to-end (~3-4 days, ~600 LoC)

PatchTST is the cleanest crypto template (single linear training path, no V2 branches; reference: `crypto/patch_tst_trainer.py:40-91`). Ship it first end-to-end so the scaffold is validated before adding 4 more experts.

### Files to create

1. **`src/sibyl/domains/equities/dl_experts/__init__.py`** — package marker, public re-exports.

2. **`src/sibyl/domains/equities/dl_experts/_shared.py`** (~150 LoC) — utilities reused by all 5 trainers:
   - `build_cross_sectional_sequences(panel_df, feature_cols, lookback) -> tuple[Tensor, Tensor, list]` — per-ticker time-series sequences for DL ingestion. Returns `(X, y, group_ids)` where group_ids preserve the (ticker, as_of) tuple for IC scoring.
   - `compute_forward_return_labels(panel_df, horizon_days=21) -> pd.Series` — uses `equities/labeling.py:TargetGenerator.compute_returns()` (line 25-43) but materializes a single horizon (not the multi-horizon list).
   - `temporal_train_val_split(X, y, groups, val_frac=0.2)` — chronological split (no shuffle), val is most recent 20%.
   - `EquitiesDLExpertConfig` dataclass — common hyperparams (lookback=60, n_epochs=50, patience=8, batch_size=256, lr=1e-3, val_frac=0.2, random_state=42).
   - `save_expert_checkpoint(model, path, config)` and `load_expert_checkpoint(path)` — write `<dir>/config.json` + `<dir>/model.pt`, mirroring crypto's pattern (`crypto/chronos_lite.py:272-290`).

3. **`src/sibyl/domains/equities/dl_experts/patch_tst_trainer.py`** (~350 LoC) — port from `crypto/patch_tst_trainer.py`:
   - `PatchTSTEquitiesModel` class — patch-based attention; reuse `crypto/patch_tst_model.py` architecture (no equities changes needed; it's just a sequence encoder + MLP head).
   - **Replace head:** swap the sigmoid output for a linear regression head (single scalar, no activation).
   - **Replace loss:** `nn.MSELoss()` instead of `nn.BCELoss()` (line 166 in crypto).
   - **Reuse:** `get_device()` from `learning/device.py:38`, the early-stopping scaffold (line 211-283 of crypto's TFT), the temporal val split.
   - `PatchTSTEquitiesTrainer.train(panel_df, feature_cols, *, config) -> PatchTSTEquitiesModel` — top-level entrypoint.
   - Persist to `models/equities_v8d/patch_tst/` via `save_expert_checkpoint`.

### Tests

- **`tests/unit/domains/equities/dl_experts/test_patch_tst_trainer.py`** (~120 LoC):
  - `test_build_sequences_shapes` — synthetic 5-ticker × 200-day panel → verify sequence shape `(N, 60, n_features)`, group_ids count.
  - `test_forward_return_labels_horizon` — verify 21d shift is correct.
  - `test_train_val_split_chronological` — verify val is the *most recent* slice, not random.
  - `test_patch_tst_smoke` — train for 2 epochs on tiny synthetic data, confirm checkpoint+config written, confirm loaded model produces finite predictions.

### Verification (Slice A)

```bash
uv run pytest tests/unit/domains/equities/dl_experts/ -q
uv run python -c "
from sibyl.domains.equities.dl_experts.patch_tst_trainer import PatchTSTEquitiesTrainer
# Smoke run on a tiny panel; confirms end-to-end imports work.
"
ls models/equities_v8d/patch_tst/{config.json,model.pt}  # should exist after a real training run
```

---

## Slice B — Remaining 4 experts (~5-7 days, ~1400 LoC)

With the scaffold validated, port the 4 remaining trainers. Each follows the PatchTST pattern: regression head, MSE loss, sibling-dir checkpoint via shared utilities.

### Files to create

1. **`src/sibyl/domains/equities/dl_experts/tft_trainer.py`** — port from `crypto/tft_trainer.py:61-336`. Skip the V2 multi-horizon/quantile branches (we only need single-horizon regression). Reuse `crypto/tft_model.py` as the architecture.

2. **`src/sibyl/domains/equities/dl_experts/mamba_trainer.py`** — port from `crypto/mamba_trainer.py`. State-space architecture; same regression-head swap.

3. **`src/sibyl/domains/equities/dl_experts/kan_trainer.py`** — port from `crypto/kan_trainer.py`. Spline-based; same regression-head swap.

4. **`src/sibyl/domains/equities/dl_experts/chronos_lite_trainer.py`** — port from `crypto/chronos_lite.py:189-549`. **Special case:** ChronosLite ingests raw OHLCV and computes returns internally (`_build_ohlcv_returns`, line 340-385). For equities, the input is already a feature panel — strip the OHLCV transformation, feed the feature DataFrame directly. Inherit from `SequenceExpert` like the crypto version.

### Per-trainer architecture deltas

For each, **only these changes** vs crypto:
- Output layer: linear scalar (no sigmoid).
- Loss: `nn.MSELoss()`.
- Label generator: replace per-row binary label with `compute_forward_return_labels(horizon_days=21)` from `_shared.py`.
- Sequence builder: use `build_cross_sectional_sequences` from `_shared.py` (handles per-ticker time-series correctly).
- Checkpoint path: `models/equities_v8d/<expert>/`.

### Tests

- **`tests/unit/domains/equities/dl_experts/test_<expert>_trainer.py`** for each — same smoke test pattern as PatchTST: synthetic panel, 2-epoch training, verify checkpoint shape, verify loaded model produces finite predictions on holdout.

### Verification (Slice B)

```bash
uv run pytest tests/unit/domains/equities/dl_experts/ -q
# Real training run (gmk; uses ROCm GPU per CLAUDE.md):
uv run python -m sibyl.domains.equities.dl_experts.train_all  # see Slice D for entry point
ls models/equities_v8d/{tft,patch_tst,mamba,kan,chronos_lite}/{config.json,model.pt}
```

---

## Slice C — DL stacker + model integration (~3-5 days, ~400 LoC + ~80 LoC delta)

### Files to create

1. **`src/sibyl/domains/equities/dl_stacker.py`** (~250 LoC) — rank-IC-weighted convex combiner.
   - **Why not reuse `learning/dirichlet_stacker.py` directly:** that stacker operates on probability dicts and updates Dirichlet alphas via likelihood under a Bernoulli model. Our experts emit continuous predicted returns. We need a continuous-score aggregator: rank-IC of each expert's predictions vs realized forward returns over a rolling window, mapped to convex weights via softmax-normalization.
   - **Class:** `EquitiesDLStacker`
     - `__init__(expert_names, decay=0.95, min_weight=0.01, window_days=60)` — exponential decay on rolling rank-IC, floor on per-expert weight.
     - `weights() -> dict[str, float]` — softmax-normalized rolling rank-IC.
     - `combine(expert_scores: dict[str, float]) -> float` — weighted sum of expert predicted returns + v7's LambdaRank score (treated as one of the experts).
     - `update(expert_scores_history: dict[str, list[float]], realized_returns: list[float]) -> None` — recompute rolling rank-IC; update internal state.
     - `fit(expert_predictions, realized_returns)` — batch initialization from validation set.
     - `save(path)` / `load(path)` — JSON persistence (mirroring `dirichlet_stacker.py:290-321`).

2. **`tests/unit/domains/equities/test_dl_stacker.py`** (~150 LoC):
   - `test_perfect_expert_dominates_weight` — synthetic data where one expert has perfect rank correlation; verify it gets ~all weight.
   - `test_uncorrelated_expert_floored` — uncorrelated expert; verify weight floor (0.01) holds.
   - `test_combine_continuous_output` — verify combined score is finite and in a sane range.
   - `test_save_load_roundtrip` — JSON persistence preserves weights.

### Files to edit

3. **`src/sibyl/domains/equities/model.py`** (~80 LoC delta):
   - Add `use_dl_stacker: bool = False` to `EquitiesPredictionModel.__init__`.
   - In `_load_dl_experts` (existing at lines 239-282), extend the loader to recognize the 5 new sibling dirs (`patch_tst/`, `mamba/`, `kan/`, `chronos_lite/`; `tft/` is already there but the loader currently expects the old skeleton — verify and reuse).
   - In `predict_full` (lines 346-545), when `use_dl_stacker=True` AND all 5 expert checkpoints loaded, route the expert outputs + v7 score through `EquitiesDLStacker.combine()` instead of the existing 50/50 ml/bayesian blend (line 472-476). Default path (use_dl_stacker=False) unchanged — v7 baseline preserved.
   - Add `expert_scores` and `stacker_weights` to the returned dict for downstream observability.

### Verification (Slice C)

```bash
uv run pytest tests/unit/domains/equities/test_dl_stacker.py -q
# Smoke a v8d prediction with the flag on:
uv run python -c "
from sibyl.domains.equities.model import EquitiesPredictionModel
m = EquitiesPredictionModel(model_dir='models/equities_v8d', use_dl_stacker=True)
# Inject a synthetic context dict, run predict_full, verify expert_scores has 5 keys + ml + bayesian
"
# v7 baseline path is unaffected:
uv run pytest tests/unit/domains/equities/test_model.py -q
```

---

## Slice D — Registration + retrain timer (~2-3 days, ~250 LoC)

### Files to create

1. **`src/sibyl/domains/equities/dl_experts/train_all.py`** (~150 LoC) — single entry point that orchestrates all 5 expert trainers sequentially with per-expert try/except (mirrors crypto pattern at `domains/crypto/training/dl_experts.py:43-160`). Fitting is sequential, not parallel — single ROCm GPU per CLAUDE.md, and crypto's reference also trains sequentially. Each expert wrapped in try/except so one failure doesn't block the others. After all experts finish, train the `EquitiesDLStacker` on the validation slice and persist `models/equities_v8d/stacker.json`.

2. **`deploy/systemd-user/sibyl-retrain-dl-experts-equities.service`** (~25 LoC) — clone the existing `sibyl-retrain-equities.service` (mentioned in CLAUDE.md user-scope timer list). ExecStart: `uv run python -m sibyl.domains.equities.dl_experts.train_all`. Same WorkingDirectory and Environment block.

3. **`deploy/systemd-user/sibyl-retrain-dl-experts-equities.timer`** (~15 LoC) — `OnCalendar=Sun *-*-* 02:00:00 America/Chicago` (Sun 02:00 CT, after equities ingest finishes — coordinated with existing retrain-equities). `Persistent=true`. `WantedBy=timers.target`.

### Files to edit

4. **`models/registry.json`** — add the `equities_v8d` row. **Block on Plan C Stream 7a landing first** (which regenerates this file via `sibyl model rescan`), or write the row to the post-7a registry as base. Shape:
   ```json
   "equities_v8d": {
     "domain": "equities",
     "version": 0,
     "path": "models/equities_v8d",
     "status": "experimental",
     "trained_at": "<ISO timestamp at first train_all completion>",
     "registered_at": "<ISO timestamp>",
     "n_features": 97,
     "model_type": "lambdarank+dl_stacker",
     "target_horizon_days": 252,
     "parent_model_id": "equities_v7",
     "metrics": {"rank_ic": null, "rank_ic_ir": null}
   }
   ```
   (Metrics are populated by the first tournament round.)

5. **`models/equities_v8d/`** — bootstrap the directory: copy `models/equities_v7/model.json` and `models/equities_v7/feature_names.json`, write a fresh `metadata.json` with `model_type="lambdarank+dl_stacker"`. The 5 DL expert subdirectories are populated by `train_all.py` on first run.

### Tournament integration (defer to follow-up if needed)

The existing tournament scorer at `tournament.py:822-914` (`score_round_for_challenger`) loads a model via `lgb.Booster` or `XGBRegressor` and calls `.predict`. **It does not invoke the equities full pipeline** including DL experts and stacker. Two options:

- **Option 1 (recommended for Slice D):** Register v8d in the tournament with a custom challenger spec that invokes `EquitiesPredictionModel(model_dir='models/equities_v8d', use_dl_stacker=True).predict_full` instead of the generic loader. Requires extending `_equities_scorer` at `tournament_registry.py:70-82` to detect the v8d marker.
- **Option 2 (defer):** Skip tournament integration in Slice D; v8d sits as `status="experimental"` until a follow-up PR extends `_equities_scorer`. Manual evaluation via the existing walk-forward backtester (`backtesting/walk_forward.py`) for the first 4 weeks.

**Pick Option 1 only if it adds <100 LoC.** Otherwise defer to a Slice E follow-up to keep Slice D shippable. **My recommendation: defer to Slice E** — the scorer extension is a meaningful surface-level change (challenger inference path), and Plan B Pillar 2.1 is also reworking that file. Better to land v8d as experimental, revisit tournament wiring once Plan B Pillar 2.1 settles.

### Verification (Slice D + post-deploy)

```bash
# Registry has v8d:
uv run python -c "
import json; r = json.load(open('models/registry.json'))
assert r.get('equities_v8d', {}).get('status') == 'experimental', r.get('equities_v8d')
print('OK')
"

# Timer & service installed and enabled:
ssh gmk 'systemctl --user list-timers | grep dl-experts-equities'
ssh gmk 'systemctl --user status sibyl-retrain-dl-experts-equities.timer'

# First train_all run produces all 5 checkpoints + stacker:
ssh gmk 'ls /home/sibyl/sibyl/models/equities_v8d/{tft,patch_tst,mamba,kan,chronos_lite}/{config.json,model.pt}'
ssh gmk 'ls /home/sibyl/sibyl/models/equities_v8d/stacker.json'

# Production v7 path is unaffected:
ssh gmk 'systemctl --user status sibyl-paper-equities | head -20'
# Expect normal logging, no errors loading v7.

# After 4-week walk-forward (Slice E follow-up):
uv run python scripts/tournament_rank.py --domain equities --dry-run
# v8d should appear in the leaderboard once the scorer is extended.
```

---

## Critical files at a glance

**New (Slice A):**
- `src/sibyl/domains/equities/dl_experts/__init__.py`
- `src/sibyl/domains/equities/dl_experts/_shared.py`
- `src/sibyl/domains/equities/dl_experts/patch_tst_trainer.py`
- `tests/unit/domains/equities/dl_experts/test_patch_tst_trainer.py`

**New (Slice B):**
- `src/sibyl/domains/equities/dl_experts/{tft,mamba,kan,chronos_lite}_trainer.py`
- `tests/unit/domains/equities/dl_experts/test_{tft,mamba,kan,chronos_lite}_trainer.py`

**New (Slice C):**
- `src/sibyl/domains/equities/dl_stacker.py`
- `tests/unit/domains/equities/test_dl_stacker.py`

**Edited (Slice C):**
- `src/sibyl/domains/equities/model.py` (~80 LoC delta — `use_dl_stacker` flag + integration in `predict_full`)

**New (Slice D):**
- `src/sibyl/domains/equities/dl_experts/train_all.py`
- `deploy/systemd-user/sibyl-retrain-dl-experts-equities.{service,timer}`
- `models/equities_v8d/{model.json, feature_names.json, metadata.json}` (bootstrap copies)

**Edited (Slice D):**
- `models/registry.json` (add `equities_v8d` row — **after Plan C Stream 7a**)

## Functions/utilities to reuse (do not rewrite)

- `src/sibyl/learning/device.py:38` — `get_device()` for ROCm/CUDA/MPS/CPU detection with fallback.
- `src/sibyl/learning/dirichlet_stacker.py:290-321` — JSON save/load pattern for the new `EquitiesDLStacker`.
- `src/sibyl/domains/equities/labeling.py:25-43` — `TargetGenerator.compute_returns()` for forward-return labels.
- `src/sibyl/domains/crypto/{patch_tst,tft,mamba,kan}_model.py` — torch `nn.Module` architectures (no equities changes needed; just swap heads + loss in trainers).
- `src/sibyl/domains/crypto/chronos_lite.py:189-289` — `ChronosLiteModel` class definition (reuse, strip OHLCV preprocessing).
- `src/sibyl/research/tournament.py:479-590` — `auto_promote_eligible()` (no edit; v8d flows through unchanged in Slice E).
- `src/sibyl/models/registry.py:23-67` — `ModelEntry` dataclass shape (use for v8d row).

## End-to-end verification (after all 4 slices)

```bash
# 1. CI green:
uv run pytest tests/unit/domains/equities/ -q
uv run ruff check src/ && uv run ruff format --check src/ tests/

# 2. Local training pipeline runs:
uv run python -m sibyl.domains.equities.dl_experts.train_all
ls models/equities_v8d/{tft,patch_tst,mamba,kan,chronos_lite}/model.pt
ls models/equities_v8d/stacker.json

# 3. Inference path produces stacker output:
uv run python -c "
from sibyl.domains.equities.model import EquitiesPredictionModel
m = EquitiesPredictionModel(model_dir='models/equities_v8d', use_dl_stacker=True)
# Confirm 5 expert keys + ml + bayesian in result['expert_probs']
"

# 4. v7 baseline unchanged:
uv run python -c "
from sibyl.domains.equities.model import EquitiesPredictionModel
m = EquitiesPredictionModel(model_dir='models/equities_v7')
# Confirm prediction shape matches pre-Stage-3 baseline
"

# 5. Production deploy on gmk:
ssh gmk 'cd /home/sibyl/sibyl && git pull && bash scripts/sync_user_units.sh'
ssh gmk 'systemctl --user list-timers | grep dl-experts-equities'

# 6. Registry has v8d:
uv run python -c "
import json; r = json.load(open('models/registry.json'))
assert r['equities_v8d']['status'] == 'experimental'
"

# 7. After first weekly cron fires (next Sunday 02:00 CT), the train_all run:
ssh gmk 'journalctl --user -u sibyl-retrain-dl-experts-equities.service --since "2 hours ago" -n 200'
```

## Out of scope for Stage 3 (deferred)

- **Slice E — tournament scorer extension:** Wire v8d into `_equities_scorer` so `auto_promote_eligible` can flip its status from `experimental → shadow_production`. Defer until Plan B Pillar 2.1 settles (it touches the same area — challenger inference). Without Slice E, v8d sits as `experimental` indefinitely; no operational risk, just slower auto-promotion.
- **Stage 3b — crypto v17 DL experts:** Wait for the parallel crypto session to merge. Re-enable the disabled stacker block at `crypto/model.py:918-930` then.
- **PPO RL execution agent / OCaml deep-hedger NN training:** ADR-006 territory; needs Stage 4 (auto soak verdicts) first.
