# Sibyl Architecture Graph

## ABC → Implementation Map

| ABC | Implementations | Location |
|-----|----------------|----------|
| `DomainPlugin` | `NFLDomainPlugin`, `CryptoDomainPlugin`, `EconomicsDomainPlugin`, `MLBDomainPlugin`, `NHLDomainPlugin`, `WeatherDomainPlugin` | `domains/base.py` → `domains/{nfl,crypto,economics,mlb,nhl,weather}/plugin.py` |
| `ContractParser` | `NFLContractParser`, `CryptoContractParser`, `EconomicsContractParser`, `MLBContractParser`, `NHLContractParser`, `WeatherContractParser` | `domains/base.py` → `domains/{nfl,crypto,economics,mlb,nhl,weather}/parser.py` |
| `PredictionModel` | `NFLPredictionModel`, `NFLFuturesModel`, `CryptoPredictionModel`, `EconomicsPredictionModel`, `MLBPredictionModel`, `NHLPredictionModel`, `WeatherPredictionModel` | `domains/base.py` → `domains/{nfl,crypto,economics,mlb,nhl,weather}/model.py` + `nfl/futures/model.py` |
| `TradingStrategy` | `DirectionalStrategy`, `MarketMaker`, `HybridStrategy`, `ArbitrageStrategy`, `StatArbStrategy`, `CrossExchangeArbStrategy`, `LongshotFaderStrategy`, `SignalEnsembleStrategy`, `MeanReversionStrategy`, `IntraMarketMicroArbStrategy` | `trading/strategy.py` → `trading/{directional,market_maker,hybrid,arbitrage,stat_arb,cross_exchange_arb,longshot_fader,signal_ensemble,mean_reversion,microarb}.py` |
| `MarketClient` | `KalshiClient`, `PolymarketClient`, `PaperMarketClient` | `markets/base.py` → `exchanges/{kalshi,polymarket}/client.py` + `markets/paper_client.py` |

## LiveTrader Dependency Tree

```
LiveTrader (execution/live_trader.py)
├── TradeExecutor (execution/trade_executor.py)
│   ├── MarketClient (markets/base.py)
│   └── PropagatorCostModel [optional] (execution/propagator_model.py) [H8: power-law impact]
├── TradingStrategy (trading/strategy.py)
│   └── DomainRegistry (domains/registry.py)
│       └── DomainPlugin[] (domains/base.py)
│           ├── ContractParser
│           └── PredictionModel
├── RiskManager (risk/risk_manager.py)
│   ├── KillSwitch (risk/kill_switch.py) [zero-equity guard D1]
│   ├── DrawdownMonitor (risk/drawdown_monitor.py) [UTC normalization D1]
│   ├── PositionLimits (risk/position_limits.py)
│   ├── VPINGate [optional] (risk/vpin_gate.py) [Layer 2.5, opt-in E5]
│   ├── LiquidityGate (risk/liquidity_gate.py) [linear scaling D1, Polymarket wash discount E5]
│   ├── FeatureHealthChecker (risk/feature_health.py)
│   │   └── PCADriftDetector [optional] (learning/feature_drift.py)
│   ├── CVaRGate (risk/tail_risk.py) [infinite-mean block D1, dynamic POT-EVT refit H4]
│   └── DriftGate [optional] (risk/drift_gate.py)
│       └── CalibrationDriftDetector (learning/drift_detector.py)
├── SettlementBus (learning/settlement_bus.py) [B3 wired]
│   ├── PerModelTracker (learning/model_tracker.py)
│   ├── CalibrationDriftDetector (learning/drift_detector.py)
│   ├── RefitTriggers (Bayesian/Elo/Economics per domain)
│   ├── DirichletStacker [crypto only] (learning/dirichlet_stacker.py)
│   ├── TabPFNExpert [crypto, optional] (learning/tabpfn_expert.py) [H5: 4th expert]
│   └── LaSCalRecalibrator [optional] (learning/lascal.py) [G7: label-shift recalibration]
├── PnLTracker (monitoring/pnl_tracker.py)
├── TradeLogger (monitoring/trade_logger.py)
├── AlertManager (monitoring/alert_manager.py)
├── PriceHistoryTracker (execution/price_history.py) [F3: shared ring buffer]
├── DrawdownPredictor [optional] (risk/drawdown_predictor.py) [H3: XGB kelly_scale()]
├── PaperPriceFeed (execution/price_feed.py) [paper mode only]
├── ImplementationShortfallTracker (monitoring/implementation_shortfall.py) [H7: execution cost decomposition]
└── Callbacks (wired by factory.py):
    ├── _contract_refresher → contract auto-rotation
    └── _contract_settler → domain-specific settlement
```

## ArbOrchestrator Dependency Tree (C7)

```
ArbOrchestrator (execution/arb_orchestrator.py)
├── DualExchangeExecutor (execution/dual_executor.py)
│   ├── TradeExecutor [kalshi] (execution/trade_executor.py)
│   └── TradeExecutor [polymarket] (execution/trade_executor.py)
├── CrossExchangeArbStrategy (trading/cross_exchange_arb.py)
├── UnifiedContractRegistry (domains/crypto/contract_registry.py)
├── CryptoMarketScanner [kalshi] (domains/crypto/market_scanner.py)
├── PolymarketCryptoScanner (domains/crypto/polymarket_scanner.py)
├── RiskManager [shared with LiveTrader] (risk/risk_manager.py)
└── AlertManager [shared with LiveTrader] (monitoring/alert_manager.py)
```

Runs alongside LiveTrader: `asyncio.gather(trader.run(), orchestrator.run())`

## Signal Flow Pipeline

```
MarketData (price_feed / exchange WS)
  → Strategy.on_market_data(contracts, prices, positions)
    → DomainPlugin.get_prediction_context() → model.predict()
    → Signal(contract_id, side, price, size, confidence, metadata)
  → RiskManager.check_signal(signal)
    → KillSwitch.is_active() → DrawdownMonitor → PositionLimits → FeatureHealth
    → returns approved/modified Signal or None
  → TradeExecutor.submit(signal)
    → MarketClient.place_order() → Fill
  → PnLTracker.record_fill(fill)
  → TradeLogger.log_fill(fill) + log_signal(signal)
```

## Factory Functions (cli/factory.py)

| Function | Creates | Notes |
|----------|---------|-------|
| `create_domain_plugin(domain, config)` | DomainPlugin | Routes "nfl"/"crypto"/"economics"/"mlb"/"nhl" |
| `create_strategy(config, registry)` | TradingStrategy | Maps strategy_type string → class |
| `create_risk_manager(config)` | RiskManager | Wires kill switch, drawdown, position limits, feature health |
| `create_exchange_client(config)` | MarketClient | "kalshi"/"polymarket"/"paper" |
| `create_trader(config)` | LiveTrader | Full assembly: strategy + risk + executor + monitoring + callbacks |
| `create_settlement_subscribers(domain_names, alert_manager)` | SettlementBus + subscribers | B3: PerModelTracker + CalibrationDriftDetector + domain refit triggers |
| `create_arb_trader(config, domain, paper)` | (LiveTrader, ArbOrchestrator) | C7: dual-exchange arb mode with DualExchangeExecutor |
| `_wire_economics_macro(plugin, config)` | — | Injects FRED data into economics plugin |
| `_make_crypto_settler(plugin, pnl)` | Callable | Contract settlement callback for crypto domain |

## Config Schema Hierarchy

```
SibylConfig (config/schema.py)
├── ExchangeConfig (exchange, api_key, api_secret, ...)
├── StrategyConfig → DirectionalStrategyConfig (edge thresholds, Kelly, vol-target, settlement boost)
├── MeanReversionStrategyConfig (Z-score thresholds, velocity, lookback)
├── RiskConfig (max_drawdown, daily_loss_limit, position_limits)
├── LiveTraderConfig (poll_interval, contracts, checkpoint, auto_generate)
├── DomainConfig (domain name → extra config dict)
├── IntegrationsConfig
│   └── MLflowConfig (tracking_uri, experiment_name)
├── CrossExchangeArbStrategyConfig (enabled, min_edge_cents, max_contracts_per_leg, cooldown, max_open_pairs, scan_interval)
├── PortfolioAllocatorConfig (enabled, risk_aversion, tau, min_weight, max_weight, equilibrium_method)
└── LoggingConfig (level, json_output, log_dir, domain_levels)
```

## Key Architectural Patterns

1. **Plugin routing**: `DomainRegistry` holds all plugins, `ContractParser.can_handle(contract_id)` dispatches
2. **Lazy model loading**: Models load XGBoost/Platt artifacts on first `predict()`, not on construction
3. **Callback coupling**: LiveTrader uses closure callbacks (`_contract_refresher`, `_contract_settler`) wired by factory — no circular imports
4. **Checkpoint persistence**: `PnLTracker.save_checkpoint()` → JSON (atomic tmp+rename), `from_checkpoint()` restores; factory merges open positions into contract list
5. **Feature core/supplementary split**: `core_feature_names()` = OHLCV-derived (always available), supplementary = external data (IV, derivatives, F&G) — `dropna` only checks core
6. **Cents everywhere**: All prices/monetary values in integer cents (1-99 = 1-99% implied prob)
7. **Paper mode**: `PaperMarketClient` + `PaperPriceFeed` (BS-derived prices) — exchange-agnostic simulation
8a. **StreamingTrader**: Alternative to LiveTrader with WebSocket + REST dual-mode (G10), exponential backoff reconnect
8b. **Propagator impact**: `PropagatorModel` (H8) provides Bouchaud power-law transient impact for `PropagatorCostModel`
8. **Signal metadata**: `Signal.metadata` carries model context (spot, strike, vol, tte, top_features) for JSONL audit trail
9. **DuckDB fast path**: `CryptoDataStore.query_engine` lazy property → trainer dispatches `_generate_samples_duckdb()` vs `_generate_samples_pandas()`
10. **Deferred imports**: Prefect/MLflow/DuckDB imported at runtime only — modules importable without optional deps
