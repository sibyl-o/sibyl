# v17 Cohort Decorrelation — Experiment Plan

> **Status:** SCOPED, not started. This unblocks the v1.3→v1.5 ladder: the ADR-005 §5 gate (made honest in v1.2) correctly HOLDS because the v17 crypto DL cohort is mean pairwise Spearman **0.987** — five architectures collapsed to one signal. The gate stays held until mean pairwise < 0.95. This plan decorrelates the cohort **without destroying each expert's skill**.

**Goal:** Get the 5-member v17 crypto DL cohort (TFT/Mamba/iTransformer/KAN/WaveNet) from 0.987 → < 0.95 mean pairwise Spearman while each expert retains predictive skill (Brier-skill > baseline).

**Owner-run:** the training runs on **gmk GPU (ROCm)** and is slow — the operator executes Phase 2+ when able to watch it. The code levers (Phase 1) are gate-independent and mergeable now.

---

## Root cause (verified against code 2026-06-17)

The five "different architectures" share **everything that determines the learned signal**:

| Dimension | Shared? | Evidence |
|---|---|---|
| Feature set | **IDENTICAL** | one `feature_cols` from `_build_samples()` → all 5 (`cohort_training.py` train call) |
| Target/label | **IDENTICAL** | `label_col="label"`, last-window element, all 5 trainers |
| Data window | **IDENTICAL** | one `generate_samples()` call, one DataFrame |
| Train/val split | **IDENTICAL** | single temporal 80/20, `val_frac=0.2` in every trainer |
| **Random seed** | **IDENTICAL (42)** | `random_state: int = 42` in all 5 trainers; **no `--random-seed` CLI flag** |

Architectural diversity alone cannot decorrelate identical training signals on the same data with the same seed. The seed-42-for-all is a literal smoking gun; the shared feature/target/split is the structural cause.

---

## Phase 0 — SKILL GATE (do this FIRST; it can kill the whole plan)

**The honest question:** are the 5 DL experts *individually skillful*, or near-coin-flip? If their Brier-IC ≈ 0.75 (random) and they predict ~0.5 on everything, they're 0.987-correlated **because they all output noise** — and **you cannot stack noise into alpha**. In that case the §5 gate *should* hold forever for this cohort, and the right move is to fix the signal (features/target) or accept crypto DL has no edge — NOT to decorrelate.

**Measurement (gmk):**
- [ ] Per-expert skill: for each of the 5 `crypto_<arch>_v17` model_ids, compute Brier-skill / Rank-IC vs the no-skill baseline on settled contracts. Sources: the tournament leaderboard (`tournament.compute_leaderboard`) and `data/validator_outcomes.jsonl` on gmk (each row's `signal.model_prob` + settled outcome).
- [ ] Prediction-spread sanity: histogram each expert's `model_prob`. If they cluster tightly around 0.5 (std < ~0.05), that's the coin-flip signature (the D2 degeneracy mode).

**Decision fork:**
- **All/most experts have real skill (Brier-skill clearly > 0, IC > baseline)** → the cohort is *skillful-but-redundant*. Proceed to Phase 1. (Expected if the DL experts inherit the XGBoost base's signal — `crypto_v17` base is AUC 0.87 / Brier 0.18, genuinely skillful.)
- **Experts are near-coin-flip** → **STOP and escalate.** Decorrelation is futile. Write up the finding: the v17 DL cohort has no individual alpha; the §5 gate correctly holds; v1.4 (DirichletStacker) is moot until a real DL signal exists. This is a more important result than the decorrelation mechanics and must not be papered over by decorrelating noise.

---

## Phase 1 — Build the diversity levers (gate-independent CODE; mergeable now, no training)

Build the Tier-1 levers (highest decorrelation-per-cost, lowest skill risk). All are wiring on existing trainer parameters — no architecture changes. TDD each.

### Task 1: per-expert random seed (the smoking gun) — ~15 LOC
- **Files:** `scripts/train_crypto_v17_cohort.py` (argparse + run_cohort), `src/sibyl/domains/crypto/cohort_training.py` (`_build_train_kwargs` / `train_and_register`).
- Add `--random-seed-base` (default 42). Derive a distinct seed per arch (e.g. `base + arch_index`), forward as `random_state` into each `trainer.train(...)` (every trainer already accepts `random_state: int`). Persist the seed used in the model sidecar for reproducibility.
- **Test:** `_build_train_kwargs` yields a distinct `random_state` per arch; same `--random-seed-base` → reproducible mapping.

### Task 2: per-expert feature-subset bagging — ~20 LOC
- **File:** `scripts/train_crypto_v17_cohort.py` (run_cohort loop, before `train_and_register`).
- Add `--feature-subset-frac` (default 1.0 = current behavior; off by default so it's inert until the experiment). When < 1.0, deterministically sample `k = int(len(feature_cols)*frac)` features per arch with a per-arch seed (`random.Random(seed_base + arch_index)`), pass that subset to the trainer. Bagging is the classic ensemble-decorrelation lever and preserves skill down to ~0.6–0.7 fraction.
- **Test:** each arch gets a distinct subset of the expected size; deterministic for a fixed base; `frac=1.0` returns the full set unchanged (inert default).

### Task 3: per-expert target horizon — ~50 LOC (net-new in the 5 trainers + forwarding)
- **Files:** all 5 trainers (`_build_sequences` signature + the label-offset loop), `cohort_training.py` (forward `target_horizon_steps`), sidecar config + the matching predictor sequence offset.
- Add `target_horizon_steps: int = 1` (default = current last-element label, inert). When >1, label at `i + horizon`. Assign a per-arch horizon vector (e.g. `[1,2,3,1,2]`). Clamp to `[1,7]`; calibrate each independently so Brier stays comparable. **Highest-confidence decorrelator** (time-series ensemble literature) but the largest change — keep it a separate, well-tested task, and gate it behind the default-off horizon=1.
- **Test:** `_build_sequences(horizon=k)` labels the element `k` ahead and drops the last `k` sequences; horizon=1 reproduces current sequences exactly (regression guard).

> Tasks 1–2 are small and low-risk (default-inert). Task 3 is the strongest lever but the biggest change; it can be a follow-up PR if Phase 2 shows 1+2 already clear 0.95. All three are **gate-independent** — they change *training*, ship no NN weights, and don't touch the §5 gate or any live path. Heavy adversarial review before merge (default-inert correctness; horizon=1 regression; skill-retention reasoning).

---

## Phase 2 — Run the experiment (gmk GPU; operator-driven, iterative)

Apply levers additively, re-measuring after each so we learn which one earns its keep (don't fire all at once and lose attribution):

1. **Seeds only** (`--random-seed-base 42`, distinct per arch). Re-train, redeploy shadow, accrue ~30–50 settled contracts, measure mean pairwise Spearman via the v1.2 `tournament.cohort_prediction_correlation`. Expected modest drop (~0.97–0.98) — establishes the additive baseline.
2. **+ feature-subset bagging** (`--feature-subset-frac 0.7`). Re-measure. Expected ~0.93–0.95.
3. **+ target horizons** (if 1–2 undershoot). Expected ~0.90–0.93.

After each step measure **both**:
- **Decorrelation:** mean pairwise Spearman (the §5 metric) — target **< 0.95**.
- **Skill retention (the guardrail):** each expert's Brier-skill / IC must stay **> baseline**. If decorrelation only came by turning experts into noise (skill drops toward coin-flip), **revert that lever** — diverse-and-skillful is the bar, not diverse-at-any-cost.

**Success = mean pairwise Spearman < 0.95 AND all 5 experts retain skill > baseline**, sustained over ≥50 settled contracts. Then the §5 gate's diversity precondition flips to pass (count + settlement permitting), and v1.4 (DirichletStacker re-enable) becomes evaluable.

---

## Explicit guardrails / anti-goals
- **Do not decorrelate by injecting noise.** A lever that drops correlation by destroying skill is a regression, not progress — the skill-retention check vetoes it.
- **Don't change `generate_samples()` configs per arch** (different labels per arch breaks the "same problem" comparison and 6h-regenerates samples).
- Defer (lower value / higher risk): data augmentation (TailGAN/VAE), per-arch loss functions, per-arch early-stopping metrics. Revisit only if Tier-1 fails.
- **Measurement honesty:** the 0.987 and all deltas come from real settled `validator_outcomes` on gmk, not training-set self-correlation.

## Deliverables
- Phase 1: one PR (Tasks 1–2, maybe 3) — the decorrelation levers, default-inert, reviewed, merged. **Buildable now without gmk.**
- Phase 0 + 2: operator-run on gmk; a short write-up of per-expert skill + the correlation deltas per lever. If Phase 0 trips the coin-flip fork, that write-up replaces Phase 2.
