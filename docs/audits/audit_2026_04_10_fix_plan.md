# Sibyl Comprehensive Fix Plan — 2026-04-10 Audit
**Prioritized by: Financial impact → Data integrity → Reliability → Quality**

---

## PHASE 0: EMERGENCY FIXES (Same Day — Before Any Trading)

These issues can cause immediate financial loss if any equities trading is attempted.

### Fix 0.1: PnL Tracker Equity Formula [FC-1]
**File:** `src/sibyl/monitoring/pnl_tracker.py`
**Change:** In `record_fill()`, add side-type branching:
```python
if pos.side in (Side.BUY, Side.SELL):
    exit_price = price_cents  # Equity: direct price
else:
    exit_price = 100 - price_cents  # Prediction market: complement
```
**Tests:** Update `tests/unit/monitoring/test_pnl_tracker.py` — add equity BUY/SELL fill cases.
**Risk:** Low — isolated change, no side effects on prediction market path.

### Fix 0.2: Paper Client Equity Fill Prices [FC-2]
**File:** `src/sibyl/markets/paper_client.py`
**Change:** In `_try_fill_order()`, add explicit BUY/SELL branches:
```python
elif order.side == Side.BUY:
    fill_price = market.best_ask_cents
    can_fill = order.price_cents >= fill_price
elif order.side == Side.SELL:
    fill_price = market.best_bid_cents
    can_fill = order.price_cents <= fill_price
```
**Tests:** Add paper client equity fill tests.
**Risk:** Low — additive branches, existing YES/NO logic unchanged.

### Fix 0.3: Position Limits reduced Flag [FC-3]
**File:** `src/sibyl/risk/position_limits.py`
**Change:** Line 488: `reduced=signal.quantity != signal.quantity` → `reduced=signal.quantity != original_quantity`
**Tests:** Verify with test that triggers expiry concentration reduction.
**Risk:** None — pure bug fix.

### Fix 0.4: Copy Trade Kill Switch Direction [FC-4]
**File:** `src/sibyl/domains/crypto/copy_trade_executor.py`
**Change:** Line 109: `abs(self._daily_pnl_cents) >= limit` → `self._daily_pnl_cents <= -self.config.max_daily_loss_cents`
**Risk:** None — only relaxes false positive blocking.

### Fix 0.5: IBKR Order Metadata Crash [EX-1]
**File:** `src/sibyl/exchanges/ibkr/client.py`
**Change:** Remove `order.metadata["decision_price_cents"]` block (lines 219-231) or add metadata field to Order.
**Risk:** Low — removes dead/crashing code.

### Fix 0.6: IBKR ForecastEx Typo [EX-2]
**File:** `src/sibyl/exchanges/ibkr/client.py`
**Change:** Line 357: `"FORECASTX"` → `"FORECASTEX"`
**Risk:** None — typo fix.

### Fix 0.7: Reconciler Parameter Mismatch [EX-3]
**File:** `src/sibyl/execution/live_trader.py`
**Change:** Line 1074: Remove `max_fix_quantity=max_fix_qty` kwarg (or add param to `Reconciler.run()`).
**Risk:** Low — fixes silent TypeError.

---

## PHASE 1: DATA INTEGRITY (1-2 Days)

These fix data corruption and leakage issues that affect model training quality.

### Fix 1.1: DB Connection Rollback on Exception [TS-3, TS-4]
**Files:** `src/sibyl/db.py`
**Change:** Add `conn.rollback()` before `self._return_connection(conn)` in ALL `except BaseException` blocks across `execute()`, `execute_returning()`, `fetch_all()`, `fetch_one()`, and their dict variants. Also add rollback in `get_connection()` finally block.
**Risk:** Medium — affects all DB callers. Run full test suite.

### Fix 1.2: PgEventBus Thread Safety [TS-1]
**File:** `src/sibyl/learning/pg_event_bus.py`
**Change:** Create a dedicated read-only connection for `_on_notify()` handler, separate from `_publisher_conn`. The listener thread should never touch the publisher connection.
**Tests:** Add thread-safety test with concurrent publish + notify.
**Risk:** Medium — new connection needs lifecycle management.

### Fix 1.3: SettlementBus Thread Safety [TS-2]
**File:** `src/sibyl/learning/settlement_bus.py`
**Change:** Add `threading.Lock` around `publish()` and `_drain_retry_queue()`.
**Risk:** Low — simple lock addition.

### Fix 1.4: External Positions Drop Short Positions [EX-4]
**File:** `src/sibyl/risk/risk_manager.py`
**Change:** Line 664: `pos.quantity > 0` → `pos.quantity != 0`
**Risk:** None — fixes silent data loss.

### Fix 1.5: Stale Health Cache Fail-Closed [H-R2]
**File:** `src/sibyl/risk/risk_manager.py`
**Change:** In `_check_feature_health()`, when cache is stale and no features available, return `RiskCheckResult(approved=False)` instead of warning and continuing.
**Risk:** Low — more conservative behavior.

### Fix 1.6: Crypto Store Read Lock [H-D1]
**File:** `src/sibyl/domains/crypto/data/store.py`
**Change:** Have `load()` also acquire `_file_lock(path)` before reading. Or: write to `.parquet.tmp` then `os.rename()` atomically.
**Risk:** Low — adds lock to read path.

### Fix 1.7: Equity Store Write Lock [H-D6]
**File:** `src/sibyl/domains/equities/data/store.py`
**Change:** Add fcntl file locking in `_save_df()` mirroring CryptoDataStore.
**Risk:** Low — same pattern already proven in crypto store.

### Fix 1.8: Macro Provider Thread Safety [H-D7]
**File:** `src/sibyl/domains/shared/macro_provider.py`
**Change:** Add `threading.Lock` with double-checked locking on cache access.
**Risk:** Low.

### Fix 1.9: Macro Provider Value Column [H-D3]
**File:** `src/sibyl/domains/shared/macro_provider.py`
**Change:** Line 114: Explicitly check for "value" column; raise error if not found.
**Risk:** Low — strict validation.

---

## PHASE 2: DATA LEAKAGE / MODEL INTEGRITY (2-3 Days)

These fix issues that invalidate model metrics and could explain inflated accuracy.

### Fix 2.1: PIT Filter for Cross-Sectional Alpha Features [DL-1, CRITICAL-E1]
**File:** `src/sibyl/domains/equities/extractor.py`
**Change:** Add `as_of` parameter to `_cross_sectional_alpha_features()` and apply `DataAccessor.filter_before(prices, as_of, "date")` at the top. Pass `as_of` from call site at line 132.
**Impact:** Fixes 14 features seeing future data.
**Risk:** Low — additive change.

### Fix 2.2: PIT Filter for Qlib Features [DL-1, CRITICAL-E2]
**File:** `src/sibyl/domains/equities/extractor.py`
**Change:** Add `as_of` parameter to `_qlib_features()`, apply PIT filter, pass `as_of` at line 163.
**Impact:** Fixes 18 additional features seeing future data.
**Risk:** Low — additive change.

### Fix 2.3: Defense-in-Depth PIT Filtering [DL-1]
**File:** `src/sibyl/domains/equities/extractor.py`
**Change:** In `extract()`, filter `prices` BEFORE dispatching to ANY sub-method:
```python
if as_of is not None and prices is not None:
    prices = DataAccessor.filter_before(prices, as_of, "date")
```
This prevents the pattern where some methods remember to filter and others don't.
**Risk:** Low — defense-in-depth.

### Fix 2.4: Conditional Autoencoder Remove Time Shuffle [CRITICAL-E3]
**File:** `src/sibyl/domains/equities/conditional_autoencoder.py`
**Change:** Remove `perm = np.random.permutation(T)`. Batch sequentially.
**Risk:** Low — removes incorrect shuffling.

### Fix 2.5: DataAccessor Fail-Closed on Missing Column [HIGH-E1]
**File:** `src/sibyl/domains/equities/data/accessor.py`
**Change:** Line 41: Return `pd.DataFrame()` instead of `return df` when date column is missing.
**Risk:** Medium — may surface hidden schema issues.

### Fix 2.6: Add Missing FRED Series [HIGH-E2]
**File:** `src/sibyl/domains/equities/ingestion.py`
**Change:** Add `"T10YIE"` and `"DFF"` to `_FRED_SERIES`.
**Risk:** None.

### Fix 2.7: Enforce as_of in Equities Model [DL-3]
**File:** `src/sibyl/domains/equities/model.py`
**Change:** Make `as_of` required in backtest mode. Raise `ValueError` if not provided.
**Risk:** Medium — may break callers.

### Fix 2.8: Leave-One-Out Sector Medians [DL-4]
**File:** `src/sibyl/domains/equities/trainer.py` + `model.py`
**Change:** During training, compute sector medians excluding the target stock.
**Risk:** Medium — requires trainer modification and retraining.

### Fix 2.9: Trainer val_es_cutoff Fix [HIGH-E5]
**File:** `src/sibyl/domains/equities/trainer.py`
**Change:** Use `val_dates.unique()` then compute 60% of unique dates, not rows.
**Risk:** Low.

### Fix 2.10: Backtest Sharpe Annualization [HIGH-E6]
**File:** `src/sibyl/domains/equities/backtest.py`
**Change:** Use `365.25 / self._config.rebalance_frequency_days` instead of hardcoded `365.25 / 30.0`.
**Risk:** None.

### Fix 2.3: FinCastExpert/NeuralRegime Training Leak [DL-3]
**File:** `src/sibyl/domains/crypto/trainer.py`
**Change:** Lines ~1628 and ~1375: Replace `samples` with `train_df`.
**Risk:** Low — fixes clear bug. May change training metrics.

### Fix 2.4: DataAccessor Naive Datetime [DL-4]
**File:** `src/sibyl/domains/equities/data/accessor.py`
**Change:** Raise `ValueError` if `as_of` is timezone-naive instead of silently assuming UTC.
**Risk:** Medium — may break callers passing naive datetimes.

### Fix 2.5: Crypto Pagination Cursor [H-D4]
**File:** `src/sibyl/domains/crypto/data/fetcher.py`
**Change:** Base cursor advancement on `validated[-1].timestamp_ms` if `validated` is non-empty.
**Risk:** Low.

### Fix 2.6: OKX Funding Rate Date Parameters [H-D5]
**File:** `src/sibyl/domains/crypto/data/derivatives_fetcher.py`
**Change:** Implement OKX pagination with `after` cursor for historical data, or document limitation and route historical requests to Bybit.
**Risk:** Medium — API integration change.

### Fix 2.7: IV Approximation for Non-ATM Options [H-D2]
**File:** `src/sibyl/domains/crypto/data/price_service.py`
**Change:** Use Deribit's `mark_iv` field directly for per-instrument IV, or filter to ATM-only options for Brenner-Subrahmanyam approximation.
**Risk:** Medium — changes vol surface inputs.

---

## PHASE 3: CRYPTO MATHEMATICAL CORRECTNESS (1-2 Days)

### Fix 3.1: zscore_prob Missing Drift [CRITICAL-C2]
**File:** `src/sibyl/domains/crypto/options_implied.py`
**Change:** Line 156: Add `(r - 0.5*σ²)*T` drift term to d2.
**Risk:** Low — mathematical correction. Changes all probability estimates by ~1-2 cents.

### Fix 3.2: BAW American Pricer Result [CRITICAL-C1]
**File:** `src/sibyl/domains/crypto/american_pricer.py`
**Change:** Capture and use BAW call price result instead of discarding it.
**Risk:** Medium — changes BAW probability method output.

### Fix 3.3: eSSVI Butterfly Arbitrage Validation [H-C5]
**File:** `src/sibyl/domains/crypto/vol_surface.py`
**Change:** Add Gatheral-Jacquier butterfly no-arbitrage check after fitting.
**Risk:** Low — adds validation, may reject more surfaces.

### Fix 3.4: Kalshi Microstructure Feature Fix [H-C1]
**File:** `src/sibyl/domains/crypto/features/extractor.py`
**Change:** Pass `None` for `model_prob_cents` or compute it correctly post-inference.
**Risk:** Low — fixes garbage feature.

---

## PHASE 4: EXCHANGE & MONITORING RELIABILITY (1-2 Days)

### Fix 4.1: Exchange Error Inheritance [H-I2]
**Files:** `exchanges/kraken/client.py`, `exchanges/alpaca/client.py`, `exchanges/ibkr/client.py`
**Change:** Make exchange-specific errors inherit from `MarketError` with proper `transient` attribute.
**Risk:** Medium — affects error handling throughout the system.

### Fix 4.2: IBKR Cancel Verification [H-I1]
**File:** `exchanges/ibkr/client.py`
**Change:** After `reqGlobalCancel()`, wait for open trades to drain with timeout. Return actual cancelled count.
**Risk:** Medium — requires async wait logic.

### Fix 4.3: Risk Manager Threading Lock [H-R1]
**File:** `src/sibyl/risk/risk_manager.py`
**Change:** Add `threading.RLock` guarding `check_signal()`, `update_bankroll()`, `update_external_positions()`.
**Risk:** Medium — must ensure no deadlock with nested locks.

### Fix 4.4: Kill Switch Reason Preservation [H-R4]
**File:** `src/sibyl/risk/risk_manager.py`
**Change:** Check `self._kill_switch.is_triggered` before calling `manual_trigger("flash_crash")`.
**Risk:** None.

### Fix 4.5: Transient Error Counter [H-I3]
**File:** `src/sibyl/execution/live_trader.py`
**Change:** Don't reset `_transient_errors = 0` on non-transient error. Maintain separate counters.
**Risk:** Low.

### Fix 4.6: Startup Replay Cap [H-I4]
**File:** `src/sibyl/learning/pg_event_bus.py`
**Change:** Add `max_replay_events` cap and optional `replay_subscribers_only` flag.
**Risk:** Low.

---

## PHASE 5: OPERATIONAL IMPROVEMENTS (3-5 Days)

### Fix 5.1: LLM Budget Controls [H-C4]
**Files:** `domains/crypto/onchain_llm.py`, `domains/crypto/chart_vision.py`
**Change:** Share Anthropic client at class level. Add LLMBudgetTracker integration.

### Fix 5.2: Polymarket Memory Leaks [H-C2]
**Files:** `domains/crypto/polymarket_wallet_monitor.py`, `domains/crypto/polymarket_trade_detector.py`
**Change:** Bound `_seen_trade_ids` sets with rolling eviction.

### Fix 5.3: Polymarket Timestamp Parsing [H-C3]
**Files:** Same as above.
**Change:** Parse timestamps to Unix epoch before comparison.

### Fix 5.4: Prompt Injection Sanitization [H-C6]
**File:** `domains/crypto/llm_signals/news_analyzer.py`
**Change:** Sanitize headlines (strip control chars, truncate, add data-only system instruction).

### Fix 5.5: Retry Pattern Upgrade [Systemic]
**Files:** All 7 data fetchers.
**Change:** Replace single-retry-on-429 with exponential backoff retry loop.

### Fix 5.6: FMP Concurrency Enforcement [Systemic]
**Files:** `domains/shared/fmp_macro_fetcher.py`, `domains/economics/data/consensus_fetcher.py`
**Change:** Add `asyncio.Semaphore(1)` or similar to serialize FMP API calls.

### Fix 5.7: FRED Timezone Consistency [MEDIUM-D1]
**Files:** Data fetchers using FRED timestamps.
**Change:** Document midnight-UTC convention; or localize to US/Eastern first.

### Fix 5.8: FMP Holiday Handling [H-D9]
**File:** `domains/shared/fmp_macro_fetcher.py`
**Change:** Use US market calendar for previous-trading-day computation.

### Fix 5.9: Backtest Architecture Match [H-C7]
**File:** `domains/crypto/backtest.py`
**Change:** Disable DirichletStacker in backtest. Match production n_estimators.

### Fix 5.10: Nowcast Silent Default [H-D10]
**File:** `domains/economics/data/nowcast_fetcher.py`
**Change:** Return `None` instead of `0.0` on field lookup failure.

---

## PHASE 6: MODEL RETRAINING (After Fixes)

After implementing Phases 0-3, the following models should be retrained:

1. **Crypto v16b** → v17: With FinCastExpert training leak fixed, corrected zscore_prob, fixed kalshi_mid_distance feature. Expected: lower but honest accuracy.
2. **Equities v2** → v3: With leave-one-out sector medians, enforced as_of, corrected macro features. Required before any equities trading.
3. **Economics v3** → v4: With FedWatch normalization fix, consensus fetcher improvements.

---

## Dependency Graph

```
Phase 0 (Emergency)     ← Do immediately, before any trading
    ↓
Phase 1 (Data Integrity) ← Required before model retraining  
    ↓
Phase 2 (Data Leakage)  ← Required before model retraining
    ↓
Phase 3 (Math)           ← Required before crypto retraining
    ↓
Phase 6 (Retrain)        ← Only after Phases 1-3 complete
    
Phase 4 (Reliability)   ← Independent, can parallel Phase 2-3
Phase 5 (Operations)    ← Independent, lowest priority
```

---

## Estimated Effort

| Phase | Issues | Effort | Priority |
|-------|--------|--------|----------|
| Phase 0 | 7 fixes | 2-3 hours | **IMMEDIATE** |
| Phase 1 | 9 fixes | 1-2 days | **HIGH** |
| Phase 2 | 13 fixes (incl. equities PIT) | 3-4 days | **CRITICAL** |
| Phase 3 | 4 fixes | 1-2 days | **HIGH** |
| Phase 4 | 6 fixes | 1-2 days | MEDIUM |
| Phase 5 | 10 fixes | 3-5 days | MEDIUM |
| Phase 6 | 3 retrains | 1-2 days | After 1-3 |
| **Total** | **52 fixes** | **~12-18 days** | — |
