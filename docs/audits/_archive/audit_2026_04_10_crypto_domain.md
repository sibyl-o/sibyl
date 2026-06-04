# Sibyl Comprehensive Audit — Crypto Domain
**Date:** 2026-04-10
**Reviewer:** Claude Opus 4.6 Code Review Agent
**Scope:** src/sibyl/domains/crypto/ (87 files, ~31K LOC, excluding data/ subdirectory)

---

## CRITICAL ISSUES

### CRITICAL-C1: BAW American Pricer Result Discarded (american_pricer.py:243-256)
- **Issue:** `implied_probability()` calls `self.price_call(S, K, T, sigma)` but **discards the return value**. Falls through to compute European N(d2) instead of American approximation.
- **Impact:** The "BAW" options-implied probability method is actually identical to European zscore_prob. When 4 methods are averaged in consensus probability, BAW is a duplicate signal, degrading probability estimation.
- **Fix:** Use the BAW call price result to derive American digital option probability.

### CRITICAL-C2: Missing Itô Drift Term in zscore_prob (options_implied.py:156)
- **Issue:** `z = math.log(target / spot) / (iv * math.sqrt(t))` — missing `(r - 0.5*σ²)*T` drift term from Black-Scholes d2.
- **Impact:** Systematic ~1-2 cent bias on all probability estimates. For near-money contracts, this is the difference between edge and no-edge.
- **Fix:** Use `d2 = (log(S/K) + (r - 0.5*σ²)*T) / (σ*√T)`.

### CRITICAL-C3: FinCastExpert and NeuralRegime Trained on Full Dataset (trainer.py:~1628, ~1375)
- **Issue:** `fincast.fit(X=samples[features], y=samples["label"])` uses the FULL dataset (`samples`) instead of `train_df`. Validation data leaks into training.
- **Impact:** Validation metrics for these ensemble experts are optimistically inflated. If these experts are ever re-enabled in a stacker, the system will overfit.
- **Fix:** Replace `samples` with `train_df` in both calls.

---

## HIGH ISSUES

### HIGH-C1: Moneyness Passed as model_prob_cents (extractor.py:441-447)
- `features.get("moneyness")` (log-ratio in [-0.5, 0.5]) passed as `model_prob_cents` (expected [1, 99]).
- **Impact:** `kalshi_mid_distance` feature is meaningless garbage (mixing log-ratio with cent scale).

### HIGH-C2: Unbounded _seen_trade_ids Memory Leak (polymarket_wallet_monitor.py:279, polymarket_trade_detector.py:72)
- `set[str]` grows indefinitely in 24/7 services. At ~200 leaders, OOM within weeks-months.

### HIGH-C3: String Timestamp Comparison (polymarket_wallet_monitor.py:595, polymarket_trade_detector.py:150-151)
- `str(timestamp) <= str(last_seen)` with mixed formats (Unix int vs ISO 8601). Unreliable dedup — trades missed or replayed.

### HIGH-C4: No LLM Budget Control in OnChainLLMAnalyzer and ChartVisionAnalyzer
- New `anthropic.Anthropic()` per call, no `LLMBudgetTracker`. Unbounded API spend.

### HIGH-C5: eSSVI Accepts Poorly Converged Surface (vol_surface.py)
- Fit accepted if `result.fun <= 1.0` — heuristic threshold. No butterfly/calendar arbitrage validation.
- **Impact:** Options-implied probabilities from arbitrageable surface.

### HIGH-C6: No Prompt Injection Sanitization in News Analyzer (news_analyzer.py)
- External headlines embedded directly into Claude prompt via `json.dumps(headlines[:20])`.

### HIGH-C7: Backtest Uses Different Architecture Than Production (backtest.py)
- DirichletStacker enabled in backtest but disabled in production. `n_estimators=200` vs production `1000`.
- **Impact:** PBO and performance metrics don't represent the deployed model.

### HIGH-C8: Copy Trade Kill Switch Triggers on Profits (copy_trade_executor.py:109)
- `abs(daily_pnl) >= max_daily_loss_cents` triggers on BOTH profits and losses.
- **Fix:** Change to `self._daily_pnl_cents <= -self.config.max_daily_loss_cents`.

---

## MEDIUM ISSUES

### MEDIUM-C1: Fractional Diff Not Vectorized (frac_diff.py)
- Python for-loop convolution instead of numpy stride tricks. Slow for large datasets.

### MEDIUM-C2: ChronosLite Validation Accuracy Computed Wrong (chronos_lite.py:604)
- Uses `y_seq[n_train:]` instead of tensor-aligned `y_val.cpu().numpy()`. Alignment risk.

### MEDIUM-C3: DDIM Update Reuses Noise Prediction (diffusion_model.py:397-406)
- Correct for eta=0 but fragile for future eta>0 extension.

### MEDIUM-C4: HAR Model Forces Positive Betas (har_model.py)
- L-BFGS-B bounds `[(1e-6, None)] * 4` prevent negative betas. Mean-reversion regimes can't be captured.

### MEDIUM-C5: GNN Training Loop Variable Scope (gnn_model.py:578)
- `epoch` referenced after loop; unbound if `n_epochs=0`.

### MEDIUM-C6: Training Decay Half-Life 180d May Be Too Long for Crypto
- 180d half-life vs crypto regime cycle ~30-60d. Audit consensus changed from 60→180d, may need reverting.

### MEDIUM-C7: FinCast Transformer Mask Fragility (fincast_expert.py:159)
- Both `mask` and `is_causal=True` passed to TransformerEncoder. Interaction differs across PyTorch versions.

### MEDIUM-C8: Variance Ratio Inner Loop Not Vectorized (efficiency_test.py:270-280)
- O(k×nq) Python inner loop called 4 times per feature computation.

---

## SYSTEMIC PATTERNS

1. **New Anthropic client per call** — `chart_vision.py`, `onchain_llm.py` instantiate per-call instead of sharing
2. **Missing LLM budget controls** — `chart_vision.py` and `onchain_llm.py` lack budget enforcement
3. **Unbounded dedup sets in long-running services** — memory leak pattern in wallet monitor + trade detector
4. **BS formula drift** — Three separate BS-derived formulas with different levels of correctness across files
5. **Training transforms not applied at inference** — Frac-diff, Savitzky-Golay, DirichletStacker all "training-only"

---

## Summary

| Severity | Count |
|----------|-------|
| CRITICAL | 3 |
| HIGH | 8 |
| MEDIUM | 8 |
| LOW | 5 |
| **Total** | **24** |
