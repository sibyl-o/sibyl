# Domain & Module Symbol Index

Quick-reference for navigating the Sibyl codebase. All paths relative to `src/sibyl/`.

## NFL Domain (`domains/nfl/`)

| Symbol | File | Notes |
|--------|------|-------|
| `NFLDomainPlugin` | `domains/nfl/plugin.py` | Season/week context, DB-backed |
| `NFLContractParser` | `domains/nfl/parser.py` | 10 regex patterns (game, spread, total, futures) |
| `NFLPredictionModel` | `domains/nfl/model.py` | XGBoost game-level (v3: 418 features, production) |
| `NFLFuturesModel` | `domains/nfl/futures/model.py` | Elo + Monte Carlo |
| `EloRatings` | `domains/nfl/futures/ratings.py` | Power ratings with HFA, regression |
| `SeasonSimulator` | `domains/nfl/futures/simulator.py` | MC season sim (playoffs, SB probs) |
| `NFLFeatureExtractor` | `domains/nfl/features/extractor.py` | Orchestrates 8 sub-extractors |
| Sub-extractors | `domains/nfl/features/` | `play_features`, `tracking_features`, `opponent_features`, `situational_features`, `synthetic_features`, `qbr_features`, `market_features`, `semantic_features` |
| `NFLModelTrainer` | `domains/nfl/trainer.py` | XGBoost training, feature pruning, temporal CV tuning |
| `NFLBacktester` | `domains/nfl/backtest.py` | Walk-forward with Kelly ROI |
| `NFLMarketScanner` | `domains/nfl/market_scanner.py` | Kalshi NFL market discovery |
| `NFLDatabase` | `domains/nfl/db.py` | psycopg2 pool, `fetch_dataframe()` |
| `TEAMS` | `domains/nfl/teams.py` | Team abbreviation constants |

## Crypto Domain (`domains/crypto/`)

| Symbol | File | Notes |
|--------|------|-------|
| `CryptoDomainPlugin` | `domains/crypto/plugin.py` | Spot price context, price service |
| `CryptoContractParser` | `domains/crypto/parser.py` | KXBTC/KXETH patterns (numeric + alpha formats) |
| `CryptoPredictionModel` | `domains/crypto/model.py` | XGBoost ML + BS fallback + Platt calibration + DirichletStacker (ML+BS combination) |
| `CryptoFeatureExtractor` | `domains/crypto/features/extractor.py` | 170 features: momentum, vol, volume, regime, calendar, microstructure, derivatives, IV, macro, VRP, event calendar, cross-asset, S/R, contrarian, fear & greed, on-chain, DeFi, funding, liquidation, FOMC, GEX, IV skew, options expiry, HMM regime, SVI vol surface, entropy, sentiment, LLM signals, eSSVI, logit diffusion, cross-domain econ |
| `CryptoModelTrainer` | `domains/crypto/trainer.py` | Early stopping, pruning, tuning, DuckDB fast path, 4-way val split, DirichletStacker fitting, 3 target modes (outcome/edge_residual/edge_class), consensus selector, NaN pre-filter |
| `CryptoBacktester` | `domains/crypto/backtest.py` | Walk-forward backtesting |
| `generate_paper_contracts()` | `domains/crypto/contract_generator.py` | Pure function for contract auto-rotation |
| `CryptoMarketScanner` | `domains/crypto/market_scanner.py` | Kalshi crypto market discovery |
| **Data pipeline** (`domains/crypto/data/`): | | |
| `CryptoDataFetcher` | `domains/crypto/data/fetcher.py` | OHLCV from Binance US |
| `DerivativesFetcher` | `domains/crypto/data/derivatives_fetcher.py` | OKX primary, Bybit fallback |
| `IVFetcher` | `domains/crypto/data/iv_fetcher.py` | Deribit implied vol |
| `MacroFetcher` | `domains/crypto/data/macro_fetcher.py` | FRED API (VIX, DXY, yields) |
| `FearGreedFetcher` | `domains/crypto/data/fear_greed_fetcher.py` | alternative.me API |
| `CryptoDataStore` | `domains/crypto/data/store.py` | Parquet storage, DuckDB lazy property |
| `CryptoPriceService` | `domains/crypto/data/price_service.py` | Rolling OHLCV cache, interval-aware cooldown |
| Data schemas | `domains/crypto/data/schema.py` | `FearGreedPoint`, etc. |
| Calendar (re-export) | `domains/crypto/data/calendar.py` | Re-exports from `domains/shared/calendar` |
| `SettlementRuleEngine` | `domains/crypto/settlement_rules.py` | Timezone-aware settlement zone detection, edge boost |
| `FractionalDifferentiator` | `domains/crypto/features/frac_diff.py` | De Prado AFML Ch.5, ADF grid search (training-time) |
| `OptionsImpliedCalculator` | `domains/crypto/options_implied.py` | Vertical spread + Z-score + touch prob (3rd DirichletStacker expert) |
| `OnChainFetcher` | `domains/crypto/data/onchain_fetcher.py` | Glassnode on-chain metrics |
| `DeFiFetcher` | `domains/crypto/data/defi_fetcher.py` | DeFi TVL, funding, liquidation |
| `CryptoSentimentFetcher` | `domains/crypto/data/sentiment_fetcher.py` | CryptoCompare social stats |
| `DollarBarAggregator` | `domains/crypto/features/bar_aggregators.py` | Dollar-volume bars (De Prado AFML Ch.2) |
| `VolumeBarAggregator` | `domains/crypto/features/bar_aggregators.py` | Volume bars |
| `SVIFitter` | `domains/crypto/features/vol_surface.py` | SVI vol surface parameterization |

## Economics Domain (`domains/economics/`)

| Symbol | File | Notes |
|--------|------|-------|
| `EconomicsDomainPlugin` | `domains/economics/plugin.py` | FRED data injection via `set_macro_data()` |
| `EconomicsContractParser` | `domains/economics/parser.py` | KXCPI, KXGDP, KXRATECUTCOUNT, KXPAYROLLS |
| `EconomicsPredictionModel` | `domains/economics/model.py` | Rule-based (not ML), prob clamped [0.02, 0.98] |
| `EconomicsFeatureExtractor` | `domains/economics/features.py` | 17 features from FRED data |
| `generate_economics_contracts()` | `domains/economics/contract_generator.py` | Paper contract generation |

## MLB Domain (`domains/mlb/`)

| Symbol | File | Notes |
|--------|------|-------|
| `MLBDomainPlugin` | `domains/mlb/plugin.py` | Season/date context, DB-backed |
| `MLBContractParser` | `domains/mlb/parser.py` | KXMLB-YY-WIN/SPREAD/TOTAL/WS/PENNANT/DIV |
| `MLBPredictionModel` | `domains/mlb/model.py` | XGBoost win/spread/total with math.erfc CDF |
| `MLBFeatureExtractor` | `domains/mlb/features/extractor.py` | 12 sub-extractors (~151 features) |
| Sub-extractors | `domains/mlb/features/` | `pitching`, `batting`, `situational`, `momentum`, `injuries`, `market`, `rolling`, `glicko2`, `weather`, `platoon`, `rest`, `statcast` |
| `MLBModelTrainer` | `domains/mlb/trainer.py` | XGBoost training, 3-way val split, temporal CV, pruning, Platt, Venn-ABERS |
| `MLBDatabase` | `domains/mlb/db.py` | psycopg2 pool, `fetch_dataframe()` |
| `MLBStatsAPI` | `domains/mlb/data/fetcher.py` | MLB Stats API client (httpx) |
| `MLBEloRatings` | `domains/mlb/ratings.py` | MLB Elo (K=4, HFA=24, no ties) |
| Data ingestion | `domains/mlb/data/ingest.py` | Delete-season-then-insert pattern |

## NHL Domain (`domains/nhl/`)

| Symbol | File | Notes |
|--------|------|-------|
| `NHLDomainPlugin` | `domains/nhl/plugin.py` | Season/date context, DB-backed |
| `NHLContractParser` | `domains/nhl/parser.py` | KXNHLGAME-* (game) + KXNHL-* (futures) |
| `NHLPredictionModel` | `domains/nhl/model.py` | XGBoost win/puck_line/total with math.erfc CDF |
| `NHLFeatureExtractor` | `domains/nhl/features/extractor.py` | 8 sub-extractors (~89 features) |
| Sub-extractors | `domains/nhl/features/` | `goaltending`, `offense`, `defense`, `situational`, `momentum`, `matchup`, `market`, `fatigue` |
| `NHLModelTrainer` | `domains/nhl/trainer.py` | XGBoost training, 3-way val split, temporal CV, pruning, Platt, Venn-ABERS |
| `NHLDatabase` | `domains/nhl/db.py` | psycopg2 pool, `fetch_dataframe()` |
| `NHLStatsAPI` | `domains/nhl/data/fetcher.py` | NHL Stats API client (api-web.nhle.com, no auth) |
| `NHLEloRatings` | `domains/nhl/ratings.py` | NHL Elo (K=8, HFA=30, OT/SO partial credit 0.4) |
| Data ingestion | `domains/nhl/data/ingest.py` | Delete-season-then-insert pattern |

## Shared (`domains/shared/`)

| Symbol | File | Notes |
|--------|------|-------|
| `days_to_next_fomc()`, `days_to_next_cpi()`, etc. | `domains/shared/calendar.py` | FOMC/CPI/JOBS/GDP (2024-2027) |
| `EventEngine`, `EventCalendar` | `domains/shared/event_engine.py` | Event triggers + approach/pass windows |
| `MacroSurpriseDetector` | `domains/shared/event_engine.py` | Post-event surprise detection via PriceHistoryTracker |
| `Glicko2System` | `domains/shared/glicko2.py` | Sport-agnostic Glicko-2 ratings (mu/phi/sigma, volatility, Glickman Algo 5.1) |
| `Glicko2Rating` | `domains/shared/glicko2.py` | Dataclass: mu, phi, sigma; elo/rd properties for Elo-scale conversion |
| `target_permutation_test` | `domains/shared/feature_testing.py` | Null-distribution feature importance p-values via permuted targets |
| `PermutationResult` | `domains/shared/feature_testing.py` | Dataclass: p_values, real_importances, significant/insignificant properties |

## Domain ABCs & Registry (`domains/`)

| Symbol | File | Notes |
|--------|------|-------|
| `DomainPlugin`, `ContractParser`, `PredictionModel` | `domains/base.py` | ABCs for all domains |
| `DomainRegistry` | `domains/registry.py` | Routes contracts to plugins via `can_handle()` |

## Learning (`learning/`)

| Symbol | File | Notes |
|--------|------|-------|
| `SettlementBus` | `learning/settlement_bus.py` | Pub/sub for settlement events |
| `BayesianCalibrationTracker` | `learning/calibration_tracker.py` | Per-bucket Beta posteriors, online calibration adjustment |
| `CalibrationDriftDetector` | `learning/drift_detector.py` | ADWIN-based drift monitor (from River) |
| `PerModelTracker` | `learning/model_tracker.py` | Per-domain accuracy, Brier score, P&L with Beta posteriors |
| `BayesianRefitTrigger` | `learning/refit_trigger.py` | Beta posterior on model accuracy, recommends refit |
| `EloRefitTrigger` | `learning/elo_refit_trigger.py` | Sport-specific refit thresholds (NFL 0.55, NHL 0.53, MLB 0.52) |
| `EconomicsRefitTrigger` | `learning/economics_refit_trigger.py` | Per-indicator Beta posteriors |
| `VennAbersCalibrator` | `learning/venn_abers.py` | Conformal prediction intervals [p_lower, p_upper] via PAVA |
| `PCADriftDetector` | `learning/feature_drift.py` | Feature distribution shift via SVD reconstruction error |
| `DirichletStacker` | `learning/dirichlet_stacker.py` | Responsibility-weighted ML+BS combination, online weight updates via settlement bus |
| `CatBoostMetaStacker` | `learning/catboost_stacker.py` | Non-linear 8-feature meta-stacker, configurable feature_names |
| `RegimeMOEStacker` | `learning/regime_moe_stacker.py` | Per-regime CatBoost specialists (3×7 features + global 8 features) |
| `RegimeConformalPredictor` | `learning/conformal_prediction.py` | Per-regime adaptive conformal (bear/neutral/bull alpha) |
| `SplitConformalPredictor` | `learning/conformal_prediction.py` | Finite-sample conformal intervals |
| `AdaptiveConformalPredictor` | `learning/conformal_prediction.py` | Online alpha adjustment |
| `AutoencoderDriftDetector` | `learning/autoencoder_drift.py` | Pure-numpy autoencoder OOD detection |
| `MetaLabeler` | `learning/meta_labeler.py` | 2nd-level XGBoost P(trade profitable) |
| `BaseLearner` | `learning/ensemble_base.py` | Unified XGB/LGB/CB interface |
| `HMMRegimeDetector` | `learning/hmm_regime.py` | 3-state Gaussian HMM (bull/neutral/bear) |
| `BorutaSHAPSelector` | `learning/boruta_shap.py` | Shadow feature permutation selection |
| `BetaCalibrator` | `learning/beta_calibrator.py` | 3-param Kull et al. 2017 calibration |
| `compute_uniqueness` | `learning/sample_weights.py` | De Prado AFML Ch.4 uniqueness + sequential bootstrap |
| `TabPFNExpert` | `learning/tabpfn_expert.py` | TabPFN zero-shot probabilistic classifier (4th DirichletStacker expert) |
| `LaSCalRecalibrator` | `learning/lascal.py` | Bayesian label-shift recalibration (P_t/P_s ratio) |
| `MarchenkoPasturDenoiser` | `trading/covariance_denoising.py` | RMT eigenvalue clipping for covariance matrices |
| `ConsensusFeatureSelector` | `learning/consensus_selector.py` | 10-model rank-based voting, threshold=0.7 (Boruta alternative) |
| `VolPercentileRegime` | `learning/vol_regime.py` | Deterministic P33/P67 regime classification (HMM fallback) |
| `RFEStabilitySelector` | `learning/rfe_stability.py` | Bootstrap RFE feature selection |

## Trading (`trading/`) — Additional

| Symbol | File | Notes |
|--------|------|-------|
| `wasserstein_kelly()` | `trading/wasserstein_kelly.py` | DRO-Kelly fraction: L1 Wasserstein worst-case probability |
| `estimate_radius()` | `trading/wasserstein_kelly.py` | Radius from Venn-ABERS interval, ensemble_std, or domain default |
| `WassersteinKellyConfig` | `trading/wasserstein_kelly.py` | Config: enabled, default_radius, min_radius, std_multiplier |

## Monitoring (`monitoring/`) — Additional

| Symbol | File | Notes |
|--------|------|-------|
| `SHAPMonitor` | `monitoring/shap_monitor.py` | Per-feature KS test on SHAP value distributions for drift detection |
| `SHAPDriftResult` | `monitoring/shap_monitor.py` | Dataclass: drifted_features, feature_details, has_drift property |
| `SHAPFeatureDrift` | `monitoring/shap_monitor.py` | Per-feature drift details: ks_statistic, p_value, mean_shift |
| `FeaturePSIMonitor` | `monitoring/psi_monitor.py` | Per-feature PSI drift detection, percentile binning |
| `AdverseSelectionAnalyzer` | `monitoring/adverse_selection.py` | Post-fill mid-price movement analysis (DuckDB) |
| `AlphaDecayAnalyzer` | `monitoring/alpha_decay.py` | Signal edge half-life tracking (DuckDB) |
| `PaperMonitorEngine` | `monitoring/paper_monitor.py` | Autonomous collect→evaluate→execute cycle |
| `ConfigAdjuster` | `monitoring/config_adjuster.py` | JSON override sidecar for parameter tuning |
| `LogQueryEngine` | `monitoring/log_query.py` | DuckDB JSONL querying |
| `CalibrationAuditor` | `monitoring/calibration_audit.py` | Brier decomposition, regime classification |

## Trading Strategies (`trading/`)

| Symbol | File | Notes |
|--------|------|-------|
| `TradingStrategy` (ABC) | `trading/strategy.py` | Base with `on_market_data()`, `on_cycle_start()` |
| `DirectionalStrategy` | `trading/directional.py` | Edge-based with Kelly sizing, correlation-aware |
| `MarketMaker` | `trading/market_maker.py` | Bid/ask spread strategy |
| `HybridStrategy` | `trading/hybrid.py` | Directional + market-making combined |
| `ArbitrageStrategy` | `trading/arbitrage.py` | Cross-contract arbitrage |
| `StatArbStrategy` | `trading/stat_arb.py` | Statistical arbitrage |
| `Signal` | `trading/signal.py` | Signal dataclass with metadata dict |
| `ClaudeSignalValidator` | `trading/claude_signal_validator.py` | Optional AI signal review |
| `CrossExchangeArbStrategy` | `trading/cross_exchange_arb.py` | Kalshi↔Polymarket arb |
| `LongshotFaderStrategy` | `trading/longshot_fader.py` | Favorite-longshot bias fading |
| `SignalEnsembleStrategy` | `trading/signal_ensemble.py` | Multi-strategy voting |
| `MeanReversionStrategy` | `trading/mean_reversion.py` | Bollinger Z-score mean reversion |
| `IntraMarketMicroArbStrategy` | `trading/microarb.py` | YES+NO < $1 detection |
| `ThompsonStrategySelector` | `trading/thompson_selector.py` | Beta-posterior bandit |
| `ContextualStrategySelector` | `trading/contextual_selector.py` | LinUCB contextual bandit |
| `BlackLittermanAllocator` | `trading/portfolio_allocator.py` | Cross-domain capital allocation |

## Risk Management (`risk/`)

| Symbol | File |
|--------|------|
| `RiskManager` | `risk/risk_manager.py` |
| `KillSwitch` | `risk/kill_switch.py` |
| `DrawdownMonitor` | `risk/drawdown_monitor.py` |
| `PositionLimits` | `risk/position_limits.py` |
| `FeatureHealthChecker` | `risk/feature_health.py` (+ optional PCADriftDetector integration) |
| `TailRiskEstimator` + `CVaRGate` | `risk/tail_risk.py` | EVT-GPD tail risk (Layer 5) |
| `LiquidityGate` | `risk/liquidity_gate.py` | Spread/depth gate (Layer 3), Polymarket wash discount |
| `DriftGate` | `risk/drift_gate.py` | Calibration drift gate (Layer 6) |
| `VPINEstimator` + `VPINGate` | `risk/vpin_gate.py` | Order flow toxicity (Layer 2.5, opt-in) |
| `ExpiryGammaScaler` | `risk/expiry_scaler.py` | Linear ramp near expiry |
| `DrawdownPredictor` | `risk/drawdown_predictor.py` | XGBClassifier on 9 daily metrics, kelly_scale() defensive sizing |

## Execution (`execution/`)

| Symbol | File | Notes |
|--------|------|-------|
| `LiveTrader` | `execution/live_trader.py` | Main async loop, systemd watchdog, SIGTERM/SIGUSR1 |
| `TradeExecutor` | `execution/trade_executor.py` | Order submission, fill tracking |
| `PaperPriceFeed` | `execution/price_feed.py` | BS-derived contract prices for paper mode |
| `ReconciliationEngine` | `execution/reconciliation.py` | Position reconciliation |
| `MicropriceEstimator` | `execution/microprice.py` | Stoikov volume-weighted microprice from order book imbalance |
| `DualExchangeExecutor` | `execution/dual_executor.py` | Routes signals to Kalshi/Polymarket TradeExecutor by target_exchange metadata |
| `ArbOrchestrator` | `execution/arb_orchestrator.py` | Async scan→execute→monitor loop for cross-exchange arb |
| `ArbOrchestratorConfig` | `execution/arb_orchestrator.py` | Config: scan_interval_seconds, enable_unwind |
| `PriceHistoryTracker` | `execution/price_history.py` | Shared per-contract ring buffer (PriceStats, z_score, velocity) |
| `StreamingTrader` | `execution/streaming_trader.py` | WebSocket + REST dual-mode trader with exponential backoff |
| `PropagatorModel` | `execution/propagator_model.py` | Bouchaud power-law transient impact G(v,t) |
| `PropagatorCostModel` | `execution/propagator_model.py` | DynamicCostModel extension with propagator-based impact |
| `ImplementationShortfallTracker` | `monitoring/implementation_shortfall.py` | Perold/Bacidore execution cost decomposition |
| `CUSUMDetector` | `monitoring/cusum_detector.py` | Page's two-sided CUSUM with Welford online mean |

## Markets & Exchanges (`markets/`, `exchanges/`)

| Symbol | File |
|--------|------|
| `MarketClient` (ABC) | `markets/base.py` |
| `PaperMarketClient` | `markets/paper_client.py` |
| `MarketRouter` | `markets/market_router.py` |
| `KalshiClient` + `KalshiAuth` | `exchanges/kalshi/client.py`, `exchanges/kalshi/auth.py` |
| `PolymarketClient` + `PolymarketAuth` | `exchanges/polymarket/client.py`, `exchanges/polymarket/auth.py` |
| Kalshi/Polymarket schemas | `exchanges/{kalshi,polymarket}/schemas.py` |
| Kalshi/Polymarket websocket | `exchanges/{kalshi,polymarket}/websocket.py` |

## Monitoring (`monitoring/`)

| Symbol | File |
|--------|------|
| `PnLTracker` | `monitoring/pnl_tracker.py` |
| `TradeLogger` | `monitoring/trade_logger.py` |
| `AlertManager` | `monitoring/alert_manager.py` |
| `CalibrationTracker` | `monitoring/calibration_tracker.py` |
| `PerformanceDashboard` | `monitoring/performance_dashboard.py` |
| `summarize()` | `monitoring/report.py` |

## Config (`config/`)

| Symbol | File |
|--------|------|
| `SibylConfig`, `ExchangeConfig`, `StrategyConfig`, `DirectionalStrategyConfig`, `RiskConfig`, `LiveTraderConfig`, `DomainConfig`, `IntegrationsConfig`, `MLflowConfig` | `config/schema.py` |
| `load_config()` | `config/loader.py` |

## CLI (`cli/`)

| Symbol | File | Notes |
|--------|------|-------|
| `app` (Typer) | `cli/__init__.py` | Entry point: `sibyl` command |
| Factory functions | `cli/factory.py` | `create_domain_plugin()`, `create_strategy()`, `create_risk_manager()`, `create_exchange_client()`, `create_trader()` |

## Model Registry (`models/`)

| Symbol | File |
|--------|------|
| `ModelRegistry`, `ModelEntry` | `models/registry.py` |
| Registry data | `models/registry.json` |
| NFL v3 artifacts | `models/nfl_v3/` |
| Crypto v6 artifacts | `models/crypto_v6/` |

## Integrations (`integrations/`)

| Symbol | File | Notes |
|--------|------|-------|
| `SibylMLflowTracker` | `integrations/mlflow_tracking.py` | Context manager, flattens params |
| `DuckDBQueryEngine` | `integrations/duckdb_store.py` | In-memory DuckDB over parquet |
| Prefect flows | `integrations/prefect_flows.py` | `crypto_data_flow()`, `crypto_train_flow()`, `crypto_daily_flow()` |

## Agents (`agents/`)

| Symbol | File |
|--------|------|
| `TradingValidator` | `agents/trading_validator.py` |
| `PortfolioMonitor` | `agents/portfolio_monitor.py` |
| `ExecutionAuditor` | `agents/execution_auditor.py` |
