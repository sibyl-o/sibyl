# Quantocracy Research Digest — Actionable Items for Sibyl

**Source**: quantocracy.com (~50 articles surveyed, 15 analyzed in depth)
**Date**: 2026-03-11
**Status**: Cataloged, not yet implemented

---

## Tier 1: High Impact, Low Effort

### 1. Base-Rate Anchoring in LLM Prompts
**Source**: "Can LLMs Beat FinBERT?" + "FinBERT Is Wrong 83%"
**Finding**: Adding `"~80% of financial headlines are NEUTRAL"` plus 8 enumerated neutral categories to LLM prompts dramatically reduces false positives. FinBERT's positive precision is only 16.8%; Claude Hybrid achieves symmetric +1.26%/-1.26% next-day return spread.
**Action**: Add base-rate anchoring to `ClaudeNewsAnalyzer` and `NarrativeRegimeDetector` prompts.
**Files**: `src/sibyl/domains/crypto/llm_signals.py`
**Effort**: ~30 min (prompt edit)

### 2. 2Y Treasury Momentum as Economics Feature
**Source**: "2-Year Notes Momentum: FOMC Cycles" (Quantpedia)
**Finding**: 12M ROC on 2Y Treasury futures captures Fed policy persistence that markets under-react to. Sharpe >0.5 over 35 years. Fed's "interest rate smoothing" (Woodford 2003) creates multi-year trends.
**Action**: Add `tnote_2y_roc_12m` feature to economics feature extractor (FRED series DGS2). Use as regime signal for KXFEDDECISION contracts — when ROC_12M > 0, Fed is in easing cycle, probability of further cuts is higher than market prices.
**Files**: `src/sibyl/domains/economics/feature_extractor.py`, economics FRED fetcher
**Effort**: ~1 hr (new FRED series + ROC calculation)

### 3. BTC Asia Monday Open Signal Weighting
**Source**: "Seasonality in Bitcoin Intraday Trend Trading" (Concretum)
**Finding**: Strongest BTC trend-following returns begin Sunday ~7PM ET (Monday Asia open). Effect became pronounced post-2020 (institutional flow). Ensemble trend-following Sharpe ~1.6 vs buy-hold 0.8 (at 20% vol target).
**Action**: Add hour-of-week feature to crypto extractor. Weight trend signals higher during Asia open window (Sun 19:00 - Mon 19:00 ET), lower during US Sunday morning (mean-reversion regime).
**Files**: `src/sibyl/domains/crypto/feature_extractor.py`
**Effort**: ~1 hr (time-of-week encoding)

### 4. CEM Allocator (Replaces/Complements PPO)
**Source**: "Reinforcement Learning for Portfolio Optimization" (Kinlay)
**Finding**: Cross-Entropy Method (344 parameters, single linear layer) beats PPO for portfolio allocation. "Substantially more stable than gradient-based methods." CEM Sharpe 1.02 vs equal-weight 0.78. Key diagnostic: train/val Sharpe ratio >2.5x = overfit.
**Action**: Add `CEMAllocator` to trading module. ~30 lines of numpy. Complement or replace `PPOStrategyTuner` for allocation decisions.
**Files**: New `src/sibyl/trading/cem_allocator.py`
**Effort**: ~2 hrs

---

## Tier 2: High Impact, Medium Effort

### 5. Point-in-Time FRED Data (ALFRED Vintage API)
**Source**: "Point-in-time economics and financial market forecasting" (Macrosynergy)
**Finding**: Using revised FRED data creates two errors: (a) hindsight false positives — features appear predictive but aren't in real-time, (b) false negatives — features that work in real-time get rejected. Average IP revision = ~60% of actual growth rate.
**Action**: Switch economics FRED fetcher to ALFRED vintage API (`realtime_start`/`realtime_end` params). Store vintage parquets. Retrain with vintage-correct features. CPI may be inadvertently robust (low revision rates).
**Files**: `src/sibyl/domains/economics/data/fred_fetcher.py`, economics trainer
**Effort**: ~4 hrs (API changes + vintage storage + retraining)

### 6. EGARCH for Asymmetric Vol Tracking
**Source**: "GARCH Volatility Clustering Across Asset Classes" (Kinlay)
**Finding**: BTC gamma = -0.0383 (downside asymmetry), SPY gamma = -0.1654 (strong), GLD gamma = +0.0452 (safe-haven inversion). EGARCH AIC beats GARCH for SPY (107.8 delta) and BTC (15.7 delta). Vol half-lives: TLT 38d > GLD 27d > BTC 24d > SPY 23d > USO 16d.
**Action**: Add EGARCH option to `VolatilityTracker`. Use asymmetric vol for Kelly scaling (reduce fractions more after negative returns). Add `arch` package dependency. Vol half-lives inform VRP exit timing.
**Files**: `src/sibyl/trading/volatility_tracker.py`, `pyproject.toml`
**Effort**: ~3 hrs

### 7. NNLS with Sign Constraints for Macro Signals
**Source**: "Macro trading signals with regression-based ML" (Macrosynergy)
**Finding**: Non-Negative Least Squares with theoretical sign constraints adds +0.2 Sharpe, +0.3 Sortino over unconstrained regression. Elastic Net over-regularizes in panel settings. Feature selection > model selection. Competitive model selection beats equal-weight averaging.
**Action**: For economics signal combination, switch any regression components to `scipy.optimize.nnls` with sign constraints per macro theory. Add competitive model selection.
**Files**: `src/sibyl/domains/economics/model.py`
**Effort**: ~3 hrs

### 8. Dealer Gamma as Cross-Domain Vol Signal
**Source**: "Do S&P500 0DTEs Options Increase Market Volatility?" (Quantpedia/Adams et al.)
**Finding**: 0DTEs REDUCE volatility by 60 annualized bps. Market makers with positive net gamma buy dips / sell rallies, creating 10-minute forward vol prediction. Effect dissipates after ~1 hour. Pre-existing positions dominate (24 bps vs 3 bps from new 0DTE).
**Action**: Add `dealer_net_gamma` estimate (from CBOE options OI data) as feature in equities/crypto cross-domain signals. VRP strategy should know 0DTE expiration days have lower realized vol. `MeanReversionStrategy` should increase confidence on high-gamma days.
**Files**: `src/sibyl/domains/shared/cross_domain_signal_provider.py`, VRP strategy
**Effort**: ~4 hrs (need options OI data source)

---

## Tier 3: Medium Impact, Low-Medium Effort

### 9. Spread Momentum for Cross-Domain Allocation
**Source**: "Systematic Allocation in International Equity Regimes" (Quantpedia)
**Finding**: 12-24M ROC on the spread between two asset classes works as allocation signal over 56 years. Binary long/short. SMA 24M produces smoothest equity curves.
**Action**: Add `CrossAssetMomentumAllocator` to `PortfolioOrchestrator`. Compute pairwise ROC(12M) across domains for rotation tilts.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~2 hrs

### 10. Hybrid LLM Sentiment Pipeline (Cost Reduction)
**Source**: "Can LLMs Beat FinBERT?" + "Target-aware Sentiment"
**Finding**: Hybrid pipeline (FinBERT/local model triage → Claude escalation for non-neutral) cuts API costs 65-88%. Structural ambiguity indicators (contrastive framing, multi-entity, causal clauses) should trigger LLM escalation regardless of classifier confidence.
**Action**: Add structural filter + local model tier before Claude in `ClaudeNewsAnalyzer`. Gemma3:4b via Ollama as local fallback.
**Files**: `src/sibyl/domains/crypto/llm_signals.py`
**Effort**: ~4 hrs (requires Ollama setup + new tier logic)

### 11. Breeden-Litzenberger Option-to-Price Sampling
**Source**: "Sampling Stock Prices Directly from Option Prices" (sitmo)
**Finding**: Model-free extraction of risk-neutral MC samples from call prices via finite differences. `F_i = 1 + e^(rT) * (C_{i+1} - C_i) / (K_{i+1} - K_i)`. No parametric assumptions. 30 lines.
**Action**: Add as 5th options-implied method in crypto. Also useful as arbitrage diagnostic (non-monotonic F_i = arb in option chain).
**Files**: `src/sibyl/domains/crypto/options_implied.py`
**Effort**: ~1 hr

### 12. Kronos Foundation Model as Ensemble Expert
**Source**: "Kronos and the Rise of Pre-Trained Market Models" (Kinlay / Shi et al.)
**Finding**: Kronos-Base (102M params, open-source) uses BSQ tokenization of OHLCVA bars. 93% IC improvement over best TSFM including Chronos. Pre-trained exclusively on financial data (12B+ K-lines, 45 exchanges). Monte Carlo inference (N=10, temp=0.6, top_p=0.90).
**Action**: Add `KronosExpert` to DirichletStacker ensemble. Fine-tune on crypto data. Could replace ChronosLite. Available on HuggingFace: `NeoQuasar/Kronos-base`.
**Files**: New `src/sibyl/domains/crypto/kronos_expert.py`, trainer
**Effort**: ~8 hrs (integration + fine-tuning pipeline)

---

## Tier 4: Lower Priority / Future Reference

### 13. Mamba Architecture Tuning
**Source**: "State-Space Models for Market Microstructure" (Kinlay)
**Findings to verify**: State dimension N=128 recommended, session-level state reset, ZOH discretization for tick/1min data, bilinear for hourly+. Hybrid Mamba+Transformer architecture worth exploring.
**Action**: Audit existing Mamba expert config. Ensure session resets between trading sessions.

### 14. Gold Positive Gamma as Risk-Off Signal
**Source**: GARCH article
**Finding**: GLD gamma = +0.0452 (vol spikes on rallies = flight-to-safety). Gold vol regime transitions predict risk-off.
**Action**: Add to `CrossDomainSignalProvider` as risk-off indicator.

### 15. Turnover Penalty in RL Reward
**Source**: RL Portfolio article
**Finding**: `reward = log(1 + exp(portfolio_log_return) * (1 - turnover * tc) - 1)` cleanly embeds costs in RL.
**Action**: Update `RLExecutionAgent` reward function.

---

## Not Relevant (Excluded)

- "Pairs Trading" articles — stat arb on equities, Sibyl's CrossExchangeArb is prediction-market focused
- "Fund Selection When Borrowing Is Restricted" — portfolio theory, not actionable
- "Correlated Time Series Generation" — synthetic data, Sibyl already has TailGAN
- "Build Better Strategies Part 6" — general backtesting eval, Sibyl has mature backtest infra
- "More Bets, Better Bets" — conceptual Kelly, Sibyl already implements full Kelly pipeline
- "A Tale of Two Prices" — conceptual stat arb intro, no technical content
