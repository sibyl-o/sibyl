# Sibyl-DX: OCaml Derivatives Trading Engine

OCaml arm of the Sibyl prediction market system, focused on low-latency derivatives execution. Runs alongside the Python system via file-based IPC — OCaml handles pricing and hedging, Python handles ML signals and domain logic.

## Architecture

```
Python Sibyl (ML + domains)          OCaml Sibyl-DX (pricing + hedging)
  7 domain plugins                     Black-Scholes / Greeks
  XGBoost / ensemble models            Delta hedge + vol arb strategies
  Risk hierarchy (6 layers)            Position limits (4 layers)
  15+ trading strategies               Strategy dispatch + A-C slicing
           │                                    │
           └──── /tmp/sibyl-dx/ ────────────────┘
                 ├── positions.json   (OCaml writes, Python reads)
                 ├── signals.json     (Python writes, OCaml reads)
                 ├── halt.json        (either writes, both read)
                 └── heartbeat.json   (both write timestamps)
```

## Module Map

> LOC are approximate snapshots and drift; regenerate with `cat lib/*/*.ml | wc -l`.

| Library | Purpose | LOC |
|---------|---------|-----|
| `contract` | Instrument types, Greeks, orderbook, order/fill/position records | 583 |
| `pricing` | Black-Scholes + Greeks, implied vol, normal CDF; SVI vol surface (Nelder-Mead fitter); SABR, Heston, Rough Heston, Bates jump-diffusion; exotic Monte Carlo | 2,634 |
| `exchange` | EXCHANGE functor interface, Deribit (REST+WS+auth+state machine), Alpaca (equity + OCC options), Kalshi, Polymarket, Paper, Backtest; CME/IBKR stubs | 3,286 |
| `trading` | Async trader loop (functor) + strategy dispatch; delta hedge, vol arb, market maker (A-S), deep hedger (NN policy w/ analytical fallback), 11 multi-leg options strategies (CSP / covered-call / iron-condor / VRP / …), portfolio-Greeks coordinator, copy trader, edge harvester; A-C/TWAP/VWAP slicing, Kyle's Lambda, propagator; feed/slippage/margin metrics; regime (types / vol / adapter / router); Festina + live-surface writers; P&L attribution; checkpoint/logging | 9,744 |
| `risk` | Kill switch (auto-triggers + checkpoint), Greeks limits + validator, position limits (4-layer), VPIN, PIN (Lee-Ready), margin gate, liquidity gate, data quality gate, CVaR gate (GPD/POT), flash crash detector (CUSUM+VPIN+spread) | 2,103 |
| `config` | TOML parser, config schema (exchange, risk, 13+ strategies, VPIN, execution, impact models, market maker, PIN, liquidity, data quality, CVaR) | 1,473 |
| `ipc` | File-based bridge (atomic JSON: positions, signals, halt, heartbeat, regime, conviction, options chain, …) + Unix-domain-socket leader-signal channel | 1,074 |
| `backtesting` | Backtest exchange, data loader (JSON + synthetic GBM), result metrics, engine orchestrator | 628 |
| `nn` | Pure-OCaml feedforward MLP inference (ReLU / Tanh / Linear) + z-score normalizer; loads JSON weights; <100µs/forward. Drives the deep hedger | 207 |
| `deep_hedger` | SBDH binary weights loader for the Bühler (2019) deep-hedging policy (tests + RL export path) | 196 |
| `monitoring` | Ring-buffer histograms + atomic counters + JSON snapshot for IPC observability export | 135 |
| `effects` | Functor-based effect/handler scaffold (log / price / risk) — **not** OCaml-5 algebraic effects; explicit functors for testability + retry / dry-run / pipeline combinators | 198 |
| `kernel` | Pure JSON request handlers for the quant kernel (ADR-007): one dispatch table backs both one-shot CLI subcommands and the persistent `serve` JSON-RPC daemon | 174 |
| **Total lib** | | **~22,738** |
| `bin/main.ml` | CLI: `price`, `iv`, `risk`, `paper`, `paper-alpaca`, `paper-kalshi`, `paper-ibkr`, `live`, `status`, `backtest`, `festina-write`, `nn-forward`, `serve` | 2,287 |
| **Tests** | 97 test files, ~22K LOC (Alcotest) | 22,859 |

## Python Parity Tracker

What has been ported from Python Sibyl, what hasn't, and what's OCaml-native.

### Ported (with adaptations for derivatives)

| Python Module | OCaml Equivalent | Notes |
|---------------|-----------------|-------|
| `markets/` types | `contract/instrument.ml` | instrument/order/position/fill/orderbook types |
| `markets/paper_client.py` | `exchange/paper.ml` | Async paper exchange with orderbook injection |
| `risk/kill_switch.py` (349 LOC) | `risk/kill_switch.ml` (260 LOC) | Daily loss, drawdown, consecutive errors, checkpoint/restore |
| `risk/position_limits.py` | `risk/position_limits.ml` | Adapted: notional-based (not contract count), underlying grouping |
| `config/` loader + schema | `config/config.ml` + `schema.ml` | Flat TOML parser, env var overrides |
| `execution/live_trader.py` loop | `trading/trader.ml` | Functor-based, exchange-parameterized, strategy dispatch + A-C slicing |
| `trading/` strategies (concept) | `trading/delta_hedge.ml`, `vol_arb.ml` | Delta hedge + vol arb with `create_strategy` adapters |
| `risk/vpin_gate.py` (222 LOC) | `risk/vpin.ml` (210 LOC) | VPIN estimator with tick/BVC classification |
| `execution/almgren_chriss.py` (287 LOC) | `trading/almgren_chriss.ml` (121 LOC) | Optimal execution scheduler (sinh formula) |
| `execution/algo_execution.py` TWAP/VWAP | `trading/algo_execution.ml` (107 LOC) | TWAP + VWAP with drop-in trade_slice output |
| `execution/kyle_lambda.py` (197 LOC) | `trading/kyle_lambda.ml` (148 LOC) | Streaming 2×2 ridge OLS, ring buffer, checkpoint |
| `execution/propagator_model.py` (363 LOC) | `trading/propagator.ml` (230 LOC) | Power-law G(v,t), 3×3 Gaussian elimination, auto-recalibrate |
| `trading/market_maker.py` | `trading/market_maker.ml` (319 LOC) | A-S quoting, inventory risk, adverse selection |
| `risk/` liquidity gate concept | `risk/liquidity_gate.ml` (95 LOC) | Spread/depth gating, soft scaling zone |
| `risk/` data quality concept | `risk/data_quality_gate.ml` (130 LOC) | Signal staleness, confidence, OB freshness, price jump |
| `risk/tail_risk.py` CVaR | `risk/cvar_gate.ml` (200 LOC) | GPD/POT CVaR estimation, method of moments fitting |
| `monitoring/flash_crash.py` | `risk/flash_crash.ml` (213 LOC) | Composite CUSUM+VPIN+spread detector, cooldown period |

### OCaml-Native (no Python equivalent)

| Module | Purpose |
|--------|---------|
| `pricing/black_scholes.ml` | Options pricing engine (Python uses external libs) |
| `pricing/vol_surface.ml` | Vol surface SVI interpolation + Nelder-Mead fitter |
| `exchange/deribit_*.ml` | Full Deribit REST + WebSocket + HMAC auth (Python uses Kalshi/Polymarket) |
| `ipc/bridge.ml` | Cross-system coordination protocol |
| `trading/portfolio.ml` | Real-time portfolio Greeks aggregation |
| `trading/algo_execution.ml` | TWAP + VWAP alternative execution schedulers |
| `trading/kyle_lambda.ml` | Streaming linear impact estimator (Kyle 1985, ridge OLS) |
| `trading/propagator.ml` | Bouchaud power-law transient impact model (self-calibrating) |
| `trading/feed_metrics.ml` | Rolling latency percentiles, fill rate, throughput tracking |
| `trading/market_maker.ml` | Avellaneda-Stoikov optimal market making (reservation price + spread) |
| `risk/pin_model.ml` | PIN estimator (VPIN approximation, Lee-Ready classification) |
| `risk/liquidity_gate.ml` | Orderbook spread/depth gating with soft scaling zone |
| `risk/data_quality_gate.ml` | Signal staleness, confidence bounds, OB freshness, price jump detection |
| `risk/cvar_gate.ml` | GPD/POT tail risk estimation with hard/soft thresholds |
| `risk/flash_crash.ml` | Flash crash detection (CUSUM+VPIN+spread composite, cooldown) |
| `risk/greeks_validator.ml` | BS input/output bounds validation (spot, strike, vol, Greeks) |
| `trading/order_tracker.ml` | Order lifecycle tracking (submit/fill/cancel/stale, snapshot/restore) |
| `trading/slippage.ml` | Execution slippage metrics (rolling window, per-side BPS tracking) |
| `trading/margin_cache.ml` | TTL-based balance caching (avoids per-signal exchange roundtrips) |
| `exchange/backtest.ml` | Timeline-backed backtest exchange (EXCHANGE implementation) |
| `backtesting/data_loader.ml` | JSON + synthetic GBM timeline generation |
| `backtesting/result.ml` | PnL, Sharpe, drawdown, trade statistics |
| `backtesting/engine.ml` | Backtest orchestrator (Trader functor + timeline loop) |
| `trading/regime.ml` | Two-axis regime state types (direction x vol_level) |
| `trading/vol_regime.ml` | Rolling realized vol percentile classification (native) |
| `trading/regime_adapter.ml` | 3x3 matrix lookup for regime-conditional parameter scaling |
| `trading/regime_router.ml` | IPC direction + native vol fallback resolver |

### Not Ported (Python-only, by design)

| Python Module | Reason |
|---------------|--------|
| `domains/` (7 plugins) | ML models stay in Python (XGBoost, ensemble, etc.) |
| `learning/` (95 files) | Calibration, stacking, regime detection — Python ML stack |
| `monitoring/` (66 files) | Observability layer — DuckDB, structured logs, TCA |
| ~~`execution/` advanced~~ | ~~TWAP/VWAP, propagator~~ **Done** (Phase 7) |
| `trading/` strategies | Directional, mean reversion, signal ensemble — Python handles signal generation |
| `risk/` layers 4-6 | Feature health, drift gate — ML-dependent, stay in Python |

### Migration Candidates (potential future ports)

| Module | Priority | Rationale |
|--------|----------|-----------|
| ~~Vol arb strategy~~ | ~~High~~ | **Done** (Phase 5) — SVI surface fitting + z-score entry/exit |
| ~~VPIN estimator~~ | ~~Medium~~ | **Done** (Phase 5) — tick/BVC classification, trader gate |
| ~~Almgren-Chriss scheduler~~ | ~~Medium~~ | **Done** (Phase 5) — sinh optimal execution schedule |
| ~~Propagator impact model~~ | ~~Medium~~ | **Done** (Phase 7) — Bouchaud power-law + self-calibration |
| ~~Kyle's Lambda~~ | ~~Low~~ | **Done** (Phase 7) — streaming 2×2 ridge OLS |
| ~~Regime detection (HMM)~~ | ~~Low~~ | **Partial** (Phase 12) — native vol regime + IPC-based direction from Python HMM; full HMM stays in Python |

## Build & Test

```bash
# Setup (first time)
opam switch create . 5.4.1
opam install . --deps-only --with-test

# Build
eval $(opam env)
dune build

# Test (645 tests)
dune test

# Run paper trading
dune exec bin/main.exe -- paper --config configs/paper_delta_hedge.toml

# Run backtest with synthetic data
dune exec bin/main.exe -- backtest -config configs/backtest_delta_hedge.toml

# View checkpoint
dune exec bin/main.exe -- status --checkpoint /tmp/sibyl-dx-checkpoint.json
```

## Phase History

| Phase | Commit | What |
|-------|--------|------|
| 1 | `f891396` | Scaffold: contract types, pricing, Greeks, portfolio, risk, vol arb stub (93 tests) |
| 2a | `58404e4` | Async migration: Jane Street Core/Async, paper exchange, exchange functor |
| 2b | `5355576` | Deribit client: REST + WebSocket + HMAC auth, config loader, strategy interface (+48 tests) |
| 3 | `defe8a0` | Trading loop: delta hedge strategy, checkpoint, structured logging, trader tests (141 tests) |
| 4 | `321b15c` | Safety: kill switch auto-triggers, IPC bridge, position limits (204 tests) |
| 5 | `ba8bdaa` | Strategy+risk+execution: vol arb (SVI fitter), VPIN gate, Almgren-Chriss scheduler (244 tests) |
| 6 | `996f25c` | Strategy refactor: closure record, runtime dispatch, batch OB, Almgren-Chriss execution slicing (250 tests) |
| 7 | `c0b2022` | Execution alpha: TWAP/VWAP schedulers, Kyle's Lambda, Bouchaud propagator, WS state machine, feed metrics (325 tests) |
| 8 | `63f9497` | Market Making: A-S optimal quoting, PIN guard, adverse selection (395 tests) |
| 9 | `b2ef635` | Production hardening: order tracker, slippage metrics, Greeks validation, margin cache, position flattening (460 tests) |
| 10 | `51489ac` | Backtesting: timeline exchange, data loader, result metrics, engine orchestrator, CLI (520 tests) |
| 11 | `d7a5584` | Risk gates: LiquidityGate, DataQualityGate, CVaRGate (GPD/POT), config + trader wiring (565 tests) |
| 12 | `2a6da58` | Regime-aware strategies (2-axis direction x vol), flash crash detection (CUSUM+VPIN+spread), native vol regime (645 tests) |

## Dependencies

OCaml 5.1+, Jane Street Core/Async, Dune 3.0.

| Package | Purpose |
|---------|---------|
| `core`, `core_unix` | Standard library, system calls |
| `async`, `async_websocket` | Concurrent I/O, WebSocket transport |
| `yojson`, `ppx_yojson_conv` | JSON serialization |
| `ppx_jane` | Sexp, compare, hash derivers |
| `digestif` | HMAC-SHA256 for Deribit auth |
| `uri`, `cohttp-async` | HTTP client |
| `alcotest` | Test framework |

## File Layout

```
ocaml/
├── bin/main.ml                    # CLI entry point
├── configs/
│   ├── paper_delta_hedge.toml     # Delta hedge paper config
│   ├── paper_vol_arb.toml        # Vol arb paper config
│   ├── paper_market_maker.toml   # Market maker paper config
│   └── backtest_delta_hedge.toml  # Backtest config (synthetic data)
├── lib/
│   ├── contract/                  # Instrument types, Greeks
│   ├── pricing/                   # Black-Scholes, vol surface
│   ├── exchange/                  # EXCHANGE interface, Deribit, Paper, Backtest
│   ├── trading/                   # Trader loop, strategy dispatch, delta hedge, vol arb, market maker, A-C/TWAP/VWAP slicing, impact models, feed metrics, regime (types, vol, adapter, router)
│   ├── risk/                      # Kill switch, position limits, VPIN, PIN model, Greeks risk, flash crash detector
│   ├── config/                    # TOML loader, schema
│   ├── ipc/                       # Cross-system bridge (file IPC + UDS leader signals)
│   ├── nn/                        # Pure-OCaml MLP inference (deep-hedger forward pass)
│   ├── deep_hedger/               # SBDH weights loader (Bühler 2019 policy)
│   ├── monitoring/                # Ring-buffer metrics + JSON snapshot for IPC
│   ├── effects/                   # Functor-based effect/handler scaffold (not OCaml-5 effects)
│   ├── kernel/                    # Pure JSON quant-kernel handlers (ADR-007: CLI + serve daemon)
│   └── backtesting/               # Backtest engine, data loader, result metrics
├── test/                          # 90+ unit test suites + integration
│   └── integration/               # 2 integration test suites
├── dune-project
└── sibyl_dx.opam
```

## Halt persistence and restart

An existing halt sentinel that cannot be read or decoded trips the kill switch
before a trading strategy runs; an absent file remains distinct. Both periodic
and graceful-shutdown checkpoints retain risk state. The simulation `paper`
entrypoint preserves restored trips and no longer unlinks the shared global halt
on restart. The Alpaca preflight still uses #2199's narrow, evidence-based recovery
for its own stale startup-position latch.

Global halt files lack per-book ownership evidence. Consequently a healthy paper
restart with a retained `shutdown:` sentinel also stays halted until explicit
operator recovery; ownership-safe automatic recovery remains open. A restart by
itself is not a clear operation. This change does not fix IPC multiwriter
ownership or signal freshness/schema issues and does not deploy or restart engines.
