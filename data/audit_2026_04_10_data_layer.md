# Sibyl Comprehensive Audit — Data Layer
**Date:** 2026-04-10
**Reviewer:** Claude Opus 4.6 Code Review Agent
**Scope:** db.py, cache.py, crypto/data/ (20 files), shared/ (34 files), equities/data/ (27 files), economics/data/ (5 files) — ~15K LOC

---

## CRITICAL ISSUES

### CRITICAL-D1: db.py execute() Returns Connection Without Rollback (lines 280-303)
- **Issue:** On non-transient exception after `cur.execute()` but before `conn.commit()`, the connection is returned to pool with an uncommitted dirty transaction. Next borrower may see or be affected by this partial write.
- **Impact:** Data corruption across concurrent pool users.
- **Fix:** Add `conn.rollback()` in `except BaseException` block.

### CRITICAL-D2: db.py get_connection() Doesn't Commit or Rollback (lines 123-129)
- **Issue:** Context manager yields connection but doesn't commit or rollback on exit. Callers who write but don't manually commit return a dirty connection.
- **Impact:** Silent data loss or unexpected data visibility.
- **Fix:** Add `conn.rollback()` in finally or commit logic.

### CRITICAL-D3: Crypto Store load() Reads Without File Lock (store.py:443-455)
- **Issue:** `save()` uses fcntl lock but `load()` does NOT. Concurrent read during write gets partially-written parquet.
- **Impact:** Corrupt/truncated DataFrame feeds NaN into feature extraction silently.
- **Fix:** Have `load()` also acquire lock, or write to temp file then atomic rename.

### CRITICAL-D4: Price Service Wrong IV Approximation for Non-ATM Options (price_service.py:341-373)
- **Issue:** Brenner-Subrahmanyam IV formula applied to ALL options, not just ATM. For deep OTM/ITM options, produces systematically wrong IV values (e.g., 2.5% IV for BTC options that should be 40-80%).
- **Impact:** Incorrect vol surface → wrong options-implied probability → wrong crypto predictions.
- **Fix:** Use Deribit's `mark_iv` field directly, or filter to ATM-only for approximation.

### CRITICAL-D5: Macro Provider Value Column Fallback Takes Wrong Column (macro_provider.py:113-114)
- **Issue:** `val_col = [c for c in df.columns if c != "timestamp"][-1]` takes the LAST non-timestamp column. If parquet has metadata columns, uses wrong column entirely.
- **Impact:** All macro features for affected series use wrong values (e.g., FRED revision timestamps instead of VIX).
- **Fix:** Explicitly check for "value" column, raise error if not found.

---

## HIGH ISSUES

### HIGH-D1: Crypto Fetcher Pagination Cursor Skips Failed Validations (fetcher.py:129-145)
- Cursor advances by raw API timestamp, not validated data timestamp. Failed validation rows create permanent OHLCV gaps.

### HIGH-D2: OKX Funding Rate Fetcher Ignores Date Parameters (derivatives_fetcher.py:96-97)
- `start`/`end` parameters accepted but not used. Only returns ~33 days regardless of requested range.
- **Impact:** Training data severely truncated for funding rate features.

### HIGH-D3: Equities Store Has No Concurrent Write Protection (equities/data/store.py:191-204)
- Unlike CryptoDataStore which uses fcntl locking, EquityDataStore has zero write protection.
- **Impact:** Parallel ingestion races on same parquet → silent data loss.

### HIGH-D4: DataAccessor Naive as_of Forcibly Localized as UTC (accessor.py:52-55)
- Naive datetime localized as UTC, but caller may intend local time (e.g., NYSE close = 16:00 ET = 21:00 UTC).
- **Impact:** Subtle look-ahead bias in backtesting.

### HIGH-D5: Macro Provider Cache Not Thread-Safe (macro_provider.py:88-96)
- No threading lock on cache read/write. Concurrent predictions get inconsistent macro data.

### HIGH-D6: Dollar Bar Aggregator Loses Overshoot (bar_aggregators.py:85-108)
- Overshoot beyond threshold reset to 0 instead of carried forward (standard De Prado implementation).
- **Impact:** Non-uniform bars that defeat statistical properties of dollar sampling.

### HIGH-D7: Imputation Seasonal Decompose Uses Previously Imputed Values (ts_imputation.py:255-269)
- Each gap imputation uses seasonal component computed from the entire array including prior imputed values.
- **Impact:** Look-ahead contamination in imputed training data.

### HIGH-D8: Consensus Fetcher Makes 14 Redundant FMP API Calls (consensus_fetcher.py:247-281)
- Full FMP calendar fetched separately for each of 14 indicators. Violates FMP single-ingestion constraint.

### HIGH-D9: FMP Previous Trading Day Skips Holidays (fmp_macro_fetcher.py:64-75)
- Only checks Saturday/Sunday, not US market holidays. Returns stale/empty data ~9 days per year.

### HIGH-D10: Nowcast GDP Estimate Defaults to 0.0 Silently (nowcast_fetcher.py:135-136)
- If API field names change, estimate silently defaults to 0.0 (valid GDP value). Indistinguishable from parse failure.

---

## MEDIUM ISSUES

### MEDIUM-D1: FRED Timestamps at Midnight UTC (macro_fetcher.py:130-131)
- VIXCLS close-of-business ~21:00 UTC stored as midnight UTC. Off-by-one-day alignment with crypto.

### MEDIUM-D2: FedWatch Mixed Format Detection Fragile (fedwatch_fetcher.py:173-177)
- If one field is percent and another decimal, normalization applies wrong divisor to the decimal one.

### MEDIUM-D3: FMP Sector Perf Percentage Parsing Fragile (fmp_macro_fetcher.py:91-98)
- If API returns float instead of string with %, value divided by 100 unnecessarily (100x too small).

### MEDIUM-D4: Sentiment Fetcher Mislabels Engagement as Sentiment (sentiment_fetcher.py:155-159)
- Reddit active_users/subscribers ratio measures engagement, not directional sentiment. Positive during crashes.

### MEDIUM-D5: IV Outlier Bounds Too Wide (iv_fetcher.py:107-115)
- Accepts IV up to 10.0 (1000%). Near-zero IV (0.000001) also passes. Both produce extreme option values.

### MEDIUM-D6: Crypto Store Schema Widening on NaN Fill (store.py:191-192)
- Integer columns widen to float64 when NaN-filled for missing columns. Type confusion downstream.

### MEDIUM-D7: Single-Retry-on-429 Pattern Across All 7 Fetchers
- All fetchers retry once on 429 then let it raise. Sustained rate limiting causes HTTPStatusError.

### MEDIUM-D8: FedWatch Probabilities Don't Sum to 1.0
- When Kalshi prices have bid-ask spreads, hike_25_prob is clipped to 0 but no renormalization.

---

## SYSTEMIC PATTERNS

1. **Single-retry-on-429** used uniformly across 7 fetchers — needs proper exponential backoff
2. **fcntl locking only in CryptoDataStore** — EquityDataStore has no write protection
3. **All DB methods have same bug** — connection returned without rollback in except BaseException
4. **FRED timestamps at midnight UTC** — systematic alignment error for intraday-significant series
5. **No FMP concurrency limit** — documented constraint not enforced in code
