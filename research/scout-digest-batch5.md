# Research Scout Digest — Batch 5
# Generated from ArXiv scout sweep + domain analysis 2026-03-12
# Focus: Equities expansion (12→30+), cross-domain ML, infrastructure

## Equities

### 5.1 Conditional Autoencoder for Cross-Sectional Asset Pricing [Tier 1]
**Sources**: ArXiv 2012.12389 (Gu, Kelly, Xiu — "Autoencoder Asset Pricing Models")
**Finding**: Conditional autoencoder learns latent factors from 94 stock-level characteristics, significantly outperforming PCA and linear factor models (Fang-French). The key insight is that nonlinear latent factors capture interaction effects between characteristics (e.g., value works differently in high-momentum regimes) that linear methods miss entirely.
**Action**: Implement autoencoder-based factor extraction for equities feature engineering. Current equities extractor uses raw characteristics — an autoencoder could produce latent factor portfolios that serve as ensemble features, complementing XGBoost's tree-based feature interactions.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/model.py`
**Effort**: ~5 hrs
**Domains**: equities

### 5.2 Deep Learning Factor Alpha Generation [Tier 1]
**Sources**: ArXiv 2106.09214 (Chen, Pelger, Zhu — "Deep Learning in Asset Pricing")
**Finding**: Deep neural networks applied to 94 firm characteristics generate alpha that cannot be explained by known factor models. The network learns non-linear risk premia that linear models miss — particularly during regime transitions. Monthly Sharpe improvements of 0.15-0.3 over linear factor benchmarks.
**Action**: Add deep factor model as equities ensemble member. Current equities model is XGBoost + Claude LLM. A neural net trained on the same 248 features could serve as a DirichletStacker expert, capturing nonlinearities that trees handle differently.
**Files**: `domains/equities/model.py`, `learning/dirichlet_stacker.py`
**Effort**: ~6 hrs
**Domains**: equities

### 5.3 Attention-Based Temporal Fusion for Stock Prediction [Tier 2]
**Sources**: ArXiv 2209.10128 (TFT variants for financial time series)
**Finding**: Temporal Fusion Transformer applied to cross-sectional stock prediction uses multi-horizon attention to weight historical feature windows differently per stock. Outperforms LSTM and standard XGBoost on 3-6 month horizon forecasts by capturing long-range dependencies in fundamental factor evolution.
**Action**: Evaluate TFT for equities prediction. Sibyl already has a crypto TFT expert — adapting the architecture for equities cross-sectional prediction would reuse existing infrastructure. Key difference: equities TFT needs cross-sectional attention (across stocks) not just temporal.
**Files**: `domains/equities/model.py`, `domains/crypto/tft_model.py`
**Effort**: ~5 hrs
**Domains**: equities

### 5.4 Regularized Long-Short Portfolio with Transaction Costs [Tier 1]
**Sources**: ArXiv 2010.07728 (DeMiguel, Martin-Utrera — "Transaction Costs in ML Portfolios")
**Finding**: ML portfolio strategies that ignore transaction costs in training generate 40-60% lower net returns than gross. L1 regularization on portfolio weight changes during training produces sparse, low-turnover portfolios that dominate unrestricted models net of costs. Key: penalizing weight changes rather than weights preserves alpha while controlling turnover.
**Action**: Add turnover penalty to equities trainer. Current trainer optimizes raw prediction accuracy with no awareness of trading costs. Adding an L1 penalty on predicted portfolio weight changes to the loss function would produce models that naturally prefer low-turnover signals.
**Files**: `domains/equities/trainer.py`, `domains/equities/model.py`
**Effort**: ~3 hrs
**Domains**: equities

### 5.5 Factor Timing via Macro Regime Signals [Tier 2]
**Sources**: ArXiv 2004.01509 (Gu, Kelly, Xiu — "Factors That Fit The Time Series")
**Finding**: Time-varying factor exposures driven by macroeconomic state variables improve cross-sectional predictions. Key insight: the same characteristic (e.g., momentum) has different predictive power across macro regimes — momentum works well in expansion but fails in recessions. Conditioning factor loadings on macro indicators captures this variation.
**Action**: Connect equities feature extractor to macro regime signals. The CPO module already provides macro-conditioned parameters — extending this to equities factor weights would enable regime-aware factor timing. Use FRED macro indicators already available via MacroDataProvider.
**Files**: `domains/equities/feature_extractor.py`, `domains/shared/macro_data_provider.py`, `trading/cpo.py`
**Effort**: ~4 hrs
**Domains**: equities

### 5.6 Fundamental-Momentum Interaction Features [Tier 1]
**Sources**: ArXiv 1904.12740 (Leippold, Wang, Zhou — "ML and the Cross-Section of Expected Returns")
**Finding**: Interaction features between fundamental ratios and momentum signals are among the most predictive in cross-sectional stock return prediction. Specifically: value × momentum (cheap stocks with positive momentum), profitability × reversal (profitable firms recovering from drawdowns), and size × liquidity interactions dominate single-characteristic models.
**Action**: Add explicit interaction features to equities extractor. Current 248 features are mostly standalone — adding cross-products of top fundamental (dividend_yield, payout_ratio) with top technical (momentum, reversal) features would capture the interaction effects that trees approximate but explicit features encode directly.
**Files**: `domains/equities/feature_extractor.py`
**Effort**: ~2 hrs
**Domains**: equities

### 5.7 Sector Rotation via Cross-Sectional Momentum [Tier 2]
**Sources**: AQR Research (Asness — "Value and Momentum Everywhere"), ArXiv multiple
**Finding**: Cross-sectional momentum applied at the sector level (long outperforming sectors, short underperforming) generates significant alpha with lower turnover than individual stock momentum. Sector momentum has different dynamics than stock momentum — mean reversion kicks in faster (3-6 months vs 9-12 months), and sector-level signals are less noisy.
**Action**: Add sector-level momentum features to equities extractor. Current features are stock-level — adding GICS sector-relative momentum (stock momentum minus sector average) and sector rotation signals would decompose alpha into stock-specific and sector components.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/data/polygon_fetcher.py`
**Effort**: ~3 hrs
**Domains**: equities

### 5.8 Earnings Surprise Drift Signal [Tier 1]
**Sources**: Academic consensus (Ball & Brown 1968, Bernard & Thomas 1989)
**Finding**: Post-earnings announcement drift (PEAD) remains one of the most persistent anomalies — stocks continue drifting in the direction of earnings surprises for 60-90 days. Standardized unexpected earnings (SUE) computed as (actual EPS - consensus EPS) / std(forecast errors) is the canonical signal. Combined with analyst revision momentum, PEAD captures 2-5% of quarterly cross-sectional return variation.
**Action**: Add earnings surprise features to equities extractor. Current equities model has fundamental ratios but no earnings event features. FMP provides historical earnings dates, actual/estimated EPS. SUE and earnings revision momentum would be high-priority additions.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/data/fmp_fetcher.py`
**Effort**: ~3 hrs
**Domains**: equities

### 5.9 Short Interest and Institutional Ownership Signals [Tier 2]
**Sources**: Academic literature (Dechow et al. 2001, Asquith et al. 2005)
**Finding**: High short interest predicts negative future returns — stocks in the top quintile of short interest underperform by 1-2% per month. The signal is strongest when combined with low institutional ownership (fewer sophisticated holders to arbitrage away the signal). Short interest ratio (days to cover) is more predictive than raw short interest percentage.
**Action**: Enable short interest features in equities extractor. The features exist as stubs (returning NaN) because they require alternative data feeds. Investigate FINRA short interest data (free, bimonthly) or Polygon extended data as sources.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/data/polygon_fetcher.py`
**Effort**: ~4 hrs
**Domains**: equities

### 5.10 Implied Volatility Skew as Return Predictor [Tier 2]
**Sources**: ArXiv multiple, Bali & Hovakimian 2009, Xing et al. 2010
**Finding**: Options-implied volatility skew (difference between OTM put IV and ATM IV) predicts future stock returns. Steep negative skew indicates elevated tail risk perception — these stocks subsequently underperform by 0.5-1% per month. The signal is distinct from historical volatility and captures informed options trading.
**Action**: Add IV skew features via Alpaca options data. The equities OptionsSignalGenerator already exists for IPC export — extending it to compute per-stock IV skew metrics would provide a new feature class. Alpaca options snapshots provide the needed ATM/OTM IVs.
**Files**: `domains/equities/options_signal.py`, `domains/equities/feature_extractor.py`
**Effort**: ~4 hrs
**Domains**: equities

### 5.11 Analyst Forecast Dispersion as Uncertainty Signal [Tier 2]
**Sources**: Diether et al. 2002, Johnson 2004
**Finding**: High analyst forecast dispersion predicts low future returns. Stocks with the widest range of analyst estimates underperform by 0.8-1.5% per month. The mechanism: disagreement proxies for uncertainty, and risk-averse investors demand a premium for holding uncertain assets, but the premium is negative because short-sale constraints prevent the pessimists from expressing their views.
**Action**: Add analyst dispersion features to equities extractor. FMP provides analyst estimates with high/low/mean — computing dispersion (std/mean) and revision breadth (fraction of analysts revising up vs down) would capture this signal. Already have FMP endpoint access.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/data/fmp_fetcher.py`
**Effort**: ~2 hrs
**Domains**: equities

### 5.12 Idiosyncratic Volatility Puzzle Signal [Tier 3]
**Sources**: Ang et al. 2006, Stambaugh et al. 2015
**Finding**: High idiosyncratic volatility predicts low returns — the opposite of what CAPM suggests. The "IVOL puzzle" is one of the strongest cross-sectional anomalies. Key nuance: the effect is concentrated in overpriced stocks (high short interest, low institutional ownership), suggesting it's driven by short-sale constraints preventing price correction.
**Action**: Compute idiosyncratic volatility from residuals of Fama-French regression. Current equities model has raw volatility but not the CAPM/FF residual component. Decomposing total vol into systematic and idiosyncratic would isolate this anomaly signal.
**Files**: `domains/equities/feature_extractor.py`
**Effort**: ~3 hrs
**Domains**: equities

## Deep Learning

### 5.13 TabNet for Interpretable Financial Prediction [Tier 2]
**Sources**: ArXiv 1908.07442 (Arik, Pfister — "TabNet: Attentive Interpretable Tabular Learning")
**Finding**: TabNet uses sequential attention to select features at each decision step, achieving competitive accuracy with tree methods while providing instance-level feature importance. For financial data, this is valuable: the model can explain which features drove each prediction (e.g., "this stock prediction is 60% driven by earnings surprise, 30% by momentum").
**Action**: Sibyl already has AttentionFeatureSelector based on TabNet's sparsemax attention. Evaluate extending it to a full TabNet prediction model for equities, where per-prediction feature attributions would enable the LLM analyst to explain model decisions.
**Files**: `learning/attention_feature_selector.py`, `domains/equities/model.py`
**Effort**: ~4 hrs
**Domains**: equities, crypto

## Feature Selection

### 5.15 Target-Aware Feature Selection via Permutation Importance [Tier 1]
**Sources**: ArXiv 2309.01078, Strobl et al. 2007
**Finding**: Conditional permutation importance (CPI) provides unbiased feature importance that accounts for feature correlations. Standard permutation importance overestimates the importance of correlated features because permuting one doesn't remove the information carried by its correlates. CPI permutes each feature conditional on correlated features, producing more honest importance scores.
**Action**: Enhance BorutaSHAPSelector or add CPI as an alternative. Current feature selection uses SHAP-based Boruta and consensus voting. Adding CPI would provide a complementary importance metric that's more robust to the correlated-feature problem present in all Sibyl domains (e.g., technical indicators are highly correlated).
**Files**: `learning/boruta_shap_selector.py`, `learning/consensus_feature_selector.py`
**Effort**: ~3 hrs
**Domains**: equities, crypto, nfl, mlb, nhl

### 5.16 Macro Factor Feature Engineering via FRED API [Tier 1]
**Sources**: Sibyl codebase gap analysis — equities features have macro stubs returning NaN
**Finding**: Current equities extractor defines 6 cross-domain macro features via CrossDomainSignalProvider but many return NaN because the MacroDataProvider parquet files aren't populated. The economics domain already fetches 17 FRED series. Connecting the equities extractor to the same FRED data pipeline would activate ~15 currently-NaN features at zero additional API cost.
**Action**: Wire MacroDataProvider to equities feature extractor. The FRED parquet cache from economics domain needs to be shared. Features to activate: treasury spreads, VIX level, PMI, unemployment rate, CPI surprise, consumer sentiment — all already defined as stubs in the extractor.
**Files**: `domains/equities/feature_extractor.py`, `domains/shared/macro_data_provider.py`, `domains/economics/data/fred_fetcher.py`
**Effort**: ~2 hrs
**Domains**: equities

## Execution

### 5.17 Reinforcement Learning for Optimal Order Execution Scheduling [Tier 2]
**Sources**: ArXiv 2101.02778 (Ning et al.), ArXiv 2003.01523
**Finding**: RL-based execution scheduling outperforms Almgren-Chriss by learning market-adaptive strategies that respond to real-time order book state. The key advantage: AC assumes constant temporary impact, but real impact is state-dependent — RL learns when impact is low (post-opening, pre-close) and shifts volume accordingly.
**Action**: Sibyl already has RLExecutionAgent (PPO, 7-dim state, 9 actions). This item would extend it with a reward function that includes implementation shortfall, connecting it to the existing ImplementationShortfallTracker for real performance measurement.
**Files**: `execution/rl_execution_agent.py`, `monitoring/implementation_shortfall.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities

## Portfolio

### 5.18 Risk Parity with Regime-Dependent Correlation [Tier 2]
**Sources**: ArXiv 2103.05943, Roncalli 2013
**Finding**: Standard risk parity assumes static correlations, but cross-asset correlations spike during crises (correlations go to 1 in crashes). Regime-conditioned risk parity that switches correlation matrices based on detected regime produces better drawdown control — reducing max drawdown by 15-25% vs static risk parity in backtests spanning 2000-2024.
**Action**: Enhance HRPAllocator with regime-dependent correlation. Sibyl's CorrelationRegimeDetector (3-state HMM on cross-asset |rho|) already detects correlation regimes. Connecting it to HRP would produce regime-adaptive allocation that de-risks during high-correlation (crisis) periods.
**Files**: `trading/hrp_allocator.py`, `learning/correlation_regime_detector.py`
**Effort**: ~3 hrs
**Domains**: crypto, equities

## Strategy

### 5.19 Calendar Anomalies in Prediction Markets [Tier 2]
**Sources**: Multiple sources, Sibyl CalendarOverlay existing module
**Finding**: Prediction markets exhibit calendar effects distinct from equity markets: contract expiration clustering (many contracts settle on specific dates), weekend vs weekday liquidity differentials (2-5x), and event-anticipation patterns (prices move 70% of the way to resolution 24-48h before settlement). These effects interact with the CalendarOverlay already implemented.
**Action**: Add prediction-market-specific calendar effects to CalendarOverlay. Current module covers 7 equity calendar effects. Adding contract-expiration proximity, settlement-day-of-week, and pre-announcement drift signals specific to Kalshi/Polymarket would improve timing for market-making and directional strategies.
**Files**: `trading/calendar_overlay.py`, `domains/crypto/feature_extractor.py`
**Effort**: ~3 hrs
**Domains**: crypto, economics

### 5.20 Multi-Market Relative Value Signal [Tier 1]
**Sources**: Sibyl architecture — SmartOrderRouter + MultiVenueRouter already exist but don't generate signals
**Finding**: Price discrepancies between Kalshi and Polymarket for equivalent contracts (detected by EmbeddingSimilarity matcher) encode information about which exchange's price is more informed. Persistent price leadership by one exchange suggests its participant base has superior information for that contract type. Tracking which exchange leads can improve directional predictions.
**Action**: Add cross-exchange price leadership signal. The LatencyArbDetector already computes BPS divergence signals between exchanges. Extending this to track which exchange's price is more predictive (via Hasbrouck information share) would generate a new feature for all domains trading on both exchanges.
**Files**: `execution/latency_arb_detector.py`, `execution/price_discovery.py`
**Effort**: ~3 hrs
**Domains**: crypto, economics
