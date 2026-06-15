<div align="center">

<img src="docs/sibyl-wordmark.svg" alt="SIBYL" width="456"><br>

<img src="https://upload.wikimedia.org/wikipedia/commons/1/19/DelphicSibylByMichelangelo.jpg" width="300" alt="Delphic Sibyl by Michelangelo"><br>

[![Crypto](https://img.shields.io/badge/Crypto-E0902A?style=for-the-badge)](src/sibyl/domains/crypto/)
[![Equities](https://img.shields.io/badge/Equities-C75B1C?style=for-the-badge)](src/sibyl/domains/equities/)
[![Economics](https://img.shields.io/badge/Economics-9C3D2E?style=for-the-badge)](src/sibyl/domains/economics/)
[![NFL](https://img.shields.io/badge/NFL-5F6B3C?style=for-the-badge)](src/sibyl/domains/nfl/)
[![NHL](https://img.shields.io/badge/NHL-4F7A6B?style=for-the-badge)](src/sibyl/domains/nhl/)
[![MLB](https://img.shields.io/badge/MLB-3E5468?style=for-the-badge)](src/sibyl/domains/mlb/)
[![Weather](https://img.shields.io/badge/Weather-5B5668?style=for-the-badge)](src/sibyl/domains/weather/)

[![CLAUDE.md](https://img.shields.io/badge/CLAUDE.md-A1906A?style=for-the-badge)](CLAUDE.md)
[![KEY_CLASSES](https://img.shields.io/badge/KEY__CLASSES-8F7E59?style=for-the-badge)](docs/KEY_CLASSES.md)
[![RUNBOOK](https://img.shields.io/badge/RUNBOOK-7D6C49?style=for-the-badge)](RUNBOOK.md)
[![TODOS](https://img.shields.io/badge/TODOS-6B5A3B?style=for-the-badge)](TODOS.md)

<sub>module map · class catalog · operations · work queue</sub>

</div>

Sibyl is a domain-agnostic prediction market and equity trading system supporting seven domains via a plugin architecture and six exchanges (Kalshi, Public.com, IBKR, Alpaca, Kraken, Polymarket) via an exchange abstraction layer. An OCaml derivatives engine (Sibyl-DX) handles options pricing, Greeks, and vol-arb strategies via file-based IPC.

**Status:** **Equities v7** (LightGBM LambdaRank, Rank IC=0.139) under the **Festina** weekly discipline is the canonical production strategy; six other domains run autonomous paper-trading flywheels. Latest release **v0.4.0** (2026-05-16) · **v1.0 GA in progress** ([ADR-006](docs/adr/006-v1.0-ga-readiness.md), soak-gated).

**Contents:** [Install](#install) · [Quick Start](#quick-start) · [Architecture](#architecture) · [CLI Reference](#cli-reference) · [Stats](#stats) · [Development](#development)

## Install

```bash
# Python (lockfile-based, via uv.lock)
uv sync --extra dev

# OCaml derivatives engine (optional)
cd ocaml && eval $(opam env) && dune build
```

## Quick Start

```bash
sibyl run --strategy directional --domain crypto --paper   # paper-trade a domain
sibyl festina run                                          # weekly equities production pipeline (Equities v7)
sibyl paper status                                         # one row per paper book
sibyl model list                                           # registered models
sibyl backtest crypto --start-year 2022 --end-year 2025

# OCaml derivatives engine
cd ocaml && dune exec sibyl_dx -- paper --strategy vol_arb --surface-model heston
```

## Architecture

The canonical primary production strategy is **Equities v7** — a LightGBM LambdaRank cross-sectional ranker (252d horizon, Rank IC=0.139, IR=1.056) operated under the **Festina** discipline (weekly cadence, conviction composite, shadow portfolio, HOLD/WATCH/TRIM/EXIT gate). Six non-equity domains run autonomous paper-trading flywheels and may promote to live routing via the per-domain ADR-004 gate. A parallel **derivatives & hedging** layer (Phase 3 / WS-D) runs a canonical position book (`src/sibyl/ipc/book_state.py`), an Intent-Ack option-execution engine (OCaml computes order intents, Python validates + executes), and a multi-leg net-Greeks risk check — all paper-first behind fail-closed gates. Current release is **v0.4.0** (2026-05-16); **v1.0 GA is in progress**, gated on the twelve mechanical criteria in [`docs/adr/006-v1.0-ga-readiness.md`](docs/adr/006-v1.0-ga-readiness.md) (mostly soak-gated — 30 days incident-free). See [`docs/adr/`](docs/adr/) for the strategic ADRs (001 exception discipline · 002 Festina · 003 futures overlay · 004 multi-domain fan-out · 005 autonomous learning loop · 006 GA readiness · 007–010 OCaml kernel + cross-language parity · 011 registry→PG cutover · 012 deep-hedger unfreeze + addendum · 013 canonical paper ledger · 015 continuous-strategy flywheel · 016 carry-forward Bayesian tournament).

### System Overview

```
                    SYSTEM OVERVIEW
     ═══════════════════════════════════════════

     Scanner ──▶ Registry ──▶ Strategy ──▶ Risk
                     │                      │
                     ▼                      ▼
               Prediction              Executor
                                           │
                                           ▼
     PnL ◀── Logger ◀── Drawdown ◀── Exchange

     ── Online Learning (SettlementBus) ──────
     CalibTracker · DriftDetector · PerModel
     Conformal · ThompsonSelector · RefitTrigger
```

### Domain Plugin System

Seven domains route through a shared plugin architecture. Each domain implements `ContractParser.can_handle()` for contract routing and `PredictionModel.predict()` for probability estimation.

```
                  DOMAIN PLUGIN SYSTEM
     ═══════════════════════════════════════════

                     Contract ID
                         │
                         ▼
                   DomainRegistry
                 (try each parser)
                         │
        ┌────────┬───────┼───────┬────────┬──────────┬─────────┐
        ▼        ▼       ▼       ▼        ▼          ▼         ▼
      NFL    Crypto    Econ    MLB      NHL      Weather  Equities
        │        │       │       │        │          │         │
        ▼        ▼       ▼       ▼        ▼          ▼         ▼
     XGBoost  XGB+BS   Rule   XGB      XGB     GFS+Bias   LightGBM
     5-seed   +Diri   based   3-way    3-way   Corrected  LambdaRank
     ensem.   Stack   65 ft   w/s/t    w/p/t   31-member  +Claude
     418 ft   53 ft   FRED    ~151 ft  ~80 ft  42 ft      97 ft
```

| Domain | Parser Patterns | Model | Data Source |
|--------|----------------|-------|------------|
| NFL | `KXNFL-*`, `KXSB-*` + 8 more | XGBoost 5-seed ensemble + Elo + MC futures simulator (v3, 418 features, 61.8% acc) | nflfastR → PostgreSQL |
| Crypto | `KXBTC*`, `KXETH*` + Polymarket tokens | XGBoost + 12-expert DirichletStacker (v16b, 53/209 features, 84.5% acc, 0.934 AUC) | Binance/Deribit/FRED/CoinMetrics → Parquet |
| Economics | `KXCPI*`, `KXGDP*`, `KXRATE*`, `KXPAY*`, `KXFEDDECISION` | Rule-based + Bayesian R/Stan (v3, 65 features from 22 FRED series, Rhat 1.004) | FRED API |
| MLB | `KXMLB-*` | XGBoost win/spread/total + 12 sub-extractors (~151 features incl. Glicko-2/Statcast/platoon) | MLB Stats API → PostgreSQL |
| NHL | `KXNHLGAME-*`, `KXNHL-*` | XGBoost + NHLFuturesModel (Elo + 10k MC bracket for Cup/conf/div) (~80 features) | NHL Stats API → PostgreSQL |
| Weather | `KXHIGH-*`, `KXLOW-*`, `KXSNOW-*` | Bias-corrected GFS-Ensemble (42 features, 31-member) + 6 strategies | Open-Meteo + NWS + GFS Ensemble |
| Equities | Stock tickers (S&P 500) | **LightGBM LambdaRank** cross-sectional (v7, IC=0.139, IR=1.056, 97/434 features) + Claude LLM analyst | Polygon + FMP + SEC EDGAR + UW → Parquet |

### Exchange Abstraction

```
                 EXCHANGE ABSTRACTION
     ═══════════════════════════════════════════

                  MarketClient (ABC)
                        │
      ┌─────────┬───────┼───────┬─────────┬────────┬────────┐
      ▼         ▼       ▼       ▼         ▼        ▼        ▼
   Kalshi  Polymarket Alpaca  Kraken    IBKR    Public    Paper
   Client    Client   Client  Client   Client   Client   Client
      ·         ·       ·       ·         ·        ·        ·
   RSA-PSS  HMAC-256 API key HMAC-512  Socket   Bearer  in-memory
   signing  base64url  auth  nonce auth Gateway  SDK-auth  no auth

     ─────────────────────────────────────────
     DualExchangeExecutor
       routes by metadata["target_exchange"]
       asyncio.gather() concurrent dispatch

     SmartOrderRouter
       price-comparison cross-exchange routing

     MultiVenueRouter
       N-venue domain-aware routing with APY carry
```

### Strategy Layer

```
                    STRATEGY LAYER
     ═══════════════════════════════════════════

     ContextualStrategySelector
       LinUCB bandit · 7-dim context
       Sherman-Morrison online updates
             ↓ falls back to ↓
     ThompsonStrategySelector
       Beta posterior bandit switching
                     │
                     │ selects
        ┌────────┬───┴────┬──────────┬──────────┐
        ▼        ▼        ▼          ▼          ▼
    Directional Hybrid  Market   Longshot   MeanRev
    Strategy    Strat   Maker    Fader      Strategy
                        Arb · CrossExch · StatArb · MicroArb

     ── SignalEnsembleStrategy ───────────────
     multi-strategy voting wrapper
     confidence-weighted majority

     ── RegimeExecutionTactics ──────────────
     regime-conditional min_edge / Kelly caps

     ── VolatilityTracker ───────────────────
     EWMA vol scaling for Kelly fractions
```

### Risk Hierarchy

Every trade signal passes through six sequential layers (plus the opt-in VPIN gate, shown as Layer 2.5). The pre-signal `PredictionQualityGate` (added post-2026-05-13 audit) chokepoints on data freshness, feature completeness, dead-zone signals, and expert health before the trade even reaches the kill switch. Layers 1-5 fail-closed on exception (block the trade). Layer 6 (DriftGate) fails open (scale-only, safe to skip).

```
              RISK HIERARCHY
     ══════════════════════════════════

     Signal
       │
       ▼
     Layer 1: KILL SWITCH ·················· HARD BLOCK
       daily loss > 10%  · peak DD > 20%
       manual kill flag  · 10 API errors · equity = 0
       │
       ▼
     Layer 2: POSITION LIMITS ·············· BLOCK / REDUCE
       2a: single position ≤ 5%
       2b: total exposure  ≤ 25%
       2c: correlation     ≤ 10%
       2d: cash reserve    ≥ 50%
       │
       ▼
     Layer 2.5: VPIN GATE (opt-in) ········· BLOCK / SCALE
       order flow toxicity (volume-sync probability)
       high VPIN = block  · elevated = scale down
       │
       ▼
     Layer 3: LIQUIDITY GATE ··············· BLOCK / SCALE
       spread > 15%  = hard block
       depth  < 10   = hard block
       spread 8-15%  = scale 1.0x → 0.5x (linear)
       │
       ▼
     Layer 4: FEATURE HEALTH ··············· BLOCK on critical
       NaN ratio · zero ratio · feature count
       PCA / autoencoder drift = warning (soft)
       critical group missing  = hard block
       │
       ▼
     Layer 5: CVaR GATE (EVT-GPD) ·········· BLOCK / SCALE
       GPD fit on daily P&L (60-day window)
       CVaR > $100 = block · GPD shape ≥ 1.0 = block
       CVaR > $50  = scale 0.5x
       │
       ▼
     Layer 6: DRIFT GATE (fail-open) ······· SCALE only
       ADWIN calibration drift detection
       drift detected  = scale 0.5x
       no drift / error = pass 1.0x (never blocks)
       │
       ▼
     Approved ──▶ TradeExecutor
```

### Execution Pipeline

```
                 EXECUTION PIPELINE
     ═══════════════════════════════════════════

     Approved Signal
       │
       ▼
     TradeExecutor
       maker positioning · stale sweep · requote
       batch ≤ 20 · exponential backoff retry
       │
       ├── CostModel variants:
       │     Fixed:       1¢ slippage + 1¢ fee
       │     Dynamic:     half-spread + linear impact
       │     Propagator:  Bouchaud transient decay
       │
       ├── Single Exchange ──▶ Kalshi
       │
       └── DualExchangeExecutor
             asyncio.gather() concurrent dispatch
                  │              │
                  ▼              ▼
               Kalshi       Polymarket
```

### Execution Alpha

```
                  EXECUTION ALPHA
     ═══════════════════════════════════════════

     FillProbability ······ logistic (7 features)
     HawkesEstimator ······ self-exciting intensity
     ExecutionML ·········· XGBoost order type
     ExecutionTiming ······ liquidity profiling
     MakerTakerOptimizer ·· limit vs market decision
     QueuePosition ········ book depth estimation
     AlgoExecution ········ TWAP / VWAP scheduling
     AlmgrenChriss ········ optimal execution schedule
     SmartOrderRouter ····· cross-exchange routing
```

### Online Learning Loop

```
                ONLINE LEARNING LOOP
     ═══════════════════════════════════════════

     Settlement Event (contract resolved)
       │
       ▼
     SettlementBus (pub/sub dispatcher)
       │
       ├──▶ BayesCalibTracker ····· Beta posterior adjust
       ├──▶ PerModelTracker ······· Brier · accuracy · P&L
       ├──▶ CalibDriftDetector ···· ADWIN error tracking
       ├──▶ ThompsonSelector ······ bandit arm update
       ├──▶ AdaptiveConformal ····· online α coverage
       ├──▶ LaSCalRecalibrator ···· post-hoc recalibration
       └──▶ VennAbers ············· [p_lower, p_upper] bounds
                  │
                  ▼
            DriftGate (Layer 6)
            scales positions when
            calibration has drifted
```

### Data Flow

```
                     DATA PIPELINE
     ═══════════════════════════════════════════

     External Source              Storage
     ───────────────              ───────
     nflfastR            ──▶  PostgreSQL
     MLB Stats API       ──▶    19 NFL + 1 view
     NHL Stats API       ──▶    6 MLB · 5 NHL

     Binance / Deribit   ──▶  Parquet
     CoinMetrics / CQ    ──▶    OHLCV · derivs · IV
                                on-chain · exchange flow

     FRED API            ──▶  In-memory
     DeFi Llama          ──▶    9 macro · TVL · yields
     Blockchain.com      ──▶    on-chain · sentiment
     News / Social       ──▶    LLM signals · narrative

     Open-Meteo / NWS    ──▶  File cache
     GFS Ensemble (31)   ──▶    per city-date
```

### Kelly Sizing Pipeline

```
                 KELLY SIZING PIPELINE
     ═══════════════════════════════════════════

     Model Probability
       │
       ▼
     BetaCalibrator ··········· 3-param (Kull 2017)
       │
       ▼
     Venn-ABERS Intervals ····· [p_lower, p_upper]
       │                        isotonic regression
       ▼
     Bayesian Kelly ··········· integrate f* over interval
       │
       ▼
     Baker-McHale Shrinkage ··· n_effective = 2000
       │
       ▼
     Wasserstein-Kelly DRO ···· L1 ball worst-case
       │                        regime-scaled radius
       ▼
     KL-Divergence Bound ······ max deviation cap
       │
       ▼
     BlackLitterman Allocator · cross-domain weights
       │                        Marchenko-Pastur denoised
       ▼
     HRP Allocator ············ Lopez de Prado 2016
       │                        hierarchical risk parity
       ▼
     EntropyPooling ··········· Meucci 2008 KL-divergence
       │                        view-consistent portfolios
       ▼
     EWMA Correl. Scaling ····· BTC↔ETH, λ=0.94
       │
       ▼
     RegimeExecutionTactics ··· regime-conditional caps
       │
       ▼
     Final Position Size (cents)
```

### Stacking Ensemble

```
                  STACKING ENSEMBLE
     ═══════════════════════════════════════════

     Base Models (5-seed diverse ensemble)
       XGB-1 · XGB-2 · XGB-3 · LGB · CatBoost
                         │
                         ▼
     DirichletStacker (up to 12 experts)
       ML Ensemble ····· 5 models voting
       Black-Scholes ··· N(d2) fallback
       OptionsImplied ·· 4 methods
       TabPFN ·········· in-context learning
       TFT ·······.····· LSTM+attention ~500K params
       ChronosLite ····· tokenized OHLCV ~67K params
       PatchTST ········ channel-independent ~200K params
       Mamba ··········· selective SSM ~300K params
       iTransformer ···· inverted attention ~100K params
       KAN ············· B-spline basis ~150K params
       WaveNet ········· dilated causal CNN ~200K params
       BayesianExpert ·· R/Stan posterior integration
                         │
              responsibility-weighted
                         │
          ┌──────────┬───┴───────────────┐
          ▼          ▼                   ▼
     CatBoost   RegimeMOE         NeuralStacker
     MetaStack  Stacker           MLP ensemble
     8 meta-ft  3 regime experts  numpy backprop
          └──────────────┬──────────────┘
                         ▼
                   BetaCalibrator
                         │
                         ▼
     MetaLabeler ·········· P(trade profitable)
       12 meta-features      2nd-level XGBoost
                         │
                         ▼
               Calibrated Probability
```

### Feature Extraction Pipeline

```
              FEATURE EXTRACTION (Crypto)
     ═══════════════════════════════════════════

     Data Sources
       Binance ···· OHLCV        On-chain ·· metrics
       Deribit ···· IV / GEX     DeFi Llama · TVL
       FRED ······· 9 macro      Calendar ·· FOMC/CPI
       F&G ········ index        Sentiment · social
                         │
                         ▼
     CryptoFeatureExtractor (170 features, 25+ groups)
       momentum(8) · volatility(6) · volume(4)
       regime(3) · contract(4) · calendar(3) · micro(3)
       derivs(7) · macro(9) · VRP(3) · events(6)
       cross(2) · S/R(2) · entropy(3) · SVI(5) · eSSVI(3)
       CUSUM(5) · options(4) · HMM(3) · logitDiff(4)
       LLM(12) · liquidation(2) · contrarian(2) · F&G(2) · IV(4)
       networkHealth(5) · exchangeFlow(5) · seasonality(6)
       realizedMeasures(5) · FOMC(2) · newsSentiment(2)
                         │
                         ▼
     Selection Pipeline
       Boruta-SHAP ──▶ Target Permute ──▶ Pruning
                         │
                         ▼
                   v16b production = 53 features
                   v17 cohort = TFT/Mamba/iTransformer/
                                KAN/WaveNet single-experts
```

### Regime Detection

```
                  REGIME DETECTION
     ═══════════════════════════════════════════

     HMMRegimeDetector
       3-state Gaussian HMM
       input: log returns + rolling σ
                    │
        ┌───────────┼───────────┐
        ▼           ▼           ▼
     State 0     State 1     State 2
      BULL       NEUTRAL      BEAR
     +μ, low    ~0μ, med    -μ, high
       vol        vol          vol

     ── Alternative Detectors ────────────────
     NeuralRegimeDetector ··· LSTM sequence
     CorrelationRegime ······ 3-state HMM on |ρ|

     ── Regime-Dependent Outputs ─────────────
                  bull    neutral    bear
     Kelly caps    0.25     0.15     0.08
     DRO radius    0.5x     1.0x     2.0x
     Conformal α   0.05     0.10     0.15
     MOE expert   bull-CB  neut-CB  bear-CB
```

### Paper Monitor Loop

```
                 PAPER MONITOR LOOP
     ═══════════════════════════════════════════

                  systemd timer (30 min)
                         │
                         ▼
     1. COLLECT ········· DuckDB on JSONL logs
          signals · fills · settlements
                         │
                         ▼
     2. EVALUATE ········ threshold checks
          win rate < 40%   → raise min_edge +1¢
          mean edge < 0    → raise min_edge +2¢
          drawdown > 8%    → lower kelly -0.02
          5 consec losses  → lower kelly -0.01
                         │
                         ▼
     3. EXECUTE ········· apply bounded adjustments
          ConfigAdjuster bounds:
            min_edge  3¢ ─── 15¢
            kelly    0.02 ── 0.25
                         │
                         ╰──────▶ (loop)
```

### OCaml Derivatives Engine (Sibyl-DX)

The OCaml engine runs alongside Python via file-based IPC (`/tmp/sibyl-dx/`). Python handles ML signals and domain logic; OCaml handles derivatives pricing and execution.

```
              OCaml DERIVATIVES ENGINE
     ═══════════════════════════════════════════

     Python Signal ──▶ IPC Bridge ──▶ OCaml
                                        │
           ┌────────────────────────────┤
           ▼                            ▼
        Pricing                     Trading
        BS · SVI · SABR          Delta Hedge
        Heston · RHeston        Vol Arb (4 models)
        Greeks · Rough          Deep Hedger (NN)
                                 Market Maker (A-S)
                                        │
                                        ▼
                                   Risk (8 gates)
                                   KillSwitch → VPIN
                                   → Liquidity → Data
                                   → CVaR → Greeks
                                   → Position → Margin
                                        │
                                        ▼
                                   Exchange
                                   Deribit · Paper
                                   Backtest
```

| Metric | Value |
|--------|-------|
| Source files | 124 lib + 110 test (235 total .ml files) |
| LOC | ~24K lib + ~25K test |
| Tests | ~1380 across 108 suites |
| Pricing models | BS, SVI, SABR, Heston, Rough Heston |
| Risk gates | 8 (vs Python's 7) |
| Strategies | delta hedge, deep hedger (NN), vol arb, market maker (Avellaneda-Stoikov), edge harvester, arb executor, copy trader |
| Festina IPC writers | `vol_term` (real SVI math), `vrp` + `stress_headroom` (sign-honest proxies pending realized-vol feed + Heston tail simulator) — `sibyl-dx festina-write` |
| Exchange | Deribit (REST+WS+HMAC), Alpaca (OCC options + equity), Kalshi (RSA-PSS), Polymarket (HMAC-SHA256), paper, backtest |
| IPC | File-based `/tmp/sibyl-dx/` + `spot_prices.json` feed |

### Monitoring & Observability

```
              MONITORING MODULES
     ═══════════════════════════════════════════

     FlashCrashDetector ···· CUSUM + VPIN + spread
     SignalCorrelation ····· rolling pred-vs-outcome
     AdverseSelection ······ DuckDB multi-horizon
     AlphaDecayAnalyzer ···· signal decay tracking
     FeaturePSI / SHAP ····· distribution shift
     DataQualityMonitor ···· completeness + freshness
     ImplShortfall ········· benchmark slippage
     TCA ··················· 4-way cost decomposition
     AnomalyExplainer ······ template + LLM narratives
     PnLAttributor ········· factor-level attribution
     ExecutionQuality ······ edge capture ratio signal
```

### Configuration

TOML configs drive paper and live trading. See `configs/README.md` for schema details.

```
configs/
  paper_crypto.toml        # Production crypto (v16b, 53 features)
  paper_nfl.toml           # NFL directional
  paper_mlb.toml           # MLB win/spread/total
  paper_all_domains.toml   # All 7 prediction market domains
  paper_equities.toml      # Equities v7 / Festina (isolated paper book)
  paper_weather_v1.toml    # Weather bias-corrected
  live_crypto.toml         # Live trading
```

### Deployment

407 systemd units (226 system-scope + 181 user-scope) manage ingestion, monitoring, paper trading, live trading, and IB Gateway. User-scope is the active growth lane.

```
deploy/systemd/        (system-scope)
  Ingestion ···· bulk · news · odds · MLB / NHL / NFL timers
                 FRED · UW · FMP · IBKR options · spot prices
  Monitoring ··· health check · IBKR connectivity probe (60s)
                 env-perms drift (6h, A5 of v1.0 GA)
  Paper ········ crypto v16b · v17 cohort · equities Festina
                 MLB · NHL · NFL · economics · weather · futures
  Live ········· Festina executor · DX gateway
  Training ····· scheduled retrain + auto-promote timer

deploy/systemd-user/   (user-scope, growth lane)
  ibgateway.service           IB Gateway 10.45 + IBC 3.23.0 via Xvfb
  sibyl-dashboard.service     ops portal on :8271
  sibyl-festina-*.service     weekly run · backfill · scoring writers
  sibyl-paper-<domain>        autonomous flywheels
  gh-runner-{1..8}.service    self-hosted CI pool
```

See `deploy/README.md` for unit descriptions, `scripts/sync_user_units.sh`
for the install path, and [`docs/runbooks/`](docs/runbooks/) for operator procedures.

### Stats

| Metric | Value |
|--------|-------|
| Python source | ~1080 files, ~350K LOC |
| R scripts | 42 files |
| SQL/Stan | 7 SQL + 6 Stan |
| OCaml source | 235 files (124 lib + 110 test, ~24K + ~25K LOC) |
| Unit tests | ~23.3K Python + ~1380 OCaml |
| Integration tests | 722 |
| Alembic migrations | 37 |
| Domains | 7 (NFL, Crypto, Economics, MLB, NHL, Weather, Equities) + futures plugin (ADR-003) |
| Research items | 408 (across 22 categories) |
| Trained models | 134 registered (PG registry is source of truth, ADR-011; 6 prod: Equities v7 + Crypto v16b + Econ Bayesian v3 + NFL v3 + MLB v2 + NHL v1 + Weather v2; 1 shadow: Equities v8_use_meta_features IC=0.158/IR=1.221/PBO=0.0 soaking vs v7; v8c demoted). Retention policy: `models/CLEANUP_POLICY.md` |
| Exchanges | Kalshi, Public.com (primary equities brokerage), IBKR (bare-metal IB Gateway 10.45 + IBC 3.23.0 on gmk), Alpaca, Kraken, Polymarket (waitlist) |
| Systemd units | 407 (226 system-scope + 181 user-scope after v1.0 GA monitoring + ADR-004 fan-out) |
| Audit-trail events | 9 types (SIGNAL/RISK_CHECK/ORDER_SENT/ORDER_FILL/ORDER_REJECTED/SETTLEMENT/KILL_SWITCH/OPERATOR_OVERRIDE/MARKET_SNAPSHOT) |
| Latest release | v0.4.0 (2026-05-16); v1.0 GA in progress per ADR-006 (12 mechanical criteria, soak-gated) |

See [CLAUDE.md](CLAUDE.md) for the complete module map, key classes, and implementation details.

## CLI Reference

> Full top-level group list: `sibyl --help`. The production-primary groups are below.

### Production (Festina · Equities · Paper · Autopilot)

```bash
sibyl festina run                              # weekly Equities v7 pipeline, end-to-end
sibyl festina gate                             # interactive HOLD/WATCH/TRIM/EXIT review
sibyl festina allocate                         # optimize target weights from conviction scores
sibyl festina execute                          # execute orders for a Festina run
sibyl festina briefing                         # print the latest weekly briefing
sibyl equities revalidate                      # Equities v7 revalidation gate (ADR-002 §5.1)
sibyl paper status                             # one-row-per-book status across all paper books
sibyl paper reconcile                          # audit each paper book's accounting self-consistency
sibyl autopilot status                         # production + shadow per domain, with key metrics
sibyl autopilot retrain --all --config configs/autopilot.toml   # candidates → backtest → promote to shadow
sibyl autopilot canary --domain equities       # promote shadow → production once gates clear
```

### Trading

```bash
sibyl run --strategy directional --domain nfl --paper
sibyl run --strategy arbitrage --exchange kalshi
sibyl run --paper --config configs/paper_multi.toml --domain nfl,crypto
sibyl run --log-level DEBUG --log-format json --paper
sibyl arb --paper --scan-interval 15
sibyl dashboard                              # ops portal web UI on :8271
sibyl validate '{"contract_id":"KXNFL-26-WIN-KC","price_cents":55}'
sibyl compare --asset BTC --min-diff 3 -o results.json
sibyl calibrate crypto
sibyl calibrate nfl --output audit.json
```

### Data & Training

```bash
sibyl fetch-data --assets BTC,ETH --start 2020-01-01
sibyl fetch-data --assets BTC --onchain --defi --options
sibyl ingest nfl pbp --season 2024
sibyl ingest nfl bulk --seasons 2022,2023,2024
sibyl ingest crypto prices
sibyl ingest mlb all --seasons 2023,2024
sibyl ingest nhl all --seasons 2023,2024
sibyl train nfl --seasons 2022,2023,2024 --val-season 2025
sibyl train crypto --data-dir data/crypto --val-season 2025
sibyl train crypto --tune --mlflow --experiment my-exp
sibyl train crypto --regime-moe --regime-conformal
sibyl train crypto --boruta --denoise --pbo --target-perm
sibyl train crypto --frac-diff --sample-uniqueness
sibyl train crypto --kan --pretrain --itransformer
sibyl train crypto --patch-tst --mamba
sibyl train crypto --rfe-stability
sibyl train mlb --seasons 2022,2023,2024 --val-season 2025
sibyl train nhl --seasons 2022,2023,2024 --val-season 2025
sibyl backtest crypto --start-year 2022 --end-year 2025
sibyl backtest nfl --train-start 2022 --start-year 2024
```

### Market Discovery

```bash
sibyl markets scan --domain nfl
sibyl markets scan --domain crypto
sibyl markets scan --domain mlb
sibyl markets scan --domain nhl
sibyl markets event --event KXSB-26
```

### Model Registry

```bash
sibyl model list
sibyl model show crypto_v6
sibyl model compare crypto_v5 crypto_v6
sibyl model promote crypto_v6 --to-status production
sibyl model scan --models-dir models
```

### Research Registry

```bash
sibyl research list
sibyl research show adaptive-kelly
sibyl research roadmap
sibyl research status adaptive-kelly implementing
sibyl research benchmark adaptive-kelly brier=0.18 auc=0.72
```

### Workflows & Reports

```bash
sibyl flow crypto-data --assets BTC,ETH
sibyl flow crypto-train --val-year 2025 --output models/crypto_v17
sibyl flow crypto-daily
sibyl report --checkpoint data/paper_state.json
sibyl soak --config configs/paper_crypto.toml --duration-hours 24
sibyl execution-report --config configs/paper_crypto.toml
sibyl dashboard                              # ops portal on :8271 (was: pnl-dashboard)
```

### Logs & Observability

```bash
sibyl logs signals --limit 50
sibyl logs fills --since 2026-02-20
sibyl logs trace <trace_id>
sibyl logs latency
sibyl logs query "SELECT * FROM logs WHERE ..."
```

### Monitoring & Diagnostics

```bash
sibyl monitor check --config configs/paper_crypto.toml
sibyl monitor status --state-file data/paper_state.json
sibyl monitor reset --state-file data/paper_state.json
sibyl monitor history --state-file data/paper_state.json
sibyl prices --contract KXBTC-26FEB21 --polls 5
```

### OCaml Derivatives Engine

```bash
cd ocaml && dune exec sibyl_dx -- price --spot 100 --strike 105 --tte 0.25
cd ocaml && dune exec sibyl_dx -- paper --strategy vol_arb --surface-model svi
cd ocaml && dune exec sibyl_dx -- backtest --data data/options.csv
```

### System

```bash
sibyl config show
sibyl db status
sibyl version
```

## Development

```bash
uv run pytest tests/ -q                         # Unit tests (~23.3K)
uv run pytest tests/ -o "addopts=" -q            # Unit + integration (~23.3K + 722)
uv run ruff check src/ tests/                    # Lint (must also pass `ruff format --check`)
uv run mypy src/sibyl/ --ignore-missing-imports  # Type check
cd ocaml && eval $(opam env) && dune test        # OCaml tests (~1380)
just pre-push                                    # Local mirror of CI gates (~2 min)
```

See [CLAUDE.md](CLAUDE.md) for the complete module map, [docs/KEY_CLASSES.md](docs/KEY_CLASSES.md) for the full class catalog, [RUNBOOK.md](RUNBOOK.md) for operations, and [TODOS.md](TODOS.md) for the active work queue.
