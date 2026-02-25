# Sibyl

<p align="center">
  <img src="https://upload.wikimedia.org/wikipedia/commons/1/19/DelphicSibylByMichelangelo.jpg" width="300" alt="Delphic Sibyl by Michelangelo">
</p>

```
                            ·  ✦  .    ★    .  ✦  ·
                     .    ·    .    ·    .    ·    .    ·
                  ✦     .    ★    .    ✦    .    ★     .
              ════════════════════════════════════════════
              ░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░
              ▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓
              ███═══════════════════════════════════════███
              ███         ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄           ███
              ███        ▐  S · I · B · Y · L ▌        ███
              ███         ▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀           ███
              ███                                      ███
              ███    ╔══════════════════════════╗       ███
              ███    ║  Prediction Market       ║       ███
              ███    ║       Trading System     ║       ███
              ███    ╚══════════════════════════╝       ███
              ███                                      ███
              ███ ┌──┐  ┌──┐  ┌──┐  ┌──┐  ┌──┐  ┌──┐ ███
              ███ │▓▓│  │▓▓│  │▓▓│  │▓▓│  │▓▓│  │▓▓│ ███
              ███ │▓▓│  │▓▓│  │▓▓│  │▓▓│  │▓▓│  │▓▓│ ███
              ███ │▓▓│  │▓▓│  │▓▓│  │▓▓│  │▓▓│  │▓▓│ ███
              ████████████████████████████████████████████
              ▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓
              ░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░
              ════════════════════════════════════════════
                     NFL · Crypto · Economics · Sports
                         MLB · NHL · Weather
```

Domain-agnostic prediction market trading system.

## Architecture

Sibyl is a domain-agnostic prediction market trading system supporting multiple prediction domains via a plugin system and multiple exchanges (Kalshi, Polymarket) via an exchange abstraction layer.

### System Overview

```
╔══════════════════════════════════════════════════════════════════╗
║  ░▒▓█  S I B Y L   T R A D I N G   S Y S T E M  █▓▒░             ║
╠══════════════════════════════════════════════════════════════════╣
║                                                                  ║
║  ┌──────────┐  ┌────────────┐  ┌──────────┐  ┌──────────────┐    ║
║  │  Market  │─▶│  Domain    │─▶│ Strategy │─▶│    Risk      │    ║
║  │  Scanner │  │  Registry  │  │  Layer   │  │  Manager     │    ║
║  └──────────┘  └─────┬──────┘  └──────────┘  └──────┬───────┘    ║
║                      │                              │            ║
║                      ▼                              ▼            ║
║              ┌────────────┐                  ┌────────────┐      ║
║              │ Prediction │                  │   Trade    │      ║
║              │   Model    │                  │  Executor  │      ║
║              └────────────┘                  └──────┬─────┘      ║
║                                                     │            ║
║                                                     ▼            ║
║  ┌──────────┐  ┌────────────┐  ┌──────────┐  ┌────────────┐      ║
║  │   PnL   │◀─│   Trade    │◀─│ Drawdown │◀─│  Exchange  │       ║
║  │ Tracker  │  │   Logger   │  │ Monitor  │  │   Client   │      ║
║  └──────────┘  └────────────┘  └──────────┘  └────────────┘      ║
║                                                                  ║
║  ╭────────────────────────────────────────────────────────────╮  ║
║  │            Online Learning  (SettlementBus)                │  ║
║  │  CalibrationTracker ◀── DriftDetector ◀── PerModelTracker  │  ║
║  │  ConformalPredictor ◀── ThompsonSelector ◀── RefitTrigger  │  ║
║  ╰────────────────────────────────────────────────────────────╯  ║
╚══════════════════════════════════════════════════════════════════╝
```

### Domain Plugin System

Six domains route through a shared plugin architecture. Each domain implements `ContractParser.can_handle()` for contract routing and `PredictionModel.predict()` for probability estimation.

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  DOMAIN PLUGIN SYSTEM  █▓▒░                              ║
╠════════════════════════════════════════════════════════════════╣
║                       Contract ID                              ║
║                           │                                    ║
║                           ▼                                    ║
║                  ┌─────────────────┐                           ║
║                  │ DomainRegistry  │                           ║
║                  │  try each       │                           ║
║                  │  parser in seq  │                           ║
║                  └────────┬────────┘                           ║
║                           │                                    ║
║      ┌──────┬──────┬──────┼──────┬──────┬──────┐               ║
║      ▼      ▼      ▼      ▼      ▼      ▼                      ║
║   ┌──────┐┌──────┐┌──────┐┌──────┐┌──────┐┌─────────┐          ║
║   │ NFL  ││Crypto││ Econ ││ MLB  ││ NHL  ││ Weather │          ║
║   └──┬───┘└──┬───┘└──┬───┘└──┬───┘└──┬───┘└────┬────┘          ║
║      │       │       │       │       │         │               ║
║      ▼       ▼       ▼       ▼       ▼         ▼               ║
║   ╭──────╮╭──────╮╭──────╮╭──────╮╭──────╮╭─────────╮          ║
║   │XGBst ││XGB+BS││Rule- ││XGB   ││XGB   ││GFS+Bias│           ║
║   │5-seed││+Diri ││based ││3-way ││3-way ││Correct │           ║
║   │ensem.││Stack ││17 ft ││w/s/t ││w/p/t ││NormCDF │           ║
║   ╰──────╯╰──────╯╰──────╯╰──────╯╰──────╯╰─────────╯          ║
║   418 feat  36 ft   FRED   ~80 ft  ~80 ft   per-city           ║
╚════════════════════════════════════════════════════════════════╝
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
╔═══════════════════════════════════════════════════════════╗
║  ░▒▓█  EXCHANGE ABSTRACTION  █▓▒░                         ║
╠═══════════════════════════════════════════════════════════╣
║                  ┌──────────────────┐                     ║
║                  │ MarketClient ABC │                     ║
║                  └────────┬─────────┘                     ║
║          ┌────────────────┼────────────────┐              ║
║          ▼                ▼                ▼              ║
║   ┌────────────┐  ┌─────────────┐  ┌────────────┐         ║
║   │   Kalshi   │  │ Polymarket  │  │   Paper    │         ║
║   │   Client   │  │   Client    │  │   Client   │         ║
║   └──────┬─────┘  └──────┬──────┘  └────────────┘         ║
║   ╭──────┴─────╮  ╭──────┴──────╮  ╭────────────╮         ║
║   │  RSA-PSS   │  │ HMAC-SHA256 │  │  in-memory │         ║
║   │  signing   │  │ base64url   │  │  no auth   │         ║
║   ╰────────────╯  ╰─────────────╯  ╰────────────╯         ║
║  ─────────────────────────────────────────────────        ║
║   ┌──────────────────────────────────────────┐            ║
║   │ DualExchangeExecutor                     │            ║
║   │  routes by metadata["target_exchange"]   │            ║
║   │  asyncio.gather() concurrent dispatch    │            ║
║   └──────────────────────────────────────────┘            ║
╚═══════════════════════════════════════════════════════════╝
```

### Strategy Layer

```
╔══════════════════════════════════════════════════════════════╗
║  ░▒▓█  STRATEGY LAYER  █▓▒░                                  ║
╠══════════════════════════════════════════════════════════════╣
║  ┌────────────────────────────────────────────────────┐      ║
║  │         ContextualStrategySelector                 │      ║
║  │     ╭──────────────────────────────────╮           │      ║
║  │     │ LinUCB bandit, 7-dim context     │           │      ║
║  │     │ Sherman-Morrison online updates  │           │      ║
║  │     ╰──────────────────────────────────╯           │      ║
║  │           ↓ falls back to ↓                        │      ║
║  │         ThompsonStrategySelector                   │      ║
║  │     ╭──────────────────────────────────╮           │      ║
║  │     │ Beta posterior bandit switching  │           │      ║
║  │     ╰──────────────────────────────────╯           │      ║
║  └───────────────────────┬────────────────────────────┘      ║
║                          │ selects                           ║
║     ┌──────────┬─────────┼─────────┬──────────┐              ║
║     ▼          ▼         ▼         ▼          ▼              ║
║  ┌────────┐┌────────┐┌────────┐┌────────┐┌──────────┐        ║
║  │Direct- ││Hybrid  ││Market  ││Longshot││MeanRev   │        ║
║  │ional   ││Strategy││Maker   ││Fader   ││Strategy  │        ║
║  └───┬────┘└────────┘└────────┘└───┬────┘└──────────┘        ║
║      │    ┌────────────┐┌─────────┐│                         ║
║      │    │ Arbitrage  ││CrossExch││                         ║
║      │    │ (StatArb)  ││  Arb    ││                         ║
║      │    └────────────┘└─────────┘│                         ║
║  ════╪═════════════════════════════╪════════                 ║
║  ╭───┴─────────────────────────────┴──────╮                  ║
║  │  SignalEnsembleStrategy                │                  ║
║  │  multi-strategy voting wrapper         │                  ║
║  │  confidence-weighted majority          │                  ║
║  ╰────────────────────────────────────────╯                  ║
╚══════════════════════════════════════════════════════════════╝
```

### Risk Hierarchy (6 Layers)

Every trade signal passes through 6 sequential risk layers. Layers 1-5 fail-closed on exception (block the trade). Layer 6 (DriftGate) fails open (scale-only, safe to skip).

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  RISK HIERARCHY  █▓▒░       6 Layers + VPIN opt-in       ║
╠════════════════════════════════════════════════════════════════╣
║  Signal ──▶                                                    ║
║  ┌──────────────────────────────────────────────────────────┐  ║
║  │ Layer 1: KILL SWITCH                     ██ HARD BLOCK   │  ║
║  │  ╭────────────────────────────────────────────────────╮  │  ║
║  │  │ Daily loss > 10%  │  Peak DD > 20%  │  equity = 0  │  │  ║
║  │  │ Manual kill flag  │  10 API errors  │              │  │  ║
║  │  ╰────────────────────────────────────────────────────╯  │  ║
║  └────────────────────────────┬─────────────────────────────┘  ║
║  ═════════════════════════════╪═══════════════════════════════ ║
║  ┌────────────────────────────▼─────────────────────────────┐  ║
║  │ Layer 2: POSITION LIMITS              ██ BLOCK / REDUCE  │  ║
║  │  ╭────────────────────────────────────────────────────╮  │  ║
║  │  │ 2a: Single position ≤ 5%   │  2c: Correl ≤ 10%    │  │   ║
║  │  │ 2b: Total exposure ≤ 25%   │  2d: Cash ≥ 50%      │  │   ║
║  │  ╰────────────────────────────────────────────────────╯  │  ║
║  └────────────────────────────┬─────────────────────────────┘  ║
║  · · · · · · · · · · · · · · ·│· · · · · · · · · · · · · · ·   ║
║  ┌────────────────────────────▼─────────────────────────────┐  ║
║  │ Layer 2.5: VPIN GATE (opt-in)        ▒▒ BLOCK / SCALE   │   ║
║  │  ╭────────────────────────────────────────────────────╮  │  ║
║  │  │ Order flow toxicity (volume-sync probability)      │  │  ║
║  │  │ High VPIN = block  │  Elevated = scale down        │  │  ║
║  │  ╰────────────────────────────────────────────────────╯  │  ║
║  └────────────────────────────┬─────────────────────────────┘  ║
║  ═════════════════════════════╪═══════════════════════════════ ║
║  ┌────────────────────────────▼─────────────────────────────┐  ║
║  │ Layer 3: LIQUIDITY GATE              ██ BLOCK / SCALE    │  ║
║  │  ╭────────────────────────────────────────────────────╮  │  ║
║  │  │ Spread > 15%  = HARD BLOCK                         │  │  ║
║  │  │ Depth < 10    = HARD BLOCK                         │  │  ║
║  │  │ Spread 8-15%  = scale 1.0x → 0.5x (linear)        │  │   ║
║  │  ╰────────────────────────────────────────────────────╯  │  ║
║  └────────────────────────────┬─────────────────────────────┘  ║
║  ═════════════════════════════╪═══════════════════════════════ ║
║  ┌────────────────────────────▼─────────────────────────────┐  ║
║  │ Layer 4: FEATURE HEALTH              ██ BLOCK on critical│  ║
║  │  ╭────────────────────────────────────────────────────╮  │  ║
║  │  │ NaN ratio, zero ratio, feature count checks        │  │  ║
║  │  │ PCA / Autoencoder drift = WARNING (soft)           │  │  ║
║  │  │ Critical group missing  = HARD BLOCK               │  │  ║
║  │  ╰────────────────────────────────────────────────────╯  │  ║
║  └────────────────────────────┬─────────────────────────────┘  ║
║  ═════════════════════════════╪═══════════════════════════════ ║
║  ┌────────────────────────────▼─────────────────────────────┐  ║
║  │ Layer 5: CVaR GATE (EVT-GPD)         ██ BLOCK / SCALE    │  ║
║  │  ╭────────────────────────────────────────────────────╮  │  ║
║  │  │ GPD fit on daily P&L (60-day window)               │  │  ║
║  │  │ CVaR > $100 = BLOCK   │  GPD shape ≥ 1.0 = BLOCK  │  │   ║
║  │  │ CVaR > $50  = SCALE 0.5x                          │  │   ║
║  │  ╰────────────────────────────────────────────────────╯  │  ║
║  └────────────────────────────┬─────────────────────────────┘  ║
║  ═════════════════════════════╪═══════════════════════════════ ║
║  ┌────────────────────────────▼─────────────────────────────┐  ║
║  │ Layer 6: DRIFT GATE (fail-open)      ░░ SCALE only       │  ║
║  │  ╭────────────────────────────────────────────────────╮  │  ║
║  │  │ ADWIN calibration drift detection                  │  │  ║
║  │  │ Drift detected  = scale 0.5x                       │  │  ║
║  │  │ No drift / error = pass 1.0x (never blocks)        │  │  ║
║  │  ╰────────────────────────────────────────────────────╯  │  ║
║  └────────────────────────────┬─────────────────────────────┘  ║
║                               ▼                                ║
║                     ┌──────────────────┐                       ║
║                     │    Approved ──▶  │                       ║
║                     │  TradeExecutor   │                       ║
║                     └──────────────────┘                       ║
╚════════════════════════════════════════════════════════════════╝
```

### Execution Pipeline

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  EXECUTION PIPELINE  █▓▒░                                ║
╠════════════════════════════════════════════════════════════════╣
║  Approved Signal                                               ║
║        │                                                       ║
║        ▼                                                       ║
║  ┌──────────────────┐    ╭──────────────────────────────────╮  ║
║  │  TradeExecutor   │───▶│ CostModel variants:              │  ║
║  │   maker position │    │  Fixed:       1¢ slip + 1¢ fee   │  ║
║  │   stale sweep    │    │  Dynamic:     half-spread+linear  │ ║
║  │   requote        │    │  Propagator:  Bouchaud decay      │ ║
║  │   batch ≤20      │    ╰──────────────────────────────────╯  ║
║  └────────┬─────────┘                                          ║
║           │                                                    ║
║      ┌────┴──────────────────────────────┐                     ║
║      │                                   │                     ║
║      ▼                                   ▼                     ║
║  ┌──────────┐            ┌─────────────────────────────┐       ║
║  │  Single  │            │  DualExchangeExecutor       │       ║
║  │ Exchange │            │  asyncio.gather() dispatch   │      ║
║  └────┬─────┘            └─────────┬──────────┬────────┘       ║
║       ▼                            ▼          ▼                ║
║   ┌────────┐               ┌────────┐  ┌───────────┐           ║
║   │ Kalshi │               │ Kalshi │  │Polymarket │           ║
║   └────────┘               └────────┘  └───────────┘           ║
╚════════════════════════════════════════════════════════════════╝
```

### Online Learning Loop

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  ONLINE LEARNING LOOP  █▓▒░                              ║
╠════════════════════════════════════════════════════════════════╣
║  Settlement Event (contract resolved)                          ║
║        │                                                       ║
║        ▼                                                       ║
║  ┌──────────────────────────────────────────┐                  ║
║  │  SettlementBus  (pub/sub dispatcher)     │                  ║
║  └───┬──────┬──────┬──────┬──────┬──────────┘                  ║
║      │      │      │      │      │                             ║
║      ▼      ▼      ▼      ▼      ▼                             ║
║  ┌──────┐┌──────┐┌──────┐┌──────┐┌──────────┐                  ║
║  │Bayes ││ Per  ││Calib ││Thomp-││Adaptive  │                  ║
║  │Calib ││Model ││Drift ││ son  ││Conformal │                  ║
║  │Track ││Track ││Detect││Select││Predictor │                  ║
║  └──┬───┘└──┬───┘└──┬───┘└──┬───┘└─────┬────┘                  ║
║     │       │       │       │          │                       ║
║     ▼       ▼       ▼       ▼          ▼                       ║
║  ╭──────╮╭──────╮╭──────╮╭──────╮╭──────────╮                  ║
║  │ Beta ││Brier ││ADWIN ││bandit││ online α │                  ║
║  │ post ││ acc  ││error ││ arm  ││ coverage │                  ║
║  │adjust││ P&L  ││track ││update││ adjust   │                  ║
║  ╰──────╯╰──────╯╰──┬───╯╰──────╯╰──────────╯                  ║
║                      │                                         ║
║                      ▼                                         ║
║              ┌─────────────────────────────┐                   ║
║              │ DriftGate (Layer 6)         │                   ║
║              │ scales positions when       │                   ║
║              │ calibration has drifted     │                   ║
║              └─────────────────────────────┘                   ║
╚════════════════════════════════════════════════════════════════╝
```

### Data Flow

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  DATA PIPELINE  █▓▒░                                     ║
╠════════════════════════════════════════════════════════════════╣
║                                                                ║
║   ╭──────────────╮              ┌────────────────────────┐     ║
║   │  nflfastR    │─────────────▶│ PostgreSQL             │     ║
║   ╰──────────────╯              │  19 NFL + 1 view       │     ║
║   ╭──────────────╮              │   6 MLB tables         │     ║
║   │ MLB Stats API│─────────────▶│   5 NHL tables         │     ║
║   ╰──────────────╯              └────────────────────────┘     ║
║   ╭──────────────╮                                             ║
║   │ NHL Stats API│──────────────────────▲                      ║
║   ╰──────────────╯                                             ║
║   ╭──────────────╮              ┌────────────────────────┐     ║
║   │Binance/Derib.│─────────────▶│ Parquet                │     ║
║   ╰──────────────╯              │  OHLCV + derivs + IV   │     ║
║   ╭──────────────╮              └────────────────────────┘     ║
║   │  FRED API    │──┐                                          ║
║   ╰──────────────╯  │          ┌────────────────────────┐      ║
║   ╭──────────────╮  ├─────────▶│ In-memory              │      ║
║   │ DeFi Llama   │──┤          │  9 macro, TVL, yields  │      ║
║   ╰──────────────╯  │          │  on-chain, sentiment   │      ║
║   ╭──────────────╮  │          └────────────────────────┘      ║
║   │Blockchain.com│──┘                                          ║
║   ╰──────────────╯              ┌────────────────────────┐     ║
║   ╭──────────────╮              │ File cache             │     ║
║   │Open-Meteo/NWS│─────────────▶│  per city-date         │     ║
║   ╰──────────────╯              └────────────────────────┘     ║
║                                                                ║
╚════════════════════════════════════════════════════════════════╝
```

### Kelly Sizing Pipeline

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  KELLY SIZING PIPELINE  █▓▒░                             ║
╠════════════════════════════════════════════════════════════════╣
║                                                                ║
║  Model Probability                                             ║
║        │                                                       ║
║        ▼                                                       ║
║  ┌────────────────────────┐  ╭──────────────────────────────╮  ║
║  │ BetaCalibrator         │  │ 3-param (Kull 2017)          │  ║
║  │                        │  │ cal(p) = 1/(1+1/(e^c·pᵃ·qᵇ))│   ║
║  └───────────┬────────────┘  ╰──────────────────────────────╯  ║
║              ▼                                                 ║
║  ┌────────────────────────┐  ╭──────────────────────────────╮  ║
║  │ Venn-ABERS Intervals   │  │ [p_lower, p_upper]           │  ║
║  │                        │  │ isotonic regression (PAVA)   │  ║
║  └───────────┬────────────┘  ╰──────────────────────────────╯  ║
║              ▼                                                 ║
║  ┌────────────────────────┐  ╭──────────────────────────────╮  ║
║  │ Bayesian Kelly         │  │ integrate f* over interval   │  ║
║  └───────────┬────────────┘  ╰──────────────────────────────╯  ║
║              ▼                                                 ║
║  ┌────────────────────────┐  ╭──────────────────────────────╮  ║
║  │ Baker-McHale Shrinkage │  │ n_effective = 2000           │  ║
║  └───────────┬────────────┘  ╰──────────────────────────────╯  ║
║              ▼                                                 ║
║  ┌────────────────────────┐  ╭──────────────────────────────╮  ║
║  │ Wasserstein-Kelly DRO  │  │ L1 ball worst-case sizing    │  ║
║  │                        │  │ regime-scaled radius          │ ║
║  └───────────┬────────────┘  ╰──────────────────────────────╯  ║
║              ▼                                                 ║
║  ┌────────────────────────┐  ╭──────────────────────────────╮  ║
║  │ KL-Divergence Bound    │  │ max deviation cap from prior │  ║
║  └───────────┬────────────┘  ╰──────────────────────────────╯  ║
║              ▼                                                 ║
║  ┌────────────────────────┐  ╭──────────────────────────────╮  ║
║  │ BlackLitterman Alloc.  │  │ cross-domain portfolio wts   │  ║
║  │                        │  │ Marchenko-Pastur denoised    │  ║
║  └───────────┬────────────┘  ╰──────────────────────────────╯  ║
║              ▼                                                 ║
║  ┌────────────────────────┐  ╭──────────────────────────────╮  ║
║  │ EWMA Correl. Scaling   │  │ BTC↔ETH, λ=0.94             │   ║
║  └───────────┬────────────┘  ╰──────────────────────────────╯  ║
║              ▼                                                 ║
║      Final Position Size (cents)                               ║
║                                                                ║
╚════════════════════════════════════════════════════════════════╝
```

### Stacking Ensemble

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  STACKING ENSEMBLE  █▓▒░                                 ║
╠════════════════════════════════════════════════════════════════╣
║                                                                ║
║  ┌─────────────── Base Models ──────────────────┐              ║
║  │ ┌─────┐ ┌─────┐ ┌─────┐ ┌─────┐ ┌────────┐  │               ║
║  │ │XGB-1│ │XGB-2│ │XGB-3│ │ LGB │ │CatBst  │  │               ║
║  │ └──┬──┘ └──┬──┘ └──┬──┘ └──┬──┘ └───┬────┘  │               ║
║  │    └───────┴───────┴───┬───┴────────┘        │              ║
║  └────────────────────────┼─────────────────────┘              ║
║                           ▼                                    ║
║  ─────────── DirichletStacker (up to 5 experts) ────────────   ║
║  ┌──────────┐┌──────────┐┌──────────┐┌────────┐┌──────────┐    ║
║  │ML Ensem. ││Black-    ││Options-  ││TabPFN  ││TFT Model │    ║
║  │(5 models)││Scholes   ││Implied   ││in-ctx  ││LSTM+attn │    ║
║  │          ││N(d2)     ││3 methods ││learning││~500K par.│    ║
║  └────┬─────┘└────┬─────┘└────┬─────┘└───┬────┘└────┬─────┘    ║
║       └──────────┬┴───────────┴──────────┘          │          ║
║                  ▼  responsibility-weighted          ▼         ║
║  ═══════════════════════════════════════════════════════════   ║
║         ┌────────────────────┐  ┌──────────────────────┐       ║
║         │CatBoostMetaStacker │  │ RegimeMOEStacker     │       ║
║         │ 8 meta-features    │  │ 3 regime specialists │       ║
║         │ non-linear combine │  │ + global fallback    │       ║
║         └─────────┬──────────┘  └──────────┬───────────┘       ║
║                   └────────┬───────────────┘                   ║
║                            ▼                                   ║
║                   ┌─────────────────┐                          ║
║                   │ BetaCalibrator  │                          ║
║                   └────────┬────────┘                          ║
║                            ▼                                   ║
║                   ┌─────────────────┐  ╭────────────────────╮  ║
║                   │  MetaLabeler    │  │ P(trade profitable) │ ║
║                   │  12 meta-feats  │  │ 2nd-level XGBoost   │ ║
║                   └────────┬────────┘  ╰────────────────────╯  ║
║                            ▼                                   ║
║                   Calibrated Probability                       ║
║                                                                ║
╚════════════════════════════════════════════════════════════════╝
```

### Feature Extraction Pipeline

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  FEATURE EXTRACTION  █▓▒░    (Crypto domain)             ║
╠════════════════════════════════════════════════════════════════╣
║                                                                ║
║  ╭──────────╮ ╭──────────╮ ╭──────────╮ ╭──────────╮           ║
║  │ Binance  │ │ Deribit  │ │  FRED    │ │  F&G     │           ║
║  │  OHLCV   │ │ IV/GEX   │ │ 9 macro  │ │  index   │           ║
║  ╰────┬─────╯ ╰────┬─────╯ ╰────┬─────╯ ╰────┬─────╯           ║
║  ╭────┴─────╮ ╭────┴─────╮ ╭────┴─────╮ ╭────┴─────╮           ║
║  │ On-chain │ │DeFi Llama│ │ Calendar │ │Sentiment │           ║
║  │ metrics  │ │ TVL/yield│ │ FOMC/CPI │ │ social   │           ║
║  ╰────┬─────╯ ╰────┬─────╯ ╰────┬─────╯ ╰────┬─────╯           ║
║       └──────┬─────┴──────┬─────┴──────┬──────┘                ║
║              ▼            ▼            ▼                       ║
║  ┌────────────────────────────────────────────────────────┐    ║
║  │  CryptoFeatureExtractor  (97 features, 17+ groups)     │    ║
║  │  ╭────────────────────────────────────────────────╮    │    ║
║  │  │ momentum(8) volatility(6) volume(4) regime(3)  │    │    ║
║  │  │ contract(4) calendar(3) micro(3) derivs(7)     │    │    ║
║  │  │ macro(9) VRP(3) events(6) cross(2) S/R(2)     │    │     ║
║  │  │ entropy(3) SVI(5) CUSUM(5) options(4) HMM(3)  │    │     ║
║  │  │ liquidation(2) contrarian(2) F&G(2) IV(4)     │    │     ║
║  │  ╰────────────────────────────────────────────────╯    │    ║
║  └─────────────────────────┬──────────────────────────────┘    ║
║                            ▼                                   ║
║  ═══════════ Selection Pipeline ══════════════════════         ║
║  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐           ║
║  │ Boruta-  │▶│ Target   │▶│ XGBoost  │▶│  Final   │           ║
║  │ SHAP     │ │ Permute  │ │  Pruning │ │ 36-50 ft │           ║
║  └──────────┘ └──────────┘ └──────────┘ └──────────┘           ║
║                                                                ║
╚════════════════════════════════════════════════════════════════╝
```

### Regime Detection

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  REGIME DETECTION  █▓▒░                                  ║
╠════════════════════════════════════════════════════════════════╣
║                                                                ║
║         ┌─────────────────────────────────┐                    ║
║         │  HMMRegimeDetector              │                    ║
║         │  3-state Gaussian HMM           │                    ║
║         │  input: log returns + rolling σ │                    ║
║         └────────┬───────────┬────────────┘                    ║
║                  │           │                                 ║
║     ┌────────────┼───────────┼────────────────┐                ║
║     ▼            ▼           ▼                                 ║
║  ╭────────╮  ╭────────╮  ╭────────╮                            ║
║  │State 0 │  │State 1 │  │State 2 │                            ║
║  │  BULL  │  │NEUTRAL │  │  BEAR  │                            ║
║  │────────│  │────────│  │────────│                            ║
║  │+μ, low │  │~0μ, med│  │-μ, high│                            ║
║  │  vol   │  │  vol   │  │  vol   │                            ║
║  ╰───┬────╯  ╰───┬────╯  ╰───┬────╯                            ║
║      │           │           │                                 ║
║  ════╪═══════════╪═══════════╪══ Regime-Dependent Outputs ═══  ║
║      ▼           ▼           ▼                                 ║
║  ┌──────────────────────────────────────────────────────────┐  ║
║  │ Kelly caps       │ 0.25 (bull) │ 0.15 (neut) │ 0.08 (bear)  ║
║  │ DRO radius mult  │ 0.5x       │ 1.0x        │ 2.0x          ║
║  │ Conformal alpha  │ 0.05       │ 0.10        │ 0.15          ║
║  │ MOE specialist   │ bull-CatB  │ neut-CatB   │ bear-CatB     ║
║  └──────────────────────────────────────────────────────────┘  ║
║                                                                ║
╚════════════════════════════════════════════════════════════════╝
```

### Paper Monitor Loop

```
╔════════════════════════════════════════════════════════════════╗
║  ░▒▓█  PAPER MONITOR LOOP  █▓▒░                                ║
╠════════════════════════════════════════════════════════════════╣
║                                                                ║
║      ╭─────────────╮  systemd timer (30 min)                   ║
║      │  TRIGGER     │──────────────────────────╮               ║
║      ╰──────┬──────╯                           │               ║
║             ▼                                  │               ║
║  ┌──────────────────┐                          │               ║
║  │ 1. COLLECT       │  DuckDB on JSONL logs    │               ║
║  │   signals, fills │  trade log analysis      │               ║
║  │   settlements    │                          │               ║
║  └────────┬─────────┘                          │               ║
║           ▼                                    │               ║
║  ┌──────────────────┐                          │               ║
║  │ 2. EVALUATE      │  Threshold checks:       │               ║
║  │  ╭─────────────────────────────────────╮    │               ║
║  │  │ win rate < 40%  → raise min_edge +1 │    │               ║
║  │  │ mean edge < 0   → raise min_edge +2 │    │               ║
║  │  │ drawdown > 8%   → lower kelly -0.02 │    │               ║
║  │  │ 5 consec losses → lower kelly -0.01 │    │               ║
║  │  ╰─────────────────────────────────────╯    │               ║
║  └────────┬─────────┘                          │               ║
║           ▼                                    │               ║
║  ┌──────────────────┐  ╭──────────────────╮    │               ║
║  │ 3. EXECUTE       │  │ ConfigAdjuster   │    │               ║
║  │   apply bounded  │  │ min_edge: 3-15¢  │    │               ║
║  │   adjustments    │  │ kelly:  0.02-0.25│    │               ║
║  └────────┬─────────┘  ╰──────────────────╯    │               ║
║           │                                    │               ║
║           ╰────────────────────────────────────╯               ║
║                        (loop)                                  ║
║                                                                ║
╚════════════════════════════════════════════════════════════════╝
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
