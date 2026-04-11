# Sibyl Comprehensive Audit — Consolidated Findings
**Date:** 2026-04-10
**Reviewers:** Claude Opus 4.6, Gemini 2.5 Pro, OpenAI o3-mini
**Scope:** Equities (31K LOC), Crypto (31K LOC), Integration Pipeline (81K LOC), Data Layer (15K LOC)
**Total LOC Reviewed:** ~157,000

---

## Audit Methodology

1. **Phase 1:** 4 parallel Claude Opus 4.6 code review agents, each reading every file in their domain
2. **Phase 2:** Gemini 2.5 Pro and OpenAI o3-mini expert consultations on critical files
3. **Phase 3:** Dedicated integration seam analysis across 7 module boundaries
4. **Cross-validation:** Key findings independently confirmed by 2+ reviewers

---

## CRITICAL ISSUES (16 total)

### Financial Correctness (4)

| ID | File | Issue | Impact | Confirmed By |
|----|------|-------|--------|--------------|
| FC-1 | `monitoring/pnl_tracker.py:154` | Exit price uses `100 - price_cents` for equity BUY/SELL fills | All equity P&L is garbage. Kill switch fed wrong equity values. | Claude, Gemini, OpenAI |
| FC-2 | `markets/paper_client.py:437-506` | Paper client fills equities at `100 - bid` instead of `bid` | All equity paper trading/backtesting produces wrong results | Claude, Gemini, OpenAI |
| FC-3 | `risk/position_limits.py:488` | `reduced=signal.quantity != signal.quantity` (always False) | Expiry concentration reductions invisible to monitoring | Claude, Gemini, OpenAI |
| FC-4 | `domains/crypto/copy_trade_executor.py:109` | `abs(pnl) >= limit` triggers kill switch on profits too | Copy trader halts on profitable days | Claude |

### Data Leakage / Look-Ahead Bias (7)

| ID | File | Issue | Impact | Confirmed By |
|----|------|-------|--------|--------------|
| DL-1 | `domains/equities/extractor.py:131-136` | **32+ features see future prices** — `_cross_sectional_alpha_features` (14 features) and `_qlib_features` (18 features) receive raw unfiltered prices with NO as_of guard | **Same bug that killed equities v1.** All training/backtesting corrupted. | Claude (100% confidence) |
| DL-2 | `domains/equities/conditional_autoencoder.py:249` | Time-period shuffle pairs characteristics[t] with returns[t'] — breaks Gu-Kelly-Xiu temporal causality | Factor extraction contaminated by non-contemporaneous returns | Claude (95% confidence) |
| DL-3 | `domains/equities/model.py:485` | `as_of` parameter not enforced (defaults to None) | Catastrophic look-ahead bias in backtesting | Gemini |
| DL-4 | `domains/equities/model.py:513-525` | Sector medians may include target stock's own data | Cross-sectional data leakage inflates backtest metrics | Gemini |
| DL-5 | `domains/crypto/trainer.py:~1628` | FinCastExpert trained on full dataset, not train fold | Validation metrics optimistically inflated | Claude |
| DL-6 | `domains/equities/data/accessor.py:52-55` | Naive as_of datetime forcibly localized as UTC | Subtle look-ahead bias if caller passes local time | Claude |
| DL-7 | `domains/equities/data/accessor.py:41` | DataAccessor returns full DataFrame on schema mismatch | PIT guard fails open — silently defeats data leakage barrier | Claude (90% confidence) |

### Infrastructure / Thread Safety (4)

| ID | File | Issue | Impact | Confirmed By |
|----|------|-------|--------|--------------|
| TS-1 | `learning/pg_event_bus.py:277` | Publisher connection used from listener thread (psycopg2 not thread-safe) | Cross-process settlement delivery silently disabled | Claude |
| TS-2 | `learning/settlement_bus.py` | No locks on subscribers, retry queue, or failure counter | Lost/duplicated settlement events | OpenAI |
| TS-3 | `db.py:280-303` | `execute()` returns connection without rollback on exception | Dirty transactions leak into connection pool | Claude |
| TS-4 | `db.py:123-129` | `get_connection()` doesn't commit or rollback | Callers who write return dirty connections | Claude |

### Exchange Integration (4)

| ID | File | Issue | Impact | Confirmed By |
|----|------|-------|--------|--------------|
| EX-1 | `exchanges/ibkr/client.py:219` | `order.metadata` AttributeError (Order has no metadata field) | Every IBKR order placement crashes | Claude |
| EX-2 | `exchanges/ibkr/client.py:357` | `"FORECASTX"` vs `"FORECASTEX"` typo | ForecastEx positions use wrong price conversion (×100 vs ×10000) | Claude |
| EX-3 | `execution/live_trader.py:1074` | `Reconciler.run()` called with non-existent `max_fix_quantity` param | Silent TypeError every reconciliation cycle | Claude |
| EX-4 | `risk/risk_manager.py:664` | External positions filter `pos.quantity > 0` drops short positions | Risk manager has incomplete exposure view | Gemini |

---

## HIGH ISSUES (33 total)

### Risk Manager (5)
- H-R1: Race conditions in check_signal/update_bankroll/update_external_positions (no locking)
- H-R2: Stale health cache TOCTOU — trades approved on degraded data when cache expires
- H-R3: Signal mutated post-risk-check (maker/taker injection after approval)
- H-R4: Kill switch trigger reason overwritten by flash crash detector
- H-R5: VPIN and flash crash disabled by default (weak default risk posture)

### Integration Pipeline (7)
- H-I1: IBKR cancel_all_orders() returns 0 always (fire-and-forget, misleading)
- H-I2: Kraken/Alpaca/IBKR errors don't inherit MarketError (all treated as non-transient)
- H-I3: Transient error counter reset on non-transient error (bleed evades threshold)
- H-I4: Startup event replay can destabilize calibration (PgEventBus replays 24h)
- H-I5: Settlement bus retry queue overflow drops events silently (maxlen=1000)
- H-I6: Blocking subscribers delay all event processing
- H-I7: No event ordering guarantees in settlement bus

### Crypto Domain (8)
- H-C1: Moneyness passed as model_prob_cents (kalshi_mid_distance feature is garbage)
- H-C2: Unbounded _seen_trade_ids memory leak in 24/7 Polymarket monitors
- H-C3: String timestamp comparison with mixed formats (unreliable dedup)
- H-C4: No LLM budget control in OnChainLLMAnalyzer and ChartVisionAnalyzer
- H-C5: eSSVI accepts poorly converged surface (no butterfly arbitrage check)
- H-C6: No prompt injection sanitization in news analyzer
- H-C7: Backtest uses different architecture than production (stacker enabled, lower n_estimators)
- H-C8: BAW American pricer result discarded (returns European probability)

### Equities Domain (11)
- H-E1: Regressor output clipping [0.01, 0.99] distorts distribution pre-calibration
- H-E2: Bayesian expert may double-count macro features with ML model
- H-E3: macro_features may contain forward-looking data (release lags, revisions)
- H-E4: FRED series missing T10YIE and DFF — interest rate features permanently NaN
- H-E5: val_es_cutoff uses row count not unique dates — ES window near-empty for 460 tickers
- H-E6: Backtest Sharpe annualization hardcodes monthly (quarterly Sharpe understated ~30%)
- H-E7: LLM analyst budget records 1/3 of actual cost ($0.15 vs $0.45 per analysis)
- H-E8: Quality filter bypassed when FMP quality data missing (endpoints dead)
- H-E9: Bayesian portfolio 0.1 scale factor disconnected from NIW posterior
- H-E10: Ownership signals as_of defaults to data max (look-ahead in training)
- H-E11: Correlation regime detector updated 460x per date with identical value

### Data Layer (10)
- H-D1: Crypto store load() reads without file lock (partial parquet read during write)
- H-D2: Price service wrong IV approximation for non-ATM options (Brenner-Subrahmanyam)
- H-D3: Macro provider value column fallback takes last column by position
- H-D4: Crypto fetcher pagination cursor skips failed validations (permanent OHLCV gaps)
- H-D5: OKX funding rate fetcher ignores date parameters (only 33 days regardless)
- H-D6: Equity store has no concurrent write protection (no fcntl lock)
- H-D7: Macro provider cache not thread-safe (TOCTOU race)
- H-D8: Dollar bar aggregator loses overshoot (not standard De Prado implementation)
- H-D9: Imputation uses previously imputed values in seasonal decomposition
- H-D10: Nowcast GDP estimate defaults to 0.0 silently (indistinguishable from parse failure)

---

## MEDIUM ISSUES (24 total)

### Risk/Trading (3)
- Drift gate fails open by design
- Confidence metric (features_present/total) is naive
- Horizon ensemble weight 0.6 is uncalibrated magic number

### Crypto (8)
- Missing Itô drift in zscore_prob (~1-2 cent systematic bias)
- Fractional diff not vectorized (slow training)
- ChronosLite validation accuracy computed on wrong array
- DDIM update reuses noise prediction (fragile for eta>0)
- HAR model forces positive betas (can't capture mean-reversion)
- Training decay 180d may be too long for crypto regime cycles
- FinCast transformer mask fragility across PyTorch versions
- Variance ratio inner loop not vectorized

### Data Layer (9)
- FRED timestamps at midnight UTC (systematic alignment error)
- FedWatch mixed format detection fragile
- FMP sector perf percentage parsing fragile
- Sentiment fetcher mislabels engagement as sentiment
- IV outlier bounds too wide (allows near-zero IV)
- Crypto store schema widening on NaN fill
- Single-retry-on-429 across all 7 fetchers
- FedWatch probabilities don't sum to 1.0
- Consensus fetcher 14 redundant FMP API calls

### Integration (4)
- DB singleton unsafe for multiprocessing
- KeyboardInterrupt handling in DB transaction()
- IBKR dead code for decision price injection
- Paper client signal dedup fragility

---

## SYSTEMIC PATTERNS (8)

1. **Prediction market assumptions leaking into equity code** — PnL tracker, paper client, and position handling all use `100 - price` formula designed for YES/NO contracts
2. **Thread safety ignored in financial-critical code** — SettlementBus, PgEventBus, MacroProvider, RiskManager all lack proper locking
3. **DB connection handling pattern bug** — All `execute()`, `fetch_*()` methods return connections without rollback in exception handlers
4. **Single-retry-on-429 across all fetchers** — 7 data fetchers use identical inadequate retry pattern
5. **Unbounded collections in long-running services** — Polymarket wallet monitor and trade detector have memory leaks
6. **New Anthropic client per LLM call** — chart_vision.py and onchain_llm.py instantiate per-call without budget control
7. **Black-Scholes formula inconsistency** — 3 separate implementations with different levels of correctness
8. **fcntl locking only in CryptoDataStore** — Equity data store has no write protection

---

## Summary Statistics

| Category | CRITICAL | HIGH | MEDIUM | LOW | Total |
|----------|----------|------|--------|-----|-------|
| Financial Correctness | 4 | 0 | 0 | 0 | 4 |
| Data Leakage | 7 | 4 | 0 | 0 | 11 |
| Thread Safety | 4 | 5 | 2 | 0 | 11 |
| Exchange Integration | 4 | 3 | 1 | 0 | 8 |
| Risk Manager | 0 | 5 | 3 | 0 | 8 |
| Crypto Domain | 3 | 8 | 8 | 5 | 24 |
| Data Layer | 5 | 10 | 9 | 3 | 27 |
| Equities Domain | 3 | 8 | 8 | 0 | 19 |
| **TOTAL** | **19** | **41** | **32** | **8** | **100** |

Equities domain review completed — see audit_2026_04_10_equities_domain.md for full details.

---

## Comparison with Previous Audit (2026-04-05 to 2026-04-10)

The previous Claude+Gemini dual-model review found 410 bugs. This targeted audit of 4 specific areas found 81 additional issues not caught by the previous audit, including:
- 16 CRITICAL issues (vs 87 CRITICAL in the full audit)
- 4 financial correctness bugs that would cause real money loss
- 4 data leakage issues that invalidate model metrics
- Critical thread safety issues in the settlement/event infrastructure
