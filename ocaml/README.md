# Sibyl-DX: OCaml Derivatives Trading Engine

OCaml arm of the Sibyl prediction market system, focused on low-latency derivatives execution. Runs alongside the Python system via file-based IPC — OCaml handles pricing and hedging, Python handles ML signals and domain logic.

## Architecture

```
Python Sibyl (ML + domains)          OCaml Sibyl-DX (pricing + hedging)
  6 domain plugins                     Black-Scholes / Greeks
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

| Library | Purpose | LOC |
|---------|---------|-----|
| `contract` | Instrument types, Greeks, orderbook, order/fill/position records | 470 |
| `pricing` | Black-Scholes, implied vol, normal CDF, vol surface (SVI + Nelder-Mead fitter) | 420 |
| `exchange` | EXCHANGE functor interface, Deribit (REST+WS+auth), Paper, CME/IBKR stubs | 1,166 |
| `trading` | Async trader loop (functor), strategy dispatch, delta hedge, vol arb, Almgren-Chriss scheduler+slicing, portfolio, checkpoint, logging | 1,549 |
| `risk` | Kill switch (auto-triggers + checkpoint), Greeks limits, position limits (4-layer), VPIN estimator, margin | 838 |
| `config` | TOML parser, config schema (exchange, risk, strategy, VPIN, execution) | 539 |
| `ipc` | File-based bridge (atomic JSON: positions, signals, halt, heartbeat) | 200 |
| **Total lib** | | **5,182** |
| `bin/main.ml` | CLI: `paper` (live trading), `status` (checkpoint viewer) | 473 |
| **Tests** | 24 test files, 250 tests (Alcotest) | 4,590 |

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

### OCaml-Native (no Python equivalent)

| Module | Purpose |
|--------|---------|
| `pricing/black_scholes.ml` | Options pricing engine (Python uses external libs) |
| `pricing/vol_surface.ml` | Vol surface SVI interpolation + Nelder-Mead fitter |
| `exchange/deribit_*.ml` | Full Deribit REST + WebSocket + HMAC auth (Python uses Kalshi/Polymarket) |
| `ipc/bridge.ml` | Cross-system coordination protocol |
| `trading/portfolio.ml` | Real-time portfolio Greeks aggregation |

### Not Ported (Python-only, by design)

| Python Module | Reason |
|---------------|--------|
| `domains/` (6 plugins) | ML models stay in Python (XGBoost, ensemble, etc.) |
| `learning/` (28 files) | Calibration, stacking, regime detection — Python ML stack |
| `monitoring/` (24 files) | Observability layer — DuckDB, structured logs, TCA |
| `execution/` advanced | TWAP/VWAP, propagator — planned for future phases |
| `trading/` strategies | Directional, mean reversion, signal ensemble — Python handles signal generation |
| `risk/` layers 3-6 | CVaR, feature health, drift — ML-dependent, stay in Python |

### Migration Candidates (potential future ports)

| Module | Priority | Rationale |
|--------|----------|-----------|
| ~~Vol arb strategy~~ | ~~High~~ | **Done** (Phase 5) — SVI surface fitting + z-score entry/exit |
| ~~VPIN estimator~~ | ~~Medium~~ | **Done** (Phase 5) — tick/BVC classification, trader gate |
| ~~Almgren-Chriss scheduler~~ | ~~Medium~~ | **Done** (Phase 5) — sinh optimal execution schedule |
| Propagator impact model | Medium | Real-time impact estimation |
| Kyle's Lambda | Low | Rolling OLS, numpy is fine |
| Regime detection (HMM) | Low | Batch operation, Python adequate |

## Build & Test

```bash
# Setup (first time)
opam switch create . 5.4.1
opam install . --deps-only --with-test

# Build
eval $(opam env)
dune build

# Test (250 tests)
dune test

# Run paper trading
dune exec bin/main.exe -- paper --config configs/paper_delta_hedge.toml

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
│   └── paper_vol_arb.toml        # Vol arb paper config
├── lib/
│   ├── contract/                  # Instrument types, Greeks
│   ├── pricing/                   # Black-Scholes, vol surface
│   ├── exchange/                  # EXCHANGE interface, Deribit, Paper
│   ├── trading/                   # Trader loop, strategy dispatch, delta hedge, vol arb, A-C slicing
│   ├── risk/                      # Kill switch, position limits, VPIN, Greeks risk
│   ├── config/                    # TOML loader, schema
│   └── ipc/                       # Cross-system bridge
├── test/                          # 22 unit test suites
│   └── integration/               # 2 integration test suites
├── dune-project
└── sibyl_dx.opam
```
