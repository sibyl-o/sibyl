# Sibyl Comprehensive Audit — Equities Domain
**Date:** 2026-04-10
**Reviewer:** Claude Opus 4.6 Code Review Agent
**Scope:** src/sibyl/domains/equities/ (84 files, ~31K LOC)

---

## CRITICAL ISSUES

### CRITICAL-E1: 14 Cross-Sectional Alpha Features See Future Prices (extractor.py:131-136)
- **Confidence:** 100%
- **Issue:** `_cross_sectional_alpha_features()` receives raw unfiltered `prices` DataFrame with NO `as_of` guard. `_technical_features()` (line 795) correctly applies `DataAccessor.filter_before()`, but this parallel method does not. Features affected: `ret_1w`, `ret_1m`, `ret_3m`, `ret_6m`, `ret_12m`, `ret_1m_rev`, `idio_vol_1m`, `illiquidity_amihud`, `beta_12m`, `max_drawdown_126d`, `shareholder_yield`, `market_cap`, and 2 more.
- **Impact:** **This is the same class of bug that caused equities v1 deprecation.** During training at historical dates, 14 cross-sectional alpha features see future returns beyond `as_of`. Live inference is safe (as_of=now), but all walk-forward backtests and historical training are corrupted.
- **Fix:** Add `as_of` parameter to `_cross_sectional_alpha_features()` and apply `DataAccessor.filter_before(prices, as_of, "date")` at the top.

### CRITICAL-E2: 18 Qlib Alpha158 Features See Future Prices (extractor.py:163)
- **Confidence:** 100%
- **Issue:** `_qlib_features(prices)` receives raw unfiltered prices, no `as_of` parameter. Computes 18 features: `rsqr_*`, `corr_close_vol_*`, `wvma_*`, `kbar_*`, `std_turn_*`, `max_ret_5d`, `min_ret_5d`.
- **Impact:** Combined with CRITICAL-E1, **32+ features out of ~90 total see future data during training**. This explains any apparent model performance.
- **Fix:** Add `as_of` parameter to `_qlib_features()`, apply PIT filter, and pass `as_of` from call site at line 163.

### CRITICAL-E3: Conditional Autoencoder Shuffles Time Periods (conditional_autoencoder.py:249)
- **Confidence:** 95%
- **Issue:** Training loop `perm = np.random.permutation(T)` shuffles the time axis. This pairs `characteristics[t]` with `returns[t']` where t≠t'. The Gu-Kelly-Xiu (2021) FactorNetwork requires chronological batches because it extracts factors from contemporaneous return cross-sections.
- **Impact:** Latent factors are contaminated by non-contemporaneous returns. Model generalizes poorly to OOS data.
- **Fix:** Remove permutation. Batch sequentially over `range(0, T, batch_size)`.

---

## HIGH ISSUES

### HIGH-E1: DataAccessor Returns Full DataFrame on Schema Mismatch (accessor.py:41)
- When `date_col` is absent from DataFrame, returns full unfiltered data instead of empty DataFrame.
- **Impact:** Schema mismatch silently defeats the primary PIT enforcement barrier. Fails open instead of safe.
- **Fix:** Return `pd.DataFrame()` instead of `df`.

### HIGH-E2: FRED Series Missing T10YIE and DFF (ingestion.py:85-97)
- `_FRED_SERIES` list is missing `"T10YIE"` (10Y breakeven inflation) and `"DFF"` (effective fed funds rate).
- Both used in extractor's `_macro_features` and `sector_extractor.py`.
- **Impact:** `macro_10y_breakeven` and `macro_fed_funds_rate` are permanently NaN. Two of the most important interest rate regime features are missing.
- **Fix:** Add `"T10YIE"` and `"DFF"` to `_FRED_SERIES`.

### HIGH-E3: Trainer val_es_cutoff Uses Row Count Not Unique Dates (trainer.py:1178)
- `val_es_cutoff = int(len(val_dates) * 0.6)` — `val_dates` has 460 tickers × N dates = huge.
- 60% of rows ≈ 0.13% of time periods with 460 tickers.
- **Impact:** XGBoost early stopping uses near-empty ES window → underfitting or training for full n_estimators.
- **Fix:** Use `val_dates.unique()` then compute 60% of unique dates.

### HIGH-E4: Backtest Sharpe Annualization Hardcodes Monthly (backtest.py:591)
- `periods_per_year = 365.25 / 30.0` regardless of actual rebalance frequency (quarterly=63d for value preset).
- **Impact:** Quarterly strategy Sharpe understated by ~30%.
- **Fix:** Use `365.25 / self._config.rebalance_frequency_days`.

### HIGH-E5: LLM Analyst Budget Records 1/3 of Actual Cost (llm_analyst.py:355)
- `estimated_cost_usd = 0.15` but 3 Claude API calls per analysis → actual cost ~$0.45.
- **Impact:** Budget tracker sees $0.15 debited, $0.45 actually spent. 3× cost overrun.
- **Fix:** Set `estimated_cost_usd = 0.45` or accumulate actual measured cost.

### HIGH-E6: Quality Filter Bypassed When Data Missing (value_portfolio.py:95-100)
- `if pf is not None and pf < threshold` — when quality data is missing (FMP endpoints are dead), filter is a no-op.
- **Impact:** Low-quality, distressed stocks not screened out. Quality filter is inoperative for most tickers.
- **Fix:** Exclude when quality data is missing OR below threshold.

### HIGH-E7: Bayesian Portfolio 0.1 Scale Factor Disconnected from NIW Posterior (bayesian_portfolio.py:269)
- `mu_i = mean + chol @ z * 0.1` — comment says NIW posterior but `0.1` is hardcoded, not `1/sqrt(kappa_n)`.
- **Impact:** 1000-sample Monte Carlo collapses to near-deterministic point estimate. Posterior uncertainty is misleading.
- **Fix:** Use `scale = 1.0 / np.sqrt(kappa_n)`.

### HIGH-E8: Ownership Signals as_of Defaults to Data Max (ownership_signals.py:188)
- When `as_of_date=None`, uses `df["date"].max()` — if stored data is stale or has future dates, introduces look-ahead bias.
- **Impact:** Insider signals during training can include future transactions.
- **Fix:** Always pass `as_of_date` in training pipeline.

---

## MEDIUM ISSUES

### MEDIUM-E1: Analysis Cache Timezone-Aware vs Naive Datetime
- `fromisoformat()` handling differs across Python versions. Cache effectively disabled on <3.11.
- **Impact:** Every LLM call hits API instead of cache. Unbounded cost.

### MEDIUM-E2: Daily LLM Budget Not Persisted
- `_daily_cost_usd` is in-memory only. Process restart resets the daily budget.
- **Impact:** Repeated crashes allow re-spending the entire daily budget.

### MEDIUM-E3: Regime Features Correlation Detector Updated 460× Per Date
- `_corr_detector.update()` called once per ticker, but correlation is stock-independent.
- **Impact:** Regime state dominated by single repeated data point. Correlation regime is meaningless.

### MEDIUM-E4: Filing 8K Count Feature Has No Date Filter
- `filing_8k_count_90d = len(filing_texts)` counts all filings, not 90-day window.
- **Impact:** Feature mislabeling; model may overweight historical filing volume.

### MEDIUM-E5: SDF Spillover Cholesky Ordering Dependence
- Diebold-Yilmaz spillover uses Cholesky orthogonalization — results depend on variable ordering.
- **Impact:** Spillover attribution is arbitrary with respect to domain ordering.

### MEDIUM-E6: Factor Timing Uses Return Momentum as Valuation Proxy
- Return-based z-score conflates factor momentum with factor valuation.
- **Impact:** Valuation timing module amplifies momentum rather than mean-reversion.

### MEDIUM-E7: LLM Model ID May Be Non-Standard
- `"claude-haiku-4-5-20251001"` may not match actual Anthropic release date codes.

### MEDIUM-E8: Sector Trainer O(n²) Date Index Lookup
- `sorted_dates.index(dt)` linear scan inside double loop. Performance issue only.

---

## ROOT CAUSE ANALYSIS

The **same class of bug that killed equities v1 is present in v2**: point-in-time enforcement is applied inconsistently across feature extraction methods. Of the major feature groups in `extract()`:

| Method | PIT Guard | Status |
|--------|-----------|--------|
| `_technical_features` | ✅ `DataAccessor.filter_before` at line 795 | SAFE |
| `_fundamental_features` | ✅ `as_of` propagated | SAFE |
| `_macro_features` | ✅ `as_of` filter on FRED DataFrames | SAFE |
| `_price_target_features` | ✅ `as_of` parameter | SAFE |
| **`_cross_sectional_alpha_features`** | ❌ **No `as_of` parameter** | **BROKEN — 14 features** |
| **`_qlib_features`** | ❌ **No `as_of` parameter** | **BROKEN — 18 features** |
| `_filing_features` | ⚠️ Depends on caller pre-filtering | FRAGILE |
| `_ownership_features` | ⚠️ Defaults to data max when as_of missing | FRAGILE |

**Recommendation:** Filter prices at the `extract()` call site BEFORE dispatching to any sub-method. This defense-in-depth approach prevents the pattern where some methods remember to filter and others don't.

---

## Summary

| Severity | Count |
|----------|-------|
| CRITICAL | 3 |
| HIGH | 8 |
| MEDIUM | 8 |
| LOW | 0 |
| **Total** | **19** |

### The equities model v2 CANNOT be trusted. 32+ of ~90 features see future data during training. The model must be retrained after fixing the PIT enforcement gaps.
