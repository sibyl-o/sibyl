# Wiring backlog — built & tested, not plugged into a run path

Auto-found by `scripts/audit_wiring.py` + 17-agent adversarial verification (2026-06-20).
Re-run `just audit-wiring` for the live list; this doc is the point-in-time backlog.

**63 DARK_FORGOTTEN** modules (production-shaped, nothing calls them), ranked by value/effort:

> **Update 2026-07-17 (live count is now 0).** The remaining 8 were re-triaged in #1103:
> `technical_fetcher`/`forecast_dispersion`/`fundamental_momentum`/`iv_skew_signal` → `DARK_DEFERRED`
> (data-blocked), `alpha_orthogonalizer`/`boltzmann_kelly`/`calendar_overlay` → `DARK_TOOL`;
> `ibs_calculator` is absent from the baseline. `configs/wiring_baseline.json` now reads
> **DARK_FORGOTTEN: 0**, DARK_DEFERRED: 68, DARK_TOOL: 64, WIRED_FP: 15 — nothing is
> forgotten-unwired; the deferred classes have named unblockers (ADR-004 live routing,
> options-broker/DL/cross-exchange infra, Statcast persistence, per-analyst estimates).

> **Update 2026-06-27 (live count is now 8, not 63).** The original 63 have been triaged in
> `configs/wiring_baseline.json`: 12 verified-redundant reclassified in #1086, and 43 more in #15 —
> 17 `DARK_DEFERRED` (paper-domain, $0 until ADR-004 live routing), 21 `DARK_DEFERRED` (infra-gated:
> options broker / DL pipeline / cross-exchange / microstructure not on the live path), 3
> `DARK_DEFERRED` (data-blocked: Statcast not persisted), and 2 pruned-as-wired (`data_quality` #1084,
> `correlation_stress` #1090). The **8 remaining `DARK_FORGOTTEN`** are the flywheel-feed equities/trading
> alpha candidates (`fundamental_momentum`, `iv_skew_signal`, `forecast_dispersion`, `technical_fetcher`,
> `ibs_calculator`, `alpha_orthogonalizer`, `calendar_overlay`, `boltzmann_kelly`) — to be routed into the
> tournament, not deferred. The table below is the original 2026-06-20 verification record; run
> `just audit-wiring --report` for the live list.

| value | effort | module | the one missing wire |
|---|---|---|---|
| high | M | `execution_auditor` | Add ExecutionAuditor instantiation to src/sibyl/cli/factory.py create_live_trader() or a new create_execution_auditor() factory function, plus wire into a sched |
| high | M | `dl_factor_alpha` | Either: (a) integrate as an optional expert in dl_experts/ pipeline with a training script (analogous to KAN/Mamba models), or (b) move to a research-only exper |
| high | M | `universal_contract_matcher` | Needs instantiation in src/sibyl/execution/copy_trade_executor.py.find_matches() or a CopyExecutor.match_cross_exchange() method |
| high | M | `latency_arb` | Missing: DualExchangeExecutor or arb_orchestrator.py should instantiate LatencyArbDetector and call update_price() on every price tick; generated DivergenceSign |
| high | M | `option_intent_ports` | Needs OptionExecutionEngine instantiation in factory and wiring to live options broker; currently the engine exists but ports are never built/injected |
| high | M | `data_quality` | Add `sibyl monitor data-quality` CLI command in src/sibyl/cli/__init__.py monitor_app, or wire into a periodic timer (e.g. sibyl-data-quality-check.timer) in de |
| high | M | `manipulation_detector` | Add invocation in market data stream handler (likely LiveTrader order flow processing or exchange connectivity layer) to update detector per trade, then check() |
| high | M | `autonomy_gates` | instantiate GateEvaluator in SupervisorState; call during watcher cycle to compute autonomy_level before intervention decisions; wire track-record from interven |
| high | M | `vrp_regime` | Either: (1) add 'if name == "vrp_harvest" to factory.py create_strategy() to instantiate VRPHarvestStrategy, OR (2) remove the config/docstring and mark it DARK |
| high | L | `algo_execution` | Missing: trade_executor.py should wire AlmgrenChrissScheduler/TWAP/VWAP for slice generation based on total_quantity and available time window. Currently no ada |
| high | L | `greeks_stress` | create GreeksStressGate class, integrate into RiskManager layer 5.5 (post-CVaR, pre-DriftGate for hedged books); wire via risk_manager_config.enable_greeks_stre |
| med | S | `news_sentiment` | Wire NewsSentimentAnalyzer instantiation + fetch() call in CryptoDomainPlugin.get_prediction_context() to populate context['news_sentiment']; add config key for |
| med | S | `earnings_drift` | Either: (a) wire into earnings_fetcher.compute_earnings_event_signals() to compute SUE/CAR on-the-fly if not already cached, or (b) document in earnings_fetcher |
| med | S | `biomechanics` | Nothing calls BiomechanicsCalculator.extract(); needs to add to MLBFeatureExtractor.__init__ and orchestrator.extract() + retrain to include in feature_names.js |
| med | S | `personnel_park` | Nothing calls PersonnelParkAdjuster.extract(); needs to add to MLBFeatureExtractor.__init__ and orchestrator.extract() + retrain |
| med | S | `pitch_sequence` | Nothing calls PitchSequenceAnalyzer.extract(); needs to add to MLBFeatureExtractor.__init__ and orchestrator.extract() + retrain |
| med | S | `sabermetrics` | Nothing calls SabermetricsCalculator.extract(); needs to add to MLBFeatureExtractor.__init__ and orchestrator.extract() + retrain |
| med | S | `strikeout_matchup` | Nothing calls StrikeoutMatchupModel.extract(); needs to add to MLBFeatureExtractor.__init__ and orchestrator.extract() + retrain |
| med | S | `ts_imputation` | Needs call in forecast_service.py or a data fetcher to impute missing daily values before feature extraction |
| med | S | `win_strength` | Needs call in sports domain feature extractors (nfl/nhl/mlb/equities) at prediction time to compute win quality features |
| med | S | `latency_tracker` | Missing: TradeExecutor or DualExchangeExecutor should instantiate LatencyTracker, record latency on every API call, and pass to SmartOrderRouter constructor. Ro |
| med | M | `trading_validator` | Add TradingValidator instantiation to factory's create_live_trader() and call validate(signal, features) before RiskManager.check_signal() in the strategy's sig |
| med | M | `narrative_regime` | Wire NarrativeRegimeDetector instantiation in model or feature pipeline; integrate with news_analyzer output (NewsAnalysis) and inject regime features (llm_regi |
| med | M | `signal_cache` | Instantiate LLMSignalCache in CryptoPredictionModel or plugin; wire an upstream analyzer callback (news_analyzer + regime detector) as refresh_fn; call start_ba |
| med | M | `technical_fetcher` | Either: (a) integrate into EquitiesFeatureExtractor if ADX/CCI features are desired, or (b) wire into a validation/comparison script that reconciles FMP's pre-c |
| med | M | `fundamental_momentum` | Either: (a) integrate into extractor as optional cross-sectional feature (with cardinality check for cross-section dimension), or (b) move to a research/backtes |
| med | M | `iv_skew_signal` | Either: (a) wire into OptionsSignalGenerator or options_flow_fetcher.compute_options_signals() if skew is a live feature, or (b) document in the options pipelin |
| med | M | `synthetic_augmentation` | Needs call in a domain trainer (e.g., src/sibyl/domains/crypto/trainer.py) at fit() time to augment tail samples before training model |
| med | M | `threshold_arb` | Missing: weather strategy should call ThresholdArbScanner.scan() in its main loop, or factory.py needs create_strategy('threshold_arb') route to wire it as an o |
| med | M | `weather_mm` | Missing: weather strategies need to wire WeatherFairValueBridge into their market_maker if enabled; or factory.py:create_strategy() weather branch needs to inst |
| med | M | `adaptive_aggression` | Missing: trade_executor.py's select_execution_style() should instantiate AdaptiveAggressionController (or defer to ExecutionMLSelector if enabled), and apply it |
| med | M | `fragmentation_tracker` | Missing: DualExchangeExecutor or SmartOrderRouter should instantiate FragmentationTracker and call update() on every price update; smart_router.route_to_exchang |
| med | M | `hawkes_mm` | Missing: create_strategy('market_maker') should offer hawkes_mm as variant via config [strategy.market_maker.use_hawkes_intensity]; factory needs to instantiate |
| med | M | `kyle_lambda` | Missing: DynamicCostModel or a new PriceImpactEstimator should instantiate KyleLambda and call update() on every execution; impact_coeff in cost model should de |
| med | M | `pmxt_lob` | Needs integration point (e.g., PMXT snapshot ingestion service or price_feed module). Currently orphaned as a Polymarket LOB analysis tool without a runner. |
| med | M | `price_discovery` | Need to instantiate PriceDiscoveryShare in factory and inject into SmartOrderRouter if use_price_discovery_tiebreak=True |
| med | M | `spread_decomposition` | Either: (a) instantiate SpreadDecomposition in factory when use_adverse_selection=True, or (b) document as experimental/deferred with explicit flag. |
| med | M | `market_router` | Either: (a) instantiate and register router in cli/factory.py strategy selection, or (b) document as experimental with a comment explaining why routing is handl |
| med | M | `adverse_selection` | Wire CLI command in src/sibyl/cli/monitor_cli.py (add subcommand handler + register in app), or remove docstring promise and document as deferred analysis tool. |
| med | M | `paper_state_db` | Instantiate PaperTradingStateDB in paper_monitor.py or trading executor to persist state to PostgreSQL instead of JSON checkpoint |
| med | M | `correlation_stress` | instantiate CorrelationShockTester in RiskManager or position_limits.py; add to PositionLimitChecker as optional correlation_stress_enabled flag |
| med | M | `boltzmann_kelly` | replace simple kelly_fraction() calls in copy_trade_executor.py with BoltzmannKellyCalculator.compute(edge, cost, pnl_history); thread pnl_history from portfoli |
| med | L | `unix_runner` | refactor supervisor watcher/retrainer/analyst as pure run(RunInput)->RunResult functions; wire via PipelineRunner.pipe(steps=[('watcher',watcher_run), ('retrain |
| low | S | `buy_dip_analysis` | Either: (a) add a comment flag like '# ADR-005 NEGATIVE_RESULT_ARCHIVE' to signal this is intentional dark storage, or (b) wire it into a research-results regis |
| low | S | `skill_xgoals` | Nothing calls SkillXGoalsCalculator methods; needs to add SkillXGoalsFeatureExtractor wrapper to NHLFeatureExtractor.__init__ and orchestrator.extract() |
| low | S | `gem_fetcher` | Needs instantiation in src/sibyl/domains/weather/data/forecast_service.py.refresh() alongside existing GFS/ECMWF/HRRR fetchers for ensemble consensus |
| low | S | `metar_fetcher` | Needs instantiation in src/sibyl/domains/weather/model.py or a nowcast correction layer to fetch latest observations for trajectory-based adjustments |
| low | M | `forecast_dispersion` | Either: (a) wire into the equities feature pipeline if forecast_dispersion is a live feature the model uses, or (b) document in plugin.py that it is available a |
| low | M | `ibs_calculator` | Either: (a) integrate as an optional intraday signal into the data layer (if real-time OHLC updates are available), or (b) document in a research runbook as an  |
| low | M | `semantic_clustering` | Needs instantiation in src/sibyl/cli/factory.py or a domain plugin's feature_extractor.py that calls it at model initialization |
| low | M | `spread_distribution` | Needs wiring into sports domain (nfl/nhl/mlb) models for margin prediction; add to model.py predict() pipeline |
| low | M | `text_baseline` | Needs integration into a domain Bayesian expert or pre-model baseline layer; add to factory.py as a signal source |
| low | M | `lp_microstructure` | No caller; needs integration point (e.g., trade analyzer microstructure auditor). Grep found zero instantiations of LPMicrostructureAnalyzer() in runtime code. |
| low | M | `relative_value_signal` | Needs integration as a composite signal generator for cross-venue routing (combining price discovery, latency arb, mean reversion). Currently orphaned design wi |
| low | M | `shap_monitor` | Wire SHAPMonitor into model training pipeline to track SHAP drift; instantiate after model fit and call check_drift() periodically during trading |
| low | M | `strategy_correlation` | Feed per-strategy PnL to StrategyCorrelationMonitor in paper_monitor.py; call check() to alert if multi-strategy correlation exceeds 0.4 threshold |
| low | M | `tca` | Instantiate PostTradeTCA in trade executor; call record_fill() and record_post_fill_mid() to track 4-way decomposition (timing/spread/impact/opportunity costs)  |
| low | M | `transaction_cost` | Instantiate TransactionCostAnalyzer in execution layer; call record_trade() after each fill to track 3-way slippage decomposition (spread/timing/impact), save r |
| low | M | `vrp_pnl_decomp` | Instantiate VRPPnLDecomposer in vrp_harvest strategy; call decompose() with realized/implied vol arrays to decompose P&L into variance edge vs gamma contributio |
| low | M | `explain_downstream` | Wire downstream_feature_check() into hypothesis promotion gate; call after explain reward selects candidates, materialize proposed_features via autopilot materi |
| low | M | `alpha_orthogonalizer` | integrate into equities domain strategy (e.g., causal_regime_portfolio.py) to orthogonalize signals before weighted combination; needs factor_betas DataFrame so |
| low | M | `calendar_overlay` | integrate into signal ensemble or directional strategy to compute composite_tilt(as_of) and scale position sizes or adjust target probabilities by tilt magnitud |
| low | L | `multi_venue_router` | Needs factory wiring and CLI route to enable multi-venue routing (currently only dual-venue SmartOrderRouter is deployed) |

## Notes
- `DARK_TOOL` (61) and `DARK_DEFERRED` (9) modules are intentionally not auto-run — see `configs/wiring_baseline.json`.
- 5 originally-forgotten modules were wired between scan and commit (xgoals, tail_dependence, causal_regime_portfolio, equity_index_beta_hedge via the new beta_snapshot, r_deps).
- The `med/S` feature-extractor cluster (news_sentiment, earnings_drift, biomechanics, pitch_sequence, sabermetrics, …) is the gkx_alpha bug class: the extractor names the feature but nothing calls the calculator → silent NaN.
