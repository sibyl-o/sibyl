# Rolling Recal — Move to the Event-Ladder Recording Boundary

> **For agentic workers:** revert the misplaced rolling layer from `SingleExpertPredictor.predict()` and re-apply recalibration at the COHORT RECORDING BOUNDARY, where the live event-ladder band probabilities are actually produced and recorded. Default-off/shadow, loop-safe. Reuses `from_observations`, `build_rolling_calibrator`, the #989 ledger persistence, and the refit script unchanged.

**Why:** Deployment verification proved the #987 rolling layer (inside `predict()`) is **inert for real brackets**. The live crypto v17 cohort records via the event-ladder path (`cohort_shadow_daemon.cycle()` → `band_probabilities()` → `CohortShadowRunner.record_known_prediction(probability=band_prob, ...)`), which calls `predict()` only for `P(S>boundary)`, **discards its metadata**, composes coherent per-bracket band probs, and records those. So `rolling_adjusted_prob` was computed-then-discarded; forward shadow was unmeasurable. Recalibrating the band prob (the recorded/scored quantity) is also the *semantically correct* target — and `build_rolling_calibrator` already learns from the recorded band probs, so the loop-safety + persistence carry over exactly.

**Architecture:** Recalibration is a RECORDING-time concern. `CohortShadowRunner` holds the predictors (each loads its `rolling_calibrator.json` sidecar at construction). Both record paths apply the per-model tracker to the final recorded probability via one `_apply_rolling` helper: shadow (flag off) records `rolling_adjusted_prob` in metadata without changing the emitted prob; applied (flag on) emits the recalibrated prob and records `calibrated_prob` (pre-rolling) for loop-safe refit.

---

### Task 1: Revert the rolling layer from `SingleExpertPredictor.predict()`

**Files:** `src/sibyl/domains/crypto/single_expert_predictor.py`; `tests/unit/domains/crypto/test_single_expert_predictor.py`

- [ ] Remove the rolling-application block from `predict()` (the `if self._rolling_tracker is not None:` block that set `metadata["rolling_adjusted_prob"]` / `rolling_recal_applied` / `calibrated_prob` and chose `emitted`). `predict()` returns the static-calibrated prob + base metadata, exactly as pre-#987.
- [ ] Remove the module-level `_rolling_recal_enabled()` from this file (moves to `cohort_shadow.py`).
- [ ] KEEP `_load_rolling_tracker()` + `self._rolling_tracker` (the predictor still loads its own sidecar — it knows its `model_dir`). Expose it: add a public property `rolling_tracker -> BayesianCalibrationTracker | None` returning `self._rolling_tracker`.
- [ ] Tests: REMOVE `TestRollingRecal` (it tested predict()'s rolling layer, now gone). ADD a small test that `rolling_tracker` exposes the loaded sidecar tracker (and is `None` with no sidecar).
- [ ] Step: run `tests/unit/domains/crypto/test_single_expert_predictor.py` green; `predict()` no longer emits rolling fields.

### Task 2: Apply recalibration at the cohort recording boundary

**Files:** `src/sibyl/domains/crypto/cohort_shadow.py`; `tests/unit/domains/crypto/test_cohort_shadow*.py` (or the existing cohort_shadow test file)

- [ ] Add module-level `_rolling_recal_enabled()` (moved verbatim from single_expert_predictor.py — env `SIBYL_CRYPTO_ROLLING_RECAL`, default off).
- [ ] Add `CohortShadowRunner._apply_rolling(self, predictor, prob: float) -> tuple[float, dict[str, Any]]`:
  ```python
  def _apply_rolling(self, predictor, prob):
      tracker = predictor.rolling_tracker
      if tracker is None:
          return prob, {}
      rolling = max(0.0, min(1.0, float(tracker.adjusted_prob(prob))))
      meta = {"rolling_adjusted_prob": rolling}
      if _rolling_recal_enabled():
          meta["rolling_recal_applied"] = True
          meta["calibrated_prob"] = float(prob)  # pre-rolling → loop-safe refit
          return rolling, meta
      meta["rolling_recal_applied"] = False
      return prob, meta
  ```
- [ ] **`record_known_prediction`** (the LIVE event-ladder path): after the `predictor` lookup, `emitted, rolling_meta = self._apply_rolling(predictor, float(probability))`; `meta.update(rolling_meta)`; build `SingleExpertPrediction(probability=emitted, ..., metadata=meta)`; record `probability=emitted` in the result.
- [ ] **`record_contract`** (per-contract/synthetic path): after `prediction = predictor.predict(seq)`, `emitted, rolling_meta = self._apply_rolling(predictor, prediction.probability)`; if `rolling_meta`: `prediction = dataclasses.replace(prediction, probability=emitted, metadata={**prediction.metadata, **rolling_meta})`. Then build/record as before.
- [ ] **Tests (the critical ones — exercise the LIVE path, not predict()):**
  - `record_known_prediction` with a predictor whose `rolling_tracker` is set + flag OFF → the written decision's signal metadata has `rolling_adjusted_prob` and `rolling_recal_applied is False`, and `model_prob` (emitted) == the input band prob (unchanged). This is the regression guard against the "inert on the live path" bug.
  - same + flag ON → emitted `model_prob` == `tracker.adjusted_prob(band_prob)`, metadata has `calibrated_prob` == band_prob.
  - predictor with no tracker → no rolling fields, emitted unchanged.
  - `record_contract` analogue (tracker set, shadow → rolling_adjusted_prob recorded, emitted unchanged).
  Inspect the written decision via the decisions ledger (use `record_decision`'s output / a tmp decisions_path) so the test covers snapshot→ledger, mirroring the existing cohort_shadow tests.

### Task 3: Docs + memory note

- [ ] Update the rolling-recal plan/docs to reflect the architecture move (predict() → recording boundary). Note the validation finding (no genuine lift; cohort has no signal) still stands — this fix makes the recal correctly-placed + forward-measurable, it does not create signal.

---

### After all tasks
- [ ] Heavy adversarial review (workflow). PRIMARY lens: **does recalibration now actually run on the LIVE event-ladder path?** (verified by a test that exercises `record_known_prediction`, not `predict()`). Secondary: predict() fully reverted (no rolling fields); loop-safety preserved (refit builds on band prob via calibrated_prob/signal_predicted_prob); shadow-safety (flag off → emitted unchanged); no regression to other domains' cohort shadow runners (they share `CohortShadowRunner`? confirm `_apply_rolling` is a no-op when `rolling_tracker` is None, which it is for non-crypto).
- [ ] `just pre-push` (dx_kernel local-socket flake unrelated).
- [ ] PR + `just safe-merge`.

### Deploy + VERIFY LIVE (the actual goal)
After merge: gmk pull + restart `sibyl-paper-crypto-v17-cohort.service`. Then CONFIRM the live event-ladder decisions carry `rolling_adjusted_prob` (tail `validator_decisions.jsonl`, check a fresh cohort cycle's rows have the field). This is the acceptance criterion that failed before — do not declare done until the LIVE daemon emits it.

### Reuse unchanged (do NOT touch)
`BayesianCalibrationTracker.from_observations`, `rolling_calibration.build_rolling_calibrator` (learns from the recorded band probs — already correct), `_signal_snapshot`/`_build_outcome_row`/`CryptoSettlementPoller._build_row` persistence (#989), `scripts/refit_rolling_calibrators.py`.
