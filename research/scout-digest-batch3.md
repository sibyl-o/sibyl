# Research Scout Digest — Batch 3
# Generated from scout sweep 2026-03-12

## Equities-Specific

### 1.1 Missing Value Handling for ML Portfolios [Tier 1]
**Sources**: ArXiv 2207.13071 (Chen, McCoy — "Missing Values Handling for Machine Learning Portfolios")
**Finding**: For 159 cross-sectional return predictors, simple cross-sectional mean imputation performs as well as sophisticated EM methods. Missingness in financial data occurs in large time-organized blocks with small cross-sectional correlations, so observed data provides little information about missing values. Sophisticated imputation introduces estimation noise that can hurt performance.
**Action**: Implement cross-sectional mean imputation for equities features. Current equities extractor has many NaN features (LLM, insider, news, institutional, short interest, options, congressional). Instead of dropping them, impute with cross-sectional means per extraction date. This is the lowest-effort fix for the IC=0.053 problem.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/trainer.py`
**Effort**: ~2 hrs
**Domains**: equities

### 1.2 Peer-Reviewed vs Data-Mined Predictors [Tier 2]
**Sources**: ArXiv 2212.10317 (Chen, Lopez-Lira, Zimmermann)
**Finding**: Mining 29,000 accounting ratios for t-statistics > 2.0 produces cross-sectional predictability comparable to peer-reviewed factors. ~50% of predictability survives out-of-sample for both approaches. Only theory-agnostic predictors show signs of outperformance. Implication: data mining with proper multiple testing correction is as valid as theory-driven factor selection.
**Action**: Add systematic factor screening to equities feature selection. Current feature pruning uses XGBoost importance — supplement with univariate t-stat screening (BonferroniScreen already exists) specifically for accounting ratios from FMP fundamentals data.
**Files**: `domains/equities/trainer.py`, `learning/feature_selection.py`
**Effort**: ~2 hrs
**Domains**: equities

### 1.3 Learn-to-Rank for Long-Short Portfolio Construction [Tier 1]
**Sources**: ArXiv 2104.12484 (Zhang, Wu, Chen)
**Finding**: ListMLE-based learn-to-rank model achieves 38% annual return with Sharpe 2 on 68 factors in China A-share market. Key insight: ranking stocks is more natural than predicting returns — the loss function directly optimizes the top/bottom decile performance rather than minimizing prediction error across all stocks.
**Action**: Implement learn-to-rank objective for equities model. Current equities model predicts binary outperformance — a ranking approach would directly optimize portfolio construction quality. XGBoost supports rank:pairwise and rank:ndcg objectives natively.
**Files**: `domains/equities/trainer.py`, `domains/equities/model.py`
**Effort**: ~3 hrs
**Domains**: equities

## Strategy

### 2.1 Kelly Estimation Risk Mitigation via Options [Tier 2]
**Sources**: ArXiv 2508.18868 (Kelly criterion + options hedging)
**Finding**: Kelly portfolios are highly sensitive to probability estimation error — a 5% error in probability can cause 20-40% Kelly fraction swings. European options create robust alternatives by bounding downside exposure when probability estimates are uncertain. Key: use option-implied probabilities as a cross-check on model probabilities.
**Action**: Add option-implied probability cross-check to Kelly sizing. Current VolatilityTracker scales Kelly by EWMA vol — supplement with option-implied constraint when available (equities via Alpaca options chain, crypto via Deribit). Cap Kelly fraction when model and market-implied probabilities diverge significantly.
**Files**: `trading/strategies/directional.py`, `trading/volatility_tracker.py`
**Effort**: ~4 hrs
**Domains**: equities, crypto

### 2.2 Kelly-VIX Hybrid Sizing [Tier 2]
**Sources**: ArXiv 2508.16598 ("Sizing the Risk: Kelly, VIX, and Hybrid Approaches")
**Finding**: Pure Kelly significantly outperforms in calm markets but suffers severe drawdowns in high-vol regimes. VIX-based scaling alone is too conservative. Hybrid approach — Kelly fraction × inverse-VIX scaling — provides superior risk-adjusted returns and 30-40% lower max drawdown. The hybrid naturally reduces sizing during stress without giving up upside in normal conditions.
**Action**: Extend VolatilityTracker with VIX-conditioned scaling. Current implementation uses EWMA vol for Kelly scaling — add VIX (or domain-equivalent volatility index) as an additional multiplier. The RegimeExecutionTactics already has regime-conditional Kelly caps — this adds continuous vol scaling within each regime.
**Files**: `trading/volatility_tracker.py`, `trading/strategies/directional.py`
**Effort**: ~2 hrs
**Domains**: equities, crypto, nfl

## Sports Analytics

### 3.1 Elo-Extended Point Spread Distributions [Tier 1]
**Sources**: ArXiv 1802.00527 (Moreland — "Predicting outcomes by redefining what it means to win")
**Finding**: Standard Elo predicts win probability but not margin. Extending Elo to predict full point-spread distributions (by incorporating margin-of-victory information into the update rule) enables spread and total betting, not just moneyline. The extended model treats each possible margin as a separate "game" and updates accordingly.
**Action**: Extend Glicko-2 ratings in NFL/MLB/NHL with margin-of-victory information. Current Glicko-2 only tracks win/loss — adding margin sensitivity would improve spread and total predictions. NFL already has point spread data in the games table; MLB has run differential; NHL has goal differential.
**Files**: `domains/shared/glicko2.py`, `domains/nfl/feature_extractor.py`, `domains/mlb/feature_extractor.py`
**Effort**: ~4 hrs
**Domains**: nfl, mlb, nhl

### 3.2 Network Hierarchy as Alternative to Elo [Tier 2]
**Sources**: ArXiv 2508.19848 (Asztalos — "Hierarchy and ranking in pairwise sports contests")
**Finding**: Network hierarchy metrics from the head-to-head results graph predict match outcomes with accuracy comparable to Elo ratings. Key advantage: hierarchy metrics capture structural properties (clustering, centrality) that Elo misses. Combined with Elo, hierarchy features add 1-3% predictive accuracy.
**Action**: Add network hierarchy features to sports extractors. Build a head-to-head results graph per season and extract: (1) PageRank centrality, (2) clustering coefficient, (3) transitivity ratio, (4) average path length to top teams. These complement existing Glicko-2 ratings.
**Files**: `domains/nfl/feature_extractor.py`, `domains/mlb/feature_extractor.py`, `domains/nhl/feature_extractor.py`
**Effort**: ~5 hrs
**Domains**: nfl, mlb, nhl

### 3.3 Opening Line Efficiency and Timing Alpha [Tier 1]
**Sources**: Pinnacle Betting Resources — "Efficient Market Hypothesis in Sports Betting: Why Early Bets Beat the Market", "What is market efficiency?"
**Finding**: Opening lines have σ≈0.15 around true probability (at ~2.00 odds), implying 95% of opening lines are accurate within ±15%. Closing lines converge to σ≈0.05. The efficiency gap between open and close creates a systematic timing edge: consistently betting opening lines yields positive CLV of 2-4% on average. The edge is larger for less popular markets (NHL > NFL).
**Action**: Add opening/closing line tracking and timing analysis to the monitoring stack. Record odds at bet placement time and at market close. Compute CLV distribution per domain and per market type. Use the σ model from Pinnacle to estimate how much timing edge we're capturing vs leaving on the table.
**Files**: `monitoring/pnl_tracker.py`, `monitoring/calibration_audit.py`, `domains/nfl/market_scanner.py`
**Effort**: ~3 hrs
**Domains**: nfl, mlb, nhl

## Deep Learning

### 4.1 Generative Time Series Imputation [Tier 3]
**Sources**: ArXiv 2512.23832 (Miao — "Bridge-TS: Exploiting Prior of Generative Time Series Imputation")
**Finding**: Bridge diffusion model with expert priors outperforms standard imputation methods on financial time series with irregular missing patterns. Key: composing domain-specific priors (e.g., mean reversion for prices, zero for missing indicators) with learned generative priors produces more realistic imputations.
**Action**: Lower priority — evaluate Bridge-TS as an alternative to cross-sectional mean imputation if simple imputation proves insufficient for equities. The domain prior concept aligns well with our regime-aware architecture.
**Files**: `domains/equities/feature_extractor.py`
**Effort**: ~6 hrs
**Domains**: equities, crypto
