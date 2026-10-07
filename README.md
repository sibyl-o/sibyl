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

</div>

Sibyl is a domain-agnostic prediction market and equity trading system supporting eight domains (seven prediction-market/equity domains plus CME futures) via a plugin architecture and nine exchanges (Kalshi, Public.com, IBKR, Alpaca, Kraken, Polymarket, Tradier, Ironbeam (CME futures), plus standalone Bybit for crypto LOB capture) via an exchange abstraction layer. An OCaml derivatives engine (Sibyl-DX) handles options pricing, Greeks, and vol-arb strategies via file-based IPC.

**Status:** **Equities v7** (LightGBM LambdaRank, Rank IC=**0.0474** — the [ADR-028](docs/adr/028-equities-cross-section-rebaseline.md) rebaseline onto real shared-calendar cross-sections; the long-quoted 0.139 was an artifact of per-ticker phase sampling and is retired) under the **Festina** weekly discipline is the canonical production strategy; seven other domains (six prediction-market domains plus CME futures, whose books are known-defective pending #2479) run paper-trading books, a research-generation + challenger-evaluation system, not a value-producing flywheel ([ADR-021](docs/adr/021-measurement-first-flywheel.md)). Latest release **v1.0.0** (2026-06-15) — the **v1.0 GA cut** ([ADR-006](docs/adr/006-v1.0-ga-readiness.md), all 12 criteria met).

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
cd ocaml && dune exec sibyl-dx -- paper -config configs/paper_vol_arb.toml
```

## Architecture

The canonical primary production strategy is **Equities v7** — a LightGBM LambdaRank cross-sectional ranker (252d horizon, Rank IC=**0.0474**, IR=**1.331**) operated under the **Festina** discipline (weekly cadence, conviction composite, shadow portfolio, HOLD/WATCH/TRIM/EXIT gate). Six non-equity domains run paper-trading books (per ADR-021 a research-generation + challenger-evaluation system, not a value-producing flywheel) and may promote to live routing via the per-domain ADR-004 gate. A parallel **derivatives & hedging** layer (Phase 3 / WS-D) runs a canonical position book (`src/sibyl/ipc/book_state.py`), an Intent-Ack option-execution engine (OCaml computes order intents, Python validates + executes), and a multi-leg net-Greeks risk check — all paper-first behind fail-closed gates. Current release is **v1.0.0** (2026-06-15) — the **v1.0 GA cut**, with all twelve mechanical criteria in [`docs/adr/006-v1.0-ga-readiness.md`](docs/adr/006-v1.0-ga-readiness.md) met (the 30-day incident-free soak completed). See [`docs/adr/`](docs/adr/) for the strategic ADRs (001 exception discipline · 002 Festina · 003 futures overlay · 004 multi-domain fan-out · 005 autonomous learning loop · 006 GA readiness · 007–010 OCaml kernel + cross-language parity · 011 registry→PG cutover · 012 deep-hedger unfreeze + addendum · 013 canonical paper ledger · 015 continuous-strategy flywheel · 016 carry-forward Bayesian tournament · 017 options strategy taxonomy · 018 volatility strategy suite · 019 v2.0 GA readiness · 020 equities live-routing path · 021 measurement-first flywheel · 022 CSP executor fold · 023 fast-domain flywheel honesty layer · 024 NFL gate rebaseline · 025 MLB/NHL leakage rebaseline · 026 v1.1 readiness · 027 satellite mandate: alpha over preservation · 028 equities cross-section rebaseline · 029 civil-day basis · 030 CLAUDE.md as a pointer file · 031 assert against reality).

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

Eight domains route through a shared plugin architecture (futures since ADR-003; its model is a placeholder, see `src/sibyl/domains/futures/model.py`). Each domain implements `ContractParser.can_handle()` for contract routing and `PredictionModel.predict()` for probability estimation.

| Domain | Parser Patterns | Model | Data Source |
|--------|----------------|-------|------------|
| NFL | `KXNFL-*`, `KXSB-*` + 8 more | XGBoost 5-seed ensemble + Elo + MC futures simulator (`nfl_lf4_20260711`, 88 features, 63.6% holdout acc, AUC 0.678 — promoted 2026-07-11) | nflfastR → PostgreSQL |
| Crypto | `KXBTC*`, `KXETH*` + Polymarket tokens | XGBoost + 12-expert DirichletStacker (v16b, 53/104 features, 84.5% acc, 0.934 AUC) | Binance/Deribit/FRED/CoinMetrics → Parquet |
| Economics | `KXCPI*`, `KXGDP*`, `KXRATE*`, `KXPAY*`, `KXFEDDECISION` | Rule-based + Bayesian R/Stan (v3, 83 extracted features → 15 consumed by the Bayesian model, from 26 FRED series, Rhat 1.003) | FRED API |
| MLB | `KXMLB-*` | XGBoost win/spread/total + 12 sub-extractors (~151 features incl. Glicko-2/Statcast/platoon) | MLB Stats API → PostgreSQL |
| NHL | `KXNHLGAME-*`, `KXNHL-*` | XGBoost + NHLFuturesModel (Elo + 10k MC bracket for Cup/conf/div) (~89 features) | NHL Stats API → PostgreSQL |
| Weather | `KXHIGH-*`, `KXLOW-*`, `KXSNOW-*` | Bias-corrected GFS-Ensemble (58 features, 31-member) + 6 strategy modules (CycleSniper · HRRROverride · PairTrader · PrecipTiming · TailHarvester · WeatherMM); the ensemble book votes over the first four, and TailHarvester is refused since #2466 | Open-Meteo + NWS + GFS Ensemble |
| Equities | Stock tickers (S&P 500) | **LightGBM LambdaRank** cross-sectional (v7, IC=0.0474, IR=1.331 per ADR-028, 97/497 features) + Claude LLM analyst | Polygon + FMP + SEC EDGAR + UW → Parquet |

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

Plus two further `MarketClient` subclasses not drawn above: **`TradierClient`** (Bearer-token, US equities + options, sandbox/live) and **`IronbeamClient`** (CME futures execution; fail-safe DEMO default). **`BybitClient`** is a *standalone* client (not a `MarketClient` subclass) that feeds the crypto funding-harvest strategy from perp/LOB capture.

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

Every trade signal passes through six sequential layers (plus the opt-in VPIN gate at Layer 2.5 and the on-by-default Margin gate at Layer 2.6). The pre-signal `PredictionQualityGate` (added post-2026-05-13 audit) chokepoints on data freshness, feature completeness, dead-zone signals, and expert health before the trade even reaches the kill switch. Layers 1-5 fail-closed on exception (block the trade). Layer 6 (DriftGate) fails open (scale-only, safe to skip).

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
     Layer 2.6: MARGIN GATE ··············· BLOCK / SCALE
       buying-power + maintenance-margin check
       insufficient margin = block (on by default)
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
       ├───────────┐
       ▼ (default) ▼ if use_wasserstein_kelly
     Bayesian    Wasserstein-Kelly DRO
     Kelly       L1-ball worst-case,
     (integrate   regime-scaled radius
     f* over
     interval)
       └─────┬─────┘
             ▼   exactly one branch runs, selected by config
     Baker-McHale Shrinkage ··· n_effective = 2000
       │                        (always applied after either branch)
       ▼
       ├──────────────┬───────────────┐
       ▼              ▼               ▼
     BlackLitterman  HRP Allocator  EntropyPooling
     cross-domain    Lopez de Prado  Meucci 2008
     weights, MP-    2016 hier.      KL-divergence
     denoised        risk parity     view-consistent
       └──────┬───────┴───────┬───────┘
              ▼   one allocator selected via config, not serial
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
     DirichletStacker (up to 12 experts, DISABLED in production)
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
     CryptoFeatureExtractor (223 features, 25+ groups)
       momentum(8) · volatility(6) · volume(4)    (illustrative subset)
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

510 systemd units (237 system-scope + 273 user-scope) manage ingestion, monitoring, paper trading, live trading, and IB Gateway. User-scope is the active growth lane.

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
  sibyl-paper-<domain>        paper books (research + challenger evaluation, ADR-021)
  gh-runner.service (+ -2..8)  self-hosted CI pool (8 runners)
```

See `deploy/README.md` for unit descriptions, `scripts/sync_user_units.sh`
for the install path, and [`docs/runbooks/`](docs/runbooks/) for operator procedures.

### Stats

| Metric | Value |
|--------|-------|
| Python source | ~1370 files, ~492K LOC |
| R scripts | 85 files (37 discoverable + 3 retired + shared helper) |
| SQL/Stan | 7 SQL + 6 Stan |
| OCaml source | 255 files (131 lib + 124 test, ~25K + ~26K LOC) |
| Unit tests | ~41.2K Python collected (2026-10-03) + ~1680 OCaml (Alcotest cases run by `dune test`) |
| Integration tests | 1286 (2026-10-03) |
| Alembic migrations | 72 |
| Domains | 7 (NFL, Crypto, Economics, MLB, NHL, Weather, Equities) + futures plugin (ADR-003) |
| Research items | 408 (across 22 categories) |
| Trained models | 881 registry rows (gmk `sibyl model list`, 2026-10-03T17:47Z; PG registry is source of truth, ADR-011; 6 prod: Equities v7 + Crypto v16b + Econ Bayesian v3 + NFL `nfl_lf4_20260711` + NHL `nhl_honest_20260711` (ADR-025 rebaseline, version 0) + Weather v2 — MLB `mlb_20260712` REVOKED 2026-08-08 on its failed ADR-025 look-1 verdict; the VOID-label former equities shadow `equities_v8_use_meta_features_2026-05-31` (artifact lost, retired-basis metrics — see `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`) is now `deprecated`, so no equities model is in shadow; the 4 `shadow_production` rows are `crypto_20260704_1900` + `deep_hedger_{spy,btc,eth}`; v8c demoted). Under ADR-028 the equities promotion bar is Rank IC **0.0563** / IR **1.88** (v7's recipe retrained on shared-calendar cross-sections), deliberately not the deployed artifact's own 0.0474. Retention policy: `models/CLEANUP_POLICY.md` |
| Exchanges | Kalshi, Public.com (primary equities brokerage), IBKR (bare-metal IB Gateway 10.45 + IBC 3.23.0 on gmk), Alpaca, Kraken, Polymarket (waitlist), Tradier (equities+options, sandbox/live), Ironbeam (CME futures execution), Bybit (standalone — crypto perp/LOB capture) |
| Systemd units | 510 (237 system-scope + 273 user-scope after v1.0 GA monitoring + ADR-004 fan-out) |
| Audit-trail events | 9 types (SIGNAL/RISK_CHECK/ORDER_SENT/ORDER_FILL/ORDER_REJECTED/SETTLEMENT/KILL_SWITCH/OPERATOR_OVERRIDE/MARKET_SNAPSHOT) |
| Latest release | **v1.0.0** (2026-06-15) — v1.0 GA cut per ADR-006 (all 12 mechanical criteria met) |

See [docs/MODULE_MAP.md](docs/MODULE_MAP.md) (generated) for the module map, [docs/MODULE_NOTES.md](docs/MODULE_NOTES.md) for per-package notes, and [docs/KEY_CLASSES.md](docs/KEY_CLASSES.md) for key classes; [CLAUDE.md](CLAUDE.md) holds pointers and the rules that must fire (ADR-030).

## CLI Reference

Full command tree: `sibyl --help` and `sibyl <group> --help`. The commands you'll actually run:

```bash
# Production loop (Festina · Equities · Paper · Autopilot)
sibyl festina run                  # weekly Equities v7 pipeline, end-to-end
sibyl festina gate                 # interactive HOLD/WATCH/TRIM/EXIT review
sibyl festina allocate             # optimize target weights from conviction scores
sibyl festina execute              # execute orders for a Festina run
sibyl paper status                 # one row per paper book
sibyl paper reconcile              # audit each book's accounting self-consistency
sibyl autopilot status             # production + shadow per domain, with key metrics
sibyl autopilot retrain --all      # candidates → backtest → promote to shadow
sibyl autopilot canary --domain equities   # promote shadow → production once gates clear

# Trade · scan · backtest
sibyl run --strategy directional --domain crypto --paper
sibyl arb --paper --scan-interval 15
sibyl markets scan --domain nfl
sibyl backtest crypto --start-year 2022 --end-year 2025
sibyl dashboard                    # ops portal on :8271

# Data · train · registries   (see `sibyl <group> --help` for the full flag set)
sibyl ingest nfl bulk --seasons 2022,2023,2024
sibyl train crypto --val-season 2025          # + --tune / --regime-moe / --boruta / --kan / --mamba / …
sibyl model list                   # · model show / compare / promote / scan
sibyl model auto-promote nfl --dry-run  # sports candidate→production gate (Δacc/ΔAUC thresholds, fail-closed)
sibyl research list                # · research show / roadmap / status / benchmark
sibyl logs signals --last 50       # · logs fills / trace / latency / query
sibyl monitor check --config configs/paper_crypto.toml   # · monitor status / reset / history

# Ops · safety · autonomous dev
sibyl kill-switches list           # · check / clear — per-strategy kill-switch state
sibyl doctor run                   # · doctor list — read-only probes: unit memory caps, data-file capacity, ledger integrity
sibyl dispatch list                # · enqueue / claim / complete / stats — autonomous-dev work queue
sibyl optimize list                # · build-panel / prompt / enqueue / consume — GEPA-style prompt optimizer

# OCaml derivatives engine · system
cd ocaml && dune exec sibyl-dx -- price -spot 100 -strike 105 -vol 0.65 -tte 0.25
cd ocaml && dune exec sibyl-dx -- paper -config configs/paper_vol_arb.toml
sibyl config show · sibyl db status · sibyl version
```

## Development

```bash
uv run pytest tests/ -q                         # Unit tests (~41.2K)
uv run pytest tests/ -o "addopts=" -q            # Unit + integration (~41.2K + 1286)
uv run ruff check src/ tests/                    # Lint (must also pass `ruff format --check`)
uv run mypy src/sibyl/ --ignore-missing-imports  # Type check
cd ocaml && eval $(opam env) && dune test        # OCaml tests (~1680 Alcotest cases)
just pre-push                                    # Local mirror of CI gates (~2 min)
```

See [docs/MODULE_MAP.md](docs/MODULE_MAP.md) for the module map, [docs/KEY_CLASSES.md](docs/KEY_CLASSES.md) for the full class catalog, [RUNBOOK.md](RUNBOOK.md) for operations, and [TODOS.md](TODOS.md) for the active work queue.
