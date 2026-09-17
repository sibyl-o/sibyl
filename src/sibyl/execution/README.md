# Execution

Async execution layer: order lifecycle management, dual-exchange routing, cross-exchange arbitrage orchestration, paper price feeds, and daily reconciliation.

## Pipeline

```
                     ┌──────────────┐
                     │  LiveTrader  │ ◀── systemd watchdog
                     │  (main loop) │     SIGTERM/SIGUSR1
                     └──────┬───────┘
                            │
              ┌─────────────┼─────────────┐
              ▼             ▼             ▼
       ┌────────────┐ ┌──────────┐ ┌──────────────┐
       │  Strategy   │ │   Risk   │ │   PnL / DD   │
       │on_market_data│ │ Manager  │ │  Tracking    │
       └──────┬─────┘ └────┬─────┘ └──────────────┘
              │             │
              ▼             ▼
         list[Signal] ──▶ check_signal()
                            │
              ┌─────────────┼──────────────┐
              ▼             ▼              ▼
       ┌──────────┐  ┌──────────────┐  ┌──────────────┐
       │  Trade   │  │    Dual      │  │     Arb      │
       │ Executor │  │  Exchange    │  │ Orchestrator │
       │ (single) │  │  Executor    │  │ (scan loop)  │
       └────┬─────┘  └──────┬───────┘  └──────┬───────┘
            │               │                  │
            ▼               ▼                  ▼
       MarketClient    Kalshi + Poly      CrossExchangeArb
       (Kalshi/Poly/    TradeExecutors     Strategy + Dual
        Paper)                             Executor
```

## LiveTrader

Main async orchestration loop. Connects strategy, risk, execution, and monitoring into a single service.

### Main Loop Cycle

```
while running:
    1. Poll contract list (refresh if configured)
    2. For each contract:
       a. Fetch market data + order book
       b. strategy.on_market_data() -> signals
       c. risk_manager.check_signal() -> approved signals
       d. executor.submit_signals() -> orders
    3. Periodic tasks:
       - Equity snapshot (every 60s)
       - PnL checkpoint (every 60s)
       - Reconciliation (every 3600s)
       - Stale order sweep
    4. Sleep poll_interval_seconds
```

### Signal Handlers

| Signal | Action |
|--------|--------|
| `SIGTERM` | Graceful shutdown: cancel orders, save checkpoint, stop |
| `SIGUSR1` | Dump status and request a bounded configuration/sidecar reload after the current poll |

`runtime_reload.py` applies TOML polling-interval changes to the actual loop.
Other changed reloadable fields are reported as `restart_required`; risk and
strategy objects are not rebuilt by a TOML reload. The stored declared config
therefore retains those unapplied values. No daemon is restarted automatically.

Sidecar reload reads the configured `monitor.overrides_path` once and reports its
content SHA256. With monitoring enabled, finite validated `min_edge_cents` and
`kelly_fraction_cap` values reach every directional leaf behind ensemble/child
wrappers. Missing or cleared entries restore the declared TOML baseline. Invalid
numeric input changes neither value; unsupported keys are reported as unapplied.
A true `kill_switch_active` request can latch a stop; false cannot authorize reset.
Other strategy classes have no implicit parameter adapter.

Field-specific reports travel in the existing process/book runtime receipt.
Their original observation time is retained as heartbeats continue. They do not
attest all mutable runtime configuration, infer a loaded-model identity or prove
that a later sidecar revision was applied. Broad effective-configuration
confirmation remains unavailable.

### Configuration (`LiveTraderConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `mode` | "paper" | "paper" or "live" |
| `poll_interval_seconds` | 5.0 | Main loop sleep |
| `equity_snapshot_interval_seconds` | 60.0 | Risk manager equity update |
| `max_contracts_per_cycle` | 50 | Contract processing cap |
| `reconciliation_interval_seconds` | 3600.0 | Daily reconciliation |
| `checkpoint_path` | "" | PnL state persistence path |
| `empty_cycle_warn_threshold` | 10 | Warn after N empty cycles |

### Key Behaviors

- **Trace ID injection**: Each poll cycle gets a UUID trace ID via `structlog.contextvars`, propagated to TradeLogger for end-to-end tracing.
- **Bankroll-on-fill**: Updates risk manager bankroll on every fill callback.
- **Strategy selector**: If `_strategy_selector` is set, delegates to `ThompsonStrategySelector` / `ContextualStrategySelector` for strategy routing.

## TradeExecutor

Bridges strategy signals to exchange orders. Manages order lifecycle with retry logic, rate-limit awareness, and cost modeling.

### Features

| Feature | Description |
|---------|-------------|
| **Retry** | Exponential backoff on RateLimitError and ConnectionError |
| **Batch** | Groups signals up to `MAX_BATCH_SIZE=20` (Kalshi limit) |
| **Cost model** | Adjusts fill price by `CostModel.per_side_cost_cents()` |
| **Maker positioning** | Posts passive BBO limit orders when spread >= threshold |
| **Stale sweep** | `sweep_stale_orders()`: cancels aging maker orders, progressive requote |
| **Fill callback** | `on_fill(order, signal)` callback for PnL/risk updates |

### Cost Models

| Model | Slippage | Fees |
|-------|----------|------|
| `CostModel` | Fixed cents | Fixed + percentage per side |
| `DynamicCostModel` | `half_spread + impact_coeff * qty` | Same as CostModel |
| `KALSHI_COSTS` | 1c | 1c per side |
| `POLYMARKET_COSTS` | 1c | 2% per side |

## DualExchangeExecutor

Thin routing wrapper holding two `TradeExecutor` instances. Routes signals by `signal.metadata["target_exchange"]` (default: "kalshi").

```python
dual = DualExchangeExecutor(kalshi_executor, polymarket_executor)
orders = await dual.submit_signals(signals)  # routes automatically
await dual.cancel_all()                      # both exchanges concurrently
await dual.sweep_stale_orders()              # both exchanges concurrently
```

Submission uses `asyncio.gather()` for concurrent dispatch to both exchanges.

## ArbOrchestrator

Async scan-execute-monitor loop for cross-exchange arbitrage, running alongside LiveTrader.

### Scan Cycle

```
while running:
    1. Scan Kalshi contracts (KalshiCryptoScanner)
    2. Scan Polymarket contracts (PolymarketCryptoScanner)
    3. Update UnifiedContractRegistry
    4. Get matched contracts (CanonicalContract keys)
    5. For each match:
       a. CrossExchangeArbStrategy.scan_opportunities()
       b. Risk-gate each signal pair
       c. DualExchangeExecutor.submit_signals()
    6. Monitor open arb pairs:
       - Detect stale/orphaned legs
       - Abort partial fills (unwind + cancel)
    7. Sleep scan_interval_seconds
```

### Exchange-Down Detection

After 3 consecutive scanner failures, the orchestrator pauses scanning for that exchange to avoid hammering a down service.

### Configuration (`ArbOrchestratorConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `scan_interval_seconds` | 15.0 | Time between scans |
| `enable_unwind` | True | Abort stale partial pairs |

## Price Feed

`PaperPriceFeed` updates `PaperMarketClient` prices from real crypto spot data during paper trading:

1. Fetches OHLCV from `CryptoPriceService` (Binance)
2. Runs Black-Scholes: `P(price > strike) = N(d2)`
3. Sets paper contract `price_cents` accordingly

Default BS parameters: BTC vol=0.65, ETH vol=0.75, risk-free=4.5%.

## Microprice Estimator

Stoikov volume-weighted microprice improving on naive mid:

```
microprice = mid + imbalance * spread
imbalance = bid_size / (bid_size + ask_size) - 0.5
```

Used by Kelly sizing for more accurate fair value estimates.

## Reconciliation

`Reconciler` verifies local state matches exchange truth. Compares positions, balance, and fills against the exchange API. Reports discrepancies by severity (info/warning/critical).

Designed as a daily scheduled task (cron 6am ET). Supports alert dispatch and configurable timeout.

## Component Table

| File | Purpose |
|------|---------|
| `live_trader.py` | `LiveTrader`: main async loop, systemd watchdog, SIGTERM/SIGUSR1, trace ID |
| `trade_executor.py` | `TradeExecutor`: order submission, retry, batch, cost model, maker positioning, stale sweep |
| `dual_executor.py` | `DualExchangeExecutor`: routes signals to Kalshi/Polymarket by metadata |
| `arb_orchestrator.py` | `ArbOrchestrator`: cross-exchange scan-execute-monitor loop |
| `price_feed.py` | `PaperPriceFeed`: BS-derived contract prices from real spot data (skips `kalshi_live`-quoted contracts) |
| `quote_feed.py` | `KalshiQuoteFeed`: throttled (≥120s) read-only public-endpoint sweep of REAL crypto yes_bid/yes_ask into the paper book (backoff + circuit breaker); `apply_scanned_quotes`: harvest quotes from the bracket-scan cache at bootstrap/refresh |
| `microprice.py` | `compute_microprice()`: Stoikov volume-weighted fair value |
| `reconciliation.py` | `Reconciler`: daily local-vs-exchange state verification |
| `streaming_trader.py` | `StreamingTrader`: WebSocket + REST dual-mode trader with exponential backoff reconnect |
| `propagator_model.py` | `PropagatorModel`: Bouchaud power-law transient impact, `PropagatorCostModel` extending DynamicCostModel |
| `price_history.py` | `PriceHistoryTracker`: shared per-contract ring buffer (PriceObservation, PriceStats) |
| `smart_router.py` | `SmartOrderRouter`: price-comparison cross-exchange routing via DualExchangeExecutor, TTL-cached orderbooks, PriceDiscoveryShare tiebreak |
| `queue_position.py` | `QueuePositionModel`: book-depth queue estimation, integrated into TradeExecutor stale sweep for smart requoting |
| `fill_probability.py` | `FillProbabilityModel`: pure-numpy logistic regression (7 features incl. hawkes_intensity), JSON persistence, z-score normalization, legacy 5/6-feature backward-compat |
| `kyle_lambda.py` | `KyleLambda`: rolling OLS price impact estimator |
| `almgren_chriss.py` | `AlmgrenChrissScheduler`: optimal execution scheduling (sinh trajectory) |
| `latency_tracker.py` | `LatencyTracker`: per-exchange rolling latency stats + cost estimation |
| `spread_decomposition.py` | `SpreadDecomposition`: Huang-Stoll 3-way decomposition |
| `trade_classifier.py` | `TradeClassifier`: Lee-Ready buy/sell classification |
| `pin_model.py` | `PINModel`: Easley-O'Hara probability of informed trading |
| `price_discovery.py` | `PriceDiscovery`: Hasbrouck information share |
| `adaptive_aggression.py` | `AdaptiveAggression`: edge-dependent execution aggression scaling |
| `algo_execution.py` | `TWAPScheduler`, `VWAPScheduler`: time/volume-weighted execution algorithms |
| `hawkes_process.py` | `HawkesEstimator`: O(1) recursive intensity tracker + MLE fitter, `HawkesParams` (branching ratio, stationarity) |
| `execution_timing.py` | `ExecutionTimingAnalyzer`: hourly liquidity profiling, `optimal_delay_hours()` deferral, `LiquidityProfile` |
| `maker_taker.py` | `MakerTakerOptimizer`: limit-vs-market E[P&L] comparison, `MakerTakerDecision` dataclass |
| `execution_ml.py` | `ExecutionMLSelector`: XGBoost multiclass (10 features → ioc/limit_best/passive), `ExecutionMLTrainer` |
| `copy_trade_executor.py` | `CopyTradeExecutor`: domain-agnostic copy trade execution (11 Kelly overlays, stale signal gate, smart venue routing, IPC position sync, edge capture tracking, exit management with time-decay/profit-take/stop-loss, dynamic slippage, partial scale-out, edge capture feedback, independent vol scaling) |
| `leader_scorer.py` | `LeaderScorer`: rolling trade performance, composite quality scoring, domain affinity, alpha decay penalty, short-term drift detection |
| `leader_settlement_tracker.py` | `LeaderSettlementTracker`: SettlementBus subscriber, Beta posterior Bayesian beliefs, JSON sidecar persistence |
| `leader_bandit.py` | `LeaderBanditSelector`: Thompson sampling for leader allocation (Beta-distributed arms, explore/exploit Kelly multiplier) |
| `leader_correlation.py` | `LeaderCorrelationTracker`: pairwise leader outcome correlation, market-pair portfolio correlation, Kish ESS convergence discount |
| `adversarial_detector.py` | `AdversarialDetector`: pump-and-dump detection, herding velocity check, market impact cap |
| `hawkes_mm.py` | `HawkesMarketMaker`: intensity-driven spread + Avellaneda-Stoikov inventory skew |
| `csp_executor/` | `FestinaCSPExecutor` (ADR-022, #1150/#1157/#1179): in-process Python cash-secured-put seller replacing OCaml `sibyl-dx-paper`. `core.py` (decide + RiskLimits + `CSPParams.params_version`/`csp_config_id()` measurement identity), `conviction.py` (PG Festina read-model), `greeks.py` (signed BS short-put greeks), `settlement.py`/`expectancy.py` (regime-bucketed), `ledger.py` (csp_trades.jsonl w/ config identity), `measurement.py` (per-config expectancy → `model_performance_series`, `:sim` discriminator), `shell.py` (order lifecycle). v1 = CSP-seller-only. |
| `latency_arb.py` | `LatencyArbDetector`: cross-exchange price divergence with BPS signals + cooldown |
| `lob_replay.py` | `LOBReplayEngine`: limit order book replay for backtesting execution strategies |
| `rl_execution.py` | `RLExecutionAgent`: pure-numpy PPO (7-dim state, 9 actions) for execution optimization |
| `rl_scheduler.py` | `RLExecutionScheduler`: RL-based optimal execution scheduling |
| `multi_venue_router.py` | `MultiVenueRouter`: N-venue domain-aware routing with APY carry |
| `structured_concurrency.py` | `TaskGroup`, `DeadlineScope`: structured concurrency primitives |
| `fragmentation_tracker.py` | `FragmentationTracker`: order fragmentation monitoring |
| `lp_microstructure.py` | `LPMicrostructure`: liquidity provider microstructure analytics |
| `pmxt_lob.py` | `PredictionMarketLOB`: prediction market limit order book model |
| `relative_value_signal.py` | `RelativeValueSignal`: cross-contract relative value detection |
| `shadow_forecaster.py` | `ShadowForecaster` (ADR-023 Phase 1, #1202/#1203): in-process record-only sidecar that scores a domain's `shadow_production` model on production's own tick/context and records under the shadow's own identity to the alpha event ledger — fail-soft, never blocks production. Seam wired via `set_shadow_forecaster` in `trading/directional.py`/`trading/hybrid.py` + `trading/signal_ensemble.py` (per-child forward). |
| `crypto_bracket_fields.py` | `crypto_scalar_bracket_fields()` / `crypto_horizon_bucket()`: shared scalar-bracket geometry + horizon-bucket helpers lifted out of `live_trader.py` so the production record path and `ShadowForecaster` stamp identical bracket fields on a crypto ledger row. |
| `equities_slate_ledger.py` | `EquitiesSlateLedger.record_slate()`: record-only writer that puts the daily equities ranked slate into `alpha_event_ledger`, so v7 -- the canonical production strategy, which had ZERO ledger rows -- becomes measurable on the ADR-027 edge-vs-market mandate. A LambdaRank emits an ORDERING, so the rank goes in `predicted_rank` and `predicted_prob` is NaN (visible) rather than a fabricated 0.5 (which would score as a plausible 0.25); `edge_cents` NULL and `side_known=False`. `contract_id` is namespaced `EQ:<TICKER>`, `event_ticker` is the SLATE (the cross-section a rank IC is computed over), and `predicted_at` is the NY session date so one day's slate cannot be double-counted. Currently DARK -- see `configs/wiring_baseline.json` for the prerequisite. |
| `options_trade_log.py` | `append_trade_log_entry()`: shared append-only writer for `data/options_trades.jsonl`, called by both the order-response proxy and `FillTracker`'s terminal-fill path; replayed by `trading/sleeves/` into per-strategy PnL. |

### Runtime book receipts

LiveTrader writes an atomic per-instance runtime receipt at start, on a separate
15-second control/heartbeat loop, and before shutdown teardown. The receipt binds
book/config identity to Linux boot ID/PID/start ticks and includes actual loaded
artifact evidence from its DomainRegistry. Per-book pause observations avoid the
ambiguity of PID-only acknowledgments when one process hosts multiple books.
Readers and the required expected-book declaration are documented in
`supervisor/README.md`; no deployed receipt or fleet inventory is inferred from
source files.
