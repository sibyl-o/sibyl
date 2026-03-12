# Research Scout Digest — Batch 6
# Generated from ArXiv scout sweep (82 papers across q-fin.PM, sports, tabular ML) 2026-03-12

## Equities

### 6.1 Explainable Regime-Aware Causal Portfolio Optimization [Tier 1]
**Sources**: ArXiv 2603.04441 (Boukardagha — "Explainable Regime Aware Investing", Sharpe 2.18 vs 1.18-1.59 benchmarks)
**Finding**: Causal Wasserstein HMM embedded in transaction-cost-aware optimization achieves Sharpe 2.18 vs 1.18-1.59 for standard benchmarks on daily cross-asset data. Key: the causal HMM separates regime assignment from portfolio construction, producing interpretable regime labels. Wasserstein distance metric makes regime transitions smooth rather than binary.
**Action**: Enhance CorrelationRegimeDetector with Wasserstein distance metric. Current HMM uses Gaussian emission — Wasserstein-based regime assignment would produce smoother regime transitions that better capture gradual market shifts. Connect to HRP allocator for regime-aware portfolio.
**Files**: `learning/correlation_regime_detector.py`, `trading/hrp_allocator.py`
**Effort**: ~5 hrs
**Domains**: equities, crypto

### 6.2 Bayesian Parametric Portfolio with 242 Signals [Tier 1]
**Sources**: ArXiv 2602.21173 (Herculano — "Bayesian Parametric Portfolio Policies", 242 signals, 1973-2023)
**Finding**: Bayesian correction for policy risk using 242 firm signals over 1973-2023 delivers higher Sharpe and lower turnover than frequentist parametric portfolios. Gains are strongest during crises when parameter uncertainty is highest. The Bayesian approach naturally shrinks unstable signal weights toward zero, acting as an automatic feature selector.
**Action**: Integrate Bayesian signal shrinkage into equities model. Current XGBoost uses 248 features — many are NaN or noisy. A Bayesian prior over feature weights would shrink unreliable signals toward zero. This complements existing Boruta-SHAP feature selection with a probabilistic alternative.
**Files**: `domains/equities/model.py`, `domains/equities/trainer.py`
**Effort**: ~4 hrs
**Domains**: equities

### 6.3 XGBoost Overreaction Detection via Sentiment [Tier 2]
**Sources**: ArXiv 2602.18912 (Lis, Slepaczuk — XGBoost with emotion features predicts equity overreactions)
**Finding**: XGBoost with transformer-derived emotion features predicts short-term equity overreactions. SHAP identifies volatility and negative sentiment as dominant drivers. The overreaction signal is distinct from momentum reversal — it specifically captures price moves that exceed fundamental news magnitude.
**Action**: Add overreaction detection features to equities extractor. Current extractor has momentum and reversal signals but no overreaction-specific features. Computing (price move / news sentiment magnitude) ratios and extreme return indicators conditional on news days would capture this effect.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/data/fmp_fetcher.py`
**Effort**: ~3 hrs
**Domains**: equities

### 6.4 Sparse Graphical Portfolio via Dependence Screening [Tier 2]
**Sources**: ArXiv 2602.03325 (Di Matteo, Riso — sparse graphical model, best-path dependence screening)
**Finding**: Sparse graphical model using best-path dependence screening delivers superior risk-adjusted performance and reduced cardinality across equities, indices, and FX. Key insight: most pairwise dependencies in large stock universes are noise — the sparse graph preserves only the 5-10% of edges that carry genuine information.
**Action**: Evaluate sparse covariance for HRP allocator. Current HRP uses full sample correlation. Adding graph-based sparsification (keeping only edges above significance threshold) would reduce estimation noise in the 445-stock universe.
**Files**: `trading/hrp_allocator.py`, `trading/marchenko_pastur.py`
**Effort**: ~3 hrs
**Domains**: equities

### 6.5 Cross-Asset Spillover Signals via Bipartite Graph [Tier 2]
**Sources**: ArXiv 2603.10559 (Liu, Grith — US-China cross-market return forecasting via directed bipartite graphs)
**Finding**: Directed bipartite graphs capturing time-ordered cross-market linkages reveal strong US-to-China return predictability asymmetry. The key is that information flows are directional and time-lagged — US sector moves predict Chinese sector returns with 1-3 day delay, but not vice versa.
**Action**: Adapt cross-market signal framework for Sibyl's CrossDomainSignalProvider. Current cross-domain signals are simple numeric features. Adding directional information flow metrics between domains (e.g., crypto volatility predicting equities risk) would capture lead-lag relationships across Sibyl's 7 domains.
**Files**: `domains/shared/cross_domain_signal_provider.py`, `domains/equities/feature_extractor.py`
**Effort**: ~4 hrs
**Domains**: equities, crypto

## Sports Analytics

### 6.6 LSTM Sequence Model for Game Outcome Prediction [Tier 1]
**Sources**: ArXiv 2512.08591 (Rios, Han — NBA LSTM, 72.35% accuracy, 76.13% AUC-ROC, 2004-2025)
**Finding**: Longitudinal LSTM on 20+ seasons of game data achieves 72.35% accuracy and 76.13% AUC-ROC, outperforming traditional ML baselines. The key advantage: LSTMs capture season-long team trajectory patterns (hot streaks, mid-season slumps, playoff intensity) that game-level XGBoost features don't encode.
**Action**: Evaluate LSTM as sports ensemble member. Current NFL/MLB/NHL models are XGBoost only. An LSTM operating on game sequences (last 10-20 games as a sequence) would capture temporal patterns complementing static per-game features. Lower priority than feature improvements but high ceiling.
**Files**: `domains/nfl/model.py`, `domains/mlb/model.py`, `domains/nhl/model.py`
**Effort**: ~6 hrs
**Domains**: nfl, mlb, nhl

### 6.7 GNN Intransitive Dominance in Match Prediction [Tier 1]
**Sources**: ArXiv 2510.20454 (Clegg, Cartlidge — temporal directed GNN, 65.7% accuracy, 3.26% ROI with Kelly)
**Finding**: Temporal directed GNNs model intransitive dominance (A beats B, B beats C, C beats A) achieving 65.7% accuracy and 3.26% ROI with Kelly staking over 1,903 tennis bets. The key: intransitive relationships are invisible to Elo/Glicko but captured by graph convolution over the matchup graph. Generalizes across team sports.
**Action**: Validate the proposed GNN intransitive competitive relationships item with this implementation evidence. This paper provides the architecture (temporal directed GNN) and performance numbers (3.26% ROI) that confirm the value of the existing proposed item. Adjust priority and add implementation details.
**Files**: `domains/nfl/model.py`, `domains/mlb/model.py`, `domains/nhl/model.py`
**Effort**: ~6 hrs
**Domains**: nfl, mlb, nhl

### 6.8 Skill-Adjusted Expected Goals for NHL [Tier 1]
**Sources**: ArXiv 2511.07703 (Noel — LightGBM xG model with shooter/goaltender skill, 5% improvement in AUC)
**Finding**: LightGBM xG model accounting for both shooter and goaltender skill via shot binning and Gower distance achieves up to 5% improvement in log loss, Brier score, and AUC over baseline NHL xG models. Key: standard xG ignores who is shooting and who is in goal — conditioning on player skill separates opportunity quality from execution quality.
**Action**: Enhance NHL feature extractor with skill-conditioned xG. Current extractor has basic shot stats. Adding shooter efficiency residuals (actual vs expected goals per shot type) and goaltender save percentage above expected would capture player-level skill signals.
**Files**: `domains/nhl/feature_extractor.py`, `domains/nhl/model.py`
**Effort**: ~4 hrs
**Domains**: nhl

### 6.9 Causal Hangover Effect on Spread Coverage [Tier 2]
**Sources**: ArXiv 2412.21181 (Santucci, Lax — visiting party cities causes worse spread coverage in NBA/MLB)
**Finding**: Using bookmaker spread data as causal instruments, visiting party cities (Las Vegas, Miami, New Orleans) has a statistically significant negative effect on NBA and MLB teams' likelihood of covering the spread. The effect is largest for prime-time games with longer stays.
**Action**: Add travel-fatigue and schedule features to sports extractors. Current NHL extractor has fatigue features (rest days, back-to-back). Extend to NFL and MLB with city-specific travel difficulty metrics, time zone changes, and game-time scheduling. The causal evidence justifies the feature engineering effort.
**Files**: `domains/nfl/feature_extractor.py`, `domains/mlb/feature_extractor.py`
**Effort**: ~3 hrs
**Domains**: nfl, mlb

### 6.10 Win Strength Metrics for Calibrated Betting [Tier 2]
**Sources**: ArXiv 2511.02815 (Allen, Savala — ML win probability + score differential for MLB run-line betting)
**Finding**: ML win probability predictions correlated with score differential as a win-strength measure yield positive returns on run-line betting, while naive ML-based betting on moneylines leads to losses. Key: the calibration of confidence matters more than raw accuracy — knowing not just who wins but by how much is essential for spread/total markets.
**Action**: Add win-strength calibration to sports models. Current models predict win probability only. Adding a separate head or post-hoc calibration for margin-of-victory would improve spread and total predictions. The VennAbers calibrator could be extended with a margin prediction.
**Files**: `domains/mlb/model.py`, `domains/nfl/model.py`, `learning/calibration.py`
**Effort**: ~3 hrs
**Domains**: mlb, nfl

## Calibration

### 6.11 Leakage-Safe Ensemble Learning with Nested Time-Aware CV [Tier 1]
**Sources**: ArXiv 2603.06671 (Mishra — "ERP-RiskBench", nested CV with time-aware splits prevents leakage)
**Finding**: Nested cross-validation with time-aware and group-aware splits prevents data leakage in financial risk detection. Stacking ensemble of gradient boosting methods achieves best fraud detection results. Key: standard k-fold CV on financial time series overstates performance by 5-15% due to temporal leakage.
**Action**: Audit all Sibyl trainers for CV leakage. CPCVSplitter handles this for crypto/sports, but equities trainer may have gaps. The paper's nested time-group CV pattern should be the standard for all domain trainers. Add a leakage validation test to the training pipeline.
**Files**: `domains/shared/cpcv_splitter.py`, `domains/equities/trainer.py`, `backtesting/multi_domain.py`
**Effort**: ~3 hrs
**Domains**: equities, crypto, nfl, mlb, nhl

### 6.12 Conformal Prediction via Gradient Boosted Tree Leaf Structure [Tier 1]
**Sources**: ArXiv 2602.22432 (Santos, Coscrato — "LoBoost", conformal prediction reusing GBT leaf structure)
**Finding**: Reusing the fitted gradient-boosted ensemble's leaf structure to define multiscale calibration groups yields local conformal prediction intervals without retraining or auxiliary models. This is essentially free calibration — the tree structure already encodes feature-space neighborhoods.
**Action**: Validate existing proposed item (conformal-prediction-for-gradient-boosted-trees) with LoBoost implementation. This paper provides the specific algorithm: use XGBoost leaf IDs as calibration groups for the existing SplitConformal/AdaptiveConformal predictors. Zero new dependencies required.
**Files**: `learning/conformal.py`, `domains/crypto/model.py`
**Effort**: ~2 hrs
**Domains**: crypto, equities

## Strategy

### 6.13 Label Horizon Optimization for Financial Forecasting [Tier 1]
**Sources**: ArXiv 2602.03395 (Song, Liu — "The Label Horizon Paradox")
**Finding**: The optimal supervision label horizon often differs from the prediction target horizon due to signal-noise tradeoffs. Bi-level optimization automatically finds the best proxy label. For example, predicting 30-day returns may be best done by training on 7-day labels because the 7-day signal has less noise while still correlating with the 30-day outcome.
**Action**: Add label horizon search to Sibyl trainers. Current crypto trainer has 3 target modes (outcome, edge_residual, edge_class) but all use the same prediction horizon for labeling and evaluation. Adding a grid search over label horizons (1d, 3d, 7d, 14d, 30d) while keeping evaluation at the trading horizon would test this hypothesis.
**Files**: `domains/crypto/trainer.py`, `domains/equities/trainer.py`
**Effort**: ~3 hrs
**Domains**: crypto, equities

### 6.14 Prediction Market Manipulation Detection [Tier 2]
**Sources**: ArXiv 2601.20452 (Smart, Mark — agent-based manipulation in prediction markets)
**Finding**: Agent-based simulations show prediction market price distortion scales with whale capital share, while persistence depends on non-whale learning rates and herding intensity. Key: manipulation is detectable by comparing price impact of individual trades to market-maker expected spread — whale trades have abnormally high permanent impact.
**Action**: Add manipulation detection to market monitoring. The FlashCrashDetector already monitors for abnormal price moves. Adding a permanent price impact classifier (comparing trade-level price impact to expected from order size) would flag potential manipulation events for manual review.
**Files**: `monitoring/flash_crash_detector.py`, `execution/price_discovery.py`
**Effort**: ~3 hrs
**Domains**: crypto, economics

### 6.15 Market-Conditioned LLM Prompting for Prediction Markets [Tier 2]
**Sources**: ArXiv 2602.21229 (Kim, Kwon — "MixMCP", market prices as Bayesian priors for LLM forecasting)
**Finding**: Market-Conditioned Prompting treats prediction market prices as Bayesian priors for LLM keyword forecasting. MixMCP outperforms both market prices and LLMs alone. Key: the LLM is told the current market probability and asked to update rather than predict from scratch — this anchoring makes the LLM an incremental updater rather than independent forecaster.
**Action**: Enhance ClaudeNewsAnalyzer with market price anchoring. Current LLM signals generate predictions without seeing current market prices. Adding the market mid-price as context in the prompt would make the LLM update from the market consensus rather than predicting independently, potentially improving calibration.
**Files**: `domains/crypto/llm_signals.py`, `domains/equities/model.py`
**Effort**: ~2 hrs
**Domains**: crypto, equities

## Deep Learning

### 6.16 Discrete Tokenization for Calibrated Tabular Transformers [Tier 1]
**Sources**: ArXiv 2603.07448 (Elmatad — discrete tokenization beats XGBoost by 10.8% on tabular data)
**Finding**: Deliberately simplistic discrete tokenization with adaptive Gaussian label smoothing enables transformers to outperform tuned XGBoost by 10.8% while producing calibrated probability density forecasts. Key: the tokenization converts continuous features to ordinal categories, making the transformer's attention mechanism work like a non-parametric density estimator.
**Action**: Validate existing proposed item (discrete-tokenization-for-tabular-transformers) with this implementation evidence. The paper confirms the approach works and provides the specific tokenization algorithm. Would integrate with existing TransformerExpert architecture.
**Files**: `learning/transformer_expert.py`, `domains/crypto/model.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities

### 6.17 Regime-Aware Volatility Forecasting via In-Context Learning [Tier 2]
**Sources**: ArXiv 2603.10299 (Asaad, Hamidi — LLM ICL outperforms classical vol forecasting during high-vol regimes)
**Finding**: LLM in-context learning with oracle-guided regime-aware demonstration sampling outperforms classical volatility forecasting methods, especially during high-volatility regimes. The key: selecting few-shot examples from the same regime as the current prediction context produces better calibrated vol estimates than using recent history regardless of regime.
**Action**: Add regime-conditioned few-shot selection to LLM signals. Current ClaudeNewsAnalyzer uses a fixed prompt template. Adding regime-aware example selection (using HMM regime labels to pick similar-regime historical examples as context) would improve the LLM's calibration during unusual market conditions.
**Files**: `domains/crypto/llm_signals.py`, `learning/hmm_regime_detector.py`
**Effort**: ~3 hrs
**Domains**: crypto

### 6.18 Adaptive Window Selection for Risk Metrics [Tier 2]
**Sources**: ArXiv 2603.01157 (Li, Lyu — "BAWS", bootstrap-based adaptive window for VaR/ES)
**Finding**: Bootstrap-based adaptive window selection for VaR/ES outperforms fixed rolling windows especially under structural breaks and regime changes. The optimal lookback window varies from 30 to 500 days depending on market conditions — during calm periods longer windows are better (more data), during transitions shorter windows are better (stale data hurts).
**Action**: Add adaptive window to CVaRGate risk layer. Current CVaRGate uses a fixed lookback. Implementing BAWS would automatically shorten the window during regime transitions and lengthen it during stable periods, improving risk estimate quality.
**Files**: `risk/cvar_gate.py`, `trading/volatility_tracker.py`
**Effort**: ~3 hrs
**Domains**: crypto, equities

## Feature Engineering

### 6.19 Generative Adversarial Risk Scenarios for Stress Testing [Tier 2]
**Sources**: ArXiv 2603.08553 (Asadi, Li — "GAR", adversarial risk scenarios preserving tail properties on S&P 500)
**Finding**: Adversarial minimax generators aligned with downstream risk objectives preserve tail risk properties better than standard conditional density estimators on S&P 500 data. Key difference from TailGAN: GAR conditions on the downstream risk metric (VaR, CVaR) rather than on historical scenarios, producing more targeted stress tests.
**Action**: Complement existing TailGAN with risk-objective-conditioned generation. TailGAN generates stress scenarios unconditionally. Adding an adversarial loss term conditioned on portfolio CVaR would produce scenarios specifically calibrated to stress-test the current portfolio composition.
**Files**: `domains/shared/tail_gan.py`, `risk/cvar_gate.py`
**Effort**: ~4 hrs
**Domains**: equities, crypto

### 6.20 Boltzmann Energy-Informed Outcome Probabilities [Tier 2]
**Sources**: ArXiv 2505.21543 (Neuman, Cohen — "Boltzmann-Informed Probabilities", outperform betting odds under Kelly on EPL)
**Finding**: Assigning hypothetical energy levels to outcomes yields Boltzmann-informed probabilities that outperform betting-odds-derived estimates under Kelly criterion on English Premier League data. The physical analogy: lower-energy (more "natural") outcomes have higher probability. This provides a physics-inspired regularization for probability estimation.
**Action**: Validate existing proposed item (boltzmann-energy-informed-kelly-criterion) with this implementation evidence. The paper confirms positive Kelly ROI on sports data, providing specific energy function and temperature parameter choices for the existing proposed registry item.
**Files**: `trading/directional.py`, `domains/nfl/model.py`
**Effort**: ~3 hrs
**Domains**: nfl, mlb, nhl
