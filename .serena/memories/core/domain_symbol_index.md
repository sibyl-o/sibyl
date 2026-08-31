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
| `NFLModelTrainer` | `domains/nfl/trainer.py` | XGBoost training, feature pruning, temporal CV tuning |
| `NFLBacktester` | `domains/nfl/backtest.py` | Walk-forward with Kelly ROI |
| `NFLMarketScanner` | `domains/nfl/market_scanner.py` | Kalshi NFL market discovery |
| `NFLDatabase` | `domains/nfl/db.py` | psycopg2 pool, `fetch_dataframe()` |

## Crypto Domain (`domains/crypto/`)

| Symbol | File | Notes |
|--------|------|-------|
| `CryptoDomainPlugin` | `domains/crypto/plugin.py` | Spot price context, price service |
| `CryptoContractParser` | `domains/crypto/parser.py` | KXBTC/KXETH patterns |
| `CryptoPredictionModel` | `domains/crypto/model.py` | XGBoost ML + BS fallback (disabled in production) + Platt + DirichletStacker (disabled in production) |
| `CryptoFeatureExtractor` | `domains/crypto/features/extractor.py` | 209 features incl. liquidity, CUSUM, exchange flow, KOL signals |
| `CryptoModelTrainer` | `domains/crypto/trainer.py` | 4 target modes, --consensus, --nan-filter, DuckDB fast path |
| `OptionsImpliedCalculator` | `domains/crypto/options_implied.py` | 4 methods (vertical, z-score, touch, BAW American) |
| `PolymarketWalletMonitor` | `domains/crypto/polymarket_wallet_monitor.py` | Leaderboard tracking, IPC for copy trader |

## Economics Domain (`domains/economics/`)

| Symbol | File | Notes |
|--------|------|-------|
| `EconomicsDomainPlugin` | `domains/economics/plugin.py` | FRED data injection |
| `EconomicsContractParser` | `domains/economics/parser.py` | 10 contract prefixes |
| `EconomicsPredictionModel` | `domains/economics/model.py` | Rule-based + Bayesian 50/50 hybrid |
| `EconomicsFeatureExtractor` | `domains/economics/features.py` | 83 features (extractor output; 15 consumed by the production Bayesian v3 model) from 26 FRED series |
| `EconomicsBayesianExpert` | `domains/economics/bayesian/` | v3 production: 15 features, Rhat 1.004 |
| `EconomicsBacktester` | `domains/economics/backtest.py` | Historical FOMC/CPI replay |
| `FOMCRoBERTaAnalyzer` | `domains/economics/fomc_roberta.py` | Transformer + keyword sentiment |

## MLB Domain (`domains/mlb/`)

| Symbol | File | Notes |
|--------|------|-------|
| `MLBDomainPlugin` | `domains/mlb/plugin.py` | Season/date context, DB-backed |
| `MLBContractParser` | `domains/mlb/parser.py` | KXMLB-* patterns |
| `MLBPredictionModel` | `domains/mlb/model.py` | XGBoost win/spread/total |
| `MLBFeatureExtractor` | `domains/mlb/features/extractor.py` | 12 sub-extractors (~151 features) |
| `MLBModelTrainer` | `domains/mlb/trainer.py` | XGBoost, Platt, Venn-ABERS |

## NHL Domain (`domains/nhl/`)

| Symbol | File | Notes |
|--------|------|-------|
| `NHLDomainPlugin` | `domains/nhl/plugin.py` | Season/date context, DB-backed |
| `NHLContractParser` | `domains/nhl/parser.py` | KXNHLGAME-* + KXNHL-* |
| `NHLPredictionModel` | `domains/nhl/model.py` | XGBoost win/puck_line/total |
| `NHLFeatureExtractor` | `domains/nhl/features/extractor.py` | 7 sub-extractors (~80+ features) |

## NFL Props Observer (`domains/nfl_props/`) — RECORD-ONLY, not a plugin domain (no plugin.py/model.py by design; 2026-08-30, PR #2013)

| Symbol | File | Notes |
|--------|------|-------|
| `NFLPropsContractParser`, `parse_prop_ticker`, `PropTicker` | `domains/nfl_props/parser.py` | `KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350` grammar; Jan/Feb = previous season |
| `PropSeries`, `load_series`, `series_for_season` | `domains/nfl_props/series.py` | TOML allow-list (`configs/nfl_props_series.toml`), fail-closed |
| `PlayerResolver`, `match_roster_rows` | `domains/nfl_props/players.py` | jersey+surname vs rosters_weekly, fail-closed None |
| `Ladder`, `market_ladder_from_quotes`, `ladder_from_probs`, `eligible`, `mean_threshold_brier`, `ladder_crps` | `domains/nfl_props/ladder.py` | PAVA exceedance ladder math |
| `LadderSnapshot`, `MarketResult`, `write_snapshots`, `write_results` | `domains/nfl_props/store.py` | two stamps (captured_at bucket / observed_at instant); guarded upsert; intra-batch dedupe |
| `ensure_player_game_stats`, `refresh_player_game_stats` | `domains/nfl_props/box_score_ddl.py` | frozen 065 DDL twin, creates matview on first ingest |
| baselines | `domains/nfl_props/baselines.py` | empirical_player/empirical_count/sportsbook_anchor (parameter-free) |
| scripts | `scripts/{capture,backfill,score}_nfl_prop_*.py` | hourly capture+sweep / weekly backfill / operator paired read |

## Weather Domain (`domains/weather/`)

| Symbol | File | Notes |
|--------|------|-------|
| `WeatherDomainPlugin` | `domains/weather/plugin.py` | Per-city, per-forecast-window |
| `WeatherContractParser` | `domains/weather/parser.py` | KXTEMP/KXPRECIP/KXSNOW patterns |
| `WeatherPredictionModel` | `domains/weather/model.py` | XGBoost + bias-corrected GFS, 42 features |
| `GFSEnsembleFetcher` | `domains/weather/data/gfs_fetcher.py` | 31-member ensemble |
| `WeatherBayesianExpert` | `domains/weather/bayesian.py` | Conjugate normal-normal updating |

## Equities Domain (`domains/equities/`) — PRODUCTION (ADR-002)

| Symbol | File | Notes |
|--------|------|-------|
| `EquitiesDomainPlugin` | `domains/equities/plugin.py` | Sector context, point-in-time enforcement |
| `EquitiesContractParser` | `domains/equities/parser.py` | Direct ticker symbols |
| `EquitiesPredictionModel` | `domains/equities/model.py` | LightGBM LambdaRank cross-sectional, 252d horizon |
| Feature pipeline | `domains/equities/features/` | 434 features (technical + fundamental + LLM + insider + macro + cross-domain + SOTA value) |
| `EquityDataStore` | `domains/equities/data/store.py` | `load_prices(ticker)` returns DataFrame with date+close |
| `_SECTOR_MAP` | `domains/equities/data/universe.py` | GICS sector mapping (445 S&P 500 + 15 ADR large-caps) |
| Festina sources | `domains/equities/festina/` | EquitiesV7Source, AccumulationSource, UWInsiderSource, UWDarkPoolSource, UWOptionsFlowSource |
| `ValuePortfolioBuilder` | `domains/equities/value_portfolio.py` | Conviction weighting, sector caps, tax-loss harvesting |
| `EquityBacktester` | `domains/equities/backtest.py` | Walk-forward, VTI benchmark |
| `EquitiesBayesianExpert` | `domains/equities/bayesian/` | Sector-regime Stan posterior |

## Festina Operating Mode (`trading/festina/`) — PRODUCTION LOOP (ADR-002)

| Symbol | File | Notes |
|--------|------|-------|
| `ConvictionComposite` | `trading/festina/__init__.py` | Weighted source blender, decay, missing-source policy |
| `ConvictionScore` | `trading/festina/__init__.py` | Per-ticker output: composite, by_source, raw_magnitudes, acceleration |
| `FestinaConfig` | `trading/festina/__init__.py` | Frozen config, normalized weights cached |
| `verdict_from_score()` | `trading/festina/__init__.py` | Maps composite + acceleration → HOLD/WATCH/TRIM/EXIT |
| `SignalSource` (ABC) | `trading/festina/sources.py` | Source plugin contract |
| `FestinaSourcePerformanceTracker` | `trading/festina/autofit.py` | In-memory IC IR accumulator per source |
| `autofit_weights()` | `trading/festina/autofit.py` | Bayesian-shrinkage IR-weighted refit, min-periods ramp |
| `excess_forward_return()` | `trading/festina/forward_returns.py` | T+H excess vs benchmark, trading-day snap, slippage cap |
| `iter_observations()` | `trading/festina/backfill.py` | Generator over historical festina_runs → SourceObservation |
| `BackfillStats` | `trading/festina/backfill.py` | Mutable counter (skipped_no_forward_return, etc.) |
| `ConvictionAllocator` | `trading/festina/allocator.py` | Long-only convex QP via SLSQP |
| `AllocatorConfig` | `trading/festina/allocator.py` | max_position, max_positions, min_conviction, gross_exposure, sector_caps, turnover_penalty |
| `_feasible_x0()` | `trading/festina/allocator.py` | Sector-cap-aware initial point — critical for SLSQP correctness |
| `plan_orders()` | `trading/festina/executor.py` | Pure planner: target_weights + positions + verdicts → OrderPlan |
| `OrderIntent` | `trading/festina/executor.py` | Side, qty, limit_cents, reason, target/current weight |
| `idempotency_key()` | `trading/festina/executor.py` | `f"festina:run={run_id}:{ticker}:{side}"` |
| `rank_correlation()`, `average_ranks()` | `trading/festina/_stats.py` | Pure-Python Spearman, shared with autofit + backtest |
| `FestinaRunRepository` | `trading/festina/repo.py` | insert_run_and_shadow, get_latest, iter_runs_in_window, upsert_composite_stats, upsert_source_stats |
| `FestinaShadowPortfolio` | `trading/festina/shadow.py` | Run-recommendation ledger, ticker-history, divergence detection |
| `FestinaStalenessCheck` | `trading/festina/staleness.py` | Source-freshness probe wired to SupervisorWatcher |
| `FestinaICBacktest`, `composite_rank_ic()`, `aggregate()` | `backtesting/festina_ic_backtest.py` | Per-run cross-sectional Rank IC of composite, IC IR aggregation |

## Shared (`domains/shared/`)

| Symbol | File | Notes |
|--------|------|-------|
| Calendar helpers | `domains/shared/calendar.py` | FOMC/CPI/JOBS/GDP (2024-2027) |
| `Glicko2System` | `domains/shared/glicko2.py` | Sport-agnostic Glicko-2 ratings |
| `target_permutation_test` | `domains/shared/feature_testing.py` | Null-distribution feature p-values |
| `MacroDataProvider` | `domains/shared/macro.py` | Shared FRED parquet reader, TTL-cached |
| `CrossDomainSignalProvider` | `domains/shared/cross_domain.py` | Inter-domain signal sharing (econ↔equities) |
| `JaccardDedup` | `domains/shared/jaccard_dedup.py` | Rolling headline deduplication |

## Domain ABCs & Registry (`domains/`)

| Symbol | File |
|--------|------|
| `DomainPlugin`, `ContractParser`, `PredictionModel` | `domains/base.py` |
| `DomainRegistry` | `domains/registry.py` |

## Learning (`learning/`)

| Symbol | File | Notes |
|--------|------|-------|
| `SettlementBus` | `learning/settlement_bus.py` | Pub/sub for settlement events |
| `PgEventBus` | `learning/pg_event_bus.py` | PG-backed cross-process event delivery |
| `BayesianCalibrationTracker` | `learning/calibration_tracker.py` | Per-bucket Beta posteriors |
| `CalibrationDriftDetector` | `learning/drift_detector.py` | ADWIN-based drift |
| `PerModelTracker` | `learning/model_tracker.py` | Per-domain accuracy/Brier/PnL |
| `BayesianRefitTrigger` | `learning/refit_trigger.py` | Beta posterior on accuracy |
| `VennAbersCalibrator` | `learning/venn_abers.py` | Conformal intervals via PAVA |
| `DirichletStacker` | `learning/dirichlet_stacker.py` | Disabled in production |
| `RegimeMOEStacker` | `learning/regime_moe_stacker.py` | Per-regime CatBoost specialists |
| `RegimeConformalPredictor` | `learning/conformal_prediction.py` | Per-regime adaptive conformal |
| `BayesianExpert` (ABC) | `learning/bayesian_expert.py` | R/Stan posterior → Python prior |
| `MetaLabeler` | `learning/meta_labeler.py` | 2nd-level XGBoost P(profitable) |
| `HMMRegimeDetector` | `learning/hmm_regime.py` | 3-state Gaussian HMM |
| `BorutaSHAPSelector` | `learning/boruta_shap.py` | Shadow feature permutation |
| `BetaCalibrator` | `learning/beta_calibrator.py` | 3-param Kull et al. 2017 |
| `RecessionProbDetector` | `learning/recession_prob.py` | Logistic on yield curve/HY OAS/ISM |

## Trading (`trading/`)

| Symbol | File | Notes |
|--------|------|-------|
| `TradingStrategy` (ABC) | `trading/strategy.py` | Base with `on_market_data()` |
| `DirectionalStrategy` | `trading/directional.py` | Edge-based + Kelly |
| `MarketMaker` | `trading/market_maker.py` | Bid/ask spread |
| `BlackLittermanAllocator` | `trading/portfolio_allocator.py` | Cross-domain capital |
| `HRPAllocator` | `trading/portfolio_allocator.py` | Hierarchical Risk Parity |
| `EntropyPoolingAllocator` | `trading/portfolio_allocator.py` | Meucci 2008 KL-divergence |
| `wasserstein_kelly()` | `trading/wasserstein_kelly.py` | DRO-Kelly worst-case |
| `AvellanedaStoikov` | `trading/avellaneda_stoikov.py` | Optimal market making |
| `AlphaOrthogonalizer` | `trading/alpha_orthogonalizer.py` | FF5+Mom factor-neutral combination |
| `CostAwareRebalancer` | `trading/cost_aware_rebalancer.py` | Garleanu-Pedersen 2013 |

## Risk Management (`risk/`)

6-layer hierarchy: KillSwitch → PositionLimits → (VPIN) → LiquidityGate → FeatureHealth → CVaRGate → DriftGate. `PredictionQualityGate` is a pre-signal chokepoint.

| Symbol | File |
|--------|------|
| `RiskManager` | `risk/risk_manager.py` |
| `KillSwitch` | `risk/kill_switch.py` |
| `DrawdownMonitor` | `risk/drawdown_monitor.py` |
| `PositionLimits` | `risk/position_limits.py` |
| `FeatureHealthChecker` | `risk/feature_health.py` |
| `TailRiskEstimator`, `CVaRGate` | `risk/tail_risk.py` |
| `LiquidityGate` | `risk/liquidity_gate.py` |
| `DriftGate` | `risk/drift_gate.py` |
| `VPINEstimator`, `VPINGate` | `risk/vpin_gate.py` |
| `PredictionQualityGate` | `risk/prediction_quality.py` |
| `StressScenarioGenerator` | `risk/stress.py` |

## Execution (`execution/`)

| Symbol | File | Notes |
|--------|------|-------|
| `LiveTrader` | `execution/live_trader.py` | Main async loop, sd_notify |
| `TradeExecutor` | `execution/trade_executor.py` | Order submission, fill tracking |
| `OrderLedger` | `execution/order_ledger.py` | JSONL append-only idempotency (reused by Festina executor) |
| `CopyTradeExecutor` | `execution/copy_trade_executor.py` | 11 Kelly overlays, IPC sync |
| `StreamingTrader` | `execution/streaming_trader.py` | WS+REST dual-mode |
| `ArbOrchestrator` | `execution/arb_orchestrator.py` | Cross-exchange arb scan loop |
| `MicropriceEstimator` | `execution/microprice.py` | Stoikov volume-weighted microprice |

## Markets & Exchanges (`markets/`, `exchanges/`)

| Symbol | File |
|--------|------|
| `MarketClient` (ABC) | `markets/base.py` |
| `PaperMarketClient` | `markets/paper_client.py` |
| `KalshiClient` + `KalshiAuth` | `exchanges/kalshi/{client,auth}.py` |
| `PolymarketClient` + `PolymarketAuth` | `exchanges/polymarket/{client,auth}.py` |
| `AlpacaClient` + `AlpacaAuth` | `exchanges/alpaca/{client,auth}.py` |
| `KrakenClient` + `KrakenAuth` | `exchanges/kraken/{client,auth}.py` |
| `IBKRClient` | `exchanges/ibkr/client.py` |
| `PublicClient` + `PublicAuth` | `exchanges/public/{client,auth}.py` (SDK-wrapped, Festina executor target) |
| `TradierClient` + `TradierAuth` | `exchanges/tradier/{client,auth}.py` |
| `IronbeamClient` + `IronbeamAuth` | `exchanges/ironbeam/{client,auth}.py` (CME futures, IBKR alternative) |
| `BybitClient` + `BybitAuth` | `exchanges/bybit/{client,auth}.py` (standalone, not a `MarketClient` subclass) |

## Monitoring (`monitoring/`)

| Symbol | File |
|--------|------|
| `PnLTracker`, `TradeLogger`, `AlertManager` | `monitoring/{pnl_tracker,trade_logger,alert_manager}.py` |
| `OpsDashboard` | `monitoring/ops_dashboard.py` (FastAPI + RBAC, port 8271, /api/festina widget) |
| `LogQueryEngine` | `monitoring/log_query.py` (DuckDB JSONL) |
| `AdverseSelectionAnalyzer` | `monitoring/adverse_selection.py` |
| `ModelPerformanceMonitor` | `monitoring/model_performance.py` |
| `DailyReconciler` | `monitoring/daily_reconciler.py` |
| `WebhookNotifier` | `monitoring/webhook.py` |
| `AuditTrail` | `monitoring/audit_trail.py` |

## Config (`config/`)

| Symbol | File |
|--------|------|
| `SibylConfig`, `TraderConfig`, `MonitorConfig`, `AllocationConfig` | `config/schema.py` |
| `load_config()` | `config/loader.py` |

## CLI (`cli/`)

| Symbol | File | Notes |
|--------|------|-------|
| `app` (Typer) | `cli/__init__.py` | Entry point: `sibyl` |
| Factory functions | `cli/factory.py` | `create_domain_plugin()`, etc. |
| `festina_app` | `cli/festina_cli.py` | 9 subcommands: weights, backfill-autofit, backtest-composite, allocate, execute, demo, run, gate, briefing |

## Model Registry (`models/`)

| Symbol | File |
|--------|------|
| `ModelRegistry`, `ModelEntry` | `models/registry.py` |
| Registry data | PostgreSQL-backed since ADR-011 (`registry.json` gitignored, regenerate via `sibyl model export-json`); 57 model dirs on disk |
