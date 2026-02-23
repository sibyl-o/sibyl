# CLAUDE.md — Sibyl: Prediction Market Trading System

## Overview

Sibyl is a domain-agnostic prediction market trading system. It started as a fork of the Kalshi trading modules from nfl-analytics, redesigned to support any binary contract market (NFL, crypto, politics, weather).

## Architecture

```
Pipeline: MarketData → Strategy → RiskManager → TradeExecutor → Exchange
                                                      ↓
                                    PnLTracker ← DrawdownMonitor
                                         ↓
                                  TradeLogger + AlertManager
```

### Domain Plugin System

Domains (NFL, crypto, economics, MLB, NHL, weather) register as plugins. The core system routes contracts to the correct domain via `ContractParser.can_handle()`:

```
Contract ID → DomainRegistry → ContractParser.can_handle() → DomainPlugin
                                                                  ↓
                                                          PredictionModel.predict()
```

### Exchange Abstraction

- `markets/` — ABCs (`MarketClient`, `Order`, `Position`, etc.)
- `exchanges/kalshi/` — Kalshi implementation (RSA-PSS auth, REST client, schemas, websocket)
- `exchanges/polymarket/` — Polymarket implementation (HMAC-SHA256 auth, CLOB REST client, schemas, websocket)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Module Map

| Module | Purpose |
|--------|---------|
| `src/sibyl/markets/` | MarketClient ABC, Order, Position, OrderBook, paper client |
| `src/sibyl/trading/` | Strategies (directional, market maker, hybrid, arbitrage, stat arb, cross-exchange arb, longshot fader), SignalEnsembleStrategy (multi-strategy voting), ThompsonStrategySelector (bandit switching), ContextualStrategySelector (LinUCB context-aware switching), BlackLittermanAllocator (cross-domain capital allocation) |
| `src/sibyl/risk/` | Kill switch, drawdown, position limits, feature health, liquidity gate, CVaR tail risk gate (EVT-GPD), risk manager |
| `src/sibyl/execution/` | Trade executor (+ CostModel/DynamicCostModel slippage/fees + maker positioning + stale order sweep), live trader, dual exchange executor, arb orchestrator, reconciliation, price feed, microprice estimator |
| `src/sibyl/cache.py` | TTLCache: generic monotonic-clock in-process TTL cache (lazy eviction, not thread-safe) |
| `src/sibyl/log_config.py` | Centralized structlog config: configure_logging() wraps 145+ stdlib loggers via ProcessorFormatter, log_timing() context manager |
| `src/sibyl/monitoring/` | PnL tracker, trade logger (trace_id injection via contextvars), alert manager, calibration, performance report, LogQueryEngine (DuckDB JSONL querying), PaperMonitorEngine (collect→evaluate→execute over JSONL), ConfigAdjuster (JSON sidecar parameter tuning), FeaturePSIMonitor (per-feature Population Stability Index drift) |
| `src/sibyl/agents/` | Trading validator, portfolio monitor, execution auditor |
| `src/sibyl/exchanges/kalshi/` | Kalshi auth, client, schemas, websocket |
| `src/sibyl/exchanges/polymarket/` | Polymarket auth, CLOB client, schemas, websocket |
| `src/sibyl/domains/` | Domain plugin ABCs and registry |
| `src/sibyl/domains/nfl/` | NFL domain plugin (first implementation) |
| `src/sibyl/domains/nfl/futures/` | Futures model: Elo ratings, Monte Carlo simulator, NFLFuturesModel |
| `src/sibyl/domains/nfl/market_scanner.py` | Kalshi NFL market discovery (scans series tickers, classifies contracts) |
| `src/sibyl/domains/nfl/backtest.py` | Walk-forward backtesting harness with Kelly ROI and calibration |
| `src/sibyl/domains/crypto/` | Crypto domain: plugin, parser, BS+ML models, features, trainer, backtest, contract generator, cross-exchange matching (contract_matcher, contract_registry), Polymarket scanner (Gamma API), Polymarket parser (registry-backed token ID parser) |
| `src/sibyl/domains/crypto/data/` | Crypto data pipeline: OHLCV fetcher, derivatives/IV/macro/fear-greed/on-chain/DeFi fetchers, parquet store, price service |
| `src/sibyl/domains/crypto/features/` | 83-feature extractor: momentum, volatility, volume, regime, calendar, microstructure (IBS, skew, SMA cross), derivatives (funding term structure), IV, macro (9 FRED series), VRP, event calendar (FOMC), cross-asset, S/R, contrarian, fear & greed, liquidation, options expiry, IV skew, GEX (gamma exposure), HMM regime, entropy (Shannon/Renyi), fractional differencing (training-time) |
| `src/sibyl/domains/shared/` | Shared utilities: FOMC/CPI calendar (used by crypto + economics), Glicko-2 rating system (sport-agnostic), Becker dataset loader (optional 33GB parquet), CPCVSplitter (Combinatorial Purged Cross-Validation, PBO, Deflated Sharpe), target permutation feature test (p-value per feature via null distribution) |
| `src/sibyl/domains/economics/` | Economics domain: plugin, parser, rule-based model, 17-feature extractor, contract generator |
| `src/sibyl/domains/mlb/` | MLB domain: plugin, parser, XGBoost model (win/spread/total, context-driven features), trainer, 6 sub-extractors (~80 features), DB (6 tables), API fetcher, Statcast, ingestion |
| `src/sibyl/domains/mlb/features/` | 80-feature extractor: pitching (20), batting (20), situational (15), momentum (12), injuries (5), market (8) |
| `src/sibyl/domains/mlb/data/` | MLB Stats API client, pybaseball Statcast wrapper, ingestion pipeline (delete-season-then-insert) |
| `src/sibyl/domains/nhl/` | NHL domain: plugin, parser, XGBoost model (win/puck_line/total, context-driven features), trainer, 7 sub-extractors (~80 features), DB (5 tables), NHL Stats API fetcher, ingestion |
| `src/sibyl/domains/nhl/features/` | 80+ feature extractor: goaltending (22), offense (19), defense (18), situational (21), momentum (12), matchup (17), market (20) |
| `src/sibyl/domains/nhl/data/` | NHL Stats API client (api-web.nhle.com, no auth), ingestion pipeline (delete-season-then-insert) |
| `src/sibyl/domains/weather/` | Weather domain: plugin, parser (KXHIGH/KXLOW/KXSNOW), bias-corrected GFS model (normal CDF), Open-Meteo + NWS fetchers, per-city bias correction |
| `src/sibyl/domains/weather/data/` | Open-Meteo GFS fetcher (free API, file-cached), NWS observation fetcher, per-city/season bias correction (train/save/load) |
| `src/sibyl/domains/crypto/options_implied.py` | Options-implied probability calculator: vertical spread (Moontower), Z-score (BS-style), touch probability (barrier), weighted consensus |
| `src/sibyl/learning/` | Online learning: SettlementBus (pub/sub), BayesianCalibrationTracker (Beta posteriors per decile), CalibrationDriftDetector (ADWIN from River), PerModelTracker (per-domain metrics), BayesianRefitTrigger + EloRefitTrigger + EconomicsRefitTrigger (model refit recommendations), VennAbersCalibrator (conformal prediction intervals via PAVA), SplitConformalPredictor + AdaptiveConformalPredictor (finite-sample coverage, online alpha adjustment), PCADriftDetector (feature distribution shift via SVD reconstruction error), AutoencoderDriftDetector (non-linear OOD detection via reconstruction error), DirichletStacker (responsibility-weighted ML+BS combination), CatBoostMetaStacker (non-linear context-dependent expert combination, 8 meta-features), BetaCalibrator (3-param beta calibration, Kull et al. 2017), MetaLabeler (2nd-level XGBoost: predicts P(trade profitable) from 12 domain-agnostic meta-features, De Prado AFML Ch.3), BaseLearner (unified wrapper for diverse ensemble: XGBoost/LightGBM/CatBoost), HMMRegimeDetector (3-state Gaussian HMM), BorutaSHAPSelector (statistical feature selection via shadow features + SHAP importance). B3 wired into production: factory creates SettlementBus + subscribers, DriftGate in RiskManager, PCA+AE in FeatureHealthChecker, Venn-ABERS + conformal intervals in domain model output, DirichletStacker + CatBoostMetaStacker in crypto model + settlement bus |
| `src/sibyl/domains/crypto/features/denoising.py` | Savitzky-Golay feature denoising: S-G polynomial smoothing on momentum/volatility/volume features during training (23 target features, window=7, poly=2) |
| `src/sibyl/trading/_legacy_parsing.py` | Extracted NFL regex parsing for backwards compat |
| `src/sibyl/models/` | Local model registry (JSON-backed catalog, lifecycle management, CLI commands) |
| `src/sibyl/research/` | Research registry (JSON-backed ML enhancement tracker, 60 items across 12 categories, CLI commands) |
| `research/` | Research artifacts: `registry.json` (catalog), `papers/` (12 topic notes), `benchmarks/` (gitignored) |
| `src/sibyl/config/` | TOML config loader, schema (incl. TraderConfig, MonitorConfig) |
| `src/sibyl/cli/` | Typer CLI entry point, component factory, `sibyl markets` + `sibyl model` + `sibyl research` + `sibyl compare` + `sibyl arb` + `sibyl calibrate` + `sibyl logs` + `sibyl monitor` commands |
| `src/sibyl/monitoring/report.py` | Performance reporting: checkpoint + trade log → summary stats |
| `src/sibyl/monitoring/calibration_audit.py` | Calibration audit: Brier decomposition (Murphy 1973), regime classification (well_calibrated/overconfident/underconfident), ECE, `sibyl calibrate` CLI |
| `src/sibyl/integrations/` | Optional integrations: MLflow tracking, DuckDB analytics, Prefect workflows |
| `deploy/` | Production deploy: systemd units (incl. paper-crypto service, monitor oneshot + 30-min timer), post-receive hook, bootstraps (full + crypto-only + Debian), PG tuning |

## Key Classes

- `TradingStrategy` (ABC) → `DirectionalStrategy`, `MarketMaker`, `HybridStrategy`, `ArbitrageStrategy`, `StatArbStrategy`, `CrossExchangeArbStrategy`, `LongshotFaderStrategy`
- `MarketClient` (ABC) → `KalshiClient`, `PolymarketClient` (live), `PaperMarketClient` (sim)
- `RiskManager.check_signal()` — gates ALL signals through 6-layer risk hierarchy: KillSwitch → PositionLimits → LiquidityGate → FeatureHealth → CVaRGate → DriftGate
- `LiveTrader.run()` — main async orchestration loop (systemd watchdog, SIGTERM/SIGUSR1 handlers)
- `DomainPlugin` (ABC) → `NFLDomainPlugin`, `CryptoDomainPlugin`, `EconomicsDomainPlugin`, `MLBDomainPlugin`, `NHLDomainPlugin`, `WeatherDomainPlugin`
- `PredictionModel` (ABC) → `NFLPredictionModel` (XGBoost game-level), `NFLFuturesModel` (Elo+MC), `CryptoPredictionModel` (XGBoost ML + BS fallback, Platt calibration, Dirichlet stacking, options-implied 3rd expert), `EconomicsPredictionModel` (rule-based, FRED data), `MLBPredictionModel` (XGBoost win/spread/total), `NHLPredictionModel` (XGBoost win/puck_line/total), `WeatherPredictionModel` (bias-corrected GFS normal CDF)
- `ContractParser` (ABC) — maps contract IDs to domains (10 NFL patterns + crypto KXBTC/KXETH + Polymarket token IDs + economics KXCPI/KXGDP/KXRATECUTCOUNT/KXPAYROLLS + MLB KXMLB-* + NHL KXNHLGAME-*/KXNHL-* + weather KXHIGH-*/KXLOW-*/KXSNOW-*)
- `MLBModelTrainer` — query games → extract features (parallel, shared DataFrames) → temporal CV → 3 XGBoost models → pruning → Platt calibration
- `MLBFeatureExtractor` — orchestrates 6 sub-extractors with _safe_merge (~80 features)
- `NHLModelTrainer` — mirrors MLB: query games → 7 sub-extractors (parallel) → temporal CV → 3 XGBoost models → pruning → Platt calibration
- `NHLFeatureExtractor` — orchestrates 7 sub-extractors with _safe_merge (~80+ features): goaltending, offense, defense, situational, momentum, matchup, market
- `EloRatings` — NFL power ratings with HFA, regression, offseason adjustments
- `NHLEloRatings` — NHL Elo (K=8, HFA=30, OT/SO partial credit 0.4)
- `MLBEloRatings` — MLB Elo (K=4, HFA=24, no ties)
- `PerModelTracker` — per-domain accuracy, Brier score, P&L with Beta posteriors
- `BayesianRefitTrigger` — Beta posterior on model accuracy, recommends refit when degraded
- `EloRefitTrigger` — sport-specific refit thresholds (NFL 0.55, NHL 0.53, MLB 0.52)
- `EconomicsRefitTrigger` — per-indicator (CPI/GDP/PAYROLLS/RATE_CUTS) Beta posteriors
- `VennAbersCalibrator` — conformal prediction intervals [p_lower, p_upper] via PAVA isotonic regression
- `PCADriftDetector` — feature distribution shift detection via SVD reconstruction error
- `Glicko2System` — sport-agnostic Glicko-2 ratings (mu/phi/sigma, volatility via Glickman Algorithm 5.1)
- `Glicko2Rating` — dataclass: mu (rating), phi (deviation), sigma (volatility), elo/rd properties
- `SeasonSimulator` — Monte Carlo season simulation (playoffs, win totals, SB probabilities)
- `NFLMarketScanner` — discovers live NFL markets on Kalshi across 7 series tickers
- `NFLBacktester` — walk-forward train/predict/evaluate with Kelly ROI and calibration
- `CryptoPriceService` — rolling OHLCV cache for crypto spot data (parquet-backed)
- `PaperPriceFeed` — BS-derived contract price updates for paper trading
- `ResearchRegistry` — JSON-backed ML research tracker (60 items across 12 categories, dependency graph, benchmarks)
- `ResearchEntry` — dataclass: item_id, status lifecycle, code_targets, papers, benchmark results
- `SettlementBus` — pub/sub for settlement events, subscribers implement `on_settlement(event)` protocol
- `BayesianCalibrationTracker` — per-bucket Beta posteriors, adjusts model probabilities online after settlements
- `CalibrationDriftDetector` — ADWIN-based drift monitor, latches `is_drifting` when error distribution shifts
- `DriftGate` — risk layer that scales position sizes to 0.5x when calibration drift is detected
- `DirichletStacker` — responsibility-weighted combination of ML + BS expert predictions, online weight updates via settlement bus
- `BetaCalibrator` — 3-parameter beta calibration (Kull et al. 2017): `calibrated(p) = 1/(1 + 1/(exp(c)·p^a·(1-p)^b))`, fit via Nelder-Mead, all 5 domains
- `LiquidityGate` — pre-trade risk layer: hard-block on wide spreads (>15%) or thin books (<10 contracts), soft-scale (0.5x) on moderate spreads (8-15%)
- `EWMACorrelationTracker` — RiskMetrics EWMA cross-asset correlation (BTC↔ETH), λ=0.94, feeds into Kelly sizing scaling when |corr| > 0.85
- `CostModel` — configurable slippage + exchange fees (per-side cost, round-trip cost, price adjustment), preset `KALSHI_COSTS` and `POLYMARKET_COSTS`
- `DynamicCostModel(CostModel)` — order-book-aware slippage: half_spread + linear market impact, preset `KALSHI_DYNAMIC_COSTS` and `POLYMARKET_DYNAMIC_COSTS`
- `ThompsonStrategySelector` — multi-armed bandit strategy switching via Beta posteriors, SettlementBus subscriber, save/load JSON state
- `MetaLabeler` — 2nd-level XGBoost classifier: predicts P(trade profitable) from 12 domain-agnostic meta-features (model_confidence, edge_magnitude, interval_width, ensemble_std, vol, hmm_regime, etc.), De Prado AFML Ch.3
- `BaseLearner` — unified wrapper for diverse ensemble members (XGBoost/LightGBM/CatBoost), consistent predict_proba/save/load interface with .meta.json sidecar for type detection
- `BorutaSHAPSelector` — Boruta feature selection using SHAP values (or XGBoost gain fallback): shadow feature permutation, hit counting, binomial classification (confirmed/rejected/tentative)
- `SavitzkyGolayDenoiser` — S-G polynomial smoothing for noisy time-series features during training (momentum, volatility, volume); handles NaN via interpolation, auto-adjusts window
- `PermutationResult` / `target_permutation_test()` — null-distribution feature importance test: trains XGBoost on permuted targets, computes per-feature p-values, filters noise features with statistical significance
- `WassersteinKellyConfig` / `wasserstein_kelly()` / `estimate_radius()` — DRO Kelly sizing via L1 Wasserstein ball: worst-case p = max(0, p-radius), radius from Venn-ABERS/ensemble_std/default (regime-scaled via `regime_multipliers`), replaces ad-hoc kelly_fraction_cap
- `SHAPMonitor` / `SHAPDriftResult` / `SHAPFeatureDrift` — SHAP-based feature drift monitoring: per-feature KS test on SHAP value distributions, save/load reference, from_model classmethod (XGBoost native pred_contribs + shap fallback)
- `DomainPlugin.get_feature_groups()` — feature group definitions for FeatureHealthChecker (all 5 domains implement)
- `CanonicalContract` — frozen dataclass: asset, strike, expiry_date, direction, match_key (cross-exchange contract normalization)
- `ContractMatcher` — matches Kalshi ↔ Polymarket contracts via canonical keys, handles direction inversion (Kalshi below ↔ Poly above-NO)
- `UnifiedContractRegistry` — in-memory registry keyed by canonical match_key, `update_from_kalshi()`/`update_from_polymarket()`, `get_matched()` for side-by-side pricing
- `PolymarketCryptoScanner` — discovers BTC/ETH contracts on Polymarket via Gamma API (public, no auth), regex parsing of question text
- `PolymarketCryptoParser` — registry-backed ContractParser for opaque Polymarket token IDs, internal cache for O(1) lookups
- `CrossExchangeArbStrategy` — Kalshi↔Polymarket cross-exchange arbitrage: `scan_opportunities()` detects price divergences, emits paired signals with `arb_pair_id`, `on_fill()` tracks leg completion and profit
- `CrossExchangeArbConfig` — arb config: min_edge_cents=5, max_contracts_per_leg=50, cooldown_seconds=10, per-exchange CostModel
- `ArbLeg` / `ArbPair` — dataclasses for tracking individual legs and paired arb positions
- `DualExchangeExecutor` — thin wrapper routing signals to Kalshi or Polymarket TradeExecutor by `metadata["target_exchange"]`, shared fill callback
- `ArbOrchestrator` — async scan→execute→monitor loop: parallel scanner, registry update, strategy evaluation, risk-gated submission
- `ArbOrchestratorConfig` — scan_interval_seconds, enable_unwind
- `CrossExchangeArbStrategyConfig` — config schema: enabled, min_edge_cents, max_contracts_per_leg, cooldown_seconds, max_open_pairs, scan_interval_seconds
- `CalibrationAuditor` — unified calibration diagnostics: Brier decomposition (Murphy 1973: reliability + resolution + uncertainty), per-bucket regime classification, ECE, rich console report, JSON export for regime gate
- `CalibrationAuditResult` — dataclass: per-bucket BucketStats, BrierDecomposition, regime_map, ECE, Brier score
- `LongshotFaderStrategy` — standalone strategy exploiting favorite-longshot bias: NO signals on contracts below threshold_cents (default 15¢), category multipliers (sports 1.0x, finance 0.3x), skip zone [40-60], half-Kelly sizing (0.125)
- `LongshotFaderConfig` — threshold_cents, skip_zone, category_multipliers, half-Kelly config
- `WeatherDomainPlugin` — 6th domain plugin: bias-corrected GFS forecasts for Kalshi weather contracts (KXHIGH/KXLOW/KXSNOW)
- `WeatherPredictionModel` — GFS-based probability: fetch forecast → apply per-city bias correction → P(temp > threshold) via normal CDF, confidence from forecast horizon
- `WeatherContractParser` — regex parser for KXHIGH-{YY}{MON}{DD}-{CITY}-T{TEMP}, KXLOW, KXSNOW tickers
- `OpenMeteoFetcher` — GFS forecast via Open-Meteo API (free, no key), file-based cache per city-date
- `NWSFetcher` — NWS observations API (settlement source), C-to-F conversion
- `BiasCorrector` — per-city per-season GFS bias model: train from (forecast, observed) pairs, save/load JSON, conservative defaults
- `OptionsImpliedCalculator` — 3-method probability extraction from Deribit options chains: vertical spread (Moontower), Z-score (BS normal CDF), touch probability (2×|delta|), weighted consensus
- `SignalEnsembleStrategy` — multi-strategy voting wrapper: wraps N child strategies, runs in parallel, combines via confidence-weighted majority vote, agreement filtering as alpha source
- `EnsembleConfig` — min_agreement (strict majority), combination_method (confidence/equal weighted), require_unanimous_edge
- `TailRiskEstimator` — EVT-based tail risk: fits GPD to daily P&L losses via POT method (scipy.stats.genpareto MLE), computes VaR/CVaR at configurable confidence levels
- `CVaRGate` — risk Layer 5: scales 0.5x when CVaR elevated (>$50), blocks when extreme (>$100), cold start pass-through
- `TailRiskConfig` — cvar_confidence=0.95, threshold_quantile=0.90, min_observations=30, window_days=60, elevated/extreme thresholds
- `ContextualStrategySelector(ThompsonStrategySelector)` — LinUCB contextual bandit for strategy selection: 7-dim context (spread_pct, vol, time_to_expiry, depth_ratio, regime, domain, win_rate), falls back to Thompson when context unavailable
- `LinUCBArm` — per-arm d×d matrix A + d×1 vector b, UCB score = θᵀx + α√(xᵀA⁻¹x), rank-1 Sherman-Morrison update
- `ContextualBanditConfig` — alpha=1.0, context_dim=7, fallback_to_thompson=True, min_context_updates=10
- `CPCVSplitter` — Combinatorial Purged Cross-Validation (De Prado AFML Ch.12): `split()`, `evaluate()`, `probability_of_backtest_overfit()`, `deflated_sharpe_ratio()`
- `SplitConformalPredictor` — finite-sample coverage prediction intervals: nonconformity scores |p-y|, quantile at ceil((n+1)(1-alpha))/n
- `AdaptiveConformalPredictor` — online alpha adjustment: alpha_{t+1} = alpha_t + gamma * (err_t - alpha_target), SettlementBus subscriber
- `AutoencoderDriftDetector` — non-linear OOD detection: d→d//2→d//4→d//2→d autoencoder, Z-score threshold on reconstruction error, mirrors PCADriftDetector interface
- `CatBoostMetaStacker` — non-linear meta-level expert combination: 8 meta-features (ml_prob, bs_prob, options_prob, ensemble_std, interval_width, time_to_expiry, vol, hmm_regime), ordered boosting prevents target leakage, batch settlement cache for periodic retrain
- `BlackLittermanAllocator` — cross-domain capital allocation: 6×6 domain covariance, equilibrium from PerModelTracker or equal-weighted, views from signal edges, weights constrained [0.05, 0.60]
- `PortfolioConfig` — BL allocator config: risk_aversion=2.5, tau=0.05, min_weight=0.05, max_weight=0.60, equilibrium_method="equal"
- `PaperMonitorEngine` — autonomous paper trading monitor: collect trade logs via DuckDB → evaluate win rate/edge/drawdown → execute parameter adjustments via ConfigAdjuster, 30-min timer cycle
- `ConfigAdjuster` — JSON sidecar (`config_overrides.json`) for autonomous parameter tuning: bounded min_edge [3,15], kelly_cap [0.02,0.25], load/save/reset, adjustment history log
- `MonitorConfig` — schema for monitor settings: thresholds (min_trades, win_rate, edge), adjustment step sizes, TOML-loadable
- `FeaturePSIMonitor` — per-feature Population Stability Index drift monitoring: percentile-based binning (10 bins), streaming (rolling deque) and batch check modes, save/load .npz reference distributions, informational only (no signal blocking)
- `FeaturePSI` / `PSIDriftResult` — per-feature PSI result (psi, status, bin_details) and aggregate result (is_drifting, feature_results, top_drifting())
- `FractionalDifferentiator` — De Prado AFML Ch.5: ADF grid search for min d per feature achieving stationarity, fit/transform/save/load, training-time only application (tree splits generalize to raw features)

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
**Status**: Global CLOB API integration complete but US access requires separate regulated platform (polymarket.us). User on waitlist. Hot wallet exists but empty. When US access granted, investigate API compatibility.

## Domain Plugin Development

Six domains implemented (NFL, crypto, economics, MLB, NHL, weather). To add another domain (e.g., politics):

1. Create `src/sibyl/domains/politics/`
2. Implement `PoliticsDomainPlugin(DomainPlugin)` in `plugin.py`
3. Implement `PoliticsContractParser(ContractParser)` in `parser.py`
4. Implement `PoliticsPredictionModel(PredictionModel)` in `model.py`
5. Register in `__init__.py`
6. Add `elif domain == "politics"` in `cli/factory.py:create_domain_plugin()`
7. Add tests in `tests/unit/domains/politics/`

Reference implementations: crypto (ML model), economics (rule-based model), MLB (full sports pipeline with DB + features + trainer), NHL (full sports pipeline mirroring MLB).

## Git Commit Style

Simple commit messages. NEVER add Co-Authored-By or AI attribution headers.

## Dependencies

Core: httpx, websockets, cryptography, typer, rich, tomli, river (ADWIN drift detection), structlog (structured logging), typing-extensions
ML/Data: xgboost, pandas, numpy, scikit-learn, pyarrow
Optional: anthropic (Claude signal validator), prefect (workflows), duckdb (analytics), mlflow (experiment tracking — install separately, conflicts w/ pyarrow>=23), pybaseball (MLB Statcast data)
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

- PostgreSQL runs in Docker container `nfl-analytics-pg-1` on localhost:5544 (start with `sudo systemctl start docker`)
- `rosters_weekly` is the storage table; `rosters` is a VIEW aliasing `gsis_id` → `player_id`
- nflfastR writes R `logical` → PostgreSQL `boolean` (not int) — UNION queries must match types
- All R scripts use delete-season-then-insert pattern for idempotent loads

## Stats (Sessions 1-35 + B1-B10 + C1-C10 + D1-D9 + E1)

- 234 source files (224 Python + 7 R + 3 SQL) + 27 deploy files, ~61K LOC src, ~64K LOC tests
- 4320 unit tests + 50 integration tests (all passing, 50 deselected)
- Integration tests excluded by default (`addopts`), opt-in via `uv run pytest -m integration`
- ruff src/ tests/: 0 errors
- 6 domains: NFL (19 DB tables + 1 view, XGBoost + 5-seed ensemble), Crypto (BS baseline + XGBoost + diverse ensemble (XGB+LGB+CB) + beta calibration + DirichletStacker + MetaLabeler + options-implied 3rd expert, parquet store, EWMA correlation tracker), Economics (rule-based, FRED), MLB (6 DB tables, XGBoost win/spread/total + beta calibration, ~80 features), NHL (5 DB tables, XGBoost win/puck_line/total + beta calibration, ~80+ features, 7 sub-extractors), Weather (bias-corrected GFS, normal CDF, Open-Meteo + NWS APIs)
- Trained models: NFL v3 (418 features, 61.8% win acc, 0.661 AUC), Crypto v6 (36 features, 80.78% acc, 0.893 AUC) — production; Crypto v7 (44 features, 76.7% acc, 0.890 AUC) — experimental A/B
- Production infra: 13 systemd units, deploy hook, 3 bootstrap scripts (full + crypto-only + Debian), PG tuning
- Strategy layer: domain-agnostic via DomainRegistry routing + domain context injection
- Observability: signal metadata (JSONL), settlement-outcome pairing, calibration analysis (ECE), per-asset/daily P&L
- Online learning wired: SettlementBus → PerModelTracker + refit triggers + CalibrationDriftDetector → DriftGate in RiskManager; PCA drift in FeatureHealthChecker; Venn-ABERS prediction intervals in all 4 XGBoost domain models; DirichletStacker for crypto ML+BS combination
- Kelly pipeline (B4): Brier-optimized model selection, Stoikov microprice, KL-divergence bounded Kelly, Baker-McHale shrinkage, Bayesian Kelly integration over Venn-ABERS intervals
- Dirichlet stacking (B5): responsibility-weighted ML+BS combination in crypto, backtest validation, trainer integration, online weight updates via settlement bus
- Data leakage fixes (B6): 3-way val split (val_es/val_cal) in crypto/MLB/NHL trainers, nested CV feature pruning + ES carve-out in NFL trainer, known-limitation docstrings for MLB/NHL season-cumulative stats; crypto upgraded to 4-way split in C1 (val_es/val_cal_prune/val_cal_calibrate)
- Calibration+ensemble+risk (B7): 3-param beta calibration (Kull et al. 2017) in all 5 domains, 5-seed XGBoost ensemble (crypto+NFL) with epistemic uncertainty, pre-trade liquidity gate (spread/depth checks + soft scaling), EWMA cross-asset correlation scaling (λ=0.94) in Kelly sizing
- CTO audit fixes (B8): HybridStrategy bounded Kelly + shrinkage, PositionLimits net exposure, FeatureHealthChecker wired in all 5 domains, NaN→native XGBoost handling, risk layer reorder (KillSwitch first), CostModel slippage+fees in TradeExecutor, NFL EPA temporal safety verified
- Registry audit (B9): 4 status corrections (adaptive-correlation/deep-ensemble/liquidity-scoring→implemented, drift-detection metadata), 4 missing items added (dirichlet-stacking, feature-health-system, pca-drift-detection, per-model-tracker), MLB/NHL models wired to feature extractors (context-driven, graceful fallback), backtest CLI extended to NFL, factory import logging
- Polymarket production readiness (B10): cross-exchange contract matching (CanonicalContract, ContractMatcher with direction inversion), UnifiedContractRegistry, Polymarket Gamma API scanner, registry-backed Polymarket token parser, `sibyl compare` CLI (parallel scanning, Rich table, JSON output), cross-exchange signal metadata in DirectionalStrategy, CostModel wired per exchange in factory, credential validation, deploy configs (3 bootstraps + docker + prod/paper TOML), `docs/POLYMARKET_SETUP.md`
- Crypto pipeline fixes + new alpha (C1): 4-way val split (val_es 60% / val_cal_prune 28% / val_cal_calibrate 12%), decay halflife 180d→60d, Baker-McHale n_effective 250→2000, dynamic BS realized vol from context, Venn-ABERS interval width monitoring, on-chain fetcher (Blockchain.com API), DeFi fetcher (DeFi Llama), expanded FRED (5→9 series), funding term structure features, liquidation cascade indicators, FOMC intraday features, feature count 56→67
- Options/derivatives alpha + regime detection (C2): Deribit options chain fetcher (OptionsFetcher, OptionSummary, OptionsChain), GEX features (dealer gamma, gamma flip distance, max pain distance, total options OI), options expiry features (days to expiry, expiry week flag, IV term structure slope), IV skew features (25d skew proxy, BTC/ETH IV divergence, IV term structure), HMM regime detection (3-state Gaussian HMM in learning/hmm_regime.py, hmmlearn optional dep), feature count 67→80
- Meta-labeling + ensemble diversification (C3): MetaLabeler (2nd-level XGBoost, 12 domain-agnostic meta-features, De Prado AFML Ch.3), BaseLearner wrapper (unified XGBoost/LightGBM/CatBoost interface with .meta.json sidecar), diverse ensemble in trainer (seeds 42-43 XGBoost + seed 44 XGBoost shallow + seed 45 LightGBM + seed 46 CatBoost, graceful fallback to XGBoost), _compute_meta_prob() updated for domain-agnostic MetaLabeler + legacy NFL path, crypto model loads meta_labeler.json + diverse ensemble, pyproject.toml crypto-ml extended (lightgbm>=4.0, catboost>=1.2)
- Strategy-level improvements (C4): favorite-longshot bias filter (longshots <15¢ require 2x edge, favorites >85¢ reduced to 0.6x), YES/NO asymmetry correction (YES <10¢ penalized 2.5x, NO >90¢ bonus 0.5x), DynamicCostModel (order-book-aware slippage: half_spread + linear market impact), ThompsonStrategySelector (multi-armed bandit strategy switching, Beta posteriors, SettlementBus subscriber)
- Feature selection + denoising (C5): BorutaSHAPSelector (shadow feature permutation, SHAP/gain importance, confirmed/rejected/tentative classification, shap>=0.43 optional dep), SavitzkyGolayDenoiser (S-G polynomial smoothing on 23 noisy time-series features during training, NaN-safe, auto-adjusting window)
- Execution alpha (C6): maker positioning in DirectionalStrategy (passive BBO posting when spread >= threshold, +2.24pp structural per Becker 2025), stale order sweep in TradeExecutor (cancel-replace with progressive requoting), CrossExchangeArbStrategy (Kalshi↔Polymarket price divergence detection, paired signals, leg fill tracking)
- Dual-client orchestration (C7): DualExchangeExecutor (signal routing by target_exchange metadata), ArbOrchestrator (async scan→execute→monitor loop, parallel scanners, risk-gated submission), `create_arb_trader()` factory, `sibyl arb` CLI command, CrossExchangeArbStrategyConfig in config schema, 4 registry status fixes (thompson-strategy/boruta-shap/meta-labeling/glicko2→implemented)
- Strategy research implementation (C8): CalibrationAuditor (Brier decomposition, regime classification, `sibyl calibrate` CLI), calibration regime gate in DirectionalStrategy, LongshotFaderStrategy (standalone bias fading, half-Kelly sizing), Weather domain (6th domain: WeatherDomainPlugin, GFS bias-corrected model, Open-Meteo + NWS fetchers, per-city BiasCorrector), OptionsImpliedCalculator (vertical spread + Z-score + touch probability, integrated as 3rd DirichletStacker expert in crypto model), Becker dataset loader (+134 tests)
- Crash recovery + arb safety (C9): KillSwitch/DrawdownMonitor snapshot/restore wired into PnL checkpoint (fixes killer bug: peak equity reset on restart doubled permissible daily loss), abort_pair() cancels resting exchange orders + unwinds filled legs, atomic arb pair risk-check (both legs or neither), pending orphan detection in get_stale_pairs(), settlement source metadata + basis risk haircut (2¢ default), MLB/NHL DB plugin wiring with graceful psycopg2 fallback (+77 tests)
- Registry fix + research implementation (C10): cross-exchange-arb status fix (implementing→implemented), SignalEnsembleStrategy (multi-strategy voting wrapper, confidence-weighted combination, majority agreement filter), TailRiskEstimator + CVaRGate (EVT-GPD tail risk, 6-layer risk hierarchy), ContextualStrategySelector (LinUCB contextual bandits extending Thompson, 7-dim context, Sherman-Morrison updates) (+102 tests)
- Production readiness audit (D1): PnL cash arithmetic fix, DualExchangeExecutor+SignalEnsemble asyncio.gather, checkpoint JSON validation, AlertManager webhook retry, TradeLogger health monitoring, DrawdownMonitor UTC normalization, LiveTrader bankroll-on-fill, ArbOrchestrator exchange-down detection, FIFO flip warning, RiskManager audit_mode, KillSwitch zero-equity guard, LiquidityGate linear interpolation, CVaRGate infinite-mean block (+38 tests)
- P2 research registry (D2): CPCVSplitter (CPCV+PBO+Deflated Sharpe), SplitConformalPredictor+AdaptiveConformalPredictor (finite-sample coverage), AutoencoderDriftDetector (pure-numpy OOD), CatBoostMetaStacker (non-linear meta-expert combination), BlackLittermanAllocator (cross-domain capital allocation). Registry 23→28 implemented (+190 tests)
- Logging infrastructure (D3): structlog centralized config (configure_logging + log_timing), trace ID propagation via contextvars (LiveTrader → TradeLogger), LoggingConfig schema + TOML/env, DuckDB LogQueryEngine (JSONL querying), `sibyl logs` CLI, --log-level/--log-format on `sibyl run` (+31 tests)
- Domain plugin audit (D4): DomainRegistry routing hardened — try/except per parser in routing loop (one bad parser no longer crashes all routing), parse() fallthrough when can_handle=True but parse=None, model load failure cached as None sentinel (prevents infinite retry), None/empty contract_id guard, exception-safe unload_all/configure_all, status() diagnostics, TTLCache utility (src/sibyl/cache.py) (+38 tests)
- Wire orphaned research modules (D5): PCA/AE drift detectors loaded from model dirs in factory→RiskManager→FeatureHealthChecker, autoencoder params added to RiskManager.__init__(), crypto trainer gains use_boruta/denoise/compute_pbo flags (BorutaSHAPSelector, SavitzkyGolayDenoiser, CPCVSplitter), ContextualStrategySelector wired into SettlementBus when contextual_bandit.enabled (+17 tests)
- Risk hierarchy hardening (D6): exception boundaries in RiskManager.check_signal() (fail-closed Layers 1-5, fail-open Layer 6), config validation (__post_init__) for TailRiskConfig/LiquidityConfig/LimitConfig/HealthConfig, single signal copy, sub-results (cvar_result/drift_result) on RiskCheckResult, monotonic clock for health cache TTL, docstring fixes (kill_switch Layer 6→1, feature_health Layer 5→4) (+48 tests)
- Integration test audit (D7): fix 2 mypy-induced test regressions (PnLTracker._auxiliary init, LiveTrader._strategy_selector hasattr→is None), 5 crypto trainer integration tests (storage-backend-agnostic, real parquet data), pytest-timeout + asyncio.wait_for flakiness fixes, MC threshold relaxation (15→12), reclassify 13 tests from integration→unit (settlement + risk stress) (+5 integration, +13 reclassified)
- D8 research quick wins: target permutation feature test (p-value per feature via null distribution, wired into crypto trainer), Wasserstein-Kelly DRO sizing (L1 Wasserstein ball worst-case Kelly, replaces ad-hoc kelly_fraction_cap, wired into DirectionalStrategy), SHAP drift monitoring (per-feature KS test on SHAP distributions, save/load reference, from_model classmethod). Registry 28→31 implemented (+34 tests)
- Paper monitor + cost wiring (D9): CostModel wired into DirectionalStrategy edge calculation (net_edge = gross - round_trip_cost), PaperMonitorEngine (collect→evaluate→execute cycle over JSONL trade logs via DuckDB), ConfigAdjuster (JSON sidecar for autonomous parameter tuning, bounded min_edge/kelly_cap), backtest Kelly ROI fix (BS baseline as market proxy, cost deduction), `sibyl monitor` CLI subgroup (check/status/reset/history), MonitorConfig schema + TOML loader, KALSHI_COSTS wired into factory DirectionalConfig, 3 systemd units (paper-crypto service, monitor oneshot, 30-min timer) (+38 tests)
- CLI flag wiring + crypto v7 + A/B paper trading (D9p2): expose --boruta/--denoise/--pbo/--target-perm on `sibyl train`, --onchain/--defi/--options/--all on `sibyl fetch-data`, --cost on `sibyl backtest`; train crypto v7 (44 features, 76.7% acc, 0.890 AUC, PBO=0.857, diverse ensemble XGB×3+LGB+CB); A/B configs (paper_crypto_v6.toml/v7.toml with isolated checkpoints/logs/monitor state); systemd unit for v7 experiment
- Regime-dependent Kelly sizing (E1): HMM regime-aware dynamic Kelly caps in DirectionalStrategy+HybridStrategy (bull→aggressive, bear→conservative), Wasserstein-Kelly DRO radius scaling by regime, hmm_regime propagated from crypto features into prediction full_output, DirectionalStrategyConfig gains regime_kelly_caps+regime_radius_multipliers, factory _int_key_dict TOML conversion (+26 tests)
- Phase 3+4c alpha sources + PSI monitoring (E2): Options-divergence signal (agreement boost/disagreement reduction in DirectionalStrategy, opt-in use_options_divergence), FractionalDifferentiator (De Prado AFML Ch.5, ADF grid search per feature, training-time only --frac-diff), Shannon/Renyi entropy features (3 new: entropy_returns_20d, entropy_volume_20d, renyi_entropy_q2, feature count 80→83), FeaturePSIMonitor (per-feature Population Stability Index drift, percentile binning, FeatureHealthChecker integration, informational only), PSI reference saved in crypto trainer (+132 tests)
- Integrations: MLflow experiment tracking, DuckDB query engine, Prefect workflow orchestration (all optional)
- Research registry: 60 ML enhancement items tracked (31 implemented, 29 proposed) across 4 priority phases and 12 categories, `sibyl research` CLI

## Documentation Sync

When making code changes, keep these in sync:
- This `CLAUDE.md` — module map, key classes, exchange auth, dependencies, stats
- `~/.claude/projects/-home-dro-rice-sibyl/memory/MEMORY.md` — Sibyl status, test counts, key patterns
- Serena MCP memories — project_overview, task_completion_checklist, suggested_commands (via `mcp__plugin_serena_serena__*` tools)
- `README.md` — CLI commands, architecture description, usage examples
- `research/README.md` — research registry summary (item counts, category/status/dependency graphs, domain coverage, Mermaid knowledge graph) — sync against `research/registry.json`
- `models/README.md` — model registry summary (version lineage, metrics, feature importance, Mermaid charts) — sync against `models/registry.json`
- Directory READMEs (20 files) — component tables, architecture diagrams, thresholds:
  - Infrastructure: `deploy/`, `configs/`, `tests/`, `scripts/`, `docs/`
  - Core systems: `src/sibyl/risk/`, `learning/`, `trading/`, `execution/`, `monitoring/`
  - Domains: `src/sibyl/domains/` (base), `nfl/`, `crypto/`, `mlb/`, `nhl/`, `weather/`, `economics/`, `shared/`
  - Exchange: `src/sibyl/markets/`, `src/sibyl/exchanges/`

A `Stop` hook automatically reminds you to check at session end. Run `/sync` for a thorough manual audit.
