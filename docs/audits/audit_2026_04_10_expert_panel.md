# Sibyl Comprehensive Audit — Expert Panel Findings
**Date:** 2026-04-10
**Reviewers:** Gemini 2.5 Pro, OpenAI o3-mini, Claude Opus 4.6
**Scope:** Risk Manager, Settlement Bus, DB Layer, Equities Model, Crypto Model

---

## 1. RISK MANAGER (risk_manager.py) — Gemini 2.5 Pro Review

### CRITICAL-1: Position Limits Bypass on Exception
- **Location:** `src/sibyl/risk/risk_manager.py` Layer 2 exception handler
- **Issue:** When `fail_closed=False` and `_position_checker.check()` throws an exception, the code logs a warning and **continues execution**, completely bypassing position limit checks.
- **Impact:** Unbounded financial loss. Any trade size can pass through if an exception is triggered in position limit calculation.
- **Fix:** Remove the `fail_closed=False` bypass path for core layers (Kill Switch, Position Limits). These should ALWAYS block on exception.

### CRITICAL-2: Stale Health Cache TOCTOU Vulnerability
- **Location:** `src/sibyl/risk/risk_manager.py` `_check_feature_health()` lines 718-766
- **Issue:** If the health cache is stale (>60s) and no new features arrive, the system logs a warning but **continues with the stale result**. A cached `healthy=True` from minutes ago is used even though the data pipeline may now be completely broken.
- **Impact:** Trading on degraded/absent data. Model predictions based on stale features.
- **Fix:** If cache is stale AND cannot be refreshed, FAIL CLOSED. Return `approved=False`.

### CRITICAL-3: External Positions Filter Drops Short Positions
- **Location:** `src/sibyl/risk/risk_manager.py` `update_external_positions()` line 664
- **Issue:** Validation filter `pos.quantity > 0` silently discards all short/negative positions from OCaml DX. The risk manager has an incomplete view of net exposure.
- **Impact:** Severe mispricing of portfolio risk. Position limits, concentration limits, and exposure calculations are wrong.
- **Fix:** Change `pos.quantity > 0` to `pos.quantity != 0`.

### HIGH-1: Race Conditions in State Updates (No Locking)
- **Location:** `check_signal()`, `update_bankroll()`, `update_external_positions()`
- **Issue:** No threading locks protect shared state. Concurrent calls can see inconsistent positions/bankroll.
- **Fix:** Add `threading.RLock` guarding all reads/writes to shared state.

### HIGH-2: Shallow Copy Shares Mutable Signal Fields
- **Location:** `check_signal()` line 299: `working = copy.copy(signal)`
- **Issue:** `copy.copy()` doesn't deep-copy nested mutable objects (like `metadata` dict). Risk layers mutating `working.metadata` also mutate caller's `signal.metadata`.
- **Note:** Line 300 does `working.metadata = dict(signal.metadata)` which creates a new dict, partially mitigating this. But any OTHER mutable fields on Signal would still be shared.

### MEDIUM-1: VPIN and Flash Crash Disabled by Default
- **Location:** `RiskManagerConfig` defaults
- **Issue:** `enforce_vpin_gate=False`, `enforce_flash_crash=False` — important protection layers are opt-in.

### MEDIUM-2: Drift Gate Fails Open By Design
- **Location:** Layer 6 exception handler
- **Issue:** Drift gate errors are silently swallowed; model could be miscalibrated without any blocking.

---

## 2. SETTLEMENT BUS + DB LAYER — OpenAI o3-mini Review

### CRITICAL-4: SettlementBus Has No Thread Safety
- **Location:** `src/sibyl/learning/settlement_bus.py`
- **Issue:** No locks protect `_subscribers`, `_retry_queue`, or `_total_failures`. Concurrent `publish()` calls can corrupt the retry queue or cause double-delivery.
- **Impact:** Lost or duplicated settlement events → wrong model calibration → wrong predictions.
- **Fix:** Add `threading.Lock` around `publish()` and `_drain_retry_queue()`.

### CRITICAL-5: Retry Queue Overflow Silently Drops Events
- **Location:** `settlement_bus.py` `_retry_queue = deque(maxlen=1000)`
- **Issue:** When the retry queue is full, oldest entries are silently dropped by `deque` behavior. Settlement events are permanently lost.
- **Impact:** Missing settlement data → incomplete model training → inaccurate PnL tracking.
- **Fix:** Log a CRITICAL error when queue is at capacity. Consider persistent storage for failed events.

### HIGH-3: No Event Ordering Guarantees
- **Location:** `publish()` calls `_drain_retry_queue()` BEFORE delivering the new event
- **Issue:** Retry events from previous failures are delivered before new events. Events can be reordered across publish calls.
- **Impact:** Time-series-dependent subscribers may process events out of order.

### HIGH-4: Blocking Subscribers Delay All Processing
- **Location:** `publish()` iterates subscribers synchronously
- **Issue:** If any subscriber's `on_settlement()` blocks, ALL subsequent subscribers are delayed.

### HIGH-5: DB Connection Leak on KeyboardInterrupt
- **Location:** `db.py` `transaction()` context manager
- **Issue:** `KeyboardInterrupt` during yield could leave connection in inconsistent state.

### MEDIUM-3: DB Singleton Unsafe for Multiprocessing
- **Location:** `db.py` `get_db()` singleton
- **Issue:** Each process creates its own pool. No shared connection management across processes.

---

## 3. EQUITIES PREDICTION MODEL — Gemini 2.5 Pro Review

### CRITICAL-6: as_of Parameter Not Enforced (Look-Ahead Bias)
- **Location:** `src/sibyl/domains/equities/model.py` `_extract_features()` line 485
- **Issue:** `as_of=context.get("as_of")` defaults to `None` if caller doesn't pass it. If the extractor defaults to "now" when `as_of` is None, backtest uses future data.
- **Impact:** Catastrophic look-ahead bias in backtesting. This is likely how v1 was corrupted.
- **Fix:** `as_of` must be REQUIRED. Raise `ValueError` if not provided during backtest mode.

### CRITICAL-7: Sector Medians Cross-Sectional Data Leakage
- **Location:** `src/sibyl/domains/equities/model.py` lines 513-525
- **Issue:** `sector_medians` computation during training may include the target stock's own data. This creates circular dependency: stock's features influence the benchmark its features are compared against.
- **Impact:** Inflated backtest performance. Effect magnified in small sectors.
- **Fix:** Leave-one-out sector median computation during training/backtesting.

### HIGH-6: Regressor Output Clipping Hides Problems
- **Location:** line 354: `raw_prob = float(np.clip(raw_score, 0.01, 0.99))`
- **Issue:** XGBRegressor outputs can legitimately be outside [0,1] for rank scores. Forcing into [0.01, 0.99] distorts the distribution before isotonic calibration.

### HIGH-7: Bayesian Expert May Double-Count Macro Features
- **Location:** lines 383-405
- **Issue:** The ML model and Bayesian expert may both use overlapping macro features, making the 50/50 blend statistically unsound.

### MEDIUM-4: Horizon Ensemble Weight 0.6 is Uncalibrated Magic Number
- **Location:** line 56: `DEFAULT_ENSEMBLE_WEIGHT = 0.6`

### MEDIUM-5: Confidence Metric is Naive (features_present/features_total)
- **Location:** lines 450-451
- **Issue:** XGBoost is robust to missing data; feature count doesn't correlate with prediction quality.

### HIGH-8: macro_features May Contain Forward-Looking Data
- **Location:** `context.get("macro")` passed to extractor
- **Issue:** Macroeconomic data has release lags (GDP released ~1 month late) and revisions. If the pipeline doesn't account for this, training data is contaminated.

---

## 4. CRYPTO PREDICTION MODEL — OpenAI o3-mini Review

### HIGH-9: 84.49% Accuracy Likely Inflated
- **Issue:** In efficient crypto markets, 55-60% accuracy is impressive. 84.49% suggests:
  - Near-settled contracts (95%+ probability) dominating the test set
  - Asymmetric class distribution (e.g., 85% YES outcomes)
  - Target leakage through features
- **Action:** Audit test set composition. Check class balance. Exclude contracts within 24h of settlement.

### HIGH-10: Feature Order Fallback is Fragile
- **Location:** `model.py` lines 146-174
- **Issue:** When `features.json` count doesn't match XGBoost's `n_features_in_`, falls back to `feature_importance.json` keys. JSON key order is NOT guaranteed by the JSON spec.
- **Impact:** Silently misaligned features → wrong predictions with high confidence.

### HIGH-11: 5-Seed Ensemble Measures Init Variance Not Diversity
- **Issue:** If all seeds use the same data split, diverse learner types (XGB/LGB/CatBoost) don't compensate. Same features + same targets + same split = correlated models.

### MEDIUM-6: DirichletStacker Loaded But "Disabled" — Code Path Risk
- **Location:** `_stacker` field is set during `load()`, never explicitly disabled for inference
- **Issue:** Any code path that checks `self._stacker is not None` could accidentally use it.

### MEDIUM-7: ChronosLite Directional Discount 0.5 is Hardcoded
- **Location:** line 225-227
- **Issue:** Not calibrated against historical data. May inject bias.

### MEDIUM-8: Ensemble Shopping Risk with 12+ Expert Models
- **Issue:** Retrospective selection of best expert combination overfits to historical data.

### LOW-1: Bayesian Calibration Tracker May Be Unstable with Few Observations
- **Issue:** `adjusted_prob()` in low-data probability buckets could produce extreme adjustments.

---

## Summary Statistics

| Severity | Count |
|----------|-------|
| CRITICAL | 7 |
| HIGH | 11 |
| MEDIUM | 8 |
| LOW | 1 |
| **TOTAL** | **27** |

## Top 10 Most Critical Findings (Ordered by Financial Impact)

1. **CRITICAL-1:** Position limits bypass on exception (unbounded loss)
2. **CRITICAL-3:** Short positions silently dropped (wrong exposure calculation)
3. **CRITICAL-6:** as_of not enforced (look-ahead bias in backtesting)
4. **CRITICAL-7:** Sector medians data leakage (inflated backtest metrics)
5. **CRITICAL-2:** Stale health cache TOCTOU (trading on degraded data)
6. **CRITICAL-4:** SettlementBus no thread safety (lost/duplicate events)
7. **CRITICAL-5:** Retry queue overflow drops events (missing settlements)
8. **HIGH-9:** Crypto 84.49% accuracy likely inflated
9. **HIGH-10:** Feature order fallback is fragile (silent misalignment)
10. **HIGH-8:** Macro features may contain forward-looking data
