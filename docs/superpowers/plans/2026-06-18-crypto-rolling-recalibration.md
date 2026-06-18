# Crypto Rolling Recalibration — Implementation Plan

> **For agentic workers:** shadow-safe, default-OFF integration. Reuses the existing `BayesianCalibrationTracker` (already a complete online-recal primitive). NO live behavior change until an operator validates on gmk and flips the flag.

**Goal:** Give each crypto cohort `SingleExpertPredictor` a per-model **rolling recalibrator** rebuilt periodically from recent settled outcomes, so predictions track the live base rate instead of the stale train-time `BetaCalibrator`. Default-off / shadow: the rolling-adjusted prob is computed and logged but does not change the emitted prob until promoted.

**Why (diagnosed 2026-06-18, `mem:systems/crypto_train_vs_live_skill_gap`):** post-bracket-fix the experts have weak-but-real ranking (holdout AUC up to 0.70) but negative Brier-skill driven by a base-rate shift (~0.24→0.46) that the static train-time `BetaCalibrator` never tracks. A Platt recal on a train split recovered most of the negative skill — miscalibration, not absent signal.

**Architecture:** Inference layer order becomes `raw → static BetaCalibrator → (rolling tracker, default-off) → prob`. A periodic offline job rebuilds each per-model rolling tracker from the recent `validator_outcomes` window and writes a `<model_dir>/rolling_calibrator.json` sidecar. The predictor loads it and applies `adjusted_prob` only when `SIBYL_CRYPTO_ROLLING_RECAL=1`; otherwise it records the shadow value in metadata without changing the emitted prob.

**Fail-closed by construction:** `adjusted_prob` returns the input unchanged when a bucket has `< min_observations` real obs; a missing/corrupt sidecar → no rolling layer. So sparse/absent data is a no-op, never a wrong adjustment.

---

### Task 1: `BayesianCalibrationTracker.from_observations`

**Files:** `src/sibyl/learning/calibration.py`; test `tests/unit/learning/test_calibration.py`

- [ ] **Step 1 — failing test.** `from_observations([probs],[labels])` builds a tracker whose `adjusted_prob` for a well-populated bucket ≈ the empirical positive rate in that bucket; sparse bucket → returns the raw prob.
- [ ] **Step 2 — run, expect FAIL** (method absent).
- [ ] **Step 3 — implement** a classmethod that constructs a fresh tracker and increments buckets from `(prob, label)` pairs (the windowed-rebuild primitive; no infinite accumulation, so it tracks drift):

```python
@classmethod
def from_observations(cls, probs, labels, **kwargs):
    t = cls(**kwargs)
    for p, y in zip(probs, labels, strict=True):
        b = t._bucket_for(p)
        if y: t.buckets[b]["alpha"] += 1
        else: t.buckets[b]["beta"] += 1
        t.n_updates += 1
    return t
```

- [ ] **Step 4 — run, expect PASS.**  - [ ] **Step 5 — commit.**

---

### Task 2: `rolling_calibration.py` — build per-model tracker from the ledger

**Files:** Create `src/sibyl/domains/crypto/rolling_calibration.py`; test `tests/unit/domains/crypto/test_rolling_calibration.py`

- [ ] **Step 1 — failing tests** for `build_rolling_calibrator(model_id, *, outcomes_path, window_days, model_dir=None)`:
  - reads only rows for `model_id` with finite `signal_predicted_prob` + bool `actual_outcome_yes`, within `window_days` of the latest `settled_at`;
  - returns a `BayesianCalibrationTracker` when ≥ `MIN_ROWS` (e.g. 200) qualifying rows, else `None` (fail-soft);
  - missing/unreadable file → `None` (no raise);
  - when `model_dir` given, writes `<model_dir>/rolling_calibrator.json`.
- [ ] **Step 2 — run, expect FAIL.**
- [ ] **Step 3 — implement.** Read JSONL (reuse the parsing posture of `tournament.cohort_prediction_correlation`), filter by model_id + window, collect `(signal_predicted_prob, 1/0)`, `BayesianCalibrationTracker.from_observations(...)`, optionally `.save()`. **Window-rebuild** (fresh tracker each run) so it tracks drift and drops the polluted pre-fix era as it ages out. Fail-soft on every error → `None`.
- [ ] **Step 4 — run, expect PASS.**  - [ ] **Step 5 — commit.**

---

### Task 3: `SingleExpertPredictor` applies the rolling layer (default-off / shadow)

**Files:** `src/sibyl/domains/crypto/single_expert_predictor.py`; test `tests/unit/domains/crypto/test_single_expert_predictor.py`

- [ ] **Step 1 — failing tests:**
  - sidecar present + `SIBYL_CRYPTO_ROLLING_RECAL=1` → emitted `probability` == `tracker.adjusted_prob(static_prob)`; metadata carries `rolling_adjusted_prob` and `rolling_recal_applied=True`, plus the pre-rolling `calibrated_prob` (loop-safety record).
  - sidecar present + flag unset (default) → emitted `probability` == static prob (UNCHANGED); metadata still records `rolling_adjusted_prob` (shadow) + `rolling_recal_applied=False`.
  - no sidecar → no `rolling_adjusted_prob`, emitted == static (no-op).
  - corrupt sidecar → load returns None, no raise, emitted == static (fail-closed).
- [ ] **Step 2 — run, expect FAIL.**
- [ ] **Step 3 — implement.** Add `_load_rolling_tracker()` (mirror `_load_calibrator`, sidecar `rolling_calibrator.json`, fail-soft None). In `predict_single`, after the static-calibrated `prob`: if a rolling tracker is loaded, compute `rolling = tracker.adjusted_prob(prob)`; record `metadata["rolling_adjusted_prob"]=rolling`; if `SIBYL_CRYPTO_ROLLING_RECAL` truthy, set emitted `probability=rolling`, `metadata["calibrated_prob"]=prob` (pre-rolling, for loop-safe future refit) and `rolling_recal_applied=True`, else `rolling_recal_applied=False` and emit `prob`. Apply identically in `predict_batch`.
- [ ] **Step 4 — run, expect PASS.**  - [ ] **Step 5 — commit.**

---

### Task 4: refit script (operator-run on gmk)

**Files:** Create `scripts/refit_rolling_calibrators.py`; test `tests/unit/domains/crypto/test_refit_rolling_calibrators.py` (importlib-load like other script tests)

- [ ] CLI: `--models crypto_tft_v17,...` (default = `stacker_gate.COHORT_MEMBERS`), `--window-days 30`, `--outcomes-path`, `--models-root`. For each model: resolve `model_dir`, `build_rolling_calibrator(..., model_dir=...)`, log written/skipped + the tracker's `ece()` before/after as a one-line JSON record. No timer in this PR (deploy follow-up); document the intended weekly cadence.
- [ ] Test the pure pieces (arg parsing of the model list, the per-model loop over a tmp ledger) via importlib.

---

### After all tasks
- [ ] Heavy adversarial review — lenses: (1) shadow-safety (flag-off path provably never changes the emitted prob; metadata-only); (2) fail-closed (missing/corrupt sidecar, sparse buckets, bad ledger rows → no-op, never a wrong adjustment); (3) **no feedback loop** in shadow (emitted=static → ledger records static → refit reads static); the promote-phase loop-safety (record pre-rolling prob) is documented as the gate to flipping the flag live; (4) no impact on other domains / non-cohort models / v7.
- [ ] `just pre-push` (note the unrelated dx_kernel local-socket flake).
- [ ] PR + `just safe-merge`.

### Validation (operator, gmk — after merge)
Run the refit script for the cohort; let shadow metadata accrue on a forward window; compare `rolling_adjusted_prob` vs static `signal_predicted_prob` on settled outcomes (Brier/ECE). Validate the lift (kan first — AUC 0.70). Only then consider flipping `SIBYL_CRYPTO_ROLLING_RECAL=1` **and** adding the pre-rolling-prob ledger field for loop-safe live refit.

### Loop-safety (mechanical, added per review)
The refit prefers a pre-rolling `calibrated_prob` over the emitted `signal_predicted_prob` when present, and the outcome ledger (`_signal_snapshot`) persists `calibrated_prob` whenever the rolling layer is applied. So the refit always buckets on the static-calibrated prob in BOTH shadow (no `calibrated_prob` → falls back to the emitted=static prob) and promoted (flag-on → `calibrated_prob` present) modes — the recalibrate-the-recalibrated feedback loop is closed by construction, not just by a docstring warning.

### Explicit non-goals (this PR)
No timer/deploy unit; no live flag flip; no change to the static `BetaCalibrator` or training. Decorrelation stays stopped (separate, correct).
