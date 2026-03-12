# Research Scout Digest — Batch 1
# Generated from scout sweep 2026-03-12

## Equities-Specific

### 1.1 Causal Regime-Aware Portfolio Construction [Tier 1]
**Sources**: ArXiv 2603.04441 (Boukardagha et al.)
**Finding**: Causal Wasserstein Hidden Markov Model identifies economic regimes with interpretable transitions, enabling dynamic portfolio allocation that adapts weights per regime without look-ahead bias.
**Action**: Adapt the causal-Wasserstein HMM approach for equities domain regime detection. Current CorrelationRegimeDetector uses 3-state HMM on cross-asset correlations — extend with causal transition structure and Wasserstein distance metric for more robust regime identification.
**Files**: `domains/equities/model.py`, `learning/regime_detector.py`
**Effort**: ~6 hrs
**Domains**: equities

### 1.2 Cross-Asset Spillover Signals via SDF [Tier 2]
**Sources**: ArXiv 2602.20856 (Avramov et al.)
**Finding**: Unified stochastic discount factor framework links firm-level signals with cross-asset spillovers. Bond-equity, commodity-equity, and FX-equity return spillovers carry predictive power for future equity returns beyond standard factor exposures.
**Action**: Add cross-asset spillover features to equities extractor. CrossDomainSignalProvider already shares econ→equities signals — extend with bond spread momentum, commodity carry, and FX momentum features derived from Alpaca/Polygon data.
**Files**: `domains/equities/feature_extractor.py`, `domains/shared/cross_domain_signal_provider.py`
**Effort**: ~4 hrs
**Domains**: equities

### 1.3 Bayesian Parametric Portfolio Policies [Tier 2]
**Sources**: ArXiv 2602.21173 (Herculano et al.)
**Finding**: Standard parametric portfolio policies (Brandt et al. 2009) overfit to in-sample characteristics. Adding Bayesian priors on policy coefficients reduces turnover 30-40% and improves out-of-sample Sharpe by 0.15-0.25 across datasets.
**Action**: Extend PortfolioOrchestrator with Bayesian parametric weights as an alternative to HRP+entropy. Use the existing BayesianExpert infrastructure to add shrinkage priors on allocation coefficients.
**Files**: `trading/portfolio_orchestrator.py`, `trading/allocators.py`
**Effort**: ~5 hrs
**Domains**: equities

### 1.4 Walk-Forward Analysis OOS Protocol [Tier 1]
**Sources**: ArXiv 2603.09219 (Pham et al.)
**Finding**: Rigorous IS/WFA/OOS protocol with combinatorial purged cross-validation prevents strategy overfitting. Key insight: anchored walk-forward with embargo periods between train/test eliminates temporal leakage that standard k-fold misses.
**Action**: Implement anchored walk-forward validation in equities trainer alongside existing CPCVSplitter. The equities model (IC=0.053) likely suffers from temporal leakage — WFA with embargo should improve OOS stability.
**Files**: `domains/equities/trainer.py`, `domains/shared/cpcv_splitter.py`
**Effort**: ~3 hrs
**Domains**: equities, crypto

## Sports Analytics

### 2.1 GNN Intransitive Competitive Relationships [Tier 1]
**Sources**: ArXiv 2510.20454 (Clegg et al.)
**Finding**: Graph neural networks capture intransitive dominance (A beats B, B beats C, C beats A) that Elo/Glicko miss entirely. Applied to tennis, generates 3.26% ROI by exploiting market inefficiencies where bookmakers assume transitivity.
**Action**: Add GNN-based matchup features to MLB and NHL extractors. Current Glicko-2 ratings assume transitivity — a GNN encoding team-vs-team edges would capture style matchup effects (e.g., power pitching vs contact hitting in MLB, defensive systems vs rush offenses in NFL).
**Files**: `domains/mlb/feature_extractor.py`, `domains/nhl/feature_extractor.py`, `domains/nfl/feature_extractor.py`
**Effort**: ~8 hrs
**Domains**: nfl, mlb, nhl

### 2.2 Boltzmann Energy-Informed Kelly Criterion [Tier 2]
**Sources**: ArXiv 2505.21543 (Neuman et al.)
**Finding**: Boltzmann distribution over match states produces probability estimates that outperform market odds when fed into Kelly criterion. Energy function encodes game-state information (score differential, time remaining) as a thermodynamic system.
**Action**: Implement energy-based probability adjustment as a calibration layer for sports models. Current models output raw probabilities — a Boltzmann energy correction using game-state features could improve calibration, especially for live/in-play markets.
**Files**: `trading/strategies/directional.py`, `learning/calibration.py`
**Effort**: ~4 hrs
**Domains**: nfl, mlb, nhl

### 2.3 FanGraphs Sabermetric Feature Integration [Tier 1]
**Sources**: FanGraphs Library (library.fangraphs.com)
**Finding**: FanGraphs provides definitive methodology for advanced baseball metrics: wOBA (weighted on-base), xwOBA (expected), FIP (fielding-independent pitching), SIERA, park factors, and WAR. MLB v3 extractor already uses some of these but several are computed incorrectly or missing.
**Action**: Audit MLB feature extractor against FanGraphs methodology. Verify wOBA weights match current season linear weights, add xwOBA-wOBA delta as a luck/regression feature, verify park factor application, add SIERA for pitcher evaluation alongside FIP.
**Files**: `domains/mlb/feature_extractor.py`, `domains/mlb/data/statcast_fetcher.py`
**Effort**: ~4 hrs
**Domains**: mlb

### 2.4 Closing Line Value as Skill Signal [Tier 1]
**Sources**: Pinnacle Betting Resources (pinnacle.com/betting-resources)
**Finding**: Consistently beating Pinnacle's closing line is the strongest predictor of long-term betting profitability. CLV measures the edge between bet placement odds and closing odds — even a 1-2% average CLV compounds to significant returns. Early betting (opening lines) shows systematic value in NBA/NFL.
**Action**: Implement CLV tracking in PnLTracker and paper trading monitor. Current system tracks edge at bet time but not CLV (bet price vs closing price). Add closing price capture and CLV computation to settlement pipeline for all sports domains.
**Files**: `monitoring/pnl_tracker.py`, `monitoring/paper_monitor.py`, `execution/trade_executor.py`
**Effort**: ~3 hrs
**Domains**: nfl, mlb, nhl

## Equities

### 3.1 Active Extension Long-Short Framework [Tier 2]
**Sources**: AQR Research — "Active Extension" white paper
**Finding**: 130/30 (or general active extension) portfolios allow managers to short overvalued stocks while maintaining full long exposure. The short leg captures alpha from negative signals that long-only constraints waste. Key: shorting contributes 15-25% of total alpha in cross-sectional models.
**Action**: Add short-signal features to equities model. Current equities model is long-only focused — add negative-signal features (high short interest momentum, earnings miss streaks, insider selling clusters) that identify stocks to avoid or short via options.
**Files**: `domains/equities/feature_extractor.py`, `domains/equities/model.py`
**Effort**: ~4 hrs
**Domains**: equities

### 3.2 Buy-the-Dip Strategy Underperformance [Tier 3]
**Sources**: AQR Research — "Hold the Dip"
**Finding**: Systematic buy-the-dip strategies underperform buy-and-hold across most equity markets and timeframes. Dip-buying is a form of contrarian timing that suffers from momentum persistence — markets that dip tend to keep dipping more often than they reverse.
**Action**: Add anti-dip feature to equities extractor: flag tickers with recent large drawdowns where momentum is still negative. This serves as a contrarian-caution signal that tempers buying on weakness.
**Files**: `domains/equities/feature_extractor.py`
**Effort**: ~1 hr
**Domains**: equities

## Deep Learning

### 4.1 LSTM Sequence Model for Sports Outcomes [Tier 2]
**Sources**: ArXiv 2512.08591 (Rios et al.)
**Finding**: LSTM architecture trained on 8 full NBA seasons (9,840 games) outperforms traditional ML models for game outcome prediction. Key insight: extended sequence length matters more than model complexity — the LSTM captures multi-game momentum patterns that per-game feature extraction misses.
**Action**: Implement LSTM sports prediction model as a DirichletStacker expert for NFL/MLB/NHL. Current sports models are all XGBoost — an LSTM operating on game-sequence data would complement the tabular features with temporal pattern recognition.
**Files**: `domains/nfl/model.py`, `domains/mlb/model.py`, `learning/stacking.py`
**Effort**: ~6 hrs
**Domains**: nfl, mlb, nhl

### 4.2 Fractional Differentiation for Stationarity [Tier 2]
**Sources**: Hudson & Thames Blog, Lopez de Prado "Advances in Financial ML"
**Finding**: Fractional differentiation (d between 0 and 1) achieves stationarity while preserving memory — unlike integer differencing (d=1) which discards long-range dependence. Optimal d can be found via ADF test at each significance level. Already in research registry as a concept but not implemented.
**Action**: Add fractional differentiation option to crypto and equities feature extractors for price-based features. Current features use log returns (d=1) or raw prices (d=0) — fractional differencing at d≈0.3-0.5 would retain more signal.
**Files**: `domains/crypto/feature_extractor.py`, `domains/equities/feature_extractor.py`
**Effort**: ~3 hrs
**Domains**: crypto, equities
