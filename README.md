# Sibyl

<p align="center">
  <img src="https://upload.wikimedia.org/wikipedia/commons/1/19/DelphicSibylByMichelangelo.jpg" width="300" alt="Delphic Sibyl by Michelangelo">
</p>

Domain-agnostic prediction market trading system.

## Architecture

Sibyl is a domain-agnostic prediction market trading system supporting multiple prediction domains via a plugin system and multiple exchanges (Kalshi, Polymarket) via an exchange abstraction layer.

### System Overview

```
┌─────────────────────────────────────────────────────────────────────┐
│                           SIBYL TRADING SYSTEM                      │
│                                                                     │
│  ┌──────────┐   ┌──────────────┐   ┌──────────┐   ┌──────────────┐  │
│  │  Market  │──▶│   Domain     │──▶│ Strategy │──▶│    Risk      │  │
│  │  Scanner │   │  Registry    │   │  Layer   │   │   Manager    │  │
│  └──────────┘   └──────────────┘   └──────────┘   └──────┬───────┘  │
│                        │                                 │          │
│                        ▼                                 ▼          │
│               ┌──────────────┐                   ┌──────────────┐   │
│               │  Prediction  │                   │  Trade       │   │
│               │  Model       │                   │  Executor    │   │
│               └──────────────┘                   └──────┬───────┘   │
│                                                         │           │
│                                                         ▼           │
│  ┌──────────┐   ┌──────────────┐   ┌──────────┐   ┌──────────────┐  │
│  │   PnL    │◀──│   Trade      │◀──│ Drawdown │◀──│  Exchange    │  │
│  │ Tracker  │   │   Logger     │   │ Monitor  │   │  Client      │  │
│  └──────────┘   └──────────────┘   └──────────┘   └──────────────┘  │
│                                                                     │
│  ┌──────────────────────────────────────────────────────────────┐   │
│  │                    Online Learning (SettlementBus)           │   │
│  │  CalibrationTracker ← DriftDetector ← PerModelTracker        │   │
│  └──────────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────┘
```

### Domain Plugin System

Six domains route through a shared plugin architecture. Each domain implements `ContractParser.can_handle()` for contract routing and `PredictionModel.predict()` for probability estimation.

```
                         Contract ID
                             │
                             ▼
                    ┌─────────────────┐
                    │ DomainRegistry  │
                    │ (try each       │
                    │  parser in      │
                    │  sequence)      │
                    └────────┬────────┘
                             │
          ┌──────┬───────┬───┴──┬──────┬─────────┐
          ▼      ▼       ▼      ▼      ▼         ▼
       ┌─────┐┌──────┐┌─────┐┌─────┐┌─────┐┌─────────┐
       │ NFL ││Crypto││Econ ││ MLB ││ NHL ││ Weather │
       └──┬──┘└──┬───┘└──┬──┘└──┬──┘└──┬──┘└─────┬───┘
          │      │       │      │      │         │
          ▼      ▼       ▼      ▼      ▼         ▼
       XGBoost  XGB+BS  Rule   XGB    XGB     GFS+Bias
       ensemble  +Diri  based  3-way  3-way   Corrected
       5-seed   Stacker        model  model   Normal CDF
```

| Domain | Parser Patterns | Model | Data Source |
|--------|----------------|-------|------------|
| NFL | `KXNFL-*`, `KXSB-*` + 8 more | XGBoost 5-seed ensemble (418 features) | nflfastR → PostgreSQL |
| Crypto | `KXBTC*`, `KXETH*` + Polymarket tokens | XGBoost + Black-Scholes + DirichletStacker (88→36 features) | Binance/Deribit/FRED → Parquet |
| Economics | `KXCPI*`, `KXGDP*`, `KXRATE*`, `KXPAY*` | Rule-based (17 FRED features) | FRED API |
| MLB | `KXMLB-*` | XGBoost win/spread/total (~80 features) | MLB Stats API → PostgreSQL |
| NHL | `KXNHLGAME-*`, `KXNHL-*` | XGBoost win/puck_line/total (~80 features) | NHL Stats API → PostgreSQL |
| Weather | `KXHIGH-*`, `KXLOW-*`, `KXSNOW-*` | Bias-corrected GFS (normal CDF) | Open-Meteo + NWS APIs |

### Exchange Abstraction

```
                    MarketClient (ABC)
                         │
            ┌────────────┼────────────┐
            ▼            ▼            ▼
     ┌────────────┐┌───────────┐┌───────────┐
     │   Kalshi   ││Polymarket ││  Paper    │
     │  Client    ││  Client   ││  Client   │
     │ (RSA-PSS)  ││(HMAC-256) ││ (in-mem)  │
     └────────────┘└───────────┘└───────────┘

     DualExchangeExecutor ── routes signals by
     metadata["target_exchange"] to correct client
```

### Strategy Layer

```
     ┌──────────────────────────────────────────────┐
     │          ContextualStrategySelector          │
     │     (LinUCB contextual bandit, 7-dim ctx)    │
     │         ↓ falls back to ↓                    │
     │      ThompsonStrategySelector                │
     │     (Beta posterior bandit switching)        │
     └──────────────────┬───────────────────────────┘
                        │ selects
        ┌───────────┬───┴───┬───────────┬──────────┬─────────┐
        ▼           ▼       ▼           ▼          ▼         ▼
   Directional   Hybrid  Market     Arbitrage  Longshot  MeanRev
   Strategy      Strat   Maker    (Stat/X-Exch) Fader   Strategy
        │                                          │
        │  ┌───────────────────────────────────┐   │
        └──│  SignalEnsembleStrategy           │───┘
           │  (multi-strategy voting wrapper,  │
           │   confidence-weighted majority)   │
           └───────────────────────────────────┘
```

### Risk Hierarchy (6 Layers)

Every trade signal passes through 6 sequential risk layers. Layers 1-5 fail-closed on exception (block the trade). Layer 6 (DriftGate) fails open (scale-only, safe to skip).

```
  Signal ──▶ ┌─────────────────────────────┐
             │ Layer 1: KILL SWITCH        │  Emergency shutdown
             │   (daily loss, peak DD,     │  ── hard block
             │    manual kill, equity=0)   │
             └────────────┬────────────────┘
                          ▼
             ┌─────────────────────────────┐
             │ Layer 2: POSITION LIMITS    │  Size enforcement
             │   L2a: Single position ≤5%  │  ── block or reduce qty
             │   L2b: Total exposure ≤25%  │
             │   L2c: Correlation ≤10%     │
             │   L2d: Cash reserve ≥50%    │
             └────────────┬────────────────┘
                          ▼
             ┌─────────────────────────────┐
             │ Layer 3: LIQUIDITY GATE     │  Market quality
             │   Hard block: spread >15%   │  ── block or scale 0.5x
             │   Soft scale: spread 8-15%  │
             │   Depth check: <10 contracts│
             └────────────┬────────────────┘
                          ▼
             ┌─────────────────────────────┐
             │ Layer 4: FEATURE HEALTH     │  Pipeline integrity
             │   NaN ratio, zero ratio,    │  ── block if features
             │   feature count checks      │     are degraded
             └────────────┬────────────────┘
                          ▼
             ┌─────────────────────────────┐
             │ Layer 5: CVaR GATE (EVT)    │  Tail risk
             │   GPD fit on daily P&L      │  ── scale 0.5x or block
             │   Elevated: CVaR > $50      │     based on CVaR level
             │   Extreme:  CVaR > $100     │
             └────────────┬────────────────┘
                          ▼
             ┌─────────────────────────────┐
             │ Layer 6: DRIFT GATE         │  Model quality
             │   ADWIN calibration drift   │  ── scale 0.5x only
             │   detection (fail-open)     │     (never blocks)
             └────────────┬────────────────┘
                          ▼
                      Approved ──▶ TradeExecutor
```

### Execution Pipeline

```
  Approved Signal
        │
        ▼
  ┌───────────────┐     ┌──────────────┐
  │ TradeExecutor │────▶│ CostModel    │  Slippage + exchange fees
  │  - maker pos  │     │ (Dynamic:    │  Market impact estimation
  │  - stale sweep│     │  half-spread │
  │  - requote    │     │  + linear)   │
  └───────┬───────┘     └──────────────┘
          │
          ├──── Kalshi (single exchange)
          │
          └──── DualExchangeExecutor (cross-exchange arb)
                  │
            ┌─────┴──────┐
            ▼            ▼
        Kalshi       Polymarket
        Client        Client
```

### Online Learning Loop

```
  Settlement Event
        │
        ▼
  ┌───────────────┐
  │ SettlementBus │──── pub/sub for settlement outcomes
  └────────┬──────┘
           │
    ┌──────┼────────────┬─────────────┬─────────────┐
    ▼      ▼            ▼             ▼             ▼
  Bayes  PerModel   Calibration   Thompson    Adaptive
  Calib  Tracker    Drift         Strategy    Conformal
  Track  (per-      Detector      Selector    Predictor
  (Beta  domain     (ADWIN)       (bandit     (online α
  post.) metrics)       │         update)     adjust)
                        │
                        ▼
                   DriftGate ── scales positions
                   when calibration has drifted
```

### Data Flow

```
  External APIs                    Internal Storage
  ─────────────                    ────────────────
  nflfastR        ──▶ PostgreSQL (19 NFL tables + 1 view)
  MLB Stats API   ──▶ PostgreSQL (6 MLB tables)
  NHL Stats API   ──▶ PostgreSQL (5 NHL tables)
  Binance/Deribit ──▶ Parquet (OHLCV, derivatives, IV)
  FRED API        ──▶ In-memory (9 macro series)
  Open-Meteo/NWS  ──▶ File cache (per city-date)
  DeFi Llama      ──▶ In-memory (TVL, yields)
  Blockchain.com  ──▶ In-memory (on-chain metrics)
```

### Kelly Sizing Pipeline

```
  Model Probability
        │
        ▼
  BetaCalibrator (Kull et al. 2017)
        │
        ▼
  Venn-ABERS Intervals [p_lower, p_upper]
        │
        ▼
  Bayesian Kelly (integrate over interval)
        │
        ▼
  Baker-McHale Shrinkage (n_eff=2000)
        │
        ▼
  KL-Divergence Bound (max deviation cap)
        │
        ▼
  BlackLitterman Allocator (cross-domain weights)
        │
        ▼
  EWMA Correlation Scaling (BTC↔ETH, λ=0.94)
        │
        ▼
  Final Position Size (cents)
```

See [CLAUDE.md](CLAUDE.md) for the complete module map, key classes, and implementation details.

## Install

```bash
uv pip install -e ".[dev]"
```

## Quick Start

```bash
sibyl run --strategy directional --domain crypto --paper   # Paper trade crypto
sibyl compare --asset BTC --min-diff 3                     # Cross-exchange price comparison
sibyl train crypto --data-dir data/crypto --val-season 2025
sibyl backtest crypto --start-year 2022 --end-year 2025
sibyl model list                                           # Browse trained models
```

## CLI Reference

### Trading

```bash
sibyl run --strategy directional --domain nfl --paper
sibyl run --strategy arbitrage --exchange kalshi
sibyl run --paper --config configs/paper_multi.toml --domain nfl,crypto
sibyl run --log-level DEBUG --log-format json --paper     # Structured logging options
sibyl arb --paper --scan-interval 15           # Cross-exchange arbitrage (Kalshi + Polymarket)
sibyl monitor --dashboard
sibyl validate '{"contract_id":"KXNFL-26-WIN-KC","price_cents":55}'
sibyl compare --asset BTC --min-diff 3 -o results.json     # Kalshi vs Polymarket prices
sibyl calibrate crypto                                     # Calibration audit (Brier decomposition)
sibyl calibrate nfl --output audit.json                    # Save audit for regime gate
```

### Data & Training

```bash
sibyl fetch-data --assets BTC,ETH --start 2020-01-01       # OHLCV + derivatives + IV + macro
sibyl fetch-data --assets BTC --onchain --defi --options    # On-chain + DeFi + options data
sibyl ingest nfl pbp --season 2024
sibyl ingest nfl bulk --seasons 2022,2023,2024
sibyl ingest crypto prices
sibyl ingest mlb all --seasons 2023,2024
sibyl ingest nhl all --seasons 2023,2024
sibyl train nfl --seasons 2022,2023,2024 --val-season 2025
sibyl train crypto --data-dir data/crypto --val-season 2025
sibyl train crypto --tune --mlflow --experiment my-exp
sibyl train crypto --regime-moe --regime-conformal            # Per-regime CatBoost + conformal
sibyl train crypto --boruta --denoise --pbo --target-perm     # Feature selection + validation
sibyl train crypto --frac-diff --sample-uniqueness            # Fractional differencing + De Prado weights
sibyl train mlb --seasons 2022,2023,2024 --val-season 2025
sibyl train nhl --seasons 2022,2023,2024 --val-season 2025
sibyl backtest crypto --start-year 2022 --end-year 2025
sibyl backtest nfl --train-start 2022 --start-year 2024
```

### Market Discovery

```bash
sibyl markets scan --domain nfl                # Discover live NFL markets on Kalshi
sibyl markets scan --domain crypto             # Discover live crypto markets
sibyl markets event --event KXSB-26            # Inspect a specific event
```

### Model Registry

```bash
sibyl model list                               # List all registered models
sibyl model show crypto_v6                     # Show model details + metrics
sibyl model compare crypto_v5 crypto_v6        # Side-by-side comparison
sibyl model promote crypto_v6 --to-status production
sibyl model scan --models-dir models           # Discover unregistered models
```

### Research Registry

```bash
sibyl research list                            # List all research items
sibyl research show adaptive-kelly             # Show item details + dependencies
sibyl research roadmap                         # Priority-grouped roadmap
sibyl research status adaptive-kelly implementing
sibyl research benchmark adaptive-kelly brier=0.18 auc=0.72
```

### Workflows & Reports

```bash
sibyl flow crypto-data --assets BTC,ETH        # Prefect: parallel data fetch
sibyl flow crypto-train --val-year 2025        # Prefect: fetch → train → evaluate
sibyl flow crypto-daily                        # Prefect: daily fetch + conditional retrain
sibyl report --checkpoint data/paper_state.json
sibyl soak --config configs/paper_crypto.toml --duration-hours 24
```

### Logs & Observability

```bash
sibyl logs signals --limit 50                  # Recent signals from JSONL trade logs
sibyl logs fills --since 2026-02-20            # Fills since date
sibyl logs trace <trace_id>                    # Full lifecycle for a trace ID
sibyl logs latency                             # Poll cycle latency percentiles
sibyl logs query "SELECT * FROM logs WHERE ..."  # Raw DuckDB SQL on JSONL
```

### Monitoring & Diagnostics

```bash
sibyl monitor check --config configs/paper_crypto.toml     # Run PaperMonitorEngine evaluation
sibyl monitor status --state-file data/paper_state.json     # Show monitor state
sibyl monitor reset --state-file data/paper_state.json      # Reset monitor state
sibyl monitor history --state-file data/paper_state.json    # Show adjustment history
sibyl prices --contract KXBTC-26FEB21 --polls 5             # Live price history diagnostics
```

### System

```bash
sibyl config --show
sibyl db status
sibyl version
```

## Development

```bash
uv run pytest tests/ -q                                    # Unit tests
uv run pytest tests/ -o "addopts=" -q                      # Unit + integration
uv run ruff check src/ tests/                              # Lint
uv run mypy src/sibyl/ --ignore-missing-imports            # Type check
```
