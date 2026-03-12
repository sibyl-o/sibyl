# Research Scout Digest — Batch 2
# Generated from scout sweep 2026-03-12

## Equities-Specific

### 1.1 Gu-Kelly-Xiu 94 Firm Characteristics [Tier 1]
**Sources**: ArXiv 1805.01104 (Gu, Kelly, Xiu — "Empirical Asset Pricing via Machine Learning"), Review of Financial Studies 2020
**Finding**: Comprehensive ML comparison (neural nets, random forests, gradient boosting, elastic net, PCA, PLS) on 94 firm-level characteristics for cross-sectional equity return prediction. Neural nets achieve highest out-of-sample R² (~0.4% monthly). Key insight: interaction effects between characteristics matter more than individual signals — ML captures nonlinear cross-terms that linear models miss.
**Action**: Audit equities feature extractor against the 94 characteristics taxonomy. Current extractor has 248 features but many are NaN. Map the GKX characteristics to available data sources (Alpaca prices, FMP fundamentals, SEC filings) and prioritize implementing the top-20 by variable importance from the paper.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/trainer.py`
**Effort**: ~6 hrs
**Domains**: equities

### 1.2 LLM Zero-Shot Stock Movement Prediction [Tier 2]
**Sources**: ArXiv 2304.07619 (Lopez-Lira, Tang — "Can LLMs Already Serve as Financial Advisors?"), multiple follow-up papers
**Finding**: GPT-4 achieves 60-65% accuracy on next-day stock movement prediction using only news headlines, outperforming traditional sentiment analysis. Key: chain-of-thought prompting with structured output (bullish/bearish/neutral + confidence) significantly outperforms simple sentiment classification. Performance degrades with longer horizons.
**Action**: Current equities model uses Claude LLM analyst with 15 structured signals. Compare prompt structure against the Lopez-Lira methodology — specifically add chain-of-thought reasoning and explicit confidence scoring. Also evaluate whether shorter-horizon predictions (1-day) outperform the current longer-horizon approach.
**Files**: `domains/equities/model.py`, `domains/equities/llm_analyst.py`
**Effort**: ~3 hrs
**Domains**: equities

## Execution

### 2.1 Conformal Prediction for Gradient Boosted Trees [Tier 1]
**Sources**: ArXiv 2602.22432 (Santos et al. — "LoBoost: Fast Model-Native Local Conformal Prediction")
**Finding**: LoBoost reuses the internal structure of gradient-boosted trees to generate adaptive prediction intervals without retraining. Achieves local coverage guarantees (not just marginal) by exploiting leaf-node membership as a natural nonconformity score. 5-10x faster than standard split conformal.
**Action**: Integrate LoBoost-style conformal intervals into XGBoost models across all domains. Current conformal predictors (Split/Adaptive/RegimeConformal) are model-agnostic wrappers — a tree-native approach would be faster and produce tighter intervals. Directly applicable to NFL/MLB/NHL/crypto/equities XGBoost models.
**Files**: `learning/conformal.py`, `domains/crypto/model.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities, nfl, mlb, nhl

### 2.2 Discrete Tokenization for Tabular Transformers [Tier 2]
**Sources**: ArXiv 2603.07448 (Elmatad et al.)
**Finding**: Discrete tokenization of continuous tabular features enables Transformers to outperform tuned XGBoost on forecasting tasks while producing calibrated probability distributions. Key: binning continuous features into learned discrete tokens gives Transformers the inductive bias they need for tabular data.
**Action**: Evaluate tokenized Transformer as an alternative ensemble member for crypto/equities. Current DL experts (TFT, PatchTST, iTransformer, KAN) operate on continuous features — a tokenized approach could complement them by capturing different patterns. Lower priority than LoBoost.
**Files**: `learning/stacking.py`, `domains/crypto/model.py`
**Effort**: ~5 hrs
**Domains**: crypto, equities

## Strategy

### 3.1 IBS Mean Reversion Signal [Tier 1]
**Sources**: r/algotrading (vaanam-dev, 217 upvotes, detailed backtests on SPY/QQQ/AAPL)
**Finding**: Internal Bar Strength IBS = (close - low) / (high - low) below 0.3 combined with a volatility-adjusted pullback filter produces 70-75% win rate mean reversion trades on equities ETFs. Profit factor ~2.0, max drawdown 12-15% on ETFs. Capital-efficient: only invested 16-25% of time. Degrades on low-liquidity single stocks.
**Action**: Add IBS as a feature to equities extractor and as a signal in MeanReversionStrategy. IBS is trivially computed from OHLCV data we already have via Alpaca. The 0.3 threshold and volatility filter map directly to our existing mean reversion framework.
**Files**: `domains/equities/feature_extractor.py`, `trading/strategies/mean_reversion.py`
**Effort**: ~2 hrs
**Domains**: equities

### 3.2 Polymarket PMXT Open Orderbook Data [Tier 2]
**Sources**: r/algotrading (SammieStyles, 669 upvotes, 91 comments — PMXT open-sourced Polymarket orderbooks)
**Finding**: PMXT project open-sourced historical and real-time Polymarket orderbook data, previously only available via expensive data providers. Includes full depth-of-book snapshots, trade history, and market metadata. Enables orderbook-based features (depth imbalance, spread dynamics, trade flow) for prediction market trading.
**Action**: Integrate PMXT orderbook data into Polymarket scanner and crypto feature extractor. Current Polymarket integration uses Gamma API for market discovery — adding orderbook depth features (bid-ask imbalance, queue position, trade flow direction) would improve execution and signal quality.
**Files**: `domains/crypto/data/polymarket_scanner.py`, `execution/microprice.py`
**Effort**: ~4 hrs
**Domains**: crypto

## Sports Analytics

### 4.1 Market Efficiency Testing Framework [Tier 1]
**Sources**: Pinnacle Betting Resources — "What is market efficiency?", "Anchoring bias and odds movement", "How efficient is the ATP Tennis betting market?"
**Finding**: Pinnacle's 2.5% margin is distributed nearly evenly across odds ranges (no favourite-longshot bias at their closing line). Efficiency increases monotonically from open to close. Key insight for Sibyl: beating the closing line by even 1-2% consistently indicates genuine skill. Anchoring bias in early odds creates exploitable inefficiency windows.
**Action**: Implement market efficiency metrics in monitoring. Track how Sibyl's bet timing relates to line movement: (1) compute CLV distribution, (2) measure efficiency of lines at bet time vs close, (3) identify optimal timing windows per sport/market type. This validates whether our edge is real or noise.
**Files**: `monitoring/pnl_tracker.py`, `monitoring/calibration_audit.py`
**Effort**: ~3 hrs
**Domains**: nfl, mlb, nhl

### 4.2 Expected Value and Volume vs Selectivity [Tier 2]
**Sources**: Pinnacle Betting Resources — "How to Calculate Expected Value", "To Bet High Volume or High Value?"
**Finding**: The volume-vs-selectivity debate is resolved by Kelly criterion: optimal strategy depends on edge distribution. With many small edges (1-3%), high volume + fractional Kelly maximizes geometric growth. With few large edges (5%+), selective high-conviction bets with full Kelly are better. Pinnacle data shows sharp bettors typically achieve 2-4% CLV, favoring volume approach.
**Action**: Add adaptive volume/selectivity logic to strategy selector. Current Thompson/Contextual selectors choose strategies but don't adapt bet frequency. When average detected edge is small (<3%), increase trade frequency with smaller Kelly fractions; when edges are large, be more selective.
**Files**: `trading/strategy_selector.py`, `trading/strategies/directional.py`
**Effort**: ~3 hrs
**Domains**: nfl, mlb, nhl

## Deep Learning

### 5.1 KAN-MLP Hybrid for Large-Scale Tabular [Tier 2]
**Sources**: ArXiv 2602.22777 (Zhang et al. — "KMLP: Scalable Hybrid Architecture")
**Finding**: Hybrid KAN+MLP architecture achieves state-of-the-art on billion-scale tabular data by combining KAN's learnable activation functions with MLP's scaling efficiency. Key: KAN handles nonlinear feature interactions while MLP layers handle high-dimensional throughput.
**Action**: Current KAN expert (KANCryptoModel) uses pure KAN architecture. Evaluate KAN-MLP hybrid variant that keeps KAN for interaction layers but uses MLP for the embedding and output heads. Should improve training speed without sacrificing the nonlinear interaction capture.
**Files**: `domains/crypto/kan_model.py`, `learning/stacking.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities
