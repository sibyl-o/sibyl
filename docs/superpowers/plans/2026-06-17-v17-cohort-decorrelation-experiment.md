# v17 Cohort Decorrelation — Experiment Plan

> **Status: STOPPED at Phase 0 (2026-06-18).** The skill gate tripped the coin-flip fork — see "Phase 0 RESULT" below. The cohort has **no individual skill to decorrelate**, so the diversity levers (Phase 1) were **not built**. Plan retained as the record of why, and as the template if a *skillful* DL cohort ever exists.
>
> _Original intent:_ unblock the v1.3→v1.5 ladder — the ADR-005 §5 gate (made honest in v1.2) HOLDS because the v17 crypto DL cohort is mean pairwise Spearman **0.987**. The plan was to decorrelate the cohort without destroying each expert's skill.

---

## Phase 0 RESULT — 2026-06-18 (read-only gmk measurement) → **STOP**

Measured each expert's individual skill over its full settled history in `data/validator_outcomes.jsonl` on gmk (`signal_predicted_prob` vs `actual_outcome_yes`):

| expert | n | mean_p | std_p | base | Brier | **Brier-skill** | AUC |
|---|---|---|---|---|---|---|---|
| crypto_tft_v17 | 91178 | 0.427 | 0.156 | 0.311 | 0.2421 | **−0.130** | 0.499 |
| crypto_mamba_v17 | 83806 | 0.071 | 0.174 | 0.320 | 0.2865 | **−0.316** | 0.621 |
| crypto_itransformer_v17 | 83821 | 0.397 | 0.103 | 0.320 | 0.2253 | **−0.035** | 0.568 |
| crypto_kan_v17 | 83806 | 0.503 | 0.123 | 0.320 | 0.2585 | **−0.188** | 0.460 |
| crypto_wavenet_v17 | 83749 | 0.460 | 0.101 | 0.320 | 0.2419 | **−0.111** | 0.533 |

mean pairwise Spearman = **0.9811** (reconfirms the ~0.987 §5 finding).

**Verdict — coin-flip fork.** Brier-skill is **negative for all five** (worse than a constant base-rate predictor); AUC is ~0.5 (tft/kan at/below random). They're 0.98-correlated because they share a dominant common component with no usable edge — not because skillful experts agree. **Decorrelation is futile and would be polishing noise.** The §5 gate correctly holds, for a deeper reason than mere correlation: the cohort has no skill.

Nuance: mamba (AUC 0.62) and itransformer (0.57) show *weak ranking* but are badly miscalibrated (mamba predicts mean 0.07 vs 0.32 base) — calibration alone would not lift them to positive skill, and 3 of 5 have no ranking at all.

**Baseline comparison (added 2026-06-18) — it is NOT "DL broken vs XGBoost works".** Scoring the XGBoost base `crypto_v16b` on the **same per-bracket settled task** in validator_outcomes: n=542, mean_p 0.599, base 0.181, Brier 0.4317, **Brier-skill −1.915**, AUC 0.487. The XGBoost base **also** has negative skill and ~0.5 AUC here — worse than the DL cohort, severely over-predicting YES (0.60 vs 0.18 base). Its reported AUC 0.87 (`models/crypto_v17/metrics.json`) was a **different (directional) training task**, not this bracket-settlement task. So on the live settled-bracket predictions that drive crypto trading, **nothing shows skill — DL or XGBoost.** Reframed: the problem is neither correlation nor DL architecture but a **train-vs-live skill/calibration gap across the whole crypto stack**. Caveat: v16b n=542 is small and the crypto scalar-bracket spec was only corrected 2026-06-02, so some of this predates the fix — confirm same-task scoring before concluding "crypto has no edge."

**Recommendation:** do NOT build Phase 1 (decorrelation is doubly pointless). The §5 gate holds correctly. v1.4 (DirichletStacker re-enable) is moot until *some* crypto model shows live skill. The real question — if crypto is a priority — is the **train-vs-live skill/calibration gap across the crypto stack** (calibration / task-alignment / post-2026-06-02 bracket data), not the DL cohort in isolation.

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
