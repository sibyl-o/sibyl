# Key Classes — Full Catalog

> Extracted from CLAUDE.md for on-demand reference. Import with `@docs/KEY_CLASSES.md` when working on specific components.

## Strategy Hierarchy

- `TradingStrategy` (ABC) → `DirectionalStrategy`, `MarketMaker`, `HybridStrategy`, `ArbitrageStrategy`, `StatArbStrategy`, `CrossExchangeArbStrategy`, `LongshotFaderStrategy`, `MeanReversionStrategy`, `IntraMarketMicroArbStrategy`, `VRPHarvestStrategy`; `update_bankroll(equity_cents)` method for dynamic Kelly sizing (LiveTrader propagates equity on mark-to-market + fill)
- `SignalEnsembleStrategy` — multi-strategy voting wrapper: wraps N child strategies, runs in parallel, combines via confidence-weighted majority vote, agreement filtering as alpha source
- `EnsembleConfig` — min_agreement (strict majority), combination_method (confidence/equal weighted), require_unanimous_edge
- `ThompsonStrategySelector` — multi-armed bandit strategy switching via Beta posteriors, SettlementBus subscriber, save/load JSON state
- `ContextualStrategySelector(ThompsonStrategySelector)` — LinUCB contextual bandit for strategy selection: 7-dim context (spread_pct, vol, time_to_expiry, depth_ratio, regime, domain, win_rate), falls back to Thompson when context unavailable
- `LinUCBArm` — per-arm d×d matrix A + d×1 vector b, UCB score = θᵀx + α√(xᵀA⁻¹x), rank-1 Sherman-Morrison update
- `ContextualBanditConfig` — alpha=1.0, context_dim=7, fallback_to_thompson=True, min_context_updates=10
- `LongshotFaderStrategy` — standalone strategy exploiting favorite-longshot bias (Becker 2025 + Burgi 2025): TTE exponential decay (FLB strongest far from expiry), split crypto/economics categories, category multipliers (politics=1.3x, sports=1.0x, economics=0.9x, weather=0.8x, crypto=0.7x, finance=0.5x), skip zone [40-60], half-Kelly sizing (0.125)
- `LongshotFaderConfig` — threshold_cents, skip_zone, category_multipliers, tte_decay_rate=2.0, half-Kelly config
- `BlackLittermanAllocator` — cross-domain capital allocation: 6×6 domain covariance, equilibrium from PerModelTracker or equal-weighted, views from signal edges, weights constrained [0.05, 0.60]
- `PortfolioConfig` — BL allocator config: risk_aversion=2.5, tau=0.05, min_weight=0.05, max_weight=0.60, equilibrium_method="equal"
- `HRPAllocator` — Hierarchical Risk Parity (Lopez de Prado 2016): correlation distance → hierarchical clustering → quasi-diag covariance → recursive inverse-variance bisection → clip weights [0.05, 0.60]
- `HRPConfig` — HRP allocator config: domains, min_weight=0.05, max_weight=0.60, linkage_method="single", min_history_days=30
- `HRPResult` — frozen dataclass: weights dict, dendrogram_order, cluster_variances
- `MeanReversionStrategy` — Bollinger-band Z-score mean-reversion: per-contract deque ring buffer (lookback=50), Z-score entry/exit (|z|>2.0 entry, |z|<0.5 exit), velocity deceleration filter, time decay, cold-start protection (min_observations=20)
- `MeanReversionConfig` — lookback_periods, z_entry_threshold, z_exit_threshold, min_observations, use_velocity_filter, use_time_decay
- `IntraMarketMicroArbStrategy` — detects YES+NO < $1 mispricing within single contracts, emits paired buy signals
- `VRPHarvestStrategy` — systematic VRP harvesting: VIX panic circuit breaker (35), VIX-damped Kelly (full at VIX<20, decay to 0.3 at VIX=35), `sell_put` (VRP≥4) and `sell_spread` (VRP≥6) signals, percentile-scaled base Kelly, max_kelly cap
- `VRPHarvestConfig` — fat_threshold=4.0, spread_threshold=6.0, panic_vix=35.0, calm_vix=20.0, base_kelly=0.10, max_kelly=0.25
- `PPOStrategyTuner` — PPO reinforcement learning agent for online tuning of DirectionalStrategy parameters (min_edge_cents, kelly_fraction_cap): Gymnasium TradingEnv (7-dim obs, Discrete(5) actions, delta-Sharpe reward), offline training from JSONL trade logs, online inference-only in LiveTrader poll cycle, safety clamping with configurable floor/ceiling bounds
- `PPOTunerConfig` — RL tuner config: update_every_n_cycles=50, edge floor/ceiling [3,15], kelly floor/ceiling [0.05,0.25], edge_step_cents=1, kelly_step=0.02, model_path, offline_log_dir, training_steps
- `RegimeExecutionTactics` — regime-conditional multiplicative scaling of min_edge and kelly_cap: per-regime multipliers (default bull=0.8/neutral=1.0/bear=1.5 for edge, bull=1.2/neutral=1.0/bear=0.6 for kelly), composable with regime_kelly_caps via min()
- `TradingEnv(gymnasium.Env)` — Gymnasium environment for PPO training: 7-dim observation (win_rate, pnl_pct, drawdown, positions, regime, edge, consecutive_losses), Discrete(5) actions (hold, inc/dec edge, inc/dec kelly), delta-Sharpe reward, replay from trade log snapshots

## Exchange & Execution

- `MarketClient` (ABC) → `KalshiClient`, `PolymarketClient`, `AlpacaClient`, `KrakenClient`, `IBKRClient`, `PublicClient` (live), `PaperMarketClient` (sim)
- `LiveTrader.run()` — main async orchestration loop (systemd watchdog, SIGTERM/SIGUSR1 handlers)
- `CostModel` — configurable slippage + exchange fees (per-side cost, round-trip cost, price adjustment), preset `KALSHI_COSTS` and `POLYMARKET_COSTS`
- `DynamicCostModel(CostModel)` — order-book-aware slippage: half_spread + linear market impact, preset `KALSHI_DYNAMIC_COSTS` and `POLYMARKET_DYNAMIC_COSTS`
- `DualExchangeExecutor` — thin wrapper routing signals to Kalshi or Polymarket TradeExecutor by `metadata["target_exchange"]`, shared fill callback
- `SmartOrderRouter(DualExchangeExecutor)` — price-comparison cross-exchange routing: fetches orderbooks concurrently, computes effective price via DynamicCostModel slippage, routes to lower cost exchange, PriceDiscoveryShare tiebreak, TTL-cached orderbooks (5s default), RoutingDecision dataclass for logging, falls back to super()._route() on failure
- `SmartRouterConfig` — use_smart_routing=True, min_price_advantage_cents=1, cache_ttl_seconds=5.0, use_price_discovery_tiebreak=True, min_is_advantage=0.05
- `QueuePositionModel` — order book queue depth estimation: depth_ahead (sum of depth at better prices), depth_ratio, fill_probability (from FillProbabilityModel), estimated_wait_seconds, should_requote() when poor position + long wait, record_fill/record_no_fill for fill rate tracking
- `QueuePositionConfig` — max_wait_before_requote=120, min_depth_ratio_for_requote=5.0, min_fill_rate=0.01
- `ArbOrchestrator` — async scan→execute→monitor loop: parallel scanner, registry update, strategy evaluation, risk-gated submission
- `ArbOrchestratorConfig` — scan_interval_seconds, enable_unwind
- `PaperPriceFeed` — BS-derived contract price updates for paper trading; skips contracts carrying a `kalshi_live` quote (real quotes take precedence, quote-fix 2026-07)
- `KalshiQuoteFeed` — throttled (≥120s full-sweep) read-only sweep of tracked crypto contracts' REAL yes_bid/yes_ask from the public Kalshi market endpoint into the paper book; sequential requests, exponential backoff on 429/errors, circuit-breaker cooldown; a failed/degenerate fetch never displaces an installed quote (age degrades it instead). `apply_scanned_quotes()` harvests quotes straight from the bracket-scan cache at bootstrap + contract refresh

## Cross-Exchange Arbitrage

- `CanonicalContract` — frozen dataclass: asset, strike, expiry_date, direction, match_key (cross-exchange contract normalization)
- `ContractMatcher` — matches Kalshi ↔ Polymarket contracts via canonical keys, handles direction inversion (Kalshi below ↔ Poly above-NO)
- `UnifiedContractRegistry` — in-memory registry keyed by canonical match_key, `update_from_kalshi()`/`update_from_polymarket()`, `get_matched()` for side-by-side pricing
- `PolymarketCryptoScanner` — discovers BTC/ETH contracts on Polymarket via Gamma API (public, no auth), regex parsing of question text
- `PolymarketCryptoParser` — registry-backed ContractParser for opaque Polymarket token IDs, internal cache for O(1) lookups
- `EmbeddingSimilarity` — TF-IDF + optional sentence-transformers for contract description similarity: find_best_match() + similarity_matrix() for cross-exchange contract matching, graceful fallback to TF-IDF when transformers unavailable
- `CrossExchangeArbStrategy` — Kalshi↔Polymarket cross-exchange arbitrage: `scan_opportunities()` detects price divergences, emits paired signals with `arb_pair_id`, `on_fill()` tracks leg completion and profit
- `CrossExchangeArbConfig` — arb config: min_edge_cents=5, max_contracts_per_leg=50, cooldown_seconds=10, per-exchange CostModel
- `CrossExchangeArbStrategyConfig` — config schema: enabled, min_edge_cents, max_contracts_per_leg, cooldown_seconds, max_open_pairs, scan_interval_seconds
- `ArbLeg` / `ArbPair` — dataclasses for tracking individual legs and paired arb positions

## Domain Plugins

- `DomainPlugin` (ABC) → `NFLDomainPlugin`, `CryptoDomainPlugin`, `EconomicsDomainPlugin`, `MLBDomainPlugin`, `NHLDomainPlugin`, `WeatherDomainPlugin`, `EquitiesDomainPlugin`
- `PredictionModel` (ABC) → `NFLPredictionModel` (XGBoost game-level), `NFLFuturesModel` (Elo+MC), `CryptoPredictionModel` (XGBoost ML + BS fallback, Platt calibration, Dirichlet stacking, options-implied 3rd expert, TFT 5th expert), `EconomicsPredictionModel` (rule-based, FRED data), `MLBPredictionModel` (XGBoost win/spread/total), `NHLPredictionModel` (XGBoost win/puck_line/total), `WeatherPredictionModel` (bias-corrected GFS normal CDF)
- `ContractParser` (ABC) — maps contract IDs to domains (10 NFL patterns + crypto KXBTC/KXETH + Polymarket token IDs + economics KXCPI/KXGDP/KXRATECUTCOUNT/KXPAYROLLS/KXFEDDECISION/KXFEDCOMBO/KXLCPIMAXYOY + MLB KXMLB-* + NHL KXNHLGAME-*/KXNHL-* + weather KXHIGH-*/KXLOW-*/KXSNOW-*/KXRAIN-*/KXWIND-* + equities)
- `DomainPlugin.get_feature_groups()` — feature group definitions for FeatureHealthChecker (all 5 domains implement)

## Sport-Specific

- `MLBModelTrainer` — query games → extract features (parallel, shared DataFrames) → temporal CV → 3 XGBoost models → pruning → Platt calibration
- `MLBFeatureExtractor` — orchestrates 6 sub-extractors with _safe_merge (~80 features)
- `NHLModelTrainer` — mirrors MLB: query games → 7 sub-extractors (parallel) → temporal CV → 3 XGBoost models → pruning → Platt calibration
- `NHLFeatureExtractor` — orchestrates 7 sub-extractors with _safe_merge (~80+ features): goaltending, offense, defense, situational, momentum, matchup, market
- `EloRatings` — NFL power ratings with HFA, regression, offseason adjustments
- `NHLEloRatings` — NHL Elo (K=8, HFA=30, OT/SO partial credit 0.4)
- `MLBEloRatings` — MLB Elo (K=4, HFA=24, no ties)
- `FOMCMinutesAnalyzer` — keyword hawkish/dovish scoring of local FOMC text files: pre-compiled regex patterns, whole-word case-insensitive matching, net_sentiment = (hawkish-dovish)/total in [-1,1], sentiment_delta from prior meeting, 2 features (fomc_hawkish_score, fomc_surprise_delta)
- `FOMCMinutesConfig` — text_dir, hawkish_terms (22 default), dovish_terms (22 default)
- `Glicko2System` — sport-agnostic Glicko-2 ratings (mu/phi/sigma, volatility via Glickman Algorithm 5.1)
- `Glicko2Rating` — dataclass: mu (rating), phi (deviation), sigma (volatility), elo/rd properties
- `SeasonSimulator` — Monte Carlo season simulation (playoffs, win totals, SB probabilities)
- `NFLMarketScanner` — discovers live NFL markets on Kalshi across 7 series tickers
- `MLBMarketScanner` — discovers live MLB markets on Kalshi (KXMLB series), classifies game vs futures
- `NHLMarketScanner` — discovers live NHL markets on Kalshi (KXNHLGAME + KXNHL series), classifies game vs futures
- `NHLFuturesModel` — Stanley Cup / conference / division probabilities via Elo + 16-team playoff bracket Monte Carlo. Lazy-loads Elo from nhl_games table (5500+ game replay), sources bracket seeds from nhl_standings top-4-per-division. Routed via NHLPredictionModel.predict_full for KXNHL-26-* contract types. Produces calibrated probabilities (confidence scales with n_sims).
- `PlayoffSimulator` / `PlayoffBracket` — 16-team NHL playoff MC. Per-game win prob via Elo with SERIES_HFA bias; closed-form best-of-7 P(win) = binomial sum. Default 10k sims. Kalshi-code normalizer (TBL→TB/LAK→LA/NJD→NJ/SJS→SJ) applied in Elo loader + bracket builder so contract IDs from the parser line up with simulation output keys.
- `NFLBacktester` — walk-forward train/predict/evaluate with Kelly ROI and calibration
- `NHLBacktester` (`domains/nhl/backtest.py`) — F11.nhl walk-forward win-probability backtester over postgres `nhl_games` (`game_type='R'`/`game_state='OFF'`); per-fold `NHLModelTrainer` + moneyline `predict_full` with leakage-safe context. Win-prob only (NHL schema has no odds). Used by autopilot `_run_nhl_walk_forward`.
- `MLBBacktester` (`domains/mlb/backtest.py`) — F11.mlb analog over postgres `mlb_games` (`status='Final'`), `win` contract. Used by autopilot `_run_mlb_walk_forward`.
- `WinProbReport` / `WinProbSeasonReport` / `WinProbPrediction` / `winprob_metrics` (`backtesting/winprob.py`) — shared win-probability result types for the NFL/NHL/MLB autopilot backtesters; `winprob_metrics` maps a report → canary gate `{hit_rate, ic(=Brier skill)}`, duck-typed so the NFL `BacktestReport` reuses it.
- `evaluate_sports_promotion` / `auto_promote_domain` (`autopilot/sports_promotion.py`, #1049) — SPORTS candidate→production gate. Pure `evaluate_sports_promotion(prod_metrics, cand_metrics, n_val_cand=…)` promotes iff Δacc≥+0.01 ∧ ΔAUC≥+0.015 ∧ Brier-not-worse on a trustworthy OOS holdout (fail-closed on missing/NaN metric, tiny val, unreadable incumbent; bootstrap refuses a coin-flip). `auto_promote_domain` resolves the candidate, checks artifact integrity, gates, and flips the registry. Exposed as `sibyl model auto-promote <domain> [--candidate] [--dry-run]`; run by `retrain_sports_weekly.sh` after each VERSIONED retrain. Paper-only ⇒ autonomous promotion is the ADR-005 paper-autonomous step. Paired with `factory._resolve_model_dir` (`@production` sentinel, #1050) so the flip reaches the flywheel.
- `CryptoPriceService` — rolling OHLCV cache for crypto spot data (parquet-backed)

## Weather Domain

- `WeatherDomainPlugin` — 6th domain plugin: bias-corrected GFS forecasts for Kalshi weather contracts (KXHIGH/KXLOW/KXSNOW)
- `WeatherPredictionModel` — GFS-based probability: fetch forecast → apply per-city bias correction → P(temp > threshold) via normal CDF, confidence from forecast horizon
- `WeatherContractParser` — regex parser for KXHIGH-{YY}{MON}{DD}-{CITY}-T{TEMP}, KXLOW, KXSNOW tickers
- `OpenMeteoFetcher` — GFS forecast via Open-Meteo API (free, no key), file-based cache per city-date
- `NWSFetcher` — NWS observations API (settlement source), C-to-F conversion
- `BiasCorrector` — per-city per-season GFS bias model: train from (forecast, observed) pairs, save/load JSON, conservative defaults
- `WeatherForecastFeeder` + `WeatherStrategyWrapper` (`domains/weather/forecast_feeder.py` / `strategy_wrapper.py`, cold-start #1181) — the per-cycle driver that makes weather strategies non-dormant: the wrapper accumulates observed (raw_city, norm_city, date, type) from `on_market_data`, `on_cycle_start` calls `feeder.feed()` (service refresh + record_forecast/update_shifts/set_hourly_precip side-channels, duck-typed). **Cold-start warm-up (#1181)**: the cycle-start feed only covers PREVIOUSLY-observed cities, so cycle 1 after every restart scored against a cold cache (every prediction stubbed `no_forecast_data`); `on_market_data` now lazily warms each newly-observed city via `feeder.warm_if_missing` (targeted single-city refresh — never the full CITY_COORDS blast) before the child scores, once per city per cycle, fail-soft.
- `ForecastExWeatherScanner` — offline/online dual-mode IBKR ForecastEx weather contract discovery: `generate_candidates()` from contract_generator, `scan()` validates via IBKR get_market_data, `kalshi_to_fx()`/`fx_to_kalshi()` ticker conversion
- `ForecastExWeatherResult` — dataclass: ticker, kalshi_ticker, parsed metadata, optional market data (bid/ask/last/volume), live_validated flag
- `EconomicsBacktester` — historical macro event replay: parses events → model predict_full() → Brier/log_loss/ECE/PnL scoring, `generate_fed_events()` with 10 known FOMC decisions (2024-2025)
- `EconomicsBacktestEvent` — dataclass: contract_id, outcome (0/1), event_date, market_mid_cents
- `EconomicsBacktestResult` — dataclass: n_events, accuracy, brier_score, log_loss, calibration_error (ECE), total_pnl_cents, by_indicator breakdown

## v8 Alpha Modules (Apr 2026)

- `FactorReturnFetcher` — Kenneth French FF5+Mom daily factor returns, parquet cache, ETF fallback (`equities/data/factor_fetcher.py`)
- `TargetGenerator.residualize_with_betas()` — per-stock rolling OLS to strip FF5+Mom factor exposure from training target (`equities/labeling.py`)
- `RecessionProbDetector` — logistic on yield curve/HY OAS/ISM, pre-calibrated coefficients, wired into RegimeExecutionTactics Kelly gating (`learning/recession_detector.py`)
- `AlphaOrthogonalizer` — cross-sectional regression to strip common factor exposure before combining alphas, inverse-variance weighting (`trading/alpha_orthogonalizer.py`)
- `CostAwareRebalancer` — Garleanu-Pedersen 2013 cost-proportional portfolio rebalancing (`trading/garleanu_pedersen.py`) **(experimental, unwired — live rebalancers are `rebalancing_engine.py` + `equities_value.py`)**
- `PEADOptionsStrategy` — pre-earnings IV crush + post-earnings drift (SUE-driven), configurable sizing/exits (`trading/pead_options.py`) **(experimental, unwired — shipped PEAD logic is `domains/equities/earnings_drift.py`)**
- `compute_earnings_season_intensity()` — calendar heuristic for peak S&P 500 reporting windows (`equities/regime_features.py`)
- `RegimeState.recession_prob` / `RegimeState.earnings_season_intensity` — new fields for v8 regime gating (`learning/regime_state.py`)
- `RegimeAdaptiveCovariance.adjust_state_conditional()` — probability-weighted per-HMM-state covariance estimation (`trading/portfolio_orchestrator.py`)

## Risk Hierarchy

- `RiskManager.check_signal()` — gates ALL signals through 6-layer risk hierarchy: KillSwitch → PositionLimits → [VPIN] → LiquidityGate → FeatureHealth → CVaRGate → DriftGate
- `LiquidityGate` — pre-trade risk layer: hard-block on wide spreads (>15%) or thin books (<10 contracts), soft-scale (0.5x) on moderate spreads (8-15%)
- `TailRiskEstimator` — EVT-based tail risk: fits GPD to daily P&L losses via POT method (scipy.stats.genpareto MLE), computes VaR/CVaR at configurable confidence levels
- `CVaRGate` — risk Layer 5: scales 0.5x when CVaR elevated (>$50), blocks when extreme (>$100), cold-start pass-through unless a cross-asset copula stress floor is set (thresholds on `max(GPD CVaR, floor)`; can gate even cold — see R/OCaml Leverage section)
- `TailRiskConfig` — cvar_confidence=0.95, threshold_quantile=0.90, min_observations=30, window_days=60, elevated/extreme thresholds
- `VPINEstimator` — Volume-Synchronized Probability of Informed Trading: bucket-based order flow toxicity from trade imbalance, configurable n_buckets and lookback
- `VPINGate` — opt-in risk Layer 2.5 (between PositionLimits and LiquidityGate): blocks when VPIN > threshold, scales when elevated
- `ExpiryGammaScaler` — linear ramp that scales position size near contract expiry (gamma increases as theta decays), opt-in via DirectionalStrategy

## Online Learning

- `SettlementBus` — pub/sub for settlement events, subscribers implement `on_settlement(event)` protocol
- `BayesianCalibrationTracker` — per-bucket Beta posteriors, adjusts model probabilities online after settlements
- `CalibrationDriftDetector` — ADWIN-based drift monitor, latches `is_drifting` when error distribution shifts
- `DriftGate` — risk layer that scales position sizes to 0.5x when calibration drift is detected
- `PerModelTracker` — per-domain accuracy, Brier score, P&L with Beta posteriors
- `AlphaEventLedger` (`learning/alpha_event_ledger.py`, ADR-021 Phase-1 P1-1, #1115) — two-phase PG-backed ledger (migration 039) that ties a *settlement* back to the `(model_id, model_version)` that produced the *prediction* — the gap `SettlementEvent`+`PerModelTracker` leave open. `record_prediction(signal, …)` inserts one immutable open row per prediction at decision time (incl. gate-rejected/unfilled WATCH/HOLD — measures the MODEL not the executor; `ON CONFLICT DO NOTHING` natural-key idempotent); `mark_settled(event, …)`/`on_settlement` back-fills on resolve (matched by `prediction_id` else natural key), computing `realized_pnl_cents = gross − cost` + `time_to_resolution_hours`. Replay-deduped on `(prediction_id, contract_id, settled_at)`, drops `is_backtest` (backtest-pollution gate), NULL `cost_cents` = explicit gross flag (never cast to 0); surfaces `skipped_missing_identity`/`unmatched_settlements` health counters. Best-effort/fail-soft — a write failure never blocks the trade/settle path.
- `mint_signal_provenance(signal, …)` / `feature_set_id(model_dir)` (`learning/alpha_event_ledger.py`) — mint+stamp the provenance spine (`prediction_id` uuid4, `feature_set_id` sha256 of the model's feature schema, `model_id`/`model_version`/`model_dir`/`regime_id`/`challenger_name`) onto `Signal.metadata` so it rides the JSONL-context dict to settlement. Idempotent on re-stamp (a re-scored name keeps its `prediction_id`).
- `BayesianRefitTrigger` — Beta posterior on model accuracy, recommends refit when degraded
- `EloRefitTrigger` — sport-specific refit thresholds (NFL 0.55, NHL 0.53, MLB 0.52)
- `EconomicsRefitTrigger` — per-indicator (CPI/GDP/PAYROLLS/RATE_CUTS) Beta posteriors
- `VennAbersCalibrator` — conformal prediction intervals [p_lower, p_upper] via PAVA isotonic regression
- `PCADriftDetector` — feature distribution shift detection via SVD reconstruction error
- `DirichletStacker` — responsibility-weighted combination of ML + BS expert predictions, online weight updates via settlement bus
- `BetaCalibrator` — 3-parameter beta calibration (Kull et al. 2017): `calibrated(p) = 1/(1 + 1/(exp(c)·p^a·(1-p)^b))`, fit via Nelder-Mead, all 5 domains
- `EWMACorrelationTracker` — RiskMetrics EWMA cross-asset correlation (BTC↔ETH), λ=0.94, feeds into Kelly sizing scaling when |corr| > 0.85
- `CPCVSplitter` — Combinatorial Purged Cross-Validation (De Prado AFML Ch.12): `split()`, `evaluate()`, `probability_of_backtest_overfit()`, `deflated_sharpe_ratio()`
- `SplitConformalPredictor` — finite-sample coverage prediction intervals: nonconformity scores |p-y|, quantile at ceil((n+1)(1-alpha))/n
- `AdaptiveConformalPredictor` — online alpha adjustment: alpha_{t+1} = alpha_t + gamma * (err_t - alpha_target), SettlementBus subscriber
- `AutoencoderDriftDetector` — non-linear OOD detection: d→d//2→d//4→d//2→d autoencoder, Z-score threshold on reconstruction error, mirrors PCADriftDetector interface
- `CatBoostMetaStacker` — non-linear meta-level expert combination: configurable feature_names (default 8: ml_prob, bs_prob, options_prob, ensemble_std, interval_width, time_to_expiry, vol, hmm_regime), ordered boosting prevents target leakage, batch settlement cache for periodic retrain
- `RegimeMOEStacker` — regime-routed CatBoost meta-stacker ensemble: 3 per-regime specialists (7 features, hmm_regime excluded) + 1 global fallback (8 features). Routes by hmm_regime; NaN/unknown→global. Min 20 samples per regime.
- `RegimeMOEConfig` — min_samples_per_regime=20, n_estimators=200, max_depth=4, lr=0.03, regime_alphas
- `RegimeConformalPredictor` — regime-routed conformal prediction ensemble: per-regime AdaptiveConformalPredictors with regime-tuned alpha/gamma (bear=0.15 wider, bull=0.05 tighter) + global SplitConformalPredictor fallback
- `RegimeConformalConfig` — regime_alphas={0: 0.15, 1: 0.10, 2: 0.05}, regime_gammas, global_alpha=0.10, min_samples_per_regime=20
- `HMMRegimeDetector` — 3-state Gaussian HMM for market regime detection
- `CorrelationRegimeDetector` — 3-state GaussianHMM on mean absolute pairwise correlation: states low-corr (0), normal (1), high-corr (2), wired into CryptoPredictionModel.predict_full(), optional hmmlearn dependency
- `OnlineFeatureSelector` — ADWIN per-feature importance drift detection: SettlementBus subscriber protocol, per-feature river.drift.ADWIN streams, retirement criteria (drift + low importance + cooldown), informational only (logs, doesn't auto-apply), save/load JSON persistence
- `OnlineFeatureSelectorConfig` — delta=0.002, shap_window=50, min_importance_threshold=0.001, retirement_cooldown_settlements=20
- `TemperatureScaler` — Guo (2017) post-hoc calibration: fit temperature T on validation set (NLL minimization), transform via sigmoid(logit(p)/T), pure-math inference (no torch), torch-optional fit
- `FocalLoss` — Lin (2017) class-imbalance loss: FL(p_t) = -α_t·(1-p_t)^γ·log(p_t), γ=2 default down-weights easy examples, torch + numpy compute modes

## ML Pipeline

- `MetaLabeler` — 2nd-level XGBoost classifier: predicts P(trade profitable) from 12 domain-agnostic meta-features (model_confidence, edge_magnitude, interval_width, ensemble_std, vol, hmm_regime, etc.), De Prado AFML Ch.3
- `BaseLearner` — unified wrapper for diverse ensemble members (XGBoost/LightGBM/CatBoost), consistent predict_proba/save/load interface with .meta.json sidecar for type detection
- `BorutaSHAPSelector` — Boruta feature selection using SHAP values (or XGBoost gain fallback): shadow feature permutation, hit counting, binomial classification (confirmed/rejected/tentative)
- `SavitzkyGolayDenoiser` — S-G polynomial smoothing for noisy time-series features during training (momentum, volatility, volume); handles NaN via interpolation, auto-adjusts window
- `PermutationResult` / `target_permutation_test()` — null-distribution feature importance test: trains XGBoost on permuted targets, computes per-feature p-values, filters noise features with statistical significance
- `FractionalDifferentiator` — De Prado AFML Ch.5: ADF grid search for min d per feature achieving stationarity, fit/transform/save/load, training-time only application (tree splits generalize to raw features)
- `OptionsImpliedCalculator` — 4-method probability extraction from Deribit options chains: vertical spread (Moontower), Z-score (BS normal CDF), touch probability (2×|delta|), BAW American (early-exercise premium), weighted consensus
- `FittedVolSurface` / `get_fitted_surface()` / `implied_bracket_probs()` (`crypto/implied_density.py`, S5a) — TTL-cached (300s/asset) serve-time eSSVI/SVI surface fit from the live Deribit per-strike chain; un-starves the 6 SVI-surface extractor features + derives options-implied bracket priors (floored, L1-renormalized over the event partition). ~1h horizon is a DOCUMENTED extrapolation (power-law ATM total-variance scaling + front-expiry smile in log-moneyness); calibration empirically tested as the `implied` baseline in `dist_eval.py`. Fail-soft: unfittable chain → NaN + fingerprint-deduped WARNING
- `compute_uniqueness` / `sequential_bootstrap` — De Prado AFML Ch.4 sample uniqueness weights: average uniqueness per observation via concurrent label overlap, sequential bootstrap for IID sampling from dependent data

## Kelly Sizing

- `WassersteinKellyConfig` / `wasserstein_kelly()` / `estimate_radius()` — DRO Kelly sizing via L1 Wasserstein ball: worst-case p = max(0, p-radius), radius from Venn-ABERS/ensemble_std/default (regime-scaled via `regime_multipliers`), replaces ad-hoc kelly_fraction_cap

## Monitoring

- `classify_prediction` / `FeatureStarvationCounter` / `StarvationVerdict` (`monitoring/feature_starvation.py`, #1061) — **observe-only feature-starvation tripwire**. `classify_prediction(result, prob, conf)` flags the starved neutral stub by OUTPUT SHAPE (`|prob−0.5|<0.02 ∧ conf≤0`), disambiguating real starvation from a genuine 50/50 via the result's feature dict (NaN-degraded ⇒ starved; populated ⇒ coin-flip) or a bare/marked stub when no dict. `FeatureStarvationCounter` (singleton via `get_counter()`, cloned from `handler_error_counter.py`) = threadsafe per-(domain,signature) rolling-window counter + rate-limited deduped WARNING; `_missing_critical_groups` names the absent critical group NaN-aware (NOT `FeatureHealthChecker`, which counts NaN as nonzero). Wired observe-only between the result and the `CachedPrediction` build in `directional.py`/`hybrid.py` `_get_prediction` (reads-never-mutates, fail-soft, NOT on the risk path). Surfaced at `GET /api/portal/feature-starvation`. Regression tripwire for #1054/#1055/#1056.
- `ScoreboardSubscriber` (`monitoring/scoreboard.py`, ADR-021 Phase-1 P1-2, #1118/#1122) — **settlement-bus subscriber + the first model-attributed longitudinal quality series**. On each settlement reads the back-filled `alpha_event_ledger` rows for the settling `(model_id, model_version, domain)` over a rolling window, computes the metric blocks, persists a time-series point to `model_performance_series` (PG SoT) and mirrors the headline to `data/<domain>/rolling_ic.jsonl` in the exact shape `/api/portal/rolling-ic` parses (NFL panel flips `not_tracked`→live, ZERO portal change). Routes binary domains (`config.domains`, NFL) to per-row Brier and scalar-bracket domains (`scalar_bracket_domains`, crypto) to event-level RPS; per-event/replay deduped (`_seen`/`_scored_events`), fail-soft off the settle path, surfaces ledger health counters.
- `compute_scoreboard(rows, …) → ScoreboardResult` (`monitoring/scoreboard.py`) — pure (DB-free) binary scoreboard over settled ledger rows. Two SEPARATE cohorts (panel: signal ≠ executed): **signal** = every settled row (Brier/log-loss/ECE over all incl. side-less; rank-IC/hit over the `side_known` subset) measuring the MODEL; **executed** = the filled subset (realized return gross over known-basis rows, NET only over the cost-known subset — a NULL cost is never cast to 0) measuring EXECUTION. Bootstrap CIs per `ScoreboardConfig`.
- `compute_scalar_bracket_scoreboard(rows, …) → ScalarBracketResult` (`monitoring/scoreboard.py`, PR-3a #1122) — pure event-level RPS scoreboard for a scalar-bracket (crypto/weather) cohort. Groups rows by scalar-bracket event, dedups to the decision-time (EARLIEST `predicted_at`) snapshot, gates on a complete mutually-exclusive partition (every bracket settled, M≥2, exactly one YES — incomplete/void counted-not-scored), orders by price, and aggregates mean per-event **RPS** (headline, lower=better) + top-1 hit vs `1/M` baseline + a per-bracket Brier/ECE DIAGNOSTIC; CI bootstrapped OVER EVENTS (bracket rows aren't independent).
- `ScoreboardConfig` / `ScoreboardResult` / `CohortMetrics` / `ScalarBracketResult` (`monitoring/scoreboard.py`) — named knobs (`window_days=365`, `scalar_window_events=500`, bootstrap n/seed/confidence, `domains`/`scalar_bracket_domains`) so the window isn't buried in the subscriber; `ScoreboardResult`=signal+executed `CohortMetrics` blocks + health; `ScalarBracketResult`=`metric_kind='rps'`, mean RPS + CI, top-1 hit vs baseline, n_events/n_brackets, Brier/ECE diagnostic.
- `ranked_probability_score` / `top1_hit` / `bootstrap_mean_ci` (+ `log_loss`/`rank_ic`/`bootstrap_brier_ci`/`bootstrap_rank_ic_ci`/`reliability_diagram_data`) (`monitoring/scoreboard_metrics.py`) — scoreboard metric primitives. `ranked_probability_score(probs_ordered, realized_idx)` = normalized RPS over an ASCENDING-price ordered partition (bounded [0,1], lower=better, rewards mass NEAR the realized bracket — what per-bracket Brier can't see); `top1_hit` = argmax-bracket accuracy (read against the `1/M` no-skill floor); `bootstrap_mean_ci` resamples the per-EVENT score vector (never bracket rows).
- `measurement_health(db)` / `evaluate_series_invariants(...)` + `MeasurementHealthReport` / `SeriesHealth` / `InvariantCheck` / `UnscoredDomain` / `DomainCoverage` (`monitoring/measurement_health.py`, ADR-021 #7 observe-only, #1134/#1138/#1151) — DB-derived measurement-health invariants over `model_performance_series` + per-domain `alpha_event_ledger` counters that make the scoreboard's silent failure modes LOUDLY observable. `measurement_health(db)` is the impure entry (powers `/api/portal/measurement-health`); `evaluate_series_invariants(series, model_rows, …) → (checks, reemission_ratio)` is the pure, DB-free, unit-testable core emitting PASS/INFO/WARN/FAIL `InvariantCheck`s. The keystone `stale_open` invariant (#1138; `_STALE_OPEN_SELECT`, partial-index-friendly `WHERE settled_at IS NULL`) FAILs a domain whose open-past-expiry ledger rows exceed BOTH `STALE_OPEN_FAIL_COUNT=10` AND `STALE_OPEN_FAIL_FRACTION=0.05` of its settled rows — surfacing the SIGNAL-vs-EXECUTED gap (unfilled WATCH/HOLD predictions that never settle) the executed-only settle path would otherwise hide; per-domain `STALE_OPEN_THRESHOLD_HOURS` (sports/weather=48h, crypto=504h, econ=1440h, default=720h), gated by `MIN_SETTLED_FOR_RATE=20`. `DomainCoverage` (#1151) adds the per-domain recorded→settled→scored coverage funnel; `UnscoredDomain` flags a domain emitting predictions but producing no series. Fail-soft, off the settle path.

**ADR-021 flywheel promotion-gate stack (#1165/#1168/#1169/#1170 equities; generalized cross-domain #1174-#1179, 2026-07-01):** the two-stage gate that turns a challenger into a promoted model. ENTRY (paper→shadow) = the backtest gate (equities Δ-IC folds; crypto Δ-Brier-skill folds); PROMOTION (shadow→production) = the live-settled confirmation gate (equities composite_rank_ic pairs; crypto per-contract Brier pairs, advisory-first); A5 feeds the equities leg. Settlement itself is fed by the ledger-driven signal-settlement sweep (#1175) so every domain's UNFILLED forecasts actually resolve.
- `evaluate_delta_ic(...)` / `select_overlapping_folds` / `effective_n_folds` / `benjamini_hochberg` + `DeltaICVerdict` (`research/backtest_gate.py`, #1165) — the pure (DB-free, no-scipy) statistical core of the promotion-to-SHADOW gate. Rules on the per-fold **Δ-IC vs the FROZEN incumbent** (the equities pipeline's common-mode look-ahead cancels in the difference), significance = one-sided **effective-sample lower bound** on the Δ-IC series (`SE = sd/√n_eff`; a permutation null would cancel the incumbent → tests the wrong hypothesis), overlapping folds de-inflated via `effective_n_folds`, campaign BH-FDR. `DEFAULT_IC_DELTA_MARGIN=0.02`, `DEFAULT_MIN_FOLDS=4`.
- `evaluate_fold(...)` / `evaluate_challenger_gate(...)` + `FoldOutcome` / `ChallengerGateReport` (`research/gate_eval.py`, #1165) — the slow I/O half feeding `backtest_gate`: per overlapping fold, trains an **E0-embargoed** (`data_end_date=fold_as_of`) challenger variant under `models/_gate/<name>@<fold>` and scores BOTH it and the frozen incumbent on the SAME fold → the Δ-IC series. Fail-closed (a fold that can't train/score drops to `delta_ic=None`); injectable `_train_fn`/`_score_fn` seams.
- `record_shadow_ic_series(db, registry, ...)` + `settleable_oos_rebalances` / `ShadowICLogSummary` (`autopilot/shadow_ic_logger.py`, #1165, hardened #1169/#1170) — **ADR-021 A5**: the axle that makes a promotion MEAN something. Scores the production + current `shadow_production` model at each settle-able **OOS** rebalance (`as_of > trained_at`, E0-safe) and persists a `composite_rank_ic` point per model per horizon (63d canary + 252d authoritative) into `model_performance_series`, keyed by the scorer's ACTUAL cohort `universe_hash` (`RoundResult.universe_hash`, #1169 — identical cohort → gate-pairable, divergent → dropped). Surfaces `skipped_score_error`/`skipped_persist_error` (#1170 — silent-failure fix); `sibyl autopilot shadow-ic-log` CLI + `sibyl-autopilot-shadow-ic-log.timer` (weekly). Feeds the starved `live_confirmation` gate.
- `live_confirmation(...)` / `decide_live_confirmation` / `pre_register_trial` / `live_gate_outcome` + `metric_kind_for_domain` (`autopilot/live_confirmation.py`, ADR-021 PR-C, #19; crypto #1178) — the shadow→PRODUCTION **live-settled** gate (Layer 1). Reads a FROZEN pre-registration from `promotion_trial_registry` (anti-hypothesis-shopping) and the paired live-settled comparison, then a graduated rule: INSUFFICIENT (`n_matched<min_n`) → NON_INFERIORITY (early) → SUPERIORITY (mature). `LIVE_GATE_DOMAINS={equities, crypto}` (#1178 — crypto metric='brier' over validator outcomes, `[domains.crypto]` knobs in `configs/autopilot.toml` mode=advisory pending soak calibration; others DEFERRED_DOMAIN); `live_gate_outcome` combines with the Layer-0 canary as advisory or mandatory (mandatory can only turn a promotion True→False). Crypto trials pre-register at `tournament.auto_promote_eligible`'s shadow flip (fail-soft — never blocks the flip). Crypto confirmation is **out-of-sample by construction** (gate-integrity fix): the trial's frozen `registered_at` is threaded into the crypto matcher so only rows with BOTH `decided_at` AND `settled_at` ≥ registration count (post-promotion predictions, not just post-promotion settles); `min_n` applies to the post-window count; a missing `registered_at` fails closed to INSUFFICIENT.
- `paired_comparison(db, ...)` + `_higher_is_better` / `PairedComparison` (`monitoring/scoreboard_pairs.py`, ADR-021 PR-C; crypto #1178) — the reader `live_confirmation` uses. Equities: matches challenger vs incumbent `model_performance_series` rows on `(window_anchor, horizon_bucket, window_days)` with **`universe_hash` equality enforced** (a mismatch is DROPPED + counted, not silently un-joined). Crypto (`_crypto_paired_comparison`, #1178): pairs per settled `contract_id` over `validator_outcomes.jsonl` (the per-challenger live evidence that exists TODAY), per-contract Brier, delta = incumbent − challenger (positive = challenger better, matching the #1174 entry gate's sign), outcome-disagreeing pairs dropped + counted, duplicates last-write-wins; a `since` bound (the live trial's `registered_at`) makes the read OOS (both `decided_at`+`settled_at` ≥ since, unparseable `since` fails closed) and BOUNDS the ledger read via `load_outcomes(domain=, settled_since=)` — the ~10^5-row file is filtered during parse, never fully materialized. Both: sign-normalized delta + bootstrap CI over MATCHED units. **Self-comparison guard** (in the shared utility): identical `(model_id, model_version)` — or identical `model_id` alone on crypto, where the pairing keys on model_id only — returns the INSUFFICIENT shape (`reason="self_comparison"`), never a computed Δ≡0 "pass".
- `evaluate_binary_fold` / `evaluate_binary_challenger_gate` + `BinaryFoldOutcome` / `BinaryChallengerGateReport` (`research/binary_gate.py`, #1174; PAIRED rework gate-integrity fix) — the crypto ENTRY gate: reuses the `backtest_gate` stats core over pre-logged `validator_outcomes.jsonl` Brier-skill (higher-better like rank-IC — no sign flip; leakage-safe by construction, no E0 fold-training needed). Each fold is **paired**: both models' Briers are computed over the INTERSECTION of contracts BOTH scored (disjoint per-model universes measured easiness, not skill), failing closed (Δ=None) below `max(MIN_OVERLAP_ABS=30, MIN_OVERLAP_FRAC=0.3 × min(universe sizes))`; outcome-disagreeing contracts dropped; self-comparison refused; ledger read bounded to the fold window. `promote_to_shadow` is honestly a pre-FDR point-pass (no caller wires the family BH-FDR yet — TODO in the property). `_binary_folds` has NO forward offset (window outcomes are already settled). Dispatched per-ontology in `tournament._backtest_gate_confirms` (equities→`gate_eval`, crypto→this, else skip).
- `_settle_signal_forecasts` / `_sweep_forecast_domain` / `_forecast_settle_domains` (`execution/live_trader.py`) + `open_forecast_rows_for_domain` (`learning/alpha_event_ledger.py`) — the **ledger-driven signal-settlement re-key** (#1175, panel 6/7 APPROVE): the reconciler that settles UNFILLED forecasts now derives BOTH identities from the ledger, not config — domains fall back to the book's REGISTERED plugins (weather's nonconforming checkpoint stem + nfl's missing checkpoint_path made `_process_ledger_domain()` return None → silent starvation every cycle), and each open row settles under its OWN `(model_id, model_version)` (nhl's filesystem-pinned config resolved model_id='' → silent skip; per-row identity also covers challenger/cohort books). The `_settled_contract_ids` scanner-suppression set no longer gates the sweep (crash-orphaned rows heal; `mark_settled_forecasts` idempotent). `_mark_settled` gained a **forecast-upgrade clause** — a genuine position settle upgrades a `settle_reason='forecast'` row with real PnL (cross-book race, first-writer-wins would zero executed rows). Skip reasons counted + logged (`_signal_settle_skips`) — the starvation was invisible precisely because every early return was silent. Live-verified: weather 0→37 settled on the first post-deploy cycle.
- `_make_nfl_settler` + `_NFL_KALSHI_TO_DB` (`cli/factory.py`, #1176) — NFL settler rewritten from a stub over the EXISTING R-ingest `games` table (4,363 rows on gmk; no migration — a parallel `nfl_games` would fork the SoT): parses `KXNFLGAME-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}` moneylines, keys by `(kickoff AT TIME ZONE 'America/New_York')::date` + home/away, finality = `home_score IS NOT NULL`, ties + NULL scores skipped (fail-safe), Kalshi→nflreadr team map (`LAR→LA`) with `.get(team, team)` no-match-skips-never-mis-settles semantics. Rows flow at the 2026 season.
- `_RECORD_ONCE_DOMAINS` (`execution/live_trader.py`, #1177) — economics joins weather's record-once-per-contract guard (was minting ~230 duplicate ledger rows/day/contract: post-approval recording every cycle + a natural key that includes `predicted_at`). Economics' `generate_paper_contracts` now returns `[]` (every emitted form was a strike-less event-ticker fiction the settler can never resolve — real Kalshi tickers carry strikes, e.g. `KXPAYROLLS-26NOV-T20000`); the factory's economics auto-gen branch is gated on `tc.auto_generate_contracts` like every other domain; `feature_starvation.classify_prediction` gains an all-NaN-features path (economics' starved shape is post-LaSCal ≈0.36 with rich keys — structurally invisible to the 0.5/conf-0 stub heuristic); `fetch-data --all` isolates the macro/FRED fetch in try/except WARNING (one failing source no longer silently kills the rest of the fetch chain).
- `persist_strategy_series_point` (`monitoring/scoreboard.py`, #1179) + migration 048 + `execution/csp_executor/measurement.py` — the **ADR-015 strategy-PnL flywheel joins the measurement table**: per-`(strategy, params_version)` PSR (futures/commodity) and expectancy (options CSP) points into `model_performance_series` (metric_kinds `psr`/`expectancy`/`cvar_reduction`; 8 new nullable columns). HONESTY GATES fail closed: empty series / n below the `futures_psr_passes` floors / NULL headline → no row. Sim streams carry an explicit `:sim` model_id suffix (the CSP NoopBroker stream is an honest measurement OF a sim, never hidden; futures paper fills likewise). `CSPParams.params_version` + `csp_config_id()` stamp identity through csp_open→settle→close; `write_futures_returns` DROPS frozen-mark days instead of emitting fake-zero returns (mark provenance `parquet_settle|frozen` stamped per day). Headlines mirror to `data/{futures,options}/rolling_ic.jsonl` (zero portal-route change).
- `assert_computable_additions` / `non_computable_additions` / `equities_feature_catalog` / `under_used_features` / `equities_formula_vocabulary` (`domains/equities/feature_catalog.py`, E1 #1168) — the computable-feature oracle (extractor names ∪ parent's trained names). `train_challenger_model` calls `assert_computable_additions` PRE-train (#1168) so a fiction `feature_addition` fails in ~0.16s naming the offender instead of a wasted ~10-min train → degenerate clone (caught only downstream by the E2 clone-guard).
- `_PAPER_STATE_REGISTRY` (`monitoring/ops_dashboard.py:55`) — filename→(domain, label) map driving `read_paper_states()` and `/api/trading`. **Extended 2026-05-21** with horizon variants (`paper_equities_{30,60,90,120,250}d_state.json`), Crypto DX (`paper_state_dx.json`), and reserved slots for Kalshi DX + Futures DX. Single source of truth — adding a paper book is a one-line edit here
- `/api/portal/paper_trading` (`monitoring/portal_routes.py`) — **2026-05-21 audit Phase 2**: unified per-book rollup joining `read_paper_states()` + `PositionsLedger.snapshot()` + `PaperSoakProgress.report_all()` + day/week/month PnL windows derived from `pnl_history` cutoff search. Returns `{rows: [{book, domain, model_id, nav_cents, day/wk/mo_pnl_cents, n_positions, kill_switch_active, soak_verdict, sharpe, max_drawdown_pct, sparkline}], summary: {total_nav_cents, n_books_armed, n_halted}}`. Backs the `/#paper-trading` dashboard page
- `/api/portal/validator_progress` (`monitoring/portal_routes.py`) — **Phase 5**: per-model_id Brier rollup from `data/validator_outcomes.jsonl` over 7d/30d windows. Ranks ascending (lower Brier = better). `_infer_architecture()` helper splits cohort (TFT/Mamba/iTransformer/KAN/WaveNet) from production (v16b)
- `/api/festina/pnl` (`monitoring/portal_routes.py`) — **Phase 3**: composite cohort × horizon (mean excess %, total hypothetical P&L, wins/losses, Sharpe-ish) + composite-minus-baseline attribution + hit_rate_by_verdict + mature_n/pending_n counters
- `paper_app` (`cli/paper_cli.py`) — **Phase 5b**: terminal-friendly CLI mirror. `sibyl paper status [--domain X] [--json]` reads the same paper-state JSON files as the dashboard, renders a rich table with NAV / day-wk-mo PnL / Sharpe / max-DD / status badge
- `ResearchRegistry` — Per-category JSON-backed ML research tracker (408 items across 22 categories, dirty-tracking saves, dependency graph, benchmarks)
- `ResearchEntry` — dataclass: item_id, status lifecycle, code_targets, papers, benchmark results
- `CalibrationAuditor` — unified calibration diagnostics: Brier decomposition (Murphy 1973: reliability + resolution + uncertainty), per-bucket regime classification, ECE, rich console report, JSON export for regime gate
- `CalibrationAuditResult` — dataclass: per-bucket BucketStats, BrierDecomposition, regime_map, ECE, Brier score
- `SHAPMonitor` / `SHAPDriftResult` / `SHAPFeatureDrift` — SHAP-based feature drift monitoring: per-feature KS test on SHAP value distributions, save/load reference, from_model classmethod (XGBoost native pred_contribs + shap fallback)
- `PaperMonitorEngine` — autonomous paper trading monitor: collect trade logs via DuckDB → evaluate win rate/edge/drawdown → execute parameter adjustments via ConfigAdjuster, 30-min timer cycle
- `ConfigAdjuster` — JSON sidecar (`config_overrides.json`) for autonomous parameter tuning: bounded min_edge [3,15], kelly_cap [0.02,0.25], load/save/reset, adjustment history log
- `MonitorConfig` — schema for monitor settings: thresholds (min_trades, win_rate, edge), adjustment step sizes, TOML-loadable
- `FeaturePSIMonitor` — per-feature Population Stability Index drift monitoring: percentile-based binning (10 bins), streaming (rolling deque) and batch check modes, save/load .npz reference distributions, informational only (no signal blocking)
- `FeaturePSI` / `PSIDriftResult` — per-feature PSI result (psi, status, bin_details) and aggregate result (is_drifting, feature_results, top_drifting())
- `drift_scale.{drift_scale_from_psi, drift_scale_for}` + `psi_monitor.{save_psi_reference, load_psi_monitor}` — roadmap B2 Kelly-de-lever helpers: map a PSI drift result → a `>=1.0` factor that `directional._compute_quantity` divides `n_eff` by (more drift → smaller bet). `drift_scale_for(monitor, features)` is the shared `predict_full` emit one-liner (crypto + NFL/NHL/MLB/equities); `save/load_psi_monitor` are the trainer-write / model-load pair. All fail-soft → 1.0 / None (inert until a trainer writes `psi_reference.npz`). Economics/weather excluded (no trainer / no named-feature dict).
- `AdverseSelectionAnalyzer` — post-fill mid-price movement analysis at 5m/15m/60m horizons: DuckDB-backed multi-horizon adverse selection with from_dataframes() classmethod, AdverseSelectionResult (n_fills, mean_adverse per horizon, worst_horizon, is_severe)
- `AlphaDecayAnalyzer` — signal edge half-life tracking: DuckDB-backed, measures how quickly edge decays after signal generation
- `SettlementRuleEngine` — timezone-aware settlement zone detection for Kalshi crypto contracts (DST-correct via zoneinfo), `settlement_edge_boost()` linear interpolation for high-confidence near-settlement trades
- `CUSUMDetector` — Page's two-sided CUSUM with Welford online mean: detects structural breaks in price series, used by DirectionalStrategy for entry suppression during cooldown
- `LaSCalRecalibrator` — Bayesian label-shift recalibration (Schumacher et al.): P_t(Y=1|X) = P_s(Y=1|X) * (π_t/π_s) / Z, updates from market prices + settlements
- `AnomalyExplainer` — template-based explanations for 6 anomaly types (spike, drift, gap, stale, outlier, regime_change) + optional Claude API LLM enhancement for richer context
- `DataQualityMonitor` — parquet data quality checks: staleness (file age), completeness (NaN ratio), anomaly detection (Z-score), configurable per-fetcher thresholds, save/load JSON state
- `PnLAttributor` — strategy-level P&L decomposition: gross_edge, timing, execution_cost, net_edge per trade, settlement dedup, aggregated attribution reports
- `TransactionCostAnalyzer` — 3-way Perold/Bacidore slippage decomposition: spread_bps + timing_bps + impact_bps, per-exchange reports, extends ImplementationShortfallTracker
- `FlashCrashDetector` — composite CUSUM+VPIN+spread signal detector: owns internal CUSUMDetector (threshold=8.0), holds external VPINEstimator + SpreadDecomposition references, FlashCrashLevel IntEnum (OK=0, WARNING=1, CRITICAL=2+), wired as KillSwitch trigger (opt-in via enforce_flash_crash on RiskConfig)
- `FlashCrashConfig` — cusum_threshold=8.0, vpin_threshold=0.8, spread_multiplier=3.0, cooldown_seconds=600
- `CryptoSentimentFetcher` — CryptoCompare Social Stats API: Reddit/Twitter activity, contra-signal Kelly filter for sentiment divergence
- `NewsSentimentAnalyzer` — CryptoCompare News API headline keyword scoring: 15 bullish + 15 bearish terms, _score_headline() normalization to [-1,1], graceful degradation (default snapshot on fetch failure), 2 features (news_sentiment_score, news_sentiment_volume)
- `NewsSentimentConfig` — api_key, timeout=10, max_articles=50, lookback_hours=24
- `StreamingTrader` — WebSocket + REST dual-mode trader: real-time market data via WS with exponential backoff reconnect, automatic REST fallback
- `StreamingConfig` — WS configuration: reconnect_delay, max_reconnect_delay, fallback_to_rest
- `TwitterKOLMonitor` — TwStalker scrape → JaccardDedup → keyword/LLM sentiment → regime shift detection → IPC atomic write, 6 features (consensus_sentiment/confidence, bullish_ratio, regime_shift, shift_direction_enc, n_kols)
- `KOLMonitorConfig` — poll_interval_s=900, sentiment_shift_threshold=0.5, max_daily_llm_cost_usd=5.0, mirror_base_url (TwStalker)
- `KOLSentimentSnapshot` — frozen dataclass: per-KOL sentiment_score (-1 to 1), confidence, regime (bullish/bearish/neutral), key_themes
- `KOLSignal` — consensus across KOLs: weighted sentiment/confidence, bullish/bearish counts, regime_shift_detected, shift_direction
- `IbkrConnectivityMonitor` (May 2026) — long-running IB Gateway connectivity probe; staged checks (asyncio.open_connection TCP → ib_async connectAsync → managedAccounts non-empty), green/yellow/red hysteresis state machine (warning_threshold=3, critical_threshold=10), webhook fires only on state transitions to avoid storms. Atomic JSON state file (default `/tmp/sibyl-ibkr-connectivity.json`) for cross-process dashboard reads via `read_state_file()`. Runs as `sibyl-ibkr-connectivity.service` (user-scope), drives `/api/broker/ibkr/status` and the Live page Broker-connectivity widget.
- `ConnectivityStatus` — dataclass: state (green/yellow/red), host/port, last_probe_at/last_success_at/last_failure_at, last_error, consecutive_failures/successes, managed_accounts, probe_count/success_count/failure_count, last_elapsed_ms; `to_dict()` for JSON serialization.
- `ProbeResult` — single-cycle outcome: ok, stage (`tcp`/`handshake`/`accounts`/`ok`), error, managed_accounts, elapsed_ms.

## H-Series: Alpha, Risk, Ensemble, Execution

- `SVIVolSurface` — SVI parameterization (Gatheral 2004) fit to Deribit options chains: 5 features (ATM variance level, skew b*rho, curvature b*sqrt(1-rho^2), min-variance moneyness, smile width)
- `DollarBarAggregator` / `VolumeBarAggregator` — Information-driven bar sampling (De Prado AFML Ch.2): emit bars on cumulative dollar/volume thresholds, streaming carry-over buffers, `compute_dollar_bar_features()` for 4 features
- `DrawdownPredictor` — XGBClassifier on 9 daily trading metrics (win_rate, vol, consecutive_losses, vpin, regime, dd, sharpe, sortino, daily_pnl), `kelly_scale()` for defensive position sizing (not a risk layer)
- `TabPFNExpert` — In-context learning ensemble member wrapper for TabPFN, stores training data at inference time, .npy save/load, optional dependency (graceful skip)
- `denoise_covariance()` / `detone_covariance()` — Random Matrix Theory Marchenko-Pastur covariance denoising (De Prado MLAM Ch.2): replaces noise eigenvalues below MP upper bound with mean, preserves signal subspace, guarantees PSD
- `ImplementationShortfallTracker` — Perold (1988) / Bacidore (2003) execution cost decomposition: delay cost (half-spread at decision time) + market impact (remainder), benchmark matching, JSON persistence, aggregated stats
- `PropagatorModel` — Bouchaud power-law transient impact model: G(v,t) = eta * v^delta * t^(-gamma), OLS calibration from historical shortfall data, JSON save/load
- `PropagatorCostModel(DynamicCostModel)` — Propagator-based spread estimation extending DynamicCostModel, carries forward base cost model fields
- `KyleLambda` — Kyle (1985) rolling OLS regression Δp = α + λV + ε: estimates permanent price impact coefficient λ from (price_change, signed_volume) pairs, ring buffer, R² tracking, JSON save/load
- `AlmgrenChrissScheduler` — Almgren-Chriss (2001) optimal execution scheduling: sinh-formula closed-form trajectory, risk_aversion controls urgency (λ→0 = TWAP), expected_cost + cost_variance + objective, integer rounding
- `LiquidityFeatureExtractor` — Amihud (2002) illiquidity + Roll (1984) spread estimator: 4 features (amihud_20d/60d, roll_spread_20d/60d), interval-aware lookback scaling
- `LatencyTracker` — per-exchange rolling latency statistics: mean, p50, p95, p99, sample count, cost estimation from latency quantiles

## Research: CUSUM Features, Tail-GAN, TFT Ensemble

- `TFTCryptoModel` — Temporal Fusion Transformer for crypto probability prediction: LSTM encoder → multi-head self-attention → sigmoid output (~500K params), predict_proba() on (batch, lookback, features) sequences, save/load with config.json + tft_model.pt
- `_TFTNetwork(nn.Module)` — Internal PyTorch module: Linear projection → LSTM → MultiheadAttention → LayerNorm → output head
- `TFTTrainer` — Trains TFT on sliding-window sequences from parquet data: temporal val split, BCE loss, early stopping, NaN handling
- `TailGAN` — WGAN-GP for synthetic tail-risk training samples: Generator + Discriminator (3-layer MLPs), fits on extreme-quantile rows, generates (X, y) pairs for training augmentation
- CUSUM batch features — 5 features in CryptoFeatureExtractor: cusum_pos, cusum_neg, cusum_break_count, cusum_time_since_break_pct, cusum_max_stat (Page's two-sided CUSUM on log returns, threshold=0.15)

## Phase 8: Deep Learning

- `ChronosLiteModel` — Tokenized-OHLCV Transformer (~67K params): bins OHLCV returns into 64 tokens via quantile boundaries, positional encoding, 2-layer TransformerEncoder, 6th DirichletStacker expert. predict_proba() on (64, 5) OHLCV return sequences. save/load with config.json + chronos_lite.pt
- `_ChronosLiteNetwork(nn.Module)` — Internal PyTorch module: Embedding → PositionalEncoding → TransformerEncoder → mean pooling → MLP head → sigmoid
- `ChronosLiteTrainer` — Trains ChronosLite on OHLCV returns from parquet: sliding-window sequences, BCE loss, early stopping, NaN handling
- `NeuralRegimeDetector` — LSTM-based soft regime assignment (~13K params): distills HMM regime labels into neural network, predict_from_prices() returns {regime, bull_prob, neutral_prob, bear_prob}. Trained via HMM teacher labels, optional torch dependency
- `_NeuralRegimeNetwork(nn.Module)` — Internal PyTorch module: LSTM → Linear → Softmax (3-class: bull/neutral/bear)

## P1: Operational Hardening, iTransformer, LLM Signals, Multi-Domain Backtest

- `SignalCorrelationMonitor` — Rolling prediction-vs-outcome Pearson/rank correlation monitor: SettlementSubscriber protocol, AlertManager integration on degradation below threshold, CorrelationReport dataclass, rolling Brier score tracking. Config: window=100, pearson_threshold=0.15
- `VolatilityTracker` — EWMA realized vol from settlement P&L with kelly_scale() output: linear interpolation (target_vol→1.0, 2×target→min_scale), wired into DirectionalStrategy._compute_quantity() as multiplicative factor. Config: window=50, halflife=24.0, target_vol=0.10, min_kelly_scale=0.3
- `ITransformerModel` — Inverted attention transformer (Liu et al. 2024, ICLR) for crypto binary prediction: transposes (B,L,F)→(B,F,L), each feature is a token, TransformerEncoder over feature tokens, 9th DirichletStacker expert. predict_proba/predict_single, save/load with config.json + .pt. Default: d_model=64, n_heads=4, n_layers=2
- `_ITransformerNetwork(nn.Module)` — Internal PyTorch module: token_embed (Linear lookback→d_model) → learnable pos_embed → TransformerEncoder → mean pooling → GELU+Sigmoid head
- `ITransformerTrainer` — Trains iTransformer on sliding-window sequences from parquet: temporal val split, BCE loss, Adam optimizer, early stopping
- `PatchTSTTrainer` — Trains PatchTST on sliding-window sequences: same temporal val split + BCE + early stopping pattern as ITransformerTrainer, configurable patch_size/d_model/n_heads
- `MambaTrainer` — Trains Mamba SSM on sliding-window sequences: same temporal val split + BCE + early stopping pattern as ITransformerTrainer, configurable d_model/d_inner/d_state/conv_kernel
- `KANModel` — Kolmogorov-Arnold Network with B-spline basis functions (Cox-de Boor recursion) + residual SiLU stabilization, 10th DirichletStacker expert. predict_proba/predict_single, save/load with config.json + kan.pt. Default: grid_size=5, spline_order=3, hidden_dims=[64,32]
- `_KANLinear(nn.Module)` — Single KAN layer: B-spline basis expansion + learnable spline coefficients + residual SiLU path for training stability
- `_KANNetwork(nn.Module)` — Flatten (B,L,F) → KANLinear stack with LayerNorm + Dropout → Linear+Sigmoid head
- `KANTrainer` — Trains KAN on sliding-window sequences: same temporal val split + BCE + early stopping pattern as PatchTSTTrainer, configurable grid_size/spline_order/hidden_dims
- `RFEStabilityResult` — Dataclass: selected features, per-feature stability scores [0,1], n_bootstrap, threshold
- `RFEStabilitySelector` — Bootstrap-aggregated RFE: draws n_bootstrap 80% subsamples, runs sklearn RFE with XGBoost on each, keeps features selected in >stability_threshold fraction of runs. Complements BorutaSHAP
- `ClaudeNewsAnalyzer` — Claude haiku-based structured JSON news analysis: sentiment_score [-1,1], confidence [0,1], key_events extraction. Keyword fallback when API unavailable. Daily cost guard ($5/day default)
- `NarrativeRegimeDetector` — Keyword-based narrative regime classification from news events: 4-regime output (risk_on, risk_off, regulatory_fear, neutral) with confidence scores
- `LLMSignalCache` — Thread-safe TTL cache with daemon background refresh thread: LLMSignalSnapshot frozen dataclass with 7 features (news_sentiment, news_confidence, event_count, 4 regime booleans), configurable refresh interval and TTL
- `LLMSignalCacheConfig` — refresh_interval_seconds=300, ttl_seconds=600, max_daily_cost_usd=5.0, enabled=True
- `MultiDomainBacktester` — Portfolio-level cross-domain backtesting engine: per-domain Kelly simulation, portfolio Sharpe, max drawdown, diversification ratio, cross-domain Pearson correlation matrix. Configurable cost_per_round_trip_cents
- `DomainBacktestConfig` — Per-domain config: domain, weight (0=equal), kelly_fraction=0.10
- `DomainResult` — Per-domain metrics: n_bets, accuracy, brier, kelly_roi, sharpe, max_drawdown_pct, pnl_series
- `MultiDomainResult` — Portfolio metrics: portfolio_sharpe, portfolio_return, max_drawdown_pct, diversification_ratio, correlation_matrix, weights, summary() JSON export

## S2: BayesianExpert Framework

- `BayesianExpert` — ABC for R/Stan posterior → Python prior integration: `_load_posterior()`, `predict()`, `update_prior()`, `blend()`. Supports conjugate updating and subprocess R script execution. Per-domain subclasses load trained posteriors from `bayesian/` subdirectories
- `EconomicsBayesianExpert` — Regime-switching Stan model expert: loads posterior from R/Stan training pipeline, integrates with EconomicsPredictionModel via `bayesian_blend_weight`
- `WeatherBayesianExpert` — Conjugate normal-normal updating for per-city temperature/precipitation bias correction: posterior tracking per variable, `_bayesian_adjust()` integration with WeatherPredictionModel
- `NFLBayesianExpert` — NFL-specific bayesian expert with R training pipeline
- `CryptoBayesianExpert` — Crypto-specific bayesian expert with R training pipeline
- `MLBBayesianExpert` — MLB-specific bayesian expert with R training pipeline
- `NHLBayesianExpert` — NHL-specific bayesian expert with R training pipeline

## U1: Execution Alpha

- `LogitDiffusionParams` — parameters for logit jump-diffusion process: sigma, jump_intensity, jump_mean_logit, jump_std_logit, total_vol()
- `LogitDiffusionCalibrator` — EM algorithm separating jumps from diffusion in probability price history: threshold_z × σ√dt classification, iterative parameter estimation
- `implied_belief_vol()` — implied belief-volatility from market prices via Newton-Raphson on logit-space BS formula (analogous to options IV)
- `first_passage_prob()` — probability of event probability reaching target before expiry, reflection principle in logit space
- `is_post_jump()` — detects if most recent price change was a jump (|Δlogit| > threshold)
- `HawkesParams` — exponential-kernel Hawkes process parameters: mu (baseline), alpha (excitation), beta (decay), branching_ratio, is_stationary, steady_state_intensity
- `HawkesEstimator` — O(1) recursive Hawkes intensity tracker + MLE fitter (L-BFGS-B on log-likelihood). Online update() + current_intensity(), offline fit_mle()
- `ExecutionTimingAnalyzer` — per-contract-type hourly liquidity profiling: record_fill(), get_profile(), optimal_delay_hours() deferral recommendation, JSON persistence
- `LiquidityProfile` — hourly volume/fill_rate/spread arrays (24 slots), normalized(), best_hour()
- `MakerTakerOptimizer` — limit-vs-market decision via E[P&L] comparison: taker (certain fill − spread cost) vs maker (fill_prob × edge × decay − opportunity cost)
- `MakerTakerDecision` — frozen dataclass: style (maker/taker), expected_improvement_cents, maker_ev, taker_ev
- `ExecutionMLSelector` — XGBoost multiclass classifier for execution style prediction (10 features → ioc/limit_best/passive), falls back to "ioc" when unfitted, JSON save/load
- `ExecutionMLTrainer` — offline trainer for ExecutionMLSelector: fit(records) → fitted selector, XGBClassifier with multi:softmax objective
- `ExecutionQualityTrigger` — rolling edge capture ratio monitoring: record_trade(predicted_edge, captured_edge), should_retrain() when ratio < threshold over min_trades
- `ExecutionQualityRefitTrigger` — RefitTrigger protocol adapter wrapping ExecutionQualityTrigger: on_settlement() extracts edge metadata, emits RefitRecommendation

## V1: eSSVI, NeuralStacker, BAW, MAE Pretrainer

- `ESSVIParams` — dataclass: eta (vol-of-vol), rho (skew), gamma (term structure power) for extended SSVI surface parameterization
- `ESSVIFitter` — fits eSSVI global surface parameterization (Hendriks & Martini 2019) across multiple expiry slices via L-BFGS-B optimization. Requires ≥2 distinct expiries with ≥3 strikes each. Extracts 3 features: term_slope, power_law_gamma, vol_of_vol
- `NeuralStacker` — MLP ensemble combiner: numpy-only backprop (no torch dependency), configurable hidden layers, BCE loss with early stopping. `fit(expert_predictions, labels, context)` / `combine(expert_probs, context)` / `save/load` (JSON config + NPZ weights). Alternative to DirichletStacker for context-dependent weighting
- `BAWPricer` — Barone-Adesi & Whaley (1987) American option approximation: Newton-Raphson critical price S*, early-exercise premium A₂·(S/S*)^q₂, `price_call()` → BAWResult, `implied_probability()` for binary contracts. 4th method in OptionsImpliedCalculator consensus (weight 0.6)
- `BAWResult` — dataclass: european_price, american_price, early_exercise_premium, critical_price, implied_prob
- `MaskedAutoencoderNetwork` — Transformer-based MAE for time-series pretraining: patch embedding + positional encoding + TransformerEncoder (matches PatchTST for weight transfer), learnable mask_token, MSE loss on masked patches. `forward_pretrain(x, mask_ratio)` → scalar loss, `get_encoder_state_dict()` for transfer
- `MaskedAutoencoderPretrainer` — orchestrates self-supervised pretraining on unlabeled OHLCV sequences: `_build_sequences()` sliding windows, `pretrain()` training loop with early stopping, saves `pretrained_encoder.pt`. Optional Phase 0.5 in crypto training pipeline (--pretrain flag)

## X1: Execution Module Wiring

- `DXBridgeConfig` — config dataclass for OCaml derivatives engine IPC bridge: enabled, base_dir (`/tmp/sibyl-dx/`), heartbeat_interval_s, position_stale_s, signal_instruments. Opt-in via `[dx_bridge]` TOML section
- `ExecutionQualityConfig` — config dataclass for execution quality monitoring retrain trigger: enabled, min_trades, edge_capture_threshold. Wired to SettlementBus via `[execution_quality]`
- `HawkesConfig` — config dataclass for Hawkes self-exciting point process: enabled, mu (baseline), alpha (excitation), beta (decay). Wired to LiveTrader `_on_fill` path via `[hawkes]`
- `ExecutionTimingConfig` — config dataclass for execution timing analyzer: enabled, max_deferral_hours, liquidity_threshold. Defers signals to liquid windows in LiveTrader `_handle_market_data` via `[execution_timing]`
- `MakerTakerConfig` — config dataclass for maker/taker optimizer: enabled, fee_cents, expected_queue_hours. Overrides order style in LiveTrader signal pipeline via `[maker_taker]`
- `ExecutionMLConfig` — config dataclass for XGBoost execution ML selector: enabled, model_path. Predicts order type in LiveTrader pre-submit via `[execution_ml]`
- `DirectionalConfig.use_logit_diffusion` — opt-in logit jump-diffusion post-jump edge scaling (logit_jump_scale multiplier)
- 4 logit diffusion features added to crypto extractor: `logit_sigma`, `logit_jump_intensity`, `logit_total_vol`, `logit_post_jump` (159 total features)

## Y1: Equities Domain + Alpaca Exchange

- `EquitiesDomainPlugin` (`domains/equities/plugin.py`) — domain plugin for US equities; routes ticker-format contracts
- `EquitiesContractParser` (`domains/equities/parser.py`) — matches 1-5 letter tickers (A-Z, optional .class suffix)
- `EquitiesMarketScanner` (`domains/equities/scanner.py`) — scans universe for outperformance signals
- `ClaudeEquityAnalyst` (`domains/equities/llm_analyst.py`) — 15-signal structured LLM analysis with parquet cache
- `EquitiesFeatureExtractor` (`domains/equities/features/extractor.py`) — 80-120 features (technical + fundamental + LLM-derived + insider + macro)
- `EquitiesPredictionModel` (`domains/equities/model.py`) — XGBoost outperformance model
- `AlpacaClient` (`exchanges/alpaca/client.py`) — MarketClient for Alpaca: equity spot + options (chain/snapshot/order), fractional shares, paper/live mode
- `AlpacaAuth` (`exchanges/alpaca/auth.py`) — API key auth (2 headers), paper/live/data URL dispatch
- `AlpacaOptionsContract` / `AlpacaOptionsSnapshot` (`exchanges/alpaca/schemas.py`) — options chain and NBBO quote dataclasses
- `PublicClient` (`exchanges/public/client.py`) — MarketClient wrapping official `publicdotcom-py` SDK: equities/options/crypto/ETF/bonds, commission-free, extended hours, price streaming, strategy preflight, fractional/notional orders, multi-leg options
- `PublicAuth` (`exchanges/public/auth.py`) — Bearer token auth via SDK; `from_env()` factory, produces `ApiKeyAuthConfig` for SDK token lifecycle
- `Side.BUY` / `Side.SELL` (`markets/base.py`) — equity order sides added to existing YES/NO enum
- `ContractType.EQUITY` / `ContractType.ETF` / `ContractType.EQUITY_OPTION` — asset class enum values

## Z1: Portfolio Integration + Dashboard Service

- `PortfolioOrchestrator` (`trading/portfolio_orchestrator.py`) — unified HRP + EntropyPooling + CorrelationRegime pipeline → allocation.json
- `AllocationConfig` (`config/schema.py`) — allocation pipeline config: total_bankroll_cents, rebalance_interval_days, entropy/correlation settings

## DX-Alpaca: OCaml Alpaca Equity Options

- `Alpaca` exchange variant (`ocaml/lib/contract/instrument.ml`) — new exchange type, compiler-enforced exhaustive matches
- `Alpaca.parse_occ_symbol` / `occ_symbol_of_option` (`ocaml/lib/exchange/alpaca.ml`) — OCC symbol parser (AAPL250620C00150000 ↔ Option)
- `Alpaca_auth` (`ocaml/lib/exchange/alpaca_auth.ml`) — env var credentials, paper/live/data URL dispatch
- `Alpaca_rest` (`ocaml/lib/exchange/alpaca_rest.ml`) — HTTP transport with retry/rate-limit
- `Alpaca_client` (`ocaml/lib/exchange/alpaca_client.ml`) — full EXCHANGE interface: connect, place_order, cancel, positions, orderbook, balance
- Portfolio multiplier fix (`ocaml/lib/trading/portfolio.ml`) — Greeks scaled by qty × multiplier (100 for equity options)
- `OptionsSignalGenerator` (`domains/equities/options_signals.py`) — converts directional forecasts → ATM option signals → IPC JSON for OCaml signal_consumer
- `OptionsSignal` — dataclass: symbol, underlying, direction, confidence, option_type, strike, expiry, quantity, source

### Supervisor (`src/sibyl/supervisor/`)
- `SupervisorConfig` (`config.py`) — configuration for autonomous paper trading oversight
- `SupervisorState` (`state.py`) — persistent state tracking for supervisor
- `SupervisorWatcher` (`watcher.py`) — 5-min scanner: paper state monitoring, settlement replay, refit queue
- `SupervisorRetrainer` (`retrainer.py`) — subprocess train → validate → deploy pipeline
- `SupervisorAnalyst` (`analyst.py`) — daily Claude Haiku diagnosis + meta-learning
- `InterventionTracker` (`intervention_tracker.py`) — meta-learning from supervisor actions
- `ValidationResult` + `validate_candidate()` (`validation.py`) — model validation gates for supervisor-driven retraining

## Final-11: DL Architecture Expansion + gRPC Serving

### Learning Infrastructure
- `DeviceManager` (`learning/device.py`) — GPU/CPU auto-detection with memory tracking, ROCm/CUDA/MPS support, singleton pattern, memory_stats() reporting
- `TemporalContrastiveEncoder` (`learning/temporal_contrastive.py`) — TS2Vec hierarchical contrastive learning: multi-scale temporal + instance-level contrastive loss, timestamp masking, variable-length input, encode() for representation extraction
- `TransformerExpert` (`learning/transformer_expert.py`) — TransformerXL autoregressive forecasting expert: segment-level recurrence (memory cache), relative positional encoding, DirichletStacker-compatible predict_proba/predict_single
- `TransformerTrainer` (`learning/transformer_trainer.py`) — trains TransformerExpert on sliding-window sequences: temporal val split, BCE loss, early stopping, memory warmup
- `MultiTaskLearner` (`learning/multi_task.py`) — shared-trunk multi-head joint training: configurable shared backbone + per-task heads, task-weighted loss combination, shared representation learning across prediction targets
- `MultiTaskTrainer` (`learning/multi_task_trainer.py`) — trains MultiTaskLearner: multi-objective optimization, per-task metrics tracking, shared feature extraction

### Crypto DL Experts
- `DiffusionModel` (`domains/crypto/diffusion_model.py`) — denoising diffusion probabilistic model for time-series forecasting: forward noise process, learned reverse denoising, configurable noise schedule, predict_proba() via sample averaging
- `DiffusionTrainer` (`domains/crypto/diffusion_trainer.py`) — trains DiffusionModel: MSE denoising loss, noise schedule annealing, early stopping
- `FinCastExpert` (`domains/crypto/fincast_expert.py`) — multi-horizon temporal fusion forecasting: variable selection, temporal attention, multi-step prediction with quantile outputs
- `GNNModel` (`domains/crypto/gnn_model.py`) — graph neural network for cross-asset dependency modeling: asset-to-asset correlation graph, message passing, node-level prediction aggregation
- `GNNTrainer` (`domains/crypto/gnn_trainer.py`) — trains GNNModel: graph construction from correlation matrix, BCE loss, early stopping
- `RAGAssistant` (`domains/crypto/rag_assistant.py`) — retrieval-augmented generation for market research: document ingestion, semantic search, LLM-powered synthesis
- `RAGRetriever` (`domains/crypto/rag_retriever.py`) — vector store retriever: TF-IDF + optional transformer embeddings, similarity search, relevance scoring
- `ChartVisionAnalyzer` (`domains/crypto/chart_vision.py`) — CNN-based chart pattern recognition: OHLCV-to-image rendering, pattern classification, confidence scoring
- `OnChainLLMAnalyzer` (`domains/crypto/onchain_llm.py`) — LLM-powered on-chain flow analysis: whale tracking, exchange flow interpretation, structured JSON output

### TFT v2 Improvements
- `TFTModel` v2 (`domains/crypto/tft_model.py`) — enhanced Temporal Fusion Transformer: improved variable selection, interpretable attention, multi-horizon forecasting

### gRPC Model Serving
- `ModelServingServer` (`serving/server.py`) — gRPC model serving: load/predict/health endpoints, concurrent model management
- `ModelServingClient` (`serving/client.py`) — async gRPC client: predict(), health_check(), model listing
- `ServingManifest` (`serving/manifest.py`) — model artifact packaging: metadata, dependencies, versioning (InputSpec/OutputSpec/DeviceRequirements sub-dataclasses)
- `ModelLoader` (`serving/model_loader.py`) — dynamic model loading: artifact unpacking, class instantiation, GPU placement

### OCaml Extensions
- `Exotic` module (`ocaml/lib/pricing/exotic.ml`) — exotic option pricing: barrier, Asian, lookback, digital options
- `Combinator` module (`ocaml/lib/contract/combinator.ml`) — contract combinator algebra: composable payoff structures

### Copy Trader (OCaml + Python)
- `Copy_trader` (`ocaml/lib/trading/copy_trader.ml`) — OCaml strategy: reads leader signals from IPC, filters by mode (Mirror/Convergence/Selective), ranks by convergence×ROI, sizes via Kelly with convergence boost, tracks positions, mirrors leader exits
- `leader_signal` / `leader_exit` / `leader_signal_queue` (`ocaml/lib/ipc/message.ml`) — IPC types for wallet monitor → copy trader communication
- `Bridge.read_leader_signals` / `clear_leader_signals` (`ocaml/lib/ipc/bridge.ml`) — IPC bridge methods for leader signal file I/O
- `PolymarketWalletMonitor` (`domains/crypto/polymarket_wallet_monitor.py`) — Python service: polls Polymarket Data API, tracks top wallets, detects trades via position diffing, computes convergence across leaders, writes atomic IPC JSON
- `classify_bucket` / `compute_convergence` (`domains/crypto/polymarket_wallet_monitor.py`) — wallet classification (conviction/specialist/active_trader/grinder/market_maker) and multi-leader convergence detection
- `CopyTradeExecutor` (`execution/copy_trade_executor.py`) — domain-agnostic copy trade executor: 11 Kelly overlays (model blend, Bayesian belief, leader correlation, regime sizing, maker positioning, herding penalty, vol scaling, Thompson bandit), stale signal gate, smart venue routing, IPC position sync, edge capture tracking, exit management (time-decay/profit-take/stop-loss), dynamic slippage (spread+TTR scaling), partial scale-out, edge capture feedback into Kelly, market-pair portfolio correlation, independent vol scaling toggle
- `CopyExecutorConfig` (`execution/copy_trade_executor.py`) — config dataclass: kill switch, cross-exchange, model blend alpha, regime sizing, maker positioning, Thompson vs Bayesian toggle
- `LeaderScorer` (`execution/leader_scorer.py`) — rolling trade performance scoring: composite (win_rate + sharpe + drawdown + domain affinity), alpha decay detection (3-bucket slope), recency-weighted win rate (exponential decay halflife=14d), decay penalty (20% on >10pp gap), short-term drift detection (last N trades WR < 0.3 → penalty)
- `LeaderSettlementTracker` (`execution/leader_settlement_tracker.py`) — SettlementBus subscriber: matches settlements to tracked leader trades, Beta(α,β) Bayesian updating, JSON sidecar persistence for beliefs
- `LeaderBanditSelector` (`execution/leader_bandit.py`) — Thompson sampling for leader allocation: Beta-distributed arms, sample_weight() draws from posterior (stochastic Kelly multiplier), JSON persistence, explore/exploit tradeoff
- `LeaderCorrelationTracker` (`execution/leader_correlation.py`) — pairwise leader outcome correlation + market-pair portfolio correlation: rolling correlation matrix, convergence_discount() for correlated leaders, portfolio_correlation_discount() for correlated markets (Kish ESS)
- `AdversarialDetector` (`execution/adversarial_detector.py`) — adversarial pattern detection: pump-and-dump (rapid entry/exit pattern), herding velocity (multiple leaders same token), market impact cap

### Festina Operating Mode (ADR-002, production)
- `ConvictionComposite` (`trading/festina/__init__.py`) — weighted source blender with normalized weights, EWMA decay per source freshness, `missing_source_policy` (`redistribute`/`zero`/`drop`)
- `ConvictionScore` (`trading/festina/__init__.py`) — frozen dataclass: composite, by_source (post-weight contributions), `raw_magnitudes` (pre-weight signal — added for autofit backfill), acceleration, missing_sources, n_sources, timestamp
- `verdict_from_score()` (`trading/festina/__init__.py`) — composite + acceleration → HOLD/WATCH/TRIM/EXIT, with acceleration-driven tier shifts
- `SignalSource` (ABC, `trading/festina/sources.py`) — fetch+score contract; concrete sources in `domains/equities/festina/`
- `FestinaSourcePerformanceTracker` (`trading/festina/autofit.py`) — in-memory accumulator; `stats()` returns per-source IC IR
- `autofit_weights()` (`trading/festina/autofit.py`) — Bayesian-shrinkage IR-weighted refit with min-periods linear ramp; clips negative IR to 0
- `excess_forward_return()` (`trading/festina/forward_returns.py`) — pure helper: T+H excess vs benchmark, trading-day snap, slippage cap, delisting tolerance
- `iter_observations()` (`trading/festina/backfill.py`) — generator over historical festina_runs → SourceObservation; per-row mode dispatch (raw/proxy/auto); `BackfillStats` mutable counter
- `ConvictionAllocator` (`trading/festina/allocator.py`) — long-only convex QP via scipy SLSQP; `AllocatorConfig` carries max_position, max_positions, min_conviction, gross_exposure (inequality), sector_caps, turnover_penalty (L1-smoothed), prior_weights
- `_feasible_x0()` (`trading/festina/allocator.py`) — sector-cap-aware initial point; greedy fill respecting per-name caps. Critical: all-equal x0 silently violates sector caps from infeasible start
- `plan_orders()` (`trading/festina/executor.py`) — pure planner: target_weights + current_positions + prices + verdicts → OrderPlan. EXIT closes, TRIM actively reduces by `trim_reduction_factor=0.25`, HOLD/WATCH respects allocator. Reduce-only sells, sells-before-buys
- `OrderIntent`, `OrderPlan` (`trading/festina/executor.py`) — output dataclasses with skipped_below_min_trade/no_price/zero_diff diagnostics
- `idempotency_key()` (`trading/festina/executor.py`) — `f"festina:run={run_id}:{ticker}:{side}"`
- `rank_correlation()`, `average_ranks()` (`trading/festina/_stats.py`) — pure-Python Spearman shared with autofit + composite-IC backtest
- `FestinaRunRepository` (`trading/festina/repo.py`) — insert_run_and_shadow (atomic), get_latest, iter_runs_in_window, set_operator_override, upsert_composite_stats, upsert_source_stats, get_source_stats
- `FestinaShadowPortfolio` (`trading/festina/shadow.py`) — run-recommendation ledger, get_positions, get_ticker_history
- `FestinaShadowPnL` (`trading/festina/shadow_pnl.py`) — **2026-05-21 audit Phase 3**: hypothetical-P&L tracker. `seed_run()` writes one row per (ticker, cohort, horizon ∈ {30,60,90}) at entry, captures close prices via `EquityDataStore`. `mature(as_of)` walks pending rows whose horizon clock has elapsed, fills exit + excess return % + hypothetical PnL via `excess_forward_return()`. Two cohorts: `festina_composite` (verdict-weighted: HOLD=+1, TRIM=-0.25, EXIT=-1 × $10k notional) and `equities_v7_baseline` (equal-weight top-N). Drives the Festina-page Realized P&L + composite-vs-baseline attribution widgets and the `/api/festina/pnl` endpoint. Daily `sibyl festina mature` timer (`sibyl-festina-mature.{service,timer}`)
- `FestinaStalenessCheck` (`trading/festina/staleness.py`) — source-freshness probe wired to SupervisorWatcher
- `composite_rank_ic()`, `aggregate()`, `CompositeICRow`, `CompositeICSummary` (`backtesting/festina_ic_backtest.py`) — per-run cross-sectional Rank IC of the *composite* (autofit measures per-source); aggregates mean IC, IC IR, hit rate
- `compute_sleeve_nav()`, `load_sleeve_nav_readonly()`, `FestinaSleeveLedger`, `SleeveNavResult` (`trading/festina/sleeve_nav.py`, ADR-020 #1072) — festina-ISOLATED live-sleeve NAV for the drawdown gates. Reconstructs festina's OWN Public.com sleeve (membership = live `order_id`s from OrderLedger; truth = `PublicClient.get_fills`; accounting = replay through `PnLTracker` FIFO seeded with `--capital`; marking = `EquityDataStore` close) so `--additive` commingling doesn't false-trip on deposits/non-festina moves. `compute_sleeve_nav` = CLI Item ② gate (fail-CLOSED, **sole checkpoint writer** `data/festina_sleeve_pnl.json`, booked-fills map piggybacks `tracked_orders`, incremental idempotent reconcile on cumulative `(qty, notional_cents)`, reduce-only SELL clamp); `load_sleeve_nav_readonly` = 15-min auto-trip (**pure-read**, no broker, fail-SOFT). NAV = `total_equity_cents` = cash + Σ(net_qty×mark), cost-basis-convention-invariant for the long-only reduce-only book
- `update_live_drawdown()`, `load_hwm()`, `SLEEVE_HWM_FILENAME` (`trading/festina/live_hwm.py`, ADR-020 #1064/#1072) — live drawdown vs persisted high-water-mark; `basis="sleeve"` + separate `festina_sleeve_hwm.json` so the sleeve peak never reads the stale whole-account `festina_live_hwm.json`. `_festina_live_dd` (`monitoring/strategy_kill_switch.py`) consumes it pure-read; `DEFAULT_TRIP_THRESHOLDS['festina']=0.20` (above the execute-path halt). Supporting read-only accessors: `PnLTracker.position_quantity`/`open_contract_ids`, `OrderLedger.all_records`

## Research Loop (idle-compute factory, Apr 2026)
- `ResearchQueue` (`research/queue.py`) — PG-backed ticket queue with 6 kinds (AUDIT/HYPOTHESIS/TOURNAMENT_RUN/EXPLAIN/SENTIMENT_LABEL/ADVERSARIAL_VALIDATION). enqueue/claim_next (FOR UPDATE SKIP LOCKED, concurrency-safe)/complete/fail/cancel; read-side stats/recent_outcomes/list. Backed by migration 008.
- `Ticket` (`research/queue.py`) — dataclass for queue rows; from_row deserializer handles dict-or-string JSONB
- `ChallengerSpec`, `RoundResult`, `LeaderboardEntry`, `TournamentState` (`research/tournament.py`) — tournament data model
- `EquityTournament` (`research/tournament.py`) — challenger management, round recording, leaderboard math, JSON state persistence with atomic writes; consecutive_lead_streak + 4-gate eligibility (mean IC > baseline+delta, streak >= required, DSR >= 0.5)
- `deflated_sharpe_ratio()` (`research/tournament.py`) — Bailey & López de Prado (2014) DSR; pure-Python (math.erfc, no scipy); penalizes best-of-N selection bias
- `DSR_TRIALS_CAP = 500` + `Tournament._effective_n_trials(concurrent)` (`research/tournament.py`, #1142) — the multiple-testing `n_trials` fed to BOTH the DSR and the Šidák family-wise correction is the count of *concurrent active* challengers clamped to `[1, DSR_TRIALS_CAP]` (`max(min(concurrent, 500), 1)`), NOT the monotonically-growing all-time `cumulative_trials` (#35). Corrects the un-promotability ratchet: a lifetime-family count would tighten the deflation forever and eventually reject every challenger regardless of merit. Replaces the lifetime-family variant (#1141) that the full 7-model panel reversed.
- `score_round_for_challenger()` (`research/tournament.py`) — real walk-forward IC: ValueScorer × forward returns × Spearman rank correlation; reuses `EquityDataStore.load_prices` for PIT discipline. `RoundResult.notes` now carries train-on-demand fallback markers (see `_equities_scorer` below).
- `_equities_scorer()` (`research/tournament_registry.py`) + `train_challenger_model` / `build_challenger_trainer_config` / `challenger_feature_allowlist` (`domains/equities/challenger_trainer.py`) — **train-on-demand flywheel closure** (v1.1, flywheel-audit #3). Score-time ablation (`feature_subset`) can only RESTRICT the parent's features, so a `feature_additions` challenger would score the byte-identical `equities_v7` parent and never win on merit. The scorer now trains a *cheap* LightGBM variant (n_estimators=60, v7-faithful LambdaRank/252d, v8-levers OFF, no Boruta/PBO/multi-horizon) into `models/<challenger>/` once (atomic `.training`-staging + rename so a mid-train crash never leaves a half-written cache), points `model_dir` at it, and clears the subset. **Fail-soft**: any training error, or a `feature_additions` the extractor can't materialize (materializability guard), scores the parent baseline and stamps `RoundResult.notes` so the leaderboard distinguishes a fallen-back challenger from a legitimately uncompetitive one. Never auto-promotes — a tournament winner still passes the full ADR-005 gate + operator sign-off.
- `render_digest()`, `render_json()` (`research/digest_renderer.py`) — Telegram-ready Markdown/JSON summary of 24h research-loop activity; fits in <4096 chars Telegram limit
- `queue_*_impl` + `queue_promote_impl` (`cli/research_cli.py`) — CLI plumbing for `sibyl research queue ...` and `sibyl research promote <model>` (4-gate enforcement before model_registry.promote)

## ChatOps × Portal Integration (Apr 2026)
- `ChatActions` (`chat_ops/actions.py`) — PG-backed action queue. 5 kinds (HALT/GATE/TRADE/PROMOTE/DEPRECATE) × 5 statuses (pending/confirmed/denied/expired/consumed). Methods: request, confirm, deny, mark_consumed, expire_pending, pending, consumable, list_recent, session_cumulative_notional, get. Atomic SQL guard `WHERE status='pending' AND expires_at > now()`. Optional `event_hook` for live fan-out to portal's LiveEventBus.
- `ChatAction` (`chat_ops/actions.py`) — dataclass for chat_actions rows; from_row deserializer handles dict-or-string JSONB; `is_expired` property for cron sweep
- `EventHook` type alias (`chat_ops/actions.py`) — `Callable[[dict[str, Any]], None]`; loose-typed so module never depends on FastAPI/Starlette
- `ChatActionsListener` (`chat_ops/notify_listener.py`) — daemon thread LISTENing on `chat_actions_changed`. Forwards parsed notifications to `on_event` callback (typically `bus.publish_sync`). Reconnects with exponential backoff capped at 30s. Closes the cross-process gap (CLI subprocess, Telegram-driven approvals) where in-process event_hook can't fire.
- `LiveEventBus.publish_sync` (`monitoring/portal_routes.py`) — sync entry-point that schedules `publish` onto the running asyncio loop via `create_task`; drops silently if no loop in thread
- `_chat_action_to_dict`, `_list_intake_dir`, `_safe_source_name` (`monitoring/portal_routes.py`) — serialization + filesystem helpers for the 8 chat-ops endpoints
- migration 009 (`migrations/versions/009_chat_actions.py`) — chat_actions table + 3 indexes (pending kind+status+expires_at, consumable kind+status+resolved_at, session_id+kind+requested_at)
- migration 010 (`migrations/versions/010_chat_actions_notify.py`) — `chat_actions_notify()` trigger function + `trg_chat_actions_notify` AFTER INSERT OR UPDATE trigger emitting `pg_notify('chat_actions_changed', json)` with `{op, action_id, kind, status, session_id}`
- `halt_consumer.consume_pending_halts()` (`risk/halt_consumer.py`) — cron-driven consumer: reads confirmed HALT actions, writes /tmp/sibyl-dx/halt.json sentinel via DXBridge, marks consumed
- `promote_consumer.consume_pending_promotes()` (`research/promote_consumer.py`) — cron-driven consumer: reads confirmed PROMOTE actions, calls registry.promote, marks consumed
- `TradeApprovalGate` (`execution/trade_approval.py`) — cumulative-per-session $1k threshold; `check()` projects new notional against `session_cumulative_notional`, requests TRADE chat-action if over, blocks-and-polls up to `SIBYL_TRADE_APPROVAL_TIMEOUT_SECONDS` (default 300s)
- `request_gate_actions`, `collect_resolved`, `build_overrides` (`trading/festina/gate_chat.py`) — Festina gate via Telegram: writes GATE chat-actions for each ticker with verdict-bearing payload, blocks up to 2h for operator decisions, builds operator_override JSONB
- `voice_intake.intake_voice()` (`research/voice_intake.py`) — claude --print transcribe + classify (factor/paper/observation/other) → HYPOTHESIS/AUDIT ticket dispatch
- `photo_intake.intake_photo()` (`research/photo_intake.py`) — claude --print OCR + paper detection → HYPOTHESIS ticket if arxiv_id/paper_url found
- `BrowserPlaywright`, `ScrapeResult`, `register`, `scrape_source` (`research/browser_scrapers/base.py`) — Playwright scraper substrate via OpenClaw browser plugin (port 18791); subprocess injection seam for testability

## Self-Improving Flywheel + Cross-Side Lessons Loop (Apr 2026)
- `route_anomaly()`, `RouteDecision` (`learning/anomaly_router.py`) — pure dispatch table mapping settlement/drift_detected/flash_crash/alpha_decay/regime_change → ticket kinds (EXPLAIN/HYPOTHESIS/AUDIT). Per-day dedup keys, no I/O.
- `AnomalyToTicketSubscriber` (`learning/anomaly_to_ticket.py`) — PgEventBus subscriber + `handle()` for non-settlement publishers. Owns 24h rolling dedup + sliding 50/day rate cap. Best-effort writes to research_queue + audit_trail + lessons (kind='anomaly').
- `LessonsStore`, `Lesson`, `VALID_KINDS` (`learning/lessons.py`) — PG-backed cross-side knowledge store (migration 011). 7 kinds × source-tagged rows × superseded_by chain. `list_recent()` supports SQL LIKE patterns for sources (typical Mac-querying-gmk shape). `supersede()` preserves provenance.
- `AutoPromoteDecision`, `EquityTournament.is_auto_promotable`, `auto_promote_eligible()` (`research/tournament.py`) — strict-gate auto-promotion: DSR ≥ 0.6 AND streak ≥ 4 AND mean_ic > baseline + 0.02 → shadow_production + audit_trail + Telegram announce + 24h rollback via DEPRECATE. Writes kind='auto_promotion' lesson.
- `send_telegram_text()` (`chat_ops/telegram_sender.py`) — fire-and-forget plain text send for auto-actor announcements (vs the inline-keyboard ChatAction send).
- `ChatActionsListener` (`chat_ops/notify_listener.py`) — daemon thread LISTENing on chat_actions_changed PG NOTIFY; forwards parsed events to portal's LiveEventBus via `loop.call_soon_threadsafe`. Reconnects with exponential backoff.
- `auto_promote_impl()` (`cli/research_cli.py`) — `sibyl research auto-promote` CLI: dry-run table + real run with audit + Telegram + JSON last-line for cron consumers.
- `emit_lesson_impl()`, `status_lessons_impl()` (`cli/lessons_cli.py`) — `sibyl lessons emit` (used by gmk routines via `_lib_lessons.sh` bash helper) + `sibyl status lessons` read CLI (Rich table or --json).
- migrations 011 (`migrations/versions/011_lessons.py`) — lessons table + 3 indexes (kind+created_at, source+created_at, partial domain+kind+created_at).
- `scripts/mac_session_debrief.py` — Mac Stop hook: builds session debrief from git log + status + memory delta, POSTs to /api/portal/lessons (bearer auth from `~/.config/sibyl/dashboard_token`); falls back to `~/.claude/projects/.../sessions/<id>/debrief.jsonl` when portal unreachable.
- `scripts/weekly_lessons_synthesis.py` — Sun 12:00 UTC synthesizer. `_build_synthesis_prompt` + `_call_claude` + `_parse_synthesis` + `_write_synthesis_lesson` + `_enqueue_hypotheses`. Reads 7d of lessons, calls `claude --print`, writes kind='synthesis' + up to 5 HYPOTHESIS tickets with provenance via `links.source_lesson_ids` and `payload.source_synthesis_lesson_id`.
- `deploy/claude-routines/_lib_lessons.sh` — bash helper sourced by routines: `emit_lesson_routine_outcome` (uses ROUTINE_SUMMARY/ROUTINE_DETAIL_JSON/LESSON_DOMAIN env vars) + `emit_lesson_generic` (any kind). Resolves SIBYL_BIN, swallows errors via `|| true`.
- `service_failure_digest.run_digest`, `extract_cause_hint`, `is_failure` (`research/service_failure_digest.py`) — SSL #5: walks sibyl-*.service units, applies 10 cause-pattern heuristics, enqueues OPS_TICKET per failed unit (idempotent via `open_units_in_queue`).
- `architect.heartbeat.write_heartbeat`, `is_active` (`architect/heartbeat.py`) — atomic JSON marker for architect↔supervisor-watch coordination (orchestrator-active gate).

## Positions Ledger (PR #19, May 2026)

- `IbkrReconciler` (`src/sibyl/positions/reconcilers/ibkr.py`) — pulls live equities/options/futures positions from IBKR Gateway via `ib_async`, tags each with `asset_class` + `domain`, writes to the positions_ledger. OPT multiplier=100 fix in this PR. Smoke-tested on gmk paper account DUQ819212.
- `PaperStateReconciler` (`src/sibyl/positions/reconcilers/paper.py`) — reads `data/paper_*_state.json` files, projects them onto the canonical positions_ledger. Bridges per-domain paper traders to the unified view used by the dashboard.
- `AlpacaReconciler` (`src/sibyl/positions/reconcilers/alpaca.py`) — REST-pull of Alpaca paper equities into the ledger. Phase 1.4b.
- `KalshiReconciler` (`src/sibyl/positions/reconcilers/kalshi.py`) — prediction-market positions ingest. Phase 1.4c.
- `DriftEvaluator`, `Breach`, `DEFAULT_POLICY` (`src/sibyl/positions/drift.py`) — declarative policy of (max_drift_pct, max_age_s) per asset_class; emits Breach events on excursion.
- `PositionsLedger` (`src/sibyl/positions/ledger.py`) — Python API for the migration-014 `positions_ledger` table. Single canonical truth across domains and brokers.

## Dashboard Decision-Support (PR #69, May 2026)

- `HaltContext`, `list_active_halts()`, `_REASON_TO_LAYER`, `_RECOVERY_HINTS` (`src/sibyl/monitoring/decision_support.py`) — pure functions composing kill-switch reason strings + paper-state flags + halt files into one operator-facing dataclass with recovery_checklist. Used by `/api/portal/halts/active`. Caught the 2026-05-13 "auto_halt with halted_at=null" black-hole pattern.

## Freshness Pattern (PR #80/#82/#84, May 2026)

- `_write_last_check_sidecar()` (`src/sibyl/domains/equities/ingestion.py`) — module-level helper. Writes `<dir>/.last_check` JSON sidecar with `{checked_at, source, universe_size, tickers_with_signals, optional global_records_seen}`. Called at the end of every event-driven sparse ingest method (11 direct + ~8 via the generic helper). Decouples "ingest verified" from "data changed" — fixes the rolling-window-API-drops-quiet-tickers pattern that surfaced via UW's `/screener/analysts` 500-row cap.
- `DashboardDataReader.read_data_freshness()` (`src/sibyl/monitoring/ops_dashboard.py`) — extended for the sidecar pattern: `mtime = max(canary_mtime, newest_sibling_mtime, sidecar_mtime)`. Backwards-compatible (no sidecar present → ignored).

## Phase 4 — Per-Sample Streaming Residuals (May 2026)
- `StreamingResidualLearner` (ABC, `learning/online_learners.py`) — abstract per-domain interface (`partial_fit` / `predict` / `state_dict` / `load_state_dict`). Mini-batch buffer (default N=5) flushes to per-sample updates; never raises into the live trader.
- `RiverPassiveAggressiveLearner` (`learning/online_learners.py`) — v1 concrete using `river.linear_model.PassiveAggressiveRegressor` (no LR tuning). Uses plain-`dict` state shape rather than `river.utils.VectorDict` (private API workaround caught in CI mypy pass).
- `StreamingBlendGate` (`learning/streaming_blend.py`) — Phase 4b safety primitives: `warmup_n=100` then `should_blend` flips True; abs-delta kill switch (`|streaming-batch| > kill_threshold` for `kill_consecutive` rounds → latched `paused`). Disk-persisted JSON state for ops-readability + restart safety. Operator clears via `clear_pause()` (no auto-recovery by design).
- `EquitiesStreamingSubscriber` (`domains/equities/streaming_residual.py`) — Phase 4c bus subscriber pairing learner+gate for the equities domain. `residual_for(features, batch_pred)` returns `alpha * learner.predict(features)` if-and-only-if gate is open; default `alpha=0.05`. Subscription is deploy-time (caller does `bus.subscribe(...)`) so two learners never race the same event stream.

## 2026-05-24 Consolidation (Phase 1-6)

- `MemoryPressureMonitor`, `ProbeSample`, `PressureStatus`, `classify`, `read_probe`, `parse_meminfo`, `parse_psi` (`monitoring/memory_pressure.py`, PR #366) — mirrors `IbkrConnectivityMonitor` pattern. Reads /proc/meminfo + /proc/pressure/memory (PSI) every 60s, writes JSON snapshot, emits webhook on GREEN/YELLOW/RED transitions with 3-sample hysteresis. Companion 5 MemoryMax=2G drop-ins under `deploy/systemd-user/memorymax-drop-ins/`.
- `init_sentry` / `_scrub_event` / `_scrub` / `_is_secret_key` (`observability.py`, PR #814) — DSN-gated, idempotent, fail-soft Sentry init wired from `log_config.configure_logging`. `before_send` recursively redacts secret-named keys (Sibyl creds + generic `secret`/`token`/`password`/`private_key`/`dsn` substrings) from extra/contexts/stack-frame vars; `send_default_pii=False`; LoggingIntegration turns ERROR logs into events. Optional `sibyl[observability]` extra (`sentry-sdk[fastapi]`, in the `prod` meta-extra); no-op when `SENTRY_DSN` unset.
- `LessonsWritebackSubscriber` (`learning/lessons_settlement_writeback.py`, PR #367) — SettlementSubscriber that writes a row to `lessons` for every settlement with `|realized_pnl_cents| > $5`. Uses existing `routine_outcome` kind + `auto:settlement_writeback` source. Computes `prediction_error = pred - outcome` into detail. Fail-soft, lazy LessonsStore resolution.
- `AlignmentState`, `HorizonAlignment`, `score_alignment`, `is_lead_time_pattern`, `HORIZON_PRESET_LEAD_TIME` (`domains/equities/horizon_alignment.py`, PR #368) — pure-function scoring for the MU pattern. Classifies per-horizon rank shape into ALIGNED_LONG / ALIGNED_SHORT / LEAD_TIME_LONG (MU) / MOMENTUM_FADE / MIXED. Spearman-like `monotonic_score`, stddev `disagreement`.
- `LeadTimeFeatures`, `extract_lead_time_features`, `parse_lead_time_from_text`, `LEAD_TIME_WEEKS_CAP` (`domains/equities/lead_time_signal.py`, PR #369) — bridges LLM `lead_time_weeks` field + SEC filing-text regex + supply_chain_analyzer proxy (precedence LLM > SEC > proxy) → `llm_lead_time_weeks` + `llm_lead_time_x_capex_ratio` features. Wired into extractor's LLM feature path. New LLM analyst prompt field.
- `VerdictOverride`, `apply_override`, `DEFAULT_LEAD_TIME_QUALIFIER_WEEKS` (`trading/festina/long_horizon_override.py`, PR #370) — Festina decision-layer policy that consumes alignment + lead-time to modify (not replace) the verdict from `verdict_from_score`. LEAD_TIME_LONG + ≥26w binding lead-time promotes one tier toward HOLD; MOMENTUM_FADE + mean_rank<0.4 demotes one tier. Off by default via `alignment_weight=0.0`. Single-tier moves only.
- `PriorBridge`, `BridgeRegistry`, `NAMED_TRANSFORMS`, `load_bridges_from_toml`, `read_bridged_prior`, `all_bridged_priors` (`learning/cross_domain_priors.py`, PR #371) — declarative cross-domain Bayesian prior bridges. TOML-loaded, named transforms (no eval), per-bridge `enabled` flag (default off). 4-week per-bridge soak policy per `docs/runbooks/cross_domain_priors.md`. Ships 3 bridges (economics→equities, weather→economics, economics→futures), all disabled.
- `scripts/equities_v8c_pipeline_diagnose.py` (PR #364) — read-only diagnostic for the v8c soak n_fills=0 incident class. Classifies post-PR-#361 state into one of six branch points (queue_empty / strategy_drift / daemon_down / v8c_specific / queue_unreadable / healthy).
- `scripts/test_parallel_sessions.sh` (PR #365) — 10-case shell stress test against `_session-guard.sh`. Verifies every guard layer fires under the 2026-05-14 branch-hijack bug class at 4× concurrent worktrees.

## R/OCaml Leverage (PR #660 + follow-ups, Jun 2026)

Theme: let already-built R/OCaml work actually influence trades — type-enforce the risk path, route computed uncertainty/tail-risk into sizing, fire the dead Bayesian hooks. All ship dark / behavior-preserving by default on live-money paths.

- `Gated` (`ocaml/lib/trading/gated.ml` + `.mli`) — phantom-typed per-signal risk pipeline. Stage markers (`unchecked`/`greeks_checked`/`poslimit_checked`/`vpin_scaled`/`dq_checked`/`cvar_checked`) index `'stage t`; `greeks`/`position_limits`/`scale_vpin`/`data_quality`/`cvar` each advance the stage AND fold their size effect into the payload. `to_order`/`final_quantity` accept only `_ cvar_checked t`, so skipping/reordering a gate or executing a raw signal is a COMPILE error. `Trader.execute_checked` (`trader.ml`) is the type-enforced exec path; `execute_signal` is the explicit unchecked bypass (shutdown/reconcile). Phantoms erase → zero runtime cost. Tests: `ocaml/test/test_gated.ml`.
- `SignalValue.uncertainty` / `ConvictionScore.uncertainty` (`trading/festina/__init__.py`) — prediction-uncertainty width threaded through the composite with the SAME weight×decay transform as magnitude (incl. redistribution). `AllocatorConfig.uncertainty_penalty_lambda` (default 0.0) + `ConvictionAllocator._effective_composite` shrink effective conviction to `composite/(1+λ·σ)`, applied consistently to the exclusion gate / max-positions cut / objective / reported objective_value. λ=0 ⇒ byte-identical. `FileBackedSource` reads an optional per-ticker `uncertainty` map (missing/malformed → 0.0). `BayesianExpert.posterior_std()` is the producer substrate.
- `CVaRGate` cross-asset stress floor (`risk/tail_risk.py`) — `apply_stress_floor(cents)` / `refit_stress_floor(returns_matrix, weights, rbridge)` run `StressScenarioGenerator` (t-copula when `rbridge` present) and convert portfolio expected-shortfall to a cents floor via `stress_cvar_floor_cents()`. `check()` thresholds on `max(historical-GPD CVaR, floor)` (and gates even in GPD cold-start), so fatter joint tails can only TIGHTEN. Floor 0 (default) ⇒ identical. Closes the gap where the t-copula fed only the dashboard.
- `RBridge.fit_copula` + `r_worker.R::handle_fit_copula` (`copula::tCopula`) — already-shipped Student-t copula for `StressScenarioGenerator.copula_scenarios` (tail-dependent joint draws; fail-soft to Gaussian). `copula` is host-installed on gmk (needs `libgsl-dev`), not lock-pinned. Co-exceedance test: `tests/unit/risk/test_stress_scenarios_rcopula.py`.
- `BayesianUpdateSubscriber` (economics), `EquitiesBayesianUpdateSubscriber`, `WeatherBayesianUpdateSubscriber` — SettlementBus → `expert.on_observation()` so regime/bias posteriors update online; wired in `cli/factory`. All throttle-persist the evolved posterior back to `model_dir` (the experts gained a `model_dir` property) so learning survives restart. Weather recovers `predicted` from `WeatherPredictionModel.get_cached_features` (forecast cached at predict time) and `observed` from `NWSFetcher.fetch_observation` (async→sync bridged, fail-soft no-op on cache miss / unavailable obs).
- `has_synthetic_pitcher_re()` (`domains/mlb/bayesian_expert.py`) — detects an MLB posterior trained in `train_mlb.R --test` mode (starter RE keyed on synthetic ids 500001–500060, dead at inference). `MLBPredictionModel` force-disables the blend (`bayesian_blend → 0.0`, overriding operator config) + warns + sets `_bayesian_blend_synthetic_disabled` when detected; a real-data retrain auto-re-enables. MLB blend now defaults 0.0; NHL gained the same `bayesian_blend` knob (default 0.4).
- `EventId` / `BinaryPortfolio` / `BracketExposure` / `event_id_of` / `CorrelatedBetError` (`exchanges/kalshi/dedup.py`) — make the correlated-bet trap (NO-on-A == YES-on-B) structurally unrepresentable: `BinaryPortfolio` keyed on `EventId` can't hold two sides of one event (`from_signals` is the dedup-as-constructor). `BracketExposure` is the DISTINCT scalar-bracket case (multi-leg legal, one joint exposure unit). Runtime-structural + mypy `NewType` enforcement (Python's ceiling — `dedupe_by_event` kept for back-compat).
- Festina OCaml live-artifact consumer (`cli/score_ocaml_festina_cli.py`) — `_live_scores` now warns loudly (structured log) on a MISSING or STALE (`as_of` > 26h) artifact instead of a quiet console line. The `--shadow → --live` flip remains an operator action: `docs/runbooks/festina_ocaml_live_flip.md`.

## Phase 3 D0 — Intent-Ack Hedging Substrate + Phase 2 Flywheel (Jun 2026, PRs #793–802)

The derivatives/hedging layer (WS-D) + continuous-strategy flywheel (WS-FLY). Paper-first, fail-closed; deep-hedger NN + DirichletStacker stay gated (ADR-005 §5 + ADR-012).

- `BookState` / `BookPosition` / `BookWriter` / `BookReader` / `LegGreeks` / `net_greeks_by_leg_group` (`ipc/book_state.py`) — the **canonical position book**: one writer of `/tmp/sibyl-dx/book/state.v1.json` (atomic tmp+rename, monotonic `sequence`), readers are pure; `BookReader.read_checked` alarms `SequenceGapError` on a missed update/rewind; `read()` is resilient (corrupt→None). Greeks are **derived on read** via a caller-supplied pricer grouped by `leg_group_id` — no second ledger. Integer cents, versioned. Mirrors DXBridge security (0700/symlink/owner). Resolves #787 position-seeding via the ADR-012 addendum (companion option-opener shares one paper account+checkpoint, two intents share a `leg_group_id`).
- `SeedScenario` / `option_opener_leg` / `seed_book` (`ipc/book_seed.py`) — synthetic D0 companion-opener seed (btc_call/eth_call/spy_put with **forward, non-expired** legs, not the stale config strikes). `scripts/seed_book.py` runs the seed→book round-trip.
- `OptionIntent` / `OptionIntentLeg` / `OptionAck` (`ipc/message.py` ↔ `ocaml/lib/ipc/message.ml`) — the **Intent-Ack** execution wire contract: book-anchored (`book_sequence`/`spot_at_calc_cents`), TTL'd (`valid_until_ts`), idempotent (`idempotency_key`). Hand-mirrored pydantic↔ppx_yojson_conv, pinned by a **byte-for-byte cross-language parity test** (no atdgen). `Bridge.write_option_intent`/`read_option_ack` = the OCaml brain half (writes `order_intent_<id>.json`).
- `OptionExecutionEngine` / `RiskVerdict` / `LegFill` / `IdempotencyStore` (In-Memory + `SqliteIdempotencyStore`) (`execution/option_execution_engine.py`) — the **Python hands**: reads intents, enforces idempotency → TTL → stale-spot → risk **in order**, submits limit@mid (never market), surfaces partial fills loudly, always writes an ack (never silent). Risk/spot/broker are injected ports. `option_intent_ports.py` wires them: `book_spot_provider` (canonical book), `build_intent_risk_check` (KillSwitch + multi-leg net-Greeks), `dry_run_broker_submit` (D0 paper shim).
- `MultiLegOptionLimitChecker` / `MultiLegLimitConfig` / `GroupGreeksBreach` (`risk/multi_leg_option_limits.py`) — caps **net** delta/gamma/vega per `leg_group_id` (the correlated-bet trap, options edition: a collar leg passes individually while the combination is naked). Reuses `net_greeks_by_leg_group`; `check_with_proposed` credits a hedge that reduces net exposure.
- `VolShock` / `CANONICAL_VOL_SHOCKS` / `taylor_revalue` / `GreeksStressEvaluator` (`risk/greeks_stress.py`) — vol-space stress (IV-spike, smile-rotation, term-shift, correlation-break with per-underlying adverse direction) + first-order Greeks-Taylor revaluation (pluggable; OCaml full-reval injectable) + `hedging_efficiency` + `passes_stress_gate`. The OOS hedging-efficiency-under-stress gate complementing ADR-012's CVaR gate (deep-hedger D4 prereq).
- `StrategyTournament` / `FuturesTournament` / `CommodityTournament` / `probabilistic_sharpe_ratio` / `score_round_for_strategy_pnl` / `score_round_for_hedger` (`research/strategy_tournament.py`) — continuous-PnL tournament scored on **PSR** (deflated Sharpe, selection-bias-penalized), registered in `tournament_registry`. Hedgers scored on **CVaR-reduction-vs-baseline**, never absolute return. ADR-015.
- `MtmAnomalySubscriber` (`learning/anomaly_to_ticket.py`) + `mtm_drawdown_route` (`learning/anomaly_router.py`) + `make_instrument_id_resolver`/`gather_settlement_prices`/`build_mtm_settler` (`learning/mtm_producer.py`) — the **MTM flywheel**: futures daily-PnL on the SettlementBus's separate MTM channel → anomaly → research ticket. Own threshold (`MTM_DRAWDOWN_THRESHOLD_CENTS`) + budget, never inherits binary-domain settlement gates. `scripts/run_mtm_settle.py` + `sibyl-mtm-settle.{service,timer}`.
- `roll_to_signals` / `PairedExecutor` (`trading/futures/paired_executor.py`) — atomic calendar-roll (close-near → open-far only if close accepted; `metadata['execution_style']='roll'` bypasses the discretionary gate). Wired into `LiveTrader._check_rolls` (inert until a `RollScheduler` is injected).
- N-book `PortfolioOrchestrator` (`trading/portfolio_orchestrator.py`) — `SleeveConfig` (per-sleeve vol-target/floor/ceil) + water-filling clamp + `AllocationResult.sleeve_vol_targets`; empty `sleeve_configs` ⇒ identical to the live equities/futures split. Per-sleeve PnL via `PnLAttributor.summarize_by_sleeve` + `GET /api/portal/pnl/by-sleeve`.
- `settlement_stats_from_events` (`learning/adr005_gate.py`) — real `sibyl_events` settlement query (fail-closed) now the default for the ADR-005 §5 settlement precondition (was a hard-coded `(0,0)`). `stacker_gate` gained an `insufficient_rounds` reason (distinct from `below_brier_threshold`).
- `project_domain_settlements` / `BINARY_DOMAINS` / `_normalize_key` (`learning/settlement_outcome_projector.py`, PRs #812/#838/#847) — per-domain settlement poller projecting `settlements.jsonl` (+ rotated `.gz` siblings) → `validator_outcomes.jsonl` for the 5 binary domains (nfl/mlb/nhl/weather/economics; crypto has its own price-at-expiry settler), fueling the binary tournaments (fixes the 0-round/ic=None gap). Contract-grained idempotency checkpoint; `_normalize_key` collapses legacy `ts|cid` keys → `cid` (pipe-safe `partition`), fixing the 11× economics duplication. The shared settlement sinks are written via `live_trader._append_jsonl_locked` (module-level `fcntl.flock` serializer, #847).
- `EquityIndexBetaHedge` book entry (`trading/futures/equity_index_beta_hedge.py`) — `equity_positions_from_book` + `hedge_signal_from_book` source the equity book from the canonical book manager (its first production entry point, D1 foundation).

## basis_harvest — US-legal CME cash-and-carry paper track (2026-07-04)

- `BasisHarvestConfig` / `ContractSpec` / `load_basis_config()` (`trading/basis/config.py`) — pre-registered frozen config (entry buffer 150 bps, BRR gate 20 bps, Kraken taker 26 bps, IM floor 25 %, stress ×2, debit spread 150 bps, transfer lag 24 h, DD tiers 7/10 %, roll window 2 d, quote max-age 25 min, BRR max-age 36 h, DTB3 max-age 7 d). `load_basis_config()` refuses to return a config with zero/negative fees — fail-closed per global-constraints.
- `plan_basis_orders(quotes, positions, config, *, tbill_bps, brr_by_root, sigma_daily_by_root, sleeve_cash_cents, observed_dd_pct, as_of)` (`trading/basis/planner.py`) — pure cash-and-carry planner: zero I/O, zero clock. Two-pass: held roots (dd_flatten → no_quote → brr_gate → sigma → roll window → basis_inverted → carry_below_tbill → HOLD); unheld roots (dd_stop_entries → BRR → sigma → BRR-tracking → OI → degenerate_quote → carry ≥ DTB3+150bps → sizing). Returns `list[BasisOrder]` (OPEN/HOLD/CLOSE/ROLL/SKIP per root).
- `BasisLedger` (`trading/basis/ledger.py`) — isolated paper sleeve: cash, `MarginState`, open `BasisPosition` map, NAV history, settled round-trip log. `apply_fill(fill)` moves cash by exactly `sum(line.amount_cents)` (futures marked-not-paid, VM carries P&L exclusively). `mark_to_market(quotes, tbill_bps, dtb3_bps, now)` is fail-closed: any NaN settlement mark aborts the whole MTM cycle; returns `MtmReport` (nav, max_dd_pct, current_dd_pct, daily_return) or `None` on skip. Persists to `paper_trading_state` (`state_id="basis_harvest"`, `domain="futures"`).
- `run_once(config, state_db, now)` (`trading/basis/orchestrator.py`) — fail-closed hourly cycle runner: halt gate → gather (IBKR quotes, Kraken LOB, BRR, DTB3) → plan → execute (fill + ledger) → DD flatten/halt gate → daily MTM + `persist_strategy_series_point` as `basis_harvest_paper_book:sim` → starvation tripwire (24 h). Any hard-input miss (futures quote, Kraken book, BRR, DTB3) records a `skipped(reason)` cycle and exits immediately.
- `fill_pair(order, quote, spec, config, *, far_quote, shadow_spot_next_cents)` (`trading/basis/fills.py`) — converts a `BasisOrder` into a `PairedFill` with per-component integer-cent `LedgerLine` records (futures_fill amount=0, spot_fill, futures_fee, spot_fee, slippage_futures amount=0, slippage_spot amount=0). Adverse-side prices throughout (OPEN: futures@bid−slip, spot@ask+slip; CLOSE: futures@ask+slip, spot@bid−slip; ROLL: near@ask+slip, far@bid−slip, no spot touch). HOLD/SKIP raise `ValueError` — caller must filter.
- `validate_brr(brr, *, spot_price_cents, now, max_age_s, sanity_band=0.02)` (`trading/basis/brr.py`) — fail-closed BRR guard: returns a rejection reason string or `None`. Stale (age > 36 h) or insane (|BRR/spot−1| > 2 %) blocks entries; never falls back to spot price. Phase-0 catch: the cfbenchmarks `__NEXT_DATA__` block served ≈108 k vs ≈62 k live spot during probe (75 % deviation — a stale pre-render, not a real BRR).
- `FundingRow` / `poll_and_append()` (`trading/basis/coinbase_series.py`) — measurement-only Coinbase CFTC perp-style funding series. Polls the public keyless `/api/v3/brokerage/market/products?product_type=FUTURE` endpoint, filters to CDE (CFTC-regulated) perpetual-style contracts (BIP-/EIP- prefixes), appends immutable `FundingRow` records to `data/coinbase_funding/YYYY-MM-DD.jsonl`. No execution path; gaps stay gaps.
