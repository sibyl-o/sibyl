# CLAUDE.md — Sibyl: Prediction Market Trading System

## Serena

At the start of every session, activate Serena for code intelligence:
```
call mcp__plugin_serena_serena__activate_project with project="sibyl"
```
Use Serena's symbolic tools (`find_symbol`, `get_symbols_overview`, `find_referencing_symbols`) for navigating the 862-file codebase instead of grepping entire files.

## Overview

Sibyl started as a domain-agnostic prediction-market trading system — a fork of the Kalshi trading modules from nfl-analytics, redesigned to support any binary contract market. As of **ADR-002 (2026-04-18)**, its production thrust has pivoted: **Equities v7** (LightGBM LambdaRank cross-sectional ranker, Rank IC=0.139) is the canonical production strategy, with UW API data as a confirmation layer and an explicit **Festina operating mode** for weekly, disciplined rebalancing. Options and prediction-market trading infrastructure remain in-tree as research substrate and risk libraries, but no longer route live orders in production mode.

## Strategic Direction (see `docs/adr/002-festina-operating-discipline.md`)

- **Production**: Equities v7 factor model + Festina operating mode (weekly cadence, conviction composite, shadow portfolio, HOLD/WATCH/TRIM/EXIT gate, rate-of-change signals)
- **Research-only**: Crypto / NFL / MLB / NHL / Weather / Economics prediction markets. Code remains but `LiveTrader(mode='production')` will not route to Kalshi or Polymarket.
- **Risk library**: OCaml DX (BS/SVI/SABR/Heston/Rough Heston, deep hedger, Greeks) kept as a Greeks library for equity option overlays (covered calls, cash-secured puts on conviction names). No standalone options trading.
- **Rationale**: retail options trading cannot produce legitimate risk-adjusted returns after 50-300 bp round-trip microstructure costs. Sophistication does not defeat microstructure. Pivot unanimously confirmed by Gemini 2.5 Pro + GPT-5-mini + local Qwen3-Thinking consultation.
- **Revisit trigger**: Equities v7 rolling Rank IC < 0.08 for 2 quarters, or new retail venue with inside-quote fills.

### Equities model version policy

- **v7** = canonical production. Frozen. `LiveTrader(mode='production')` reads only v7.
- **v8c** = shadow soak (4-week paper validation against v7). Cannot auto-promote to live without operator approval + full gate (IC, IR, hit, corr-vs-v7, DSR, PBO).
- **v8 levers** (`residualize_target` + `rank_normalize` + `use_meta_features`, all three on simultaneously) **empirically degrade** vs v7: rank_ic 0.1094 (−21%), IR 0.804 (−24%), hit 0.831 (−8%) on 2026-05-02. Forensic at `data/equities_v8_levers_forensic.md`. **Keep defaults False.** Future lever experiments should ablate one-at-a-time, not stacked.
- **v9 candidates** (`v9_20260428`, `v9_20260430`) auto-promoted on the IC-ratio≥1.05 gate; treat as **experimental** until the full 6-metric gate passes.
- `configs/paper_equities_v8c.toml` and `paper_equities_v14.toml` are research configs, not promotion paths. Never auto-route to a live exchange.

## Architecture

```
Pipeline: MarketData → Strategy → RiskManager → TradeExecutor → Exchange
                                                      ↓
                                    PnLTracker ← DrawdownMonitor
                                         ↓
                                  TradeLogger + AlertManager
```

### Domain Plugin System

Domains (NFL, crypto, economics, MLB, NHL, weather, equities) register as plugins. The core system routes contracts to the correct domain via `ContractParser.can_handle()`:

```
Contract ID → DomainRegistry → ContractParser.can_handle() → DomainPlugin
                                                                  ↓
                                                          PredictionModel.predict()
```

### Exchange Abstraction

- `markets/` — ABCs (`MarketClient`, `Order`, `Position`, etc.)
- `exchanges/kalshi/` — Kalshi implementation (RSA-PSS auth, REST client, schemas, websocket)
- `exchanges/polymarket/` — Polymarket implementation (HMAC-SHA256 auth, CLOB REST client, schemas, websocket)
- `exchanges/alpaca/` — Alpaca implementation (API key auth, REST client, fractional shares, paper mode, options chain/snapshot/order)
- `exchanges/kraken/` — Kraken implementation (HMAC-SHA512 nonce auth, REST client, public/private rate limiting)
- `exchanges/ibkr/` — IBKR TWS implementation (socket auth to IB Gateway, equities/CME futures/ForecastEx, BUY-only exit conversion, 3.83% APY tracking)
- `exchanges/public/` — Public.com implementation (SDK-wrapped, Bearer token auth, equities/options/crypto/ETF/bonds, commission-free, fractional shares, price streaming, strategy preflight)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Module Map

| Module | Purpose |
|--------|---------|
| `src/sibyl/markets/` | MarketClient ABC, Order, Position, OrderBook, paper client |
| `src/sibyl/trading/` | Strategies (directional, market maker, hybrid, arb, stat arb, cross-exchange arb, longshot fader, microarb, mean reversion, VRP harvest), SignalEnsemble, Thompson/Contextual strategy selectors, BlackLitterman allocator, HRPAllocator (Hierarchical Risk Parity, Lopez de Prado 2016), Marchenko-Pastur covariance denoising, PPOStrategyTuner (RL parameter tuning), AvellanedaStoikov (optimal market making), RegimeExecutionTactics (regime-conditional min_edge/Kelly + recession probability gating), VolatilityTracker (EWMA vol Kelly scaling), EntropyPoolingAllocator (Meucci 2008 KL-divergence portfolio optimizer), PortfolioOrchestrator (unified HRP+entropy+regime allocation pipeline → allocation.json, state-conditional covariance), CEMAllocator (cross-entropy method Dirichlet portfolio), CalendarOverlay (7 calendar effects composite tilt), CPO (macro-conditioned min_edge/kelly_cap), HawkesMarketMaker (intensity-driven spread + inventory skew), BoltzmannKellyCalculator (wealth distribution-adjusted Kelly), KellyOptionsCalculator (options-specific Kelly with time decay/vol scaling), AlphaOrthogonalizer (FF5+Mom factor-neutral alpha combination), CostAwareRebalancer (Garleanu-Pedersen 2013 cost-proportional dampening) |
| `src/sibyl/risk/` | 6-layer risk hierarchy: KillSwitch (vol-scaled, velocity trigger) → PositionLimits → (VPIN) → LiquidityGate → FeatureHealth → CVaRGate → DriftGate, PredictionQualityGate (pre-signal quality chokepoint), ExpiryGammaScaler, DrawdownPredictor, StressScenarioGenerator (copula + historical replay + tail scenarios) |
| `src/sibyl/execution/` | TradeExecutor (CostModel/DynamicCostModel/PropagatorCostModel, maker positioning, stale sweep), LiveTrader, StreamingTrader (WS+REST dual-mode), DualExchangeExecutor, SmartOrderRouter (price-comparison cross-exchange routing), MultiVenueRouter (N-venue domain-aware routing with APY carry), ArbOrchestrator, PropagatorModel, KyleLambda, AlmgrenChrissScheduler, LatencyTracker, AdaptiveAggression, AlgoExecution (TWAP/VWAP), PINModel (Easley-O'Hara), PriceDiscovery (Hasbrouck), SpreadDecomposition (Huang-Stoll), TradeClassifier (Lee-Ready), FillProbabilityModel (logistic fill prediction, 7 features incl. hawkes_intensity), QueuePositionModel (book depth queue estimation), HawkesEstimator (self-exciting point process), HawkesMarketMaker (Hawkes intensity-driven spread + Avellaneda-Stoikov inventory skew), LatencyArbDetector (cross-exchange price divergence with BPS signals + cooldown), ExecutionMLSelector (XGBoost order type prediction), ExecutionTimingAnalyzer (liquidity profiling), MakerTakerOptimizer (limit vs market decision), RLExecutionAgent (pure-numpy PPO, 7-dim state, 9 actions), LOBReplayEngine (limit order book replay for backtesting), RLExecutionScheduler (RL-based optimal execution), TaskGroup/DeadlineScope (structured concurrency), CopyTradeExecutor (11 Kelly overlays, stale gate, smart routing, IPC sync, edge capture, exit management, dynamic slippage, scale-out, edge capture feedback, vol scaling), LeaderScorer (rolling quality + alpha decay + short-term drift detection), LeaderSettlementTracker (Bayesian beliefs, persistence), LeaderBanditSelector (Thompson sampling leader allocation), LeaderCorrelationTracker (pairwise leader + market-pair correlation discount), AdversarialDetector (pump-and-dump, herding velocity), reconciliation, price feed, microprice |
| `src/sibyl/monitoring/` | PnL tracker, trade logger, alert manager, calibration audit, performance report, LogQueryEngine (DuckDB), PaperMonitorEngine, PaperTradingStateDB (PG-backed paper state persistence), ConfigAdjuster, FeaturePSIMonitor, SHAPMonitor, AdverseSelectionAnalyzer (DuckDB multi-horizon), AlphaDecayAnalyzer, CUSUMDetector, ImplementationShortfallTracker, DataQualityMonitor, PnLAttributor, TransactionCostAnalyzer, TCA (4-way cost decomposition), AnomalyExplainer (template+LLM anomaly explanations), FlashCrashDetector (composite CUSUM+VPIN+spread, 3/4 threshold), SignalCorrelationMonitor (rolling pred-vs-outcome correlation alerting), ExecutionQualityTrigger (edge capture ratio retrain signal), OpsDashboard (FastAPI + RBAC auth, port 8271), StrategyCorrelationMonitor (multi-strategy pairwise PnL correlation alerting), TwitterKOLMonitor (TwStalker scrape → keyword/LLM sentiment → regime shift detection → IPC signals, 6 features), HeartbeatMonitor (dead man's switch + kill switch alerting), AuditTrail (append-only JSONL compliance log, 8 event types), ModelPerformanceMonitor (rolling Brier/accuracy drift detection), DailyReconciler (internal vs exchange position/balance comparison), PortfolioRiskAnalyzer (historical VaR, stress testing, 4 scenarios), WebhookNotifier (Slack/Discord/generic, HTTPS-only, fire-and-forget), decision_support (HaltContext + list_active_halts: dual-source halt enumeration from kill_switches/*.halted files + paper_*_state.json kill_switch.triggered, recovery_checklist + reason→layer classification — powers `/api/portal/halts/active` and Live page Active-halts widget), IbkrConnectivityMonitor (60s async TCP+ib_async+managedAccounts probe with green/yellow/red hysteresis, transition-only webhook alerts via EVENT_BROKER_CONNECTIVITY, atomic JSON state file at /tmp/sibyl-ibkr-connectivity.json — powers `/api/broker/ibkr/status` and Live page Broker-connectivity widget) |
| `src/sibyl/learning/` | SettlementBus, PgEventBus (PG LISTEN/NOTIFY cross-process event bus wrapping SettlementBus), BayesianCalibrationTracker, CalibrationDriftDetector, PerModelTracker, refit triggers, VennAbers, conformal predictors (Split/Adaptive/RegimeConformal), PCA/AE drift, DirichletStacker, CatBoostMetaStacker, RegimeMOEStacker, NeuralStacker (MLP ensemble combiner), BetaCalibrator, MetaLabeler, BaseLearner, HMMRegimeDetector, NeuralRegimeDetector (LSTM), BorutaSHAPSelector, ConsensusFeatureSelector (multi-model rank-based voting), CausalFeatureSelector (PC algorithm DAG discovery), sample uniqueness weights, LaSCalRecalibrator, TabPFNExpert, TemperatureScaler+FocalLoss (neural calibration), UncertaintyDecomposer (epistemic vs aleatoric), CorrelationRegimeDetector (3-state HMM on cross-asset |rho|), OnlineFeatureSelector (ADWIN per-feature importance drift), BayesianExpert (R/Stan posterior → Python prior integration), MaskedAutoencoderNetwork (self-supervised pretraining), FeatureStore (parquet-backed, versioned, lineage tracking), VolPercentileRegime (deterministic P33/P67 HMM fallback), calibration_metrics (Brier score, ECE), ActiveLearner (entropy/margin/least-confident query strategy), AttentionFeatureSelector (TabNet-style sparsemax feature selection), DeviceManager (GPU/CPU auto-detection, memory tracking), TemporalContrastiveEncoder (TS2Vec hierarchical contrastive learning), TransformerExpert+trainer (TransformerXL autoregressive forecasting), MultiTaskLearner+trainer (shared-trunk multi-head joint training), TabNetModel (sequential attention tabular prediction), DiscreteTokenizer (VQ-VAE/quantile/kmeans time series tokenization), RecessionProbDetector (logistic on yield curve/HY OAS/ISM → recession probability), RegimeState (+ recession_prob, earnings_season_intensity fields) |
| `src/sibyl/domains/nfl/` | NFL plugin, XGBoost model, Elo, futures (MC simulator), market scanner, backtest, R ingestion |
| `src/sibyl/domains/crypto/` | Crypto plugin, BS+ML models, 209-feature extractor (+4 liquidity, +5 CUSUM, +5 network health, +5 exchange flow, +6 seasonality, +5 realized measures, +2 FOMC, +2 news sentiment, +12 LLM signals, +3 eSSVI, +4 logit diffusion, +6 cross-domain econ, +6 KOL signals), ChronosLite/TFT/PatchTST/Mamba/iTransformer/KAN/WaveNet/BayesianExpert ensemble members (up to 12 DirichletStacker experts, all with trainers), trainer (4 target modes: outcome/edge_residual/edge_class/cost_aware, --consensus/--nan-filter flags), backtest, cross-exchange matching, Polymarket scanner/parser, options-implied calculator (4 methods: vertical spread, z-score, touch, BAW American), SVI+eSSVI vol surface, BAW American pricer, MAE pretrainer, contract lifecycle, settlement risk model, variance ratio test, LOB features, EmbeddingSimilarity (TF-IDF+transformer contract matching), FinancialPatternRetriever (PCA-reduced pattern retrieval for time series), LLM signals (ClaudeNewsAnalyzer, NarrativeRegimeDetector, LLMSignalCache, ClaudeContractParser), DeepHedgeTrainer (Heston sim, CVaR loss, NN weight export), HARModel (HAR-QLIKE realized vol forecasting), DiffusionModel+trainer (denoising diffusion probabilistic forecasting), FinCastExpert (multi-horizon temporal fusion forecasting), GNNModel+trainer (graph neural network for cross-asset dependency), RAGAssistant+RAGRetriever (retrieval-augmented generation for market research), ChartVisionAnalyzer (CNN-based chart pattern recognition), OnChainLLMAnalyzer (LLM-powered on-chain flow analysis), PolymarketWalletMonitor (leaderboard tracking, position diffing, convergence detection, IPC writer for copy trader) |
| `src/sibyl/domains/crypto/data/` | OHLCV, derivatives/IV/macro/fear-greed/on-chain/DeFi/sentiment/CoinMetrics/CryptoQuant/news-sentiment fetchers, dollar/volume/tick-imbalance bar aggregators, parquet store, price service |
| `src/sibyl/domains/economics/` | Economics plugin, rule-based + Bayesian hybrid model (50/50 blend), 65-feature extractor (32 trainable + 25 runtime, +3 FMP macro, +4 equity-derived, +8 KOL-thesis stress), 22 FRED series, 6 data fetchers (nowcast w/ FRED fallback, fedwatch w/ Kalshi fallback, consensus, fed_statement, FRED, market scanner), distribution model (CDF bracket pricing), online Bayes regime updating via SettlementBus, per-indicator expert routing, 10 contract prefixes (7 original + KXFEDDECISION/KXFEDCOMBO/KXLCPIMAXYOY), EconomicsBacktester (historical FOMC/CPI event replay, Brier/calibration/PnL), FOMCRoBERTaAnalyzer (transformer+keyword sentiment), v1 Bayesian (17 features, Rhat 1.003) + v2 distributional (15 features, constant sigma, Rhat 1.008) + v3 (improved MCMC + per-indicator CPI K=1 model, 6 features) |
| `src/sibyl/domains/mlb/` | MLB plugin, XGBoost (win/spread/total), 12 sub-extractors (~151 features incl. rolling/Glicko-2/weather/platoon), 8 DB tables (+ game-level boxscores), API/Statcast, market scanner, live weather fetch |
| `src/sibyl/domains/nhl/` | NHL plugin, XGBoost (win/puck_line/total), 7 sub-extractors (~80+ features), 5 DB tables, NHL API, market scanner + `futures/` (NHLFuturesModel + PlayoffSimulator: 16-team bracket MC, Cup/conference/division predictions via Elo from nhl_games + bracket from nhl_standings, Kalshi-code normalizer TBL→TB/LAK→LA/NJD→NJ/SJS→SJ) |
| `src/sibyl/domains/weather/` | Weather plugin, XGBoost+bias-corrected GFS model (42 features, 4-season bias, logistic snow gate, PAVA monotonicity), Open-Meteo + NWS + GFS Ensemble (31-member) fetchers, per-city bias correction, learned precip sigma, horizon scaling, staleness detection, BayesianExpert (conjugate normal-normal updating), 6 weather strategies (CycleSniper, HRRROverride, PairTrader, TailHarvester, PrecipTiming, WeatherMM), ForecastExWeatherScanner (IBKR FX- prefix discovery) |
| `src/sibyl/domains/equities/` | Equities plugin, LightGBM LambdaRank cross-sectional value ranker (252d horizon, 97 features from 496 declared, IC=0.139), Claude LLM analyst, 434 features (technical + fundamental + LLM + insider + macro + cross-domain + SOTA value: intangible-adjusted BM, QMJ composite, ROIC-WACC persistence, accrual quality, SUE, CAP fade rate, Kelly sizing), Polygon/FMP/Finnhub/SEC EDGAR data fetchers, FactorReturnFetcher (Kenneth French FF5+Mom, ETF fallback), universe screening (445 S&P 500 + 15 ADR large-cap tickers, 11 GICS sectors), ValuePortfolioBuilder (conviction weighting, regime exposure, quality filter, sector cap, tax-loss harvesting, anti-bias guardrails), EquityBacktester (walk-forward, VTI benchmark, conviction/regime modes), v8 alpha levers (target residualization, rank normalization, meta-features, options NaN threshold, PBO gate, regime-conditional IC), MoatScorer (competitive advantage quantification), SupplyChainAnalyzer, EquitiesBayesianExpert, OptionsSignalGenerator, CausalRegimeAllocator, DLFactorAlphaModel, FirmCharacteristicsCalculator (94-char Gu-Kelly-Xiu), ConditionalAutoencoder, ActiveExtensionBuilder (130/30), EquitiesTFTModel, BayesianPortfolioOptimizer, SDFSpilloverAnalyzer, FactorTimingModel (macro-regime style rotation), IVSkewAnalyzer, OwnershipSignalGenerator (insider+institutional flow), EquityFinnhubNewsFetcher (keyword sentiment), EarningsSeasonIntensity (calendar-based regime) |
| `src/sibyl/domains/shared/` | FOMC/CPI calendar, FOMCMinutesAnalyzer (keyword hawkish/dovish scoring), Glicko-2 ratings, Becker loader, CPCVSplitter, target permutation test, TailGAN (WGAN-GP stress scenarios), VAEAugmentor (β-VAE tail-focused synthetic data), LogitDiffusionCalibrator (jump-diffusion pricing for prediction markets), MacroDataProvider (shared FRED parquet reader, TTL-cached), CrossDomainSignalProvider (inter-domain signal sharing: econ↔equities), FMPMacroFetcher (sector perf, treasury, risk premium), JaccardDedup (rolling headline deduplication), TextBaselineExpert (TF-IDF k-NN outcome prior), GNNMatchupModel (graph attention for cross-asset/team networks), LSTMSportsModel (LSTM sequence prediction for sports momentum), PointProcessRankingModel (Hawkes process team ranking), NetworkRankingModel (PageRank team ranking), TimeSeriesImputer (adaptive financial data imputation) |
| `src/sibyl/models/` | Model registry (JSON or PG backend via `SIBYL_REGISTRY_BACKEND`, lifecycle, CLI) |
| `src/sibyl/cli/` | Typer CLI split into 15 sub-modules (trading, training, copy_cli, ingest_cli, equities_cli, markets_cli, backtest_cli, research_cli, supervisor_cli, models_cli, architect_cli, fetch_data_cli, config_cli, monitor_cli, logs_cli) + coordinator `__init__.py`. Commands: `sibyl run/train/model/research/scan/calibrate/logs/monitor/dashboard/allocate/copy/kol/rank/report-equities/freshness/backtest/walk-forward/reconcile` |
| `src/sibyl/research/` | Research registry (408 items, 22 categories, JSON or PG backend, CLI with --phase filter), ResearchScout (35 sources: arxiv/reddit/web/github/hackernews/twitter), digest pipeline, ResearchQueue (PG ticket queue, 6 kinds: AUDIT/HYPOTHESIS/TOURNAMENT_RUN/EXPLAIN/SENTIMENT_LABEL/ADVERSARIAL_VALIDATION), EquityTournament (challenger spec management + DSR + leaderboard), score_round_for_challenger (walk-forward IC: ValueScorer × forward returns × Spearman), digest_renderer (Telegram-ready Markdown summary) |
| `src/sibyl/serving/` | gRPC model serving: server (load/predict/health endpoints), client (async inference), manifest (model artifact packaging), model_loader (dynamic model loading), proto definitions |
| `src/sibyl/config/` | TOML config loader, schema (TraderConfig, MonitorConfig, PPOTunerConfig, AllocationConfig) |
| `src/sibyl/supervisor/` | Autonomous paper trading oversight: Watcher (5-min scan, settlement replay, refit queue), Retrainer (subprocess train → validate → deploy), Analyst (daily Claude Haiku diagnosis + meta-learning), InterventionTracker |
| `src/sibyl/agents/` | Trading validator, portfolio monitor, execution auditor |
| `src/sibyl/integrations/` | Optional: MLflow, DuckDB analytics, Prefect workflows |
| `src/sibyl/backtesting/` | MultiDomainBacktester (portfolio-level cross-domain backtesting, Kelly simulation, diversification ratio), WalkForwardLiveBacktester (production-code replay: same Strategy/Risk/Executor/PnL as live, PaperMarketClient with historical price injection), FestinaICBacktest (composite-level Rank IC backtest, per-run cohort metrics + IC IR aggregation, persists to festina_composite_stats) |
| `src/sibyl/trading/festina/` | Festina operating-mode subpackage (ADR-002): ConvictionComposite + FestinaConfig (weighted source blender, decay, missing-source policy), FestinaSourcePerformanceTracker + autofit_weights (Bayesian-shrinkage IR-weighted refit with min-periods ramp), excess_forward_return + iter_observations (T+90d backfill with trading-day snap), ConvictionAllocator (long-only convex QP via SLSQP with sector caps + cardinality preprocessing + L1-smoothed turnover), plan_orders + OrderIntent (pure executor planner: verdict-aware EXIT/TRIM/HOLD diff, reduce-only sells, sells-before-buys, idempotency keys), FestinaRunRepository + FestinaShadowPortfolio + composite_stats/source_stats persistence, rank_correlation/average_ranks pure-Python stats. Closes signals→composite→gate→allocator→broker loop. |
| `src/sibyl/chat_ops/` | OpenClaw × Telegram approval substrate: ChatActions (PG-backed action queue with HALT/GATE/TRADE/PROMOTE/DEPRECATE kinds × pending/confirmed/denied/expired/consumed lifecycle, atomic SQL guard, optional event_hook for live fan-out), ChatActionsListener (PG LISTEN/NOTIFY thread that forwards cross-process state changes to the portal's LiveEventBus via migration 010 trigger). Wired into the portal at /api/portal/chatops/* (9 endpoints: actions/intake/scrapers/scrapes/digests/routine-log/lessons + resolve/run/promote mutations) and the Bloomberg-density chatops.html page (5-pane layout incl. Auto-actions, /ws/live live updates, 30s polling fallback). |
| `src/sibyl/learning/lessons.py` + `anomaly_router.py` + `anomaly_to_ticket.py` | Self-improving flywheel: AnomalyToTicketSubscriber (PgEventBus subscriber that turns settlement losses / drift / flash crash / alpha decay / regime change into research_queue tickets via the pure anomaly_router; 24h dedup + 50/day rate cap; emits 'anomaly' lesson rows). LessonsStore (cross-side knowledge store, migration 011): 7 kinds × source-tagged rows × superseded_by chain. Both Mac sessions (mac:claude-code via Stop hook → POST /api/portal/lessons) and gmk routines (gmk:NN-routine via _lib_lessons.sh helper) write here; sibyl_lessons() MCP tool reads. Weekly synthesizer (`scripts/weekly_lessons_synthesis.py` Sun 12:00 UTC) → kind=synthesis lesson + auto-enqueued HYPOTHESIS tickets, closing the loop end-to-end. |
| `src/sibyl/db.py` | Shared PostgreSQL connection pool (SibylDatabase, ThreadedConnectionPool, retry logic, module-level singleton) |
| `src/sibyl/cache.py` | TTLCache (monotonic-clock, lazy eviction) |
| `src/sibyl/log_config.py` | Centralized structlog config, log_timing() context manager |
| `deploy/` | 41 systemd units (31 services + 10 timers), post-receive hook, 3 bootstraps, PG tuning. Local dev: `sibyl-dashboard.service` (systemd user unit, port 8271) |

## Key ABCs & Hierarchies

> Full class catalog with descriptions: `docs/KEY_CLASSES.md`

- `TradingStrategy` → DirectionalStrategy, MarketMaker, HybridStrategy, ArbitrageStrategy, StatArbStrategy, CrossExchangeArbStrategy, LongshotFaderStrategy, MeanReversionStrategy, IntraMarketMicroArbStrategy, VRPHarvestStrategy
- `MarketClient` → KalshiClient, PolymarketClient, AlpacaClient, KrakenClient, IBKRClient, PublicClient, PaperMarketClient
- `DomainPlugin` → NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- `PredictionModel` → NFLPredictionModel (XGBoost), NFLFuturesModel (Elo+MC), CryptoPredictionModel (XGBoost+BetaCal, stacker disabled, BS fallback disabled), EconomicsPredictionModel (rule-based+Bayesian), MLBPredictionModel (XGBoost), NHLPredictionModel (XGBoost), WeatherPredictionModel (GFS+CDF), EquitiesPredictionModel (XGBoost+Claude)
- `ContractParser` — maps contract IDs to domains (NFL/crypto/economics/MLB/NHL/weather patterns + Polymarket token IDs)
- `RiskManager.check_signal()` — 6-layer hierarchy: KillSwitch (vol-scaled, velocity trigger) → PositionLimits → LiquidityGate → FeatureHealth → CVaRGate → DriftGate
- `PredictionQualityGate.check()` — pre-signal quality chokepoint: data freshness, feature completeness, dead zone, expert health
- `LiveTrader.run()` — main async orchestration loop (systemd watchdog, SIGTERM/SIGUSR1)
- `SettlementBus` — pub/sub for settlement events → online learning subscribers
- `PgEventBus` — PG-backed SettlementBus wrapper: persistence in `sibyl_events`, cross-process delivery via LISTEN/NOTIFY, startup replay, cross-domain signal cache
- `BayesianExpert` — R/Stan posterior → Python prior integration base class; domain experts: EconomicsBayesianExpert (regime-switching Stan), WeatherBayesianExpert (conjugate normal-normal), EquitiesBayesianExpert (sector-regime Stan), NFLBayesianExpert, CryptoBayesianExpert, MLBBayesianExpert, NHLBayesianExpert

## Prices

All monetary values in **cents** (1-99 = 1-99% implied probability). No floats for money.

## Test Commands

```bash
# Unit tests only (default — integration excluded via addopts)
uv run pytest tests/ -q

# All tests (unit + integration, requires devdb01)
uv run pytest tests/ -o "addopts=" -q

# Integration tests only
uv run pytest -m integration -v

# Specific module
uv run pytest tests/unit/risk/ -o "addopts=" -q
uv run pytest tests/unit/trading/ -o "addopts=" -q
```

## Exchange Auth

### Kalshi
Environment variables: `KALSHI_KEY_ID`, `KALSHI_PRIVATE_KEY` (PEM inline or file path)
Auth: RSA-PSS signing via `KalshiAuth.from_env()`

### Polymarket
Environment variables: `POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`, `POLYMARKET_PASSPHRASE`, `POLYMARKET_ADDRESS`
Auth: HMAC-SHA256 (base64url-encoded secret)
**Status**: Global CLOB API integration complete but US access requires separate regulated platform (polymarket.us). User on waitlist.

### Kraken
Environment variables: `KRAKEN_API_KEY`, `KRAKEN_API_SECRET`
Auth: HMAC-SHA512 nonce-based signing via `KrakenAuth.from_env()`

### IBKR (Interactive Brokers)
Connection: Socket to IB Gateway (localhost:4001 live, 4002 paper). No env vars — Gateway handles auth after manual login.
Environment variables (optional): `IBKR_HOST`, `IBKR_PORT`, `IBKR_CLIENT_ID`, `IBKR_PAPER`, `IBKR_MONITOR_CLIENT_ID`, `IBKR_MONITOR_INTERVAL_S`
Products: Equities (SMART routing), CME futures (micro BTC/ETH), ForecastEx prediction markets (BUY-only, 3.83% APY)
Dependency: `ib_async` (optional extra: `pip install sibyl[ibkr]`)

**Production deploy on gmk** (see `MEMORY.md` for the full saga):
- Bare-metal IB Gateway 10.45 + IBC 3.23.0 under `~/.config/systemd/user/ibgateway.service`. Headless via Xvfb :99 — no Sway/X11 session needed at boot. Linger=yes makes the user manager start at boot, `WantedBy=default.target` fires the unit. ExecStart wraps `gatewaystart.sh -inline`.
- Connectivity probe at `~/.config/systemd/user/sibyl-ibkr-connectivity.service` runs `python -m sibyl.monitoring.ibkr_connectivity` every 60s, writes JSON snapshot to `/tmp/sibyl-ibkr-connectivity.json`, alerts via webhook on YELLOW (≥3 fails) / RED (≥10 fails) transitions.
- Smoke test: `uv run python scripts/test_ibkr_connection.py` for one-shot 5-stage validation.
- **Gotchas worth re-reading before touching**: paper-account password ≠ live password (separate IBKR auth backend); use `gatewaystart.sh` not `twsstart.sh`; pass `-inline` for systemd; do not retry paper logins more than 3-4 times (locks the live parent).

### Public.com
Environment variables: `PUBLIC_API_SECRET`, `PUBLIC_ACCOUNT_ID`
Auth: Bearer token via official SDK (`publicdotcom-py`), auto-refresh with 5-min buffer
Products: Equities, options (single + multi-leg), crypto, ETFs, bonds — commission-free
Dependency: `publicdotcom-py` (installed)

## Domain Plugin Development

Seven domains implemented (NFL, crypto, economics, MLB, NHL, weather, equities). To add another domain (e.g., politics):

1. Create `src/sibyl/domains/politics/`
2. Implement `PoliticsDomainPlugin(DomainPlugin)` in `plugin.py`
3. Implement `PoliticsContractParser(ContractParser)` in `parser.py`
4. Implement `PoliticsPredictionModel(PredictionModel)` in `model.py`
5. Register in `__init__.py`
6. Add `elif domain == "politics"` in `cli/factory.py:create_domain_plugin()`
7. Add tests in `tests/unit/domains/politics/`

Reference implementations: crypto (ML model), economics (rule-based), MLB/NHL (full sports pipeline with DB + features + trainer).

## Kalshi Betting — Correlated-Bet Trap

**CRITICAL:** Kalshi binary markets (NFL, NHL, MLB, NBA, NCAA) list each contest as TWO contracts, one per team. `NO on Team A` is mathematically identical to `YES on Team B` — they always settle the same. Taking both doubles exposure, doesn't diversify.

Before recommending Kalshi bets, dedupe by event_ticker (strip the trailing `-TEAM` suffix). See `.claude/rules/kalshi-betting.md` for detection pattern. Paper trader market scanners currently emit both sides — a known bug in `src/sibyl/domains/{nhl,mlb,nfl}/market_scanner.py`.

## Git Commit Style

Simple commit messages. NEVER add Co-Authored-By or AI attribution headers.

## Dependencies

Core: httpx, websockets, cryptography, typer, rich, tomli, river, structlog, typing-extensions
ML/Data: xgboost, pandas, numpy, scikit-learn, pyarrow, yfinance
Deep Learning: torch (ROCm 6.4 — `pyproject.toml` uses `pytorch-rocm` index). 7 DL modules auto-detect GPU via `_get_device()`. XGBoost GPU does NOT work on AMD/ROCm — silently falls back to CPU.
Optional: anthropic, prefect, duckdb, mlflow (install separately, conflicts w/ pyarrow>=23), pybaseball, fastapi+uvicorn (dashboard extra), ib_async (IBKR extra)
Dev: pytest, ruff, mypy

## Data Ingestion

### R Scripts (`src/sibyl/domains/nfl/ingestion/`)

| Script | Tables | Source |
|--------|--------|--------|
| `ingest_pbp.R` | games, plays | nflreadr play-by-play |
| `ingest_current_season.R` | games | nflreadr schedules |
| `ingest_tracking.R` | nextgen_passing/rushing/receiving | nflreadr NextGen Stats |
| `ingest_injuries.R` | injuries, team_injury_load | nflreadr injuries |
| `ingest_coaching.R` | coaching_staff (HC) | nflreadr |
| `ingest_qbr.R` | espn_qbr | nflreadr |
| `ingest_bulk.R` | rosters_weekly, snap_counts, pfr_passing, pfr_defense, combine, depth_charts, ftn_charting, participation | nflreadr bulk |

### Database Notes

- PostgreSQL runs as Docker container `sibyl-db-1` (TimescaleDB `latest-pg16`) on localhost:**5433**. Start with `docker compose up -d db` from repo root (Docker daemon must be running). Connection settings live in `.env` (`DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD`). `sibyl db status` shows the configured connection + current alembic revision; `sibyl db migrate` applies migrations to head.
- `rosters_weekly` is the storage table; `rosters` is a VIEW aliasing `gsis_id` → `player_id`
- nflfastR writes R `logical` → PostgreSQL `boolean` (not int) — UNION queries must match types
- All R scripts use delete-season-then-insert pattern for idempotent loads
- **System tables** (migration 003): `model_registry`, `research_registry`, `paper_trading_state` (+ positions/pnl_history/tracked_orders), `allocation_state`, `sibyl_events` — shared pool via `src/sibyl/db.py` (max 5 connections)
- Backend selection: `SIBYL_REGISTRY_BACKEND=pg` enables PG for model/research registries (default: `json`)
- `sibyl_events` has AFTER INSERT trigger for auto `pg_notify()` — powers PgEventBus cross-process delivery
- Migration: `uv run alembic upgrade head` then `uv run python scripts/migrate_json_to_pg.py`

## Stats

- 907 Python source files + 39 R + 4 SQL + 5 Stan + 199 OCaml (lib+test) + 221 deploy units (~123 services + 86 timers system-scope; 7 user-scope on gmk: paper-killswitch-reset / ingest-mlb / ingest-etfs / ingest-nfl / ownership-sweep / ibkr-connectivity / ibgateway), ~287K LOC src, ~288K LOC tests, 15 alembic migrations
- 18,883 unit tests + 391 integration tests collected (19,274 total), CI green
- Exchanges: Kalshi (live, $100), Polymarket (waitlist), Alpaca (paper), Kraken (new), IBKR/ForecastEx (new), Public.com (primary brokerage, SDK-wrapped)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- **Full codebase audit (2026-04-05 to 2026-04-10):** Claude+Gemini dual-model review of 152K LOC found 410 bugs (87 CRITICAL, 97 HIGH, 118 MEDIUM, 82 LOW). All 410 fixed across 46 commits. Audit findings in `data/audit_findings_*.md` (8 files).
- Trained models: NFL v3 (418 features, 61.8% acc, 0.661 AUC), **Crypto v16b PRODUCTION (53 features, 84.49% acc, 0.934 AUC, PBO 0.863, regularized)**, Economics Bayesian v3 (15 features, 6000 draws, Rhat 1.004, ESS 1757), **Equities v7 PRODUCTION (97 features, Rank IC=0.139, IC IR=1.056, hit rate 89.9%, LightGBM LambdaRank, 252d horizon, 497 feature pool)**, **Equities v8c SHADOW_PRODUCTION (102 features, IC=0.112, IC IR=1.106, hit=89.2%, mono=0.90, PBO=0.0 — flagged 2026-04-23 for 4-week shadow soak vs v7)**, MLB v1 PRODUCTION, NHL v1 PRODUCTION (+ NHLFuturesModel for Cup/conference/division via Elo + 10k MC playoff bracket from nhl_standings), Weather v2 PRODUCTION (bias-corrected GFS). All crypto v1-v15 deprecated, equities v1-v6 + v8/v8a deprecated, Economics Bayesian v1/v2 deprecated. 93 registered models: 6 production / 1 shadow_production / 35 experimental / 48 deprecated / 3 candidate (v9 retrain candidates auto-promoted on ratio≥1.05 vs v7; daily crypto retrains accumulate in experimental).
- Production hardening: PredictionQualityGate (wired), should_trade flag (fail-closed), DirichletStacker disabled, kill switch vol scaling + velocity trigger + config validation, settlement bus retry + lock contention fix, IPC staleness hardening, shadow mode, concentration limits, DataAccessor (equities point-in-time enforcement), scale factor caps in risk manager, group Kelly hard cap, circuit breakers at order gateway, heartbeat dead man's switch, model drift monitoring (Brier + accuracy), RBAC auth (fail-closed), webhook notifications (HTTPS-only), immutable audit trail (8 event types), daily reconciliation, async settlement, recession probability gating (Kelly halved >40%), regime-conditional covariance (state-weighted Σ), alpha orthogonalization (FF5+Mom factor neutralization), cost-aware rebalancing (Garleanu-Pedersen 2013)
- Production infra: 215 systemd units (209 system + 6 user-scope: full Festina stack festina-backfill/run/execute/uw-scoring/v7-bootstrap + sibyl-retrain-equities + sibyl-ingest-nhl + sibyl-ingest-mlb + sibyl-ingest-etfs + sibyl-fill-reconciler + sibyl-feature-autopilot + sibyl-ingest-crypto-daily + sibyl-data-freshness-alert + sibyl-paper-killswitch-reset). User-scope units installed via `scripts/sync_user_units.sh` after every `git pull` on gmk. Deploy hook, 3 bootstraps, RUNBOOK.md. NucBox `deploy.conf` references only `--extra prod` (single source of truth in pyproject.toml) — drift detector at `scripts/check-deploy-extras.sh`.
- Research registry: 408 items across 22 categories
- Research scout: 35 configured sources in `configs/research_sources.toml`, 6 types (arxiv, reddit, web, github, hackernews, twitter), IDF-weighted dedup

> Full session-by-session changelog: `docs/SESSION_LOG.md`

## OCaml Sibyl-DX (Derivatives Engine)

Located in `ocaml/` — runs alongside Python via file-based IPC (`/tmp/sibyl-dx/`).

- **OCaml handles**: Pricing (BS, SVI, SABR, Heston, Rough Heston), Greeks, delta hedge, deep hedger (NN policy), vol arb, market maker (Avellaneda-Stoikov), execution (Almgren-Chriss/TWAP/VWAP)
- **Python handles**: ML signals, domain logic, model training, deep hedge training (CVaR loss)
- **Stats**: 87 lib files, 82 test files, ~1131 tests across 82 suites
- **Risk hierarchy**: Kill Switch → VPIN → LiquidityGate → Greeks Risk → Position Limits → DataQualityGate → CVaRGate → MarginGate → Execute
- **Production readiness**: Graceful shutdown (cancel orders → flatten → checkpoint → halt IPC → log), preflight connectivity checks, margin utilization gate, partial fill handling
- **Strategies**: delta hedge, deep hedger (Bühler et al. 2019, NN policy + analytical fallback), vol arb (SVI/SABR/Heston/Rough Heston), market maker (Avellaneda-Stoikov), edge harvester (IPC-fed contract edges), arb executor (cross-exchange Kalshi↔Polymarket), copy trader (Polymarket wallet mimicry via IPC leader signals)
- **Exchange**: Deribit REST+WS+HMAC, Alpaca REST (OCC options + equity, paper/live), Kalshi REST (RSA-PSS auth), Polymarket CLOB REST (HMAC-SHA256 auth), Paper, Backtest (timeline-based)
- **Edge pipeline**: Python `edge_scanner_service.py --arb` writes edges+arbs to IPC → OCaml reads, filters, executes
- **Regime**: Two-axis regime state (direction from Python HMM via IPC × volatility from native rolling percentile), 3×3 multiplier adapter, IPC-primary with native fallback
- **Flash crash**: Composite CUSUM+VPIN+spread blow-out detector, auto-trips kill switch with 600s cooldown
- **Build**: `cd ocaml && eval $(opam env) && dune build && dune test`

## Local Development Services

The Ops Dashboard runs as a systemd user service on the dev machine:

| Service | Unit | Port | Status |
|---------|------|------|--------|
| Ops Dashboard | `~/.config/systemd/user/sibyl-dashboard.service` | 8271 | `systemctl --user status sibyl-dashboard` |

```bash
# Management
systemctl --user start sibyl-dashboard     # Start
systemctl --user stop sibyl-dashboard      # Stop
systemctl --user restart sibyl-dashboard   # Restart after code changes
journalctl --user -u sibyl-dashboard -f    # Tail logs

# Enabled at login (WantedBy=default.target)
# Auto-restarts on failure (RestartSec=5)
# Runs: uvicorn sibyl.monitoring.ops_dashboard:_bg_app_factory --factory --host 127.0.0.1 --port 8271
```

## Subagent Patterns

**Two-phase pattern for cross-domain changes**: (1) parallel worktree agents create new files (modules, tests, R scripts); (2) sequential edits in main workspace for shared files (model.py, `__init__.py`, CLI). Worktree-isolated edits to existing files don't propagate back — only new files persist.

**Parallelize**: new files per domain, domain test suites (crypto/nfl/nhl/mlb/learning/trading are independent), R script creation, doc updates across 20+ READMEs.
**Don't parallelize**: edits to shared files — do those sequentially in main.

**Agent types**: `general-purpose`+worktree for new domain module+tests; `Explore` for codebase search; `Plan` for architecture; `code-reviewer` post-batch.

**Safety protocol** — three hooks prevent work loss:
1. `claude-worktree-guard` (WorktreeRemove): auto-commits dirty worktrees before removal.
2. `claude-subagent-checkpoint` (SubagentStop): logs agent id/type/summary to `~/.claude/plans/agent-progress.log` (survives compaction).
3. `claude-progress-writer` (PostToolUse on Bash): logs every `git commit` to the same log.

**Agent discipline** before returning from a worktree: `git add -A && git commit -m "..."`, `git push origin HEAD`, include branch+commit hash in result. After compaction, read `~/.claude/plans/agent-progress.log` to recover.

## Documentation Sync

When making code changes, keep these in sync:
- `MEMORY.md` "Active Context" section — update EVERY session end (what was done, commit, next steps)
- This `CLAUDE.md` — module map, key ABCs, exchange auth, dependencies, stats
- `docs/KEY_CLASSES.md` — full class catalog with descriptions
- `docs/SESSION_LOG.md` — implementation history and per-session changelog
- `~/.claude/projects/-home-dro-rice-sibyl/memory/MEMORY.md` — Sibyl status, test counts, key patterns
- Serena MCP memories — project_overview, task_completion_checklist, suggested_commands
- `README.md` — CLI commands, architecture description, usage examples
- `research/README.md` — research registry summary — sync against `research/categories/*.json`
- `models/README.md` — model registry summary — sync against `models/registry.json`
- Directory READMEs (20 files) — component tables, architecture diagrams, thresholds:
  - Infrastructure: `deploy/`, `configs/`, `tests/`, `scripts/`, `docs/`
  - Core systems: `src/sibyl/risk/`, `learning/`, `trading/`, `execution/`, `monitoring/`
  - Domains: `src/sibyl/domains/` (base), `nfl/`, `crypto/`, `mlb/`, `nhl/`, `weather/`, `economics/`, `shared/`
  - Exchange: `src/sibyl/markets/`, `src/sibyl/exchanges/`

A `Stop` hook automatically reminds you to check at session end. Run `/sync` for a thorough manual audit.
