# Sibyl — Project Overview

## Purpose
Sibyl is a **domain-agnostic prediction market trading system**. It supports any binary contract market (NFL, crypto, politics, weather) through a domain plugin architecture. Currently targets Kalshi and Polymarket.

## Architecture
```
Pipeline: MarketData → Strategy → RiskManager → TradeExecutor → Exchange
                                                      ↓
                                    PnLTracker ← DrawdownMonitor
                                         ↓
                                  TradeLogger + AlertManager
```

### Domain Plugin System
- `DomainPlugin` ABC → `PredictionModel` + `ContractParser`
- Contracts routed via `ContractParser.can_handle()`
- Six domains: NFL (`domains/nfl/`), Crypto (`domains/crypto/`), Economics (`domains/economics/`), MLB (`domains/mlb/`), NHL (`domains/nhl/`), Weather (`domains/weather/`)

### Exchange Abstraction
- `markets/` — ABCs (MarketClient, Order, Position)
- `exchanges/kalshi/` — Kalshi (RSA-PSS auth, REST client, schemas, websocket)
- `exchanges/polymarket/` — Polymarket (HMAC-SHA256 auth, CLOB client, schemas, websocket)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

### Polymarket Status (Feb 2026)
- **Global platform** (polymarket.com): CLOB API, self-custody wallets, USDC.e on Polygon
  - Full integration built: auth, client, schemas, websocket, scanner, cross-exchange matching
  - 3 client bugs fixed: balance endpoint (→ /balance-allowance on CLOB), positions param (address→user), fills param (address→user)
  - `sibyl compare` CLI works (Gamma API is public, no auth needed)
- **US platform** (polymarket.us): CFTC-regulated, FCM intermediaries, bank/card deposits, KYC
  - Different infrastructure — NOT compatible with CLOB API integration
  - Invite-only / waitlist access (Feb 2026)
  - User is on waitlist — codes COVERS/TWITTER may skip it
- **Hot wallet**: 0xEC9BB22936aA06c4f9a9332Dc671023F929D4Eda (EMPTY — funds returned to Ledger)
  - Private key: ~/.config/sibyl/polymarket_wallet.key
  - API creds in .env (POLYMARKET_API_KEY/SECRET/PASSPHRASE/ADDRESS)
  - Creds are for global CLOB API — may not work on US platform
- **When US access granted**: investigate if US platform has API access or if it's web-only
  - May need new auth flow, deposit method, and possibly different client implementation
  - Existing PolymarketClient + scanner + compare CLI still valid for global platform

## Key Design Decisions
- **Prices in cents**: 1-99¢ = 1-99% implied probability, all P&L in integer cents
- **No scipy**: Uses `math.erfc` for normal CDF
- **PEP 517 src layout**: `src/sibyl/` prevents accidental local imports
- **6 core deps only**: httpx, websockets, cryptography, typer, rich, tomli
- **TOML config**: Cascade: `/etc/sibyl/config.toml` → `~/.config/sibyl/` → `./sibyl.toml` → explicit path → `SIBYL_CONFIG` env var
- **systemd ready**: LiveTrader has sd_notify watchdog, SIGTERM/SIGUSR1 signal handlers
- **DB creds from .env**: `_load_dotenv()` reads project-root `.env` file, env vars override

## Module Map
| Module | Purpose |
|--------|---------|
| `src/sibyl/markets/` | MarketClient ABC, Order, Position, OrderBook, paper client |
| `src/sibyl/trading/` | Strategies (directional, market maker, hybrid, arbitrage, stat arb, cross-exchange arb, longshot fader, microarb, mean reversion), SignalEnsembleStrategy (multi-strategy voting), ThompsonStrategySelector, ContextualStrategySelector (LinUCB), BlackLittermanAllocator, PPOStrategyTuner (RL parameter tuning) |
| `src/sibyl/risk/` | Kill switch, drawdown, position limits, feature health, liquidity gate, CVaR tail risk gate (EVT-GPD + dynamic POT), drift gate, risk manager, VPIN gate (opt-in Layer 2.5), ExpiryGammaScaler, DrawdownPredictor |
| `src/sibyl/execution/` | Trade executor (+ CostModel/DynamicCostModel/PropagatorCostModel slippage/fees + maker positioning + stale order sweep), live trader, dual exchange executor, arb orchestrator, PropagatorModel (Bouchaud transient impact), KyleLambda (rolling OLS price impact), AlmgrenChrissScheduler (optimal execution), reconciliation, price feed, microprice estimator |
| `src/sibyl/monitoring/` | PnL tracker, trade logger (signal metadata, settlement events, trace_id injection, log_benchmark), alert manager, calibration, performance report, LogQueryEngine (DuckDB JSONL querying), PaperMonitorEngine (autonomous monitor), ConfigAdjuster (JSON override sidecar), FeaturePSIMonitor (per-feature PSI drift), SHAPMonitor (SHAP drift KS test), AdverseSelectionAnalyzer, AlphaDecayAnalyzer, ImplementationShortfallTracker (Perold/Bacidore) |
| `src/sibyl/cache.py` | TTLCache: generic monotonic-clock in-process TTL cache (lazy eviction, not thread-safe) |
| `src/sibyl/log_config.py` | Centralized structlog config: configure_logging() + log_timing(), ProcessorFormatter wraps all 145+ stdlib loggers |
| `src/sibyl/agents/` | Trading validator, portfolio monitor, execution auditor |
| `src/sibyl/exchanges/kalshi/` | Kalshi auth, client, schemas, websocket |
| `src/sibyl/exchanges/polymarket/` | Polymarket auth, CLOB client, schemas, websocket |
| `src/sibyl/domains/` | Domain plugin ABCs and registry |
| `src/sibyl/domains/nfl/` | NFL domain plugin (features, model, parser, ingestion, trainer) |
| `src/sibyl/domains/nfl/futures/` | Futures model: Elo ratings, Monte Carlo simulator, NFLFuturesModel |
| `src/sibyl/domains/nfl/market_scanner.py` | Kalshi NFL market discovery (scans 7 series tickers) |
| `src/sibyl/domains/nfl/backtest.py` | Walk-forward backtesting with Kelly ROI and calibration |
| `src/sibyl/domains/crypto/` | Crypto domain: plugin, parser, BS+ML models, features, trainer, backtest, contract generator |
| `src/sibyl/domains/crypto/data/` | Crypto data pipeline: OHLCV fetcher, derivatives/IV/macro fetchers, parquet store, price service |
| `src/sibyl/domains/crypto/features/` | ~97-feature extractor (88+4 liquidity+5 CUSUM): core 31 (momentum, volatility, volume, regime, calendar, microstructure) + 13 Tier 1 (VRP, event calendar, cross-asset, S/R, contrarian) + 12 supplementary (derivatives, IV, macro, Fear & Greed opt-in) + C1 alpha (on-chain MVRV, stablecoin supply, expanded FRED, funding term structure, liquidation cascade, FOMC) + C2 alpha (GEX/gamma, IV skew, options expiry, HMM regime) + entropy (Shannon/Renyi, 3 features) + liquidity (Amihud illiquidity + Roll spread, 4 features) |
| `src/sibyl/domains/economics/` | Economics domain: plugin, parser, rule-based model, 17-feature extractor, contract generator |
| `src/sibyl/domains/shared/` | Shared utilities: FOMC/CPI/JOBS/GDP calendar (used by crypto + economics), Glicko-2 rating system (sport-agnostic), target permutation feature test, EventCalendar + MacroSurpriseDetector, CPCVSplitter, TailGAN (WGAN-GP tail-risk augmentation) |
| `src/sibyl/config/` | TOML config loader, schema (incl. TraderConfig) |
| `src/sibyl/domains/mlb/` | MLB domain: plugin, parser, XGBoost model (win/spread/total), trainer, 6 sub-extractors (~80 features), DB (6 tables), API fetcher, Statcast, ingestion |
| `src/sibyl/domains/nhl/` | NHL domain: plugin, parser, XGBoost model (win/puck_line/total), trainer, 7 sub-extractors (~80+ features), DB (5 tables), NHL Stats API fetcher, ingestion |
| `src/sibyl/research/` | Research registry: per-category JSON files (138 items across 16 categories), CLI commands (--phase filter, categories subcommand) |
| `research/` | Research artifacts: index.json manifest + categories/*.json (16 per-category files), papers/ (12 topic notes), benchmarks/ (gitignored) |
| `src/sibyl/domains/weather/` | Weather domain: plugin, parser (KXHIGH/KXLOW/KXSNOW), GFS bias-corrected model, Open-Meteo + NWS fetchers, per-city bias correction |
| `src/sibyl/domains/crypto/options_implied.py` | Options-implied probability: vertical spread, Z-score, touch prob, weighted consensus |
| `src/sibyl/monitoring/calibration_audit.py` | Calibration audit: Brier decomposition, regime classification, ECE, `sibyl calibrate` CLI |
| `src/sibyl/cli/` | Typer CLI entry point, component factory, `sibyl markets` + `sibyl model` + `sibyl research` + `sibyl compare` + `sibyl arb` + `sibyl calibrate` + `sibyl logs` + `sibyl monitor` commands |
| `src/sibyl/monitoring/report.py` | Performance reporting: checkpoint + trade log → summary stats |
| `src/sibyl/models/` | Local model registry: JSON-backed catalog, lifecycle management (production/staging/deprecated/experimental) |
| `src/sibyl/integrations/` | Optional integrations: MLflow tracking, DuckDB analytics, Prefect workflows |
| `deploy/` | Production deploy: systemd units (13 total incl. paper-crypto service, monitor oneshot + timer), post-receive hook, bootstraps (full + crypto-only + Debian), PG tuning (25 files) |

## Database (NFL Domain)
- PostgreSQL on localhost:5544, database `devdb01`
- 19 tables + 1 view: games, plays, nextgen_*, espn_qbr, injuries, team_injury_load, coaching_staff, rosters_weekly (+rosters view), odds_history, semantic_news, snap_counts, pfr_passing, pfr_defense, combine, depth_charts, ftn_charting, participation, players, draft_picks, officials
- `rosters` is a VIEW aliasing `gsis_id` → `player_id` (for NextGen stats JOINs)
- nflfastR writes R `logical` → PostgreSQL `boolean` (not int)

## Crypto Domain
- Parquet-backed data store (BTC, ETH daily OHLCV from Binance US)
- **Training pipeline (session 26)**: Early stopping (`early_stopping_rounds=15` XGBoost param), feature importance pruning (`min_feature_importance` threshold on `feature_importances_`), temporal CV grid search (`_tune_hyperparams()` over max_depth/gamma/min_child_weight), F&G features opt-in only via `include_fear_greed=False` default (prevents noisy daily signal regression)
- CryptoPriceService provides rolling OHLCV cache for live/paper trading (interval-aware: 1h for paper, 1d default)
- `price_interval` TOML config wired in factory.py; cooldown scales with interval (1h→60s, 1d→300s)
- PaperPriceFeed derives contract prices from BS using real spot data
- Model: Black-Scholes baseline (live IV) + XGBoost ML (Crypto v6: 36 features, Platt calibration, 80.78% acc, 0.893 AUC, tuned depth=5/gamma=0.5/mcw=10)
- Spot price synced from plugin context → model (no hardcoded defaults in live use)
- Alpha data: derivatives (OKX/Bybit), implied vol (Deribit), macro (FRED API)
- Exit signals: strategy generates closing signals when edge reverses on held positions
- Contract auto-rotation: `generate_paper_contracts()` creates fresh tickers from spot prices (factory wires closure-based refresher)
- PnL checkpointing: JSON save/load for crash recovery (atomic write, saved on fill/shutdown/periodic)
- Zero-signal alerts: consecutive empty cycle counter with configurable warning threshold
- Shutdown: `stop()` cancels in-flight orders before task cancellation
- Position retention: checkpoint positions merged into contract list on restore + refresh (prevents orphaned positions)
- Auto-settlement: `_contract_settler` callback settles expired contracts at intrinsic value (side-aware, FIFO avg entry)

## Documentation Structure
- `CLAUDE.md` (10K chars) — condensed: module map, ABC hierarchies, operational info
- `docs/KEY_CLASSES.md` (14K chars) — full class catalog with descriptions (extracted from CLAUDE.md)
- `docs/SESSION_LOG.md` (8K chars) — implementation history and per-session changelog (extracted from CLAUDE.md)
- Directory READMEs (20 files) — component tables, architecture diagrams, thresholds

## Stats (Sessions 1-35 + B1-B10 + C1-C10 + D1-D9 + E1-E5 + F1-F4 + G1-G10 + H1-H8 + I1-I4 + J1-J2 + K1 + L1-L3)
- 271 source files (261 Python + 7 R + 3 SQL) + 26 deploy files (in deploy/)
- ~73K LOC src, ~77K LOC tests
- 5608 unit tests + 50 integration tests (all passing, 50 deselected)
- ruff: 0 errors
- 6 domains: NFL (19 tables + 1 view, XGBoost), Crypto (BS + diverse ensemble [XGB+LGB+CB] + Platt + Beta + DirichletStacker + MetaLabeler + HMM regime + options-implied 3rd expert + TabPFN + TFT + PatchTST + Mamba, parquet), Economics (rule-based, FRED), MLB (6 tables, XGBoost, ~80 features), NHL (5 tables, XGBoost, ~80+ features), Weather (bias-corrected GFS, normal CDF, Open-Meteo + NWS)
- Research registry: 138 ML enhancement items (78 implemented, 59 proposed, 1 superseded) across 16 per-category files, `sibyl research` CLI (--phase filter, categories subcommand)
- Trained models: NFL v3 (418 features, 61.8% win acc, 0.661 AUC), Crypto v6 (36 features, 80.78% acc, 0.893 AUC) — production; Crypto v7 (44 features, 76.7% acc, 0.890 AUC), Crypto v8 (50 features, 74.77% acc, 0.872 AUC, PBO 0.762), Crypto v9 (51 features, 77.47% acc, 0.879 AUC, PBO 0.800), Crypto v9_rmoe (51 features, 77.45% acc, 0.878 AUC, PBO 0.829) — experimental
- Correlation-aware Kelly sizing, FIFO mark-to-market P&L, signal immutability
- Production deploy infra: 14 systemd units, post-receive hook, bootstraps (full + crypto-only + Debian), PG tuning
- Crypto deploy: service decoupled from PG, config.paper-crypto.toml, bootstrap-crypto.sh (no PG/R/NFL)
- Console output: BUY YES/NO labels, fills/positions in header, contextual no-signal messages
- Production hardening: contract auto-rotation, PnL checkpointing, zero-signal alerts, shutdown order cancel
- 24/7 readiness: position retention on contract refresh, auto-settlement of expired contracts
- Observability (session 23): signal metadata in JSONL, settlement-outcome pairing, calibration analysis (ECE), per-asset/daily P&L, data freshness warnings
- **Integrations (session 26)**: `SibylMLflowTracker` in `integrations/mlflow_tracking.py` (experiment tracking, install mlflow separately — conflicts with pyarrow>=23), `DuckDBQueryEngine` in `integrations/duckdb_store.py` (parquet analytics with predicate pushdown, SQL LEAD() batch labels), Prefect flows in `integrations/prefect_flows.py` (3 flows: crypto-data, crypto-train, crypto-daily), optional deps: `sibyl[prefect]`, `sibyl[duckdb]`
- **Session 27**: DuckDB fast path wired into crypto trainer `_generate_samples()` (2-3x speedup), NFL trainer gains feature pruning + hyperparameter tuning (parity with crypto), monitoring modules (calibration_tracker, performance_dashboard) refactored for testability + 26 new tests, bootstrap/deploy configs updated to v5, crypto v5→v6 trained (v6: 80.78% acc, 0.893 AUC, 36 features after pruning 20/56, tuned mcw=10)
- **Session 28**: Local model registry
- **Session 29**: Fixed 9 mypy CI errors (no-any-return, call-overload, arg-type) across 5 files; deploy count 18→20 (Debian bootstrap + systemd service) (`src/sibyl/models/registry.py`) — JSON-backed catalog of all 6 models, CLI commands (`sibyl model list/show/compare/promote/scan`), auto-registration from training pipeline, +38 tests
- **Session 31**: Crypto v6 training — all 56 features including 3 new microstructure (IBS, return_skewness, sma_cross). 36 features survived pruning. Tuned: depth=5, gamma=0.5, mcw=10. v6 beats v5: AUC +0.0014, Brier -0.0009. v5 deprecated, all configs updated to v6.
- **Session 34**: Zero-trade bugfix — crypto paper trading bootstrap deadlock. Factory bootstrap error handling, refresher always created, PaperPriceFeed.refresh_assets() breaks empty-contract deadlock, signal chain logging in directional.py. +12 tests.
- **Session 35**: NHL domain (5th domain) — 18 source files, 17 test files, +490 tests. Parser (6 contract types: moneyline/puck_line/total/stanley_cup/conference/division), XGBoost model (win_prob/puck_line/total), 7 feature sub-extractors (~80+ features), DB (5 tables), NHL Stats API fetcher, trainer, factory+CLI wired.
- **Session 30**: Market expansion — 3 new crypto microstructure features (IBS, return_skewness, sma_cross → 56 total), new Economics domain (parser, rule-based model, 17-feature extractor, plugin, contract generator), shared calendar module refactored from crypto, FRED data wiring in factory, paper trading config, +76 tests
- **Session B1**: Online learning foundation — SettlementBus (pub/sub), BayesianCalibrationTracker (Beta posteriors per decile), CalibrationDriftDetector (ADWIN from River), DriftGate (risk layer), +92 tests
- **Session B2**: Refit triggers, PCA drift, Venn-ABERS, per-model tracker — PerModelTracker (per-domain metrics with Beta posteriors), BayesianRefitTrigger + EloRefitTrigger (NFL/NHL/MLB) + EconomicsRefitTrigger (per-indicator), VennAbersCalibrator (conformal prediction intervals via PAVA), PCADriftDetector (feature drift via SVD reconstruction error), NHLEloRatings + MLBEloRatings, live_trader domain fix, +150 tests
- **Session B3**: Wiring + Glicko-2 — PCA drift wired into FeatureHealthChecker (soft warning), SettlementBus + PerModelTracker + refit triggers + CalibrationDriftDetector + DriftGate wired into factory/LiveTrader, Venn-ABERS prediction intervals (prob_lower/prob_upper) surfaced in all 4 XGBoost domain models, Glicko-2 rating system (sport-agnostic, Glickman Algorithm 5.1) in domains/shared/glicko2.py, +85 tests
- **Session B4**: Kelly sizing pipeline — Brier-optimized model selection (4 trainers AUC→Brier), Stoikov microprice estimator (execution/microprice.py), KL-divergence bounded Kelly (_bounded_kelly), Baker-McHale shrinkage (_apply_shrinkage, _get_n_effective), Bayesian Kelly integration over Venn-ABERS intervals (_bayesian_kelly), NO-side interval flip, default_n_effective config, 5 research items implemented, +32 tests
- **Session B5**: Dirichlet stacking — DirichletStacker class (learning/dirichlet_stacker.py, responsibility-weighted ML+BS combination), CryptoBacktester extended with combined predictions, trainer fits stacker alongside Platt/Venn-ABERS (saves dirichlet_stacker.json), model loads stacker and combines ML+BS in predict_full() (model_type crypto_ml_stacked), factory subscribes stacker to settlement bus for online weight updates, validation script (scripts/validate_dirichlet.py), +51 tests
- **Session B6**: Data leakage fixes — 3-way val split (val_es/val_cal) in crypto/MLB/NHL trainers, NFL nested CV feature pruning + ES carve-out from penultimate season, known-limitation docstrings for season-cumulative stats, +4 tests
- **Session B6**: Data leakage fixes — Crypto/MLB/NHL trainers: 3-way val split (val_es 60% for early stopping, val_cal 40% for calibration). NFL trainer: nested CV feature pruning (_prune_features_cv, intersection of fold survivors), ES carved from penultimate training season (not val). MLB/NHL: known-limitation docstrings for season-cumulative stats. New metrics: n_val_es/n_val_cal (crypto/MLB/NHL), n_train_core/n_train_es (NFL). +4 tests
- **Session B7**: Calibration+ensemble+risk — BetaCalibrator (3-param, Kull et al. 2017) in all 5 domain trainers/models, 5-seed XGBoost ensemble (crypto+NFL) with epistemic uncertainty (ensemble_std feeds Baker-McHale shrinkage), LiquidityGate in risk pipeline (spread/depth checks, soft scaling), EWMACorrelationTracker (λ=0.94 BTC↔ETH) with Kelly sizing scaling when |corr|>0.85, +105 tests
- **Session B8**: CTO audit — 7 critical fixes: HybridStrategy bounded Kelly, PositionLimits net exposure, FeatureHealthChecker wired in all 5 domains (get_feature_groups()), NaN→native XGBoost handling, risk layer reorder (KillSwitch→PositionLimits→Liquidity→FeatureHealth→DriftGate), CostModel slippage+fees (KALSHI_COSTS/POLYMARKET_COSTS), NFL EPA temporal safety verified, +70 tests
- **Session B10**: Polymarket production readiness — cross-exchange contract matching (CanonicalContract, ContractMatcher with direction inversion), UnifiedContractRegistry, Polymarket Gamma API scanner, registry-backed Polymarket token parser, `sibyl compare` CLI, cross-exchange signal metadata, CostModel per exchange, credential validation, deploy configs, +105 tests
- **Session C1**: Crypto pipeline fixes + new alpha — 4-way val split (val_es/val_cal_prune/val_cal_calibrate), decay halflife 180→60d, Baker-McHale n_effective 250→2000, dynamic BS realized vol, Venn-ABERS width monitoring, on-chain fetcher (Blockchain.com), DeFi fetcher (DeFi Llama), expanded FRED (5→9), funding term structure, liquidation cascade, FOMC features. Feature count 56→67, +46 tests
- **Session C2**: Options/derivatives alpha + HMM regime — options_fetcher.py (Deribit GEX/gamma/max pain), options expiry features, IV skew features, HMMRegimeDetector (3-state bull/neutral/bear on returns+vol), feature count 67→~80, +54 tests
- **Session C3**: Meta-labeling + ensemble diversification — MetaLabeler (2nd-level XGBoost, 12 domain-agnostic meta-features, P(trade profitable)), BaseLearner wrapper (unified XGB/LGB/CB interface with .meta.json sidecar), diverse ensemble (seeds 42-43 XGB, 44 XGB-shallow, 45 LGB, 46 CB with optional dep fallback), _compute_meta_prob() domain-agnostic, pyproject crypto-ml extras (hmmlearn+lightgbm+catboost), +54 tests
- **Session C4**: Strategy-level improvements — favorite-longshot bias filter (longshots <15¢ require 2x edge, favorites >85¢ reduced to 0.6x), YES/NO asymmetry correction (YES <10¢ penalized 2.5x, NO >90¢ bonus 0.5x via _compute_effective_min_edge()), DynamicCostModel (order-book-aware slippage: half_spread + linear market impact, extends CostModel), ThompsonStrategySelector (multi-armed bandit with Beta posteriors, SettlementBus subscriber, save/load JSON), +69 tests
- **Session C5**: Feature selection + denoising — BorutaSHAPSelector (learning/boruta_shap.py: shadow feature permutation, SHAP importance or XGBoost gain fallback, confirmed/rejected/tentative classification, shap>=0.43 optional dep), SavitzkyGolayDenoiser (domains/crypto/features/denoising.py: S-G polynomial smoothing on 23 noisy time-series features during training, NaN-safe interpolation, auto-adjusting window), +42 tests
- **Session C6**: Execution alpha — maker positioning in DirectionalStrategy (passive BBO posting when spread >= threshold, Becker 2025 +2.24pp), stale order sweep in TradeExecutor (cancel-replace with progressive requoting, TrackedOrder extensions), CrossExchangeArbStrategy (Kalshi↔Polymarket arb detection, paired signals, leg fill tracking, per-exchange CostModel), lazy import via __getattr__ in trading/__init__.py, +50 tests
- **Session C7**: Dual-client orchestration — DualExchangeExecutor (signal routing by target_exchange metadata to Kalshi/Polymarket TradeExecutors), ArbOrchestrator (async scan→execute→monitor loop, parallel scanners, risk-gated submission, stale pair unwinding), create_arb_trader() factory function, `sibyl arb` CLI command, CrossExchangeArbStrategyConfig in config schema, 4 registry status corrections (thompson-strategy/boruta-shap/meta-labeling/glicko2→implemented), +39 tests
- **Session C8**: Strategy research implementation — CalibrationAuditor (Brier decomposition, regime classification, `sibyl calibrate` CLI), calibration regime gate in DirectionalStrategy, LongshotFaderStrategy (standalone bias fading, half-Kelly sizing), Weather domain (6th: GFS bias-corrected model, Open-Meteo + NWS fetchers, per-city BiasCorrector), OptionsImpliedCalculator (vertical spread + Z-score + touch probability, 3rd DirichletStacker expert), Becker dataset loader, +134 tests
- **Session C9**: Crash recovery + arb safety — KillSwitch/DrawdownMonitor snapshot/restore via PnL checkpoint (fixes peak equity reset on restart), abort_pair() cancels resting exchange orders + unwinds filled legs, atomic arb pair risk-check, pending orphan detection, settlement source metadata + basis risk haircut (2¢ default), MLB/NHL DB plugin wiring with graceful psycopg2 fallback, +77 tests
- **Session B9**: Registry audit + codebase fixes — 4 registry status corrections (adaptive-correlation/deep-ensemble/liquidity-scoring→implemented B7, drift-detection metadata), 4 new registry entries (dirichlet-stacking B5, feature-health-system B8, pca-drift-detection B3, per-model-tracker B2), MLB+NHL models wired to feature extractors (context-driven DataFrames, graceful fallback), backtest CLI extended to NFL, factory import logging.
- **Session C10**: Registry fix + research implementation — cross-exchange-arb status fix (implementing→implemented), SignalEnsembleStrategy (multi-strategy voting wrapper, confidence-weighted majority combination), TailRiskEstimator + CVaRGate (EVT-GPD tail risk as risk Layer 5, 6-layer hierarchy), ContextualStrategySelector (LinUCB contextual bandits extending Thompson, 7-dim context, Sherman-Morrison updates). Registry now 60 items (31 implemented, 29 proposed). +102 tests.
- **Session D1**: Production readiness audit — 9-component pipeline hardening (16 files, +1200/-98 lines): PnL cash arithmetic fix (matched>1 double-count), DualExchangeExecutor+SignalEnsemble asyncio.gather concurrency, checkpoint JSON validation, AlertManager 3-attempt webhook retry, TradeLogger health monitoring, DrawdownMonitor UTC normalization, DirectionalStrategy confidence None-check, LiveTrader bankroll-on-fill, ArbOrchestrator exchange-down detection, FIFO flip warning, RiskManager audit_mode, KillSwitch zero-equity guard, Reconciliation alert+timeout, LiquidityGate linear interpolation scaling, CVaRGate infinite-mean block. +38 tests.
- **Session D2**: P2 research registry — 5 items: CPCVSplitter (CPCV backtest, PBO, De Prado AFML Ch.12), SplitConformalPredictor+AdaptiveConformalPredictor (finite-sample coverage, online alpha), AutoencoderDriftDetector (pure-numpy autoencoder OOD, FeatureHealth integration), CatBoostMetaStacker (non-linear 8-feature meta-level expert combination, preferred over DirichletStacker), BlackLittermanAllocator (cross-domain capital allocation, domain weight scaling in Kelly). Integrated into crypto model/trainer, DirectionalStrategy, factory. Registry 23→28 implemented. +190 tests.
- **Session D3**: Logging infrastructure — structlog centralized config (configure_logging + log_timing), trace ID propagation via contextvars (uuid4 hex[:12] in LiveTrader, auto-inject in TradeLogger), LoggingConfig schema + TOML/env parsing, DuckDB LogQueryEngine (JSONL querying: signals/fills/trace/latency/raw SQL), `sibyl logs` CLI command group, --log-level/--log-format on `sibyl run`. structlog>=24.1.0 dep. +31 tests (17 log_config + 14 log_query).
- **Session D5**: Wire orphaned research modules — PCA/autoencoder drift detectors loaded from model dir artifacts into RiskManager→FeatureHealthChecker, BorutaSHAP/SavitzkyGolay/CPCV-PBO opt-in flags in crypto trainer, ContextualStrategySelector subscribed to SettlementBus when contextual_bandit.enabled. +17 tests.
- **Session D6**: Risk hierarchy hardening — exception boundaries in RiskManager.check_signal() (fail-closed Layers 1-5, fail-open Layer 6 DriftGate), config validation (__post_init__) for TailRiskConfig/LiquidityConfig/LimitConfig/HealthConfig, single signal copy, sub-results (cvar_result/drift_result) on RiskCheckResult, monotonic clock for health cache TTL, docstring fixes, README architecture diagrams, CI test fixes. +48 tests.
- **Session D8**: Research quick wins — target permutation feature test (domains/shared/feature_testing.py, statistically principled p-value feature pruning via null distribution), Wasserstein-Kelly DRO sizing (trading/wasserstein_kelly.py, L1 Wasserstein worst-case Kelly, radius from Venn-ABERS/ensemble_std), SHAP drift monitoring (monitoring/shap_monitor.py, per-feature KS test on SHAP value distributions). Wired into crypto trainer + DirectionalStrategy. Registry 28→31 implemented. +34 tests.
- **Session D9**: Paper trading readiness — CostModel wired into DirectionalStrategy edge calculation (net_edge = gross - round_trip_cost), PaperMonitorEngine (autonomous collect→evaluate→execute cycle over JSONL trade logs via DuckDB, 5 rules: daily_loss/accuracy/consecutive_losses/calibration_drift/kill_switch), ConfigAdjuster (JSON override sidecar, bounded auto-adjustments min_edge [3,15] / kelly_cap [0.02,0.25]), backtest Kelly ROI fix (BS baseline market proxy, cost deduction), `sibyl monitor` CLI subgroup (check/status/reset/history), MonitorConfig schema, KALSHI_COSTS wired into factory, 3 systemd units (paper-crypto service, monitor oneshot, 30-min timer). +38 tests.
- **Session D9p2**: CLI flag wiring + crypto v7 + A/B paper trading — expose --boruta/--denoise/--pbo/--target-perm on `sibyl train`, --onchain/--defi/--options/--all on `sibyl fetch-data`, --cost on `sibyl backtest`; refresh 26 parquet data files; train crypto v7 (44 features, 76.7% acc, 0.890 AUC, PBO=0.857, diverse ensemble XGB×3+LGB+CB); A/B configs (paper_crypto_v6.toml/v7.toml); systemd unit for v7 experiment.
- **Session D7**: Integration test audit — fix 2 mypy-induced test regressions (PnLTracker._auxiliary init, _strategy_selector hasattr→is None), 5 crypto trainer integration tests (storage-backend-agnostic, real parquet), pytest-timeout + asyncio.wait_for flakiness hardening, MC threshold 15→12, reclassify 13 tests integration→unit (settlement + risk stress), refactor conftest DB skip. +5 integration, +13 reclassified.
- **Session E1**: Regime-dependent Kelly sizing — HMM regime-aware dynamic Kelly caps in DirectionalStrategy+HybridStrategy (regime_kelly_caps: {0: bull, 1: neutral, 2: bear}), Wasserstein-Kelly DRO radius scaling by regime (regime_radius_multipliers), hmm_regime propagated from crypto features→full_output, DirectionalStrategyConfig+HybridConfig extended, factory _int_key_dict. +26 tests.
- **Session E2**: Phase 3+4c (parallel agents) — Options-divergence signal (3a: agreement boost/disagreement reduction in DirectionalStrategy, opt-in use_options_divergence), FractionalDifferentiator (3b: De Prado AFML Ch.5, ADF grid search per feature, --frac-diff CLI, training-time only), Shannon/Renyi entropy features (3c: 3 new features count 80→83), FeaturePSIMonitor (4c: per-feature PSI drift, percentile binning, FeatureHealthChecker integration, informational only), PSI reference saved in crypto trainer. +132 tests.
- **Session E3**: CLAUDE.md condensation (41K→10K chars) — extracted docs/KEY_CLASSES.md (14K, full class catalog) + docs/SESSION_LOG.md (8K, session changelog), condensed module map + ABC hierarchies in CLAUDE.md, fixed 10 mypy CI errors (no-any-return, tuple variance, dict invariance, variable reuse) across 5 files, updated /sync skill. Commit `06b72ae`.
- **Session E4**: Phase 4a+4b Regime-MOE — RegimeMOEStacker (per-regime CatBoost meta-stackers: 3 specialists with 7 features + global 8-feature fallback, routes by hmm_regime), RegimeConformalPredictor (per-regime adaptive conformal intervals: bear=0.15/neutral=0.10/bull=0.05 alpha + global SplitConformalPredictor fallback), CatBoostMetaStacker configurable feature_names (backwards compatible), retroactive HMM regime labeling in trainer (_compute_regime_labels via GaussianHMM on ret_1d, state sorting by mean return), --regime-moe/--regime-conformal opt-in CLI flags. Wired into crypto trainer/model/CLI. +34 tests.
- **Session E5**: Phase 5 P3 quick wins — 8 research items implemented: sample_weights (compute_uniqueness + sequential_bootstrap, De Prado AFML Ch.4), ExpiryGammaScaler (linear ramp, DirectionalStrategy opt-in), VPINEstimator+VPINGate (Layer 2.5 in RiskManager, opt-in), IntraMarketMicroArbStrategy (YES+NO < $1 detection), AdverseSelectionAnalyzer + AlphaDecayAnalyzer (monitoring, DuckDB-backed), Polymarket wash discount (LiquidityGate exchange-aware depth haircut), --sample-uniqueness CLI flag. Registry 39→48 implemented. +117 tests.
- **Session F1**: MeanReversionStrategy — Bollinger-band Z-score mean-reversion strategy (per-contract deque ring buffer, velocity deceleration filter, time decay, cold-start protection, exit signals, Kelly sizing), MeanReversionConfig, wired into schema/factory/__init__/registry. `expiration` field added to MarketData. +41 tests.
- **Session F2**: SettlementRuleEngine — timezone-aware settlement zone detection for Kalshi crypto contracts (DST-correct via zoneinfo, both numeric and alpha contract ID parsing), settlement_edge_boost linear interpolation for high-confidence near-settlement trades, wired into DirectionalStrategy (opt-in use_settlement_boost), schema/factory config. +54 tests.
- **Session F3**: PriceHistoryTracker — shared per-contract ring buffer (PriceObservation NamedTuple, PriceStats frozen dataclass), wired into LiveTrader._poll_cycle + MeanReversionStrategy, `sibyl prices` CLI command, factory creates tracker in create_live_trader(). Registry 50→51 implemented. +56 tests.
- **Session F4**: EventEngine — EventType StrEnum (FOMC/CPI/JOBS/GDP/OPTIONS_EXPIRY/CRYPTO_SETTLEMENT), Event frozen dataclass with approach/pass windows, EventCalendar (loads static dates, get_upcoming/recent/is_in_window/next_event), MacroSurpriseDetector (PriceHistoryTracker post-event surprise in std devs), calendar.py extended with JOBS/GDP dates (2024-2027) + public aliases, DirectionalStrategy gains event_cooldown + event_approach_boost + per-type multipliers. +74 tests.
- **Session G1**: Config drift fix — DirectionalStrategyConfig 24→55 fields (full parity with DirectionalConfig), factory passthrough for all fields (CRITICAL: Wasserstein-Kelly silently disabled in paper trading), loader builds all 9 strategy configs (was 4), _build_dataclass warns on unknown keys, conformal intervals wired into Kelly sizing (intersect with Venn-ABERS), meta-labeler injected from domain model, default_n_effective 250→2000, DomainConfig extra keys routed without warning. +18 tests.
- **Session I1**: CUSUM structural break features — 5 batch CUSUM features in CryptoFeatureExtractor (88→93 features), trainer use_cusum_features flag, --cusum-features CLI. +12 tests.
- **Session I2**: Tail-GAN stress scenarios — TailGAN (WGAN-GP) synthetic tail-risk training augmentation, trainer use_tail_augmentation flag, --tail-augment CLI, deep=["torch>=2.0"] optional dep. +16 tests.
- **Session I3**: TFT ensemble member — TFTCryptoModel (LSTM→MultiheadAttention→sigmoid, ~500K params) + TFTTrainer, 5th DirichletStacker expert, trainer use_tft flag, --tft CLI. +20 tests.
- **Risk audit**: Wire correlation group resolver into Layer 3 (dynamic group_resolver callable in PositionLimitChecker + factory, max_correlation_pct in RiskConfig), position-aware group Kelly seeding (on_cycle_start seeds _group_kelly_used from positions), val_year auto-detection (crypto trainer defaults to current year). +17 tests.
- **Session I4**: PPO strategy tuner — PPOStrategyTuner (Gymnasium TradingEnv + SB3 PPO, 7-dim obs, Discrete(5) actions, delta-Sharpe reward), online tuning of min_edge_cents + kelly_fraction_cap in LiveTrader, offline JSONL training, safety clamping, PPOTunerConfig schema + TOML loader, factory wiring with recursive _find_directional_config, `--ppo-tuner` CLI + `train-ppo` subcommand, `rl` optional dep (stable-baselines3, gymnasium). Registry 65 implemented. +42 tests.
- **Session D4**: Domain plugin audit — DomainRegistry routing hardened: try/except per parser (one bad parser no longer crashes all routing), parse() fallthrough on can_handle=True+parse=None, model load failure cached as None sentinel (prevents infinite retry), None/empty contract_id guard, exception-safe unload_all/configure_all, status() diagnostics. TTLCache utility (src/sibyl/cache.py, ~55 LOC generic monotonic-clock cache). +38 tests (25 registry audit + 13 cache).
- **Session J1**: External audit fixes — 3 fixes from 6-claim code review: (1) dynamic bankroll in Kelly sizing (update_bankroll() on TradingStrategy ABC, overrides in DirectionalStrategy/HybridStrategy/SignalEnsembleStrategy, LiveTrader propagates equity at mark-to-market + on-fill), (2) cross-asset correlation propagation through predict_full() (one-liner: result["cross_asset_correlation"] from context), (3) frequency-aware CryptoFeatureExtractor (interval param + _bars() multiplier, all lookbacks scaled by bars-per-day, wired through trainer/model/plugin/backtest). 2 claims confirmed FALSE (regime blindness, bootstrap deadlock). +18 tests.
- **Session K1**: v9 training + paper validation + P5 research — Crypto v9 trained (51 features, 77.47% acc, 0.879 AUC, PBO 0.800, CUSUM+uniqueness+denoise+tune), v9_rmoe variant (PBO 0.829), walk-forward backtest (0.919 AUC across 48 monthly periods 2022-2026), paper trading configs (paper_crypto_v9.toml, live_crypto.toml with $100/$10K bankroll), systemd unit (sibyl-paper-crypto-v9.service), paper trading deployed and running, P5 research scoping (12 proposed items), registry 66→78.
- **Session J2**: P5 research registry expansion — Refactored registry from single registry.json to 16 per-category files under research/categories/ with index.json manifest (dirty-tracking saves, backwards-compat fallback). Added 60 new P5 items across 4 themes: deep_learning (15), microstructure (14), llm_signals (12), execution (+10), cross-cutting (+9). CLI: --phase filter, `sibyl research categories` subcommand. Registry 78→138 items (65 implemented, 72 proposed, 1 superseded). +15 tests.
- **Session L1**: Microstructure + calibration + execution foundations — 5 research items: LiquidityFeatureExtractor (Amihud 2002 + Roll 1984, 4 features, crypto 93→97), KyleLambda (Kyle 1985 rolling OLS price impact, standalone), TemperatureScaler + FocalLoss (Guo 2017 + Lin 2017 neural calibration, torch-optional), AlmgrenChrissScheduler (Almgren-Chriss 2001 optimal execution, sinh closed-form). Registry 65→70 implemented. +124 tests.
- **Session L2**: Observability & measurement — 5 research items: DataQualityMonitor (parquet staleness/completeness/anomaly/NaN), LatencyTracker (per-exchange rolling stats, cost estimation), PnLAttributor (strategy-level P&L decomposition: gross_edge/timing/execution/net_edge), TransactionCostAnalyzer (3-way Perold/Bacidore slippage: spread+timing+impact BPS). Registry 70→75 implemented. +179 tests.
- **Session L3**: Model architecture upgrades — 3 research items: PatchTSTModel (Nie et al. 2023 channel-independent patched transformer, ~200K params), MambaCryptoModel (Gu & Dao 2024 selective SSM, pure PyTorch sequential scan, ~300K params), UncertaintyDecomposer (law of total variance: epistemic vs aleatoric, kelly_scale). All standalone DirichletStacker experts (no trainer wiring). Fixed torch.silu/softplus→F.silu/F.softplus for PyTorch 2.10. Registry 75→78 implemented. +77 tests.