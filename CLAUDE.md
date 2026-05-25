# CLAUDE.md — Sibyl: Prediction Market Trading System

## Serena

At the start of every session, activate Serena for code intelligence:
```
call mcp__plugin_serena_serena__activate_project with project="sibyl"
```
Use Serena's symbolic tools (`find_symbol`, `get_symbols_overview`, `find_referencing_symbols`) for navigating the 941-file codebase instead of grepping entire files.

## Overview

Sibyl started as a domain-agnostic prediction-market trading system — a fork of the Kalshi trading modules from nfl-analytics, redesigned to support any binary contract market. **Equities v7** (LightGBM LambdaRank cross-sectional ranker, Rank IC=0.139) is the canonical primary production strategy, run under the **Festina operating mode** (weekly cadence, conviction composite, shadow portfolio, HOLD/WATCH/TRIM/EXIT gate). Per **ADR-004 (2026-05-09)** the production surface is now multi-domain — non-equity domains may promote to live routing via a per-domain gate. Per **ADR-005 (2026-05-10)** the learning loop is autonomous: settlement → anomaly → research_queue → tournament → leaderboard → auto-promote-to-shadow runs without operator intervention; only live capital allocation requires explicit `/promote_from_shadow` sign-off. Per **ADR-003 (2026-05-02)** centrally-cleared futures sit as a parallel production layer above the equity book.

## Strategic Direction (see `docs/adr/006-deep-hedger-unfreeze.md`, `005-autonomous-multi-domain-learning.md`, `004-multi-domain-fanout.md`, `003-futures-overlay-layer.md`, `002-festina-operating-discipline.md`)

- **Primary production**: Equities v7 factor model + Festina operating mode. Engineering attention budgets favor v7 features, v8/v9 challengers, the Festina executor.
- **Multi-domain production (ADR-004)**: All 7 domains (NFL, MLB, NHL, Weather, Economics, Crypto, Equities) run autonomous paper-trading flywheels. Per-domain promotion to live routing is gradient — paper → shadow is autonomous, shadow → live requires operator `/promote_from_shadow` plus the ADR-004 §7 criteria (4-week paper soak, 100+ settlement events, manual reconciliation).
- **Autonomous learning (ADR-005)**: Settlement events drive anomaly→ticket→tournament→shadow-promotion without daily operator supervision. PPO RL execution agent and OCaml deep hedger NN training are explicitly deferred until ≥5 diverse DL experts ship (DirichletStacker re-enable threshold).
- **Futures overlay (ADR-003)**: ES/MES on IBKR with TSMOM + beta overlay, in phased rollout. Allocated via `PortfolioOrchestrator` at a configurable `futures_share` (default 0.30) alongside Festina at `equity_share` (default 0.70).
- **OCaml DX engine**: Greeks library + edge harvester for equity-option overlays (covered calls on holds, cash-secured puts on watches). Standalone retail options market-taking remains retired per ADR-002 §1's microstructure argument.
- **Deep hedger cross-domain rollout (ADR-006, 2026-05-25)**: The OCaml `Deep_hedger` NN substrate is unfrozen behind a programmatic deploy gate that mirrors ADR-005 §5. `src/sibyl/trading/hedging/` adds per-underlying Heston calibration (`heston_calibrator.py`), the fail-closed gate (`hedger_gate.py`, ≥5 DL experts + ≥100 settlement ticks/3 domains + NN CVaR₉₅ beats analytical), staging→prod promotion (`promote.py`), and an activation-aware NumPy inference twin (`policy_inference.py`). Per-underlying policies (BTC/ETH/SPY/ES) train via `scripts/run_deep_hedger_cycle.py` (weekly `sibyl-deep-hedger-train.timer`). **No production weights ship until the gate passes** — until then `Nn_inference.load` finds no file and the OCaml strategy + Python `EquityIndexBetaHedge` run their analytical baselines (no-regression invariant). One JSON artifact, two hosts: OCaml hedges crypto + equity-option-overlay books (`paper_{deep_hedger,eth_hedger,equity_overlay_hedger}.toml`); Python modulates the ES beta overlay (under-rebalance only). `SIBYL_DEEP_HEDGER_BYPASS_GATE=1` for offline experiments.
- **Long-horizon overlay (2026-05-24 consolidation)**: `horizon_alignment.py` + `lead_time_signal.py` surface the **MU pattern** (1w weak / 52w strong + multi-quarter binding lead-time) for Festina's `long_horizon_override` to optionally promote EXIT→TRIM. Off by default (`long_horizon_alignment_weight=0.0`). Mirror demote on the inverse momentum-fade pattern. See PRs #368 / #369 / #370.
- **Cross-domain Bayesian priors (2026-05-24 consolidation)**: `cross_domain_priors.py` + `configs/cross_domain_priors.toml` ship 3 named bridges (economics→equities, weather→economics, economics→futures) gated bridge-by-bridge with 4-week per-bridge soak per `docs/runbooks/cross_domain_priors.md`. All disabled by default. See PR #371.
- **Memory-pressure probe (2026-05-24 consolidation)**: `monitoring/memory_pressure.py` + `sibyl-memory-pressure.{service,timer}` + 5 MemoryMax drop-ins. PSI + MemAvailable hysteresis. See PR #366.
- **Revisit triggers**: see ADR-005 §Revisit triggers and ADR-002's preserved trigger (v7 rolling Rank IC < 0.08 for 2 quarters, or new retail venue with inside-quote fills).

### Equities model version policy

- **v7** = canonical production. Frozen. `LiveTrader(mode='production')` reads only v7.
- **v8c** = shadow soak (4-week paper validation against v7). Cannot auto-promote to live without operator approval + full gate (IC, IR, hit, corr-vs-v7, DSR, PBO).
- **v8 levers** (`residualize_target` + `rank_normalize` + `use_meta_features`, all three on simultaneously) **empirically degrade** vs v7: rank_ic 0.1094 (−21%), IR 0.804 (−24%), hit 0.831 (−8%) on 2026-05-02. Forensic at `data/equities_v8_levers_forensic.md`. **Keep defaults False.** Future lever experiments should ablate one-at-a-time, not stacked.
- **v9 candidates** (`v9_20260428`, `v9_20260430`) auto-promoted on the IC-ratio≥1.05 gate; treat as **experimental** until the full 6-metric gate passes.
- `configs/paper_equities_v8c.toml` and `paper_equities_v14.toml` are research configs, not promotion paths. Never auto-route to a live exchange.

## Architecture

```
Pipeline: MarketData → Strategy → RiskManager → TradeExecutor → Exchange
                                                      ↓
                                    PnLTracker ← DrawdownMonitor
                                         ↓
                                  TradeLogger + AlertManager
```

### Domain Plugin System

Domains (NFL, crypto, economics, MLB, NHL, weather, equities) register as plugins. The core system routes contracts to the correct domain via `ContractParser.can_handle()`:

```
Contract ID → DomainRegistry → ContractParser.can_handle() → DomainPlugin
                                                                  ↓
                                                          PredictionModel.predict()
```

### Exchange Abstraction

- `markets/` — ABCs (`MarketClient`, `Order`, `Position`, etc.)
- `exchanges/kalshi/` — Kalshi implementation (RSA-PSS auth, REST client, schemas, websocket)
- `exchanges/polymarket/` — Polymarket implementation (HMAC-SHA256 auth, CLOB REST client, schemas, websocket)
- `exchanges/alpaca/` — Alpaca implementation (API key auth, REST client, fractional shares, paper mode, options chain/snapshot/order)
- `exchanges/kraken/` — Kraken implementation (HMAC-SHA512 nonce auth, REST client, public/private rate limiting)
- `exchanges/ibkr/` — IBKR TWS implementation (socket auth to IB Gateway, equities/CME futures/ForecastEx, BUY-only exit conversion, 3.83% APY tracking)
- `exchanges/public/` — Public.com implementation (SDK-wrapped, Bearer token auth, equities/options/crypto/ETF/bonds, commission-free, fractional shares, price streaming, strategy preflight)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Module Map

> Full class catalog with descriptions: `docs/KEY_CLASSES.md`. Rows below are one-line purpose summaries; consult KEY_CLASSES.md for the per-class breakdown.

| Module | Purpose |
|--------|---------|
| `src/sibyl/markets/` | MarketClient ABC + Order/Position dataclasses + paper client. |
| `src/sibyl/trading/` | 10+ strategies, Kelly/portfolio allocators (HRP, BlackLitterman, Entropy Pooling, CEM), regime tactics, Avellaneda-Stoikov + Hawkes market-makers, alpha orthogonalizer, cost-aware rebalancer. Festina subpackage = ADR-002 production loop. |
| `src/sibyl/risk/` | 6-layer risk hierarchy (KillSwitch → PositionLimits → VPIN → Liquidity → FeatureHealth → CVaR → DriftGate), prediction-quality gate, drawdown predictor, stress scenario generator. |
| `src/sibyl/execution/` | TradeExecutor (3 cost models) + LiveTrader, smart/multi-venue routers, propagator/Kyle-lambda/Almgren-Chriss schedulers, fill/queue/Hawkes models, RL execution agent (PPO), copy-trade executor with leader scoring + adversarial detector. |
| `src/sibyl/monitoring/` | PnL + trade logger + alerts, calibration audit, drift monitors (PSI, SHAP, ADWIN, conformal), data quality, flash-crash detector, IBKR connectivity probe, ops dashboard at port 8271 with two-layer auth, structured webhooks (8 event types). |
| `src/sibyl/learning/` | Online learning loop (SettlementBus → calibration trackers → drift detection → re-fit triggers). Stacking ensembles (Dirichlet, CatBoost meta, RegimeMOE, Neural). Bayesian R/Stan integration. Conformal predictors. Feature store. |
| `src/sibyl/domains/nfl/` | NFL plugin: XGBoost + Elo + futures MC simulator + nflfastR (R) ingestion. |
| `src/sibyl/domains/crypto/` | Crypto plugin: 209-feature extractor, 12-expert DirichletStacker (TFT/Mamba/iTransformer/KAN/WaveNet/etc), BS+ML hybrid, options-implied calc, SVI+eSSVI vol surface, BAW American pricer, deep hedger, RAG/chart-vision/on-chain LLM analyzers. |
| `src/sibyl/domains/crypto/data/` | OHLCV / derivatives / macro / on-chain / sentiment fetchers, parquet store, dollar/volume/tick-imbalance bar aggregators. |
| `src/sibyl/domains/economics/` | Rule-based + Bayesian (R/Stan) hybrid, 65 features from 22 FRED series, 10 Kalshi contract prefixes, FOMC RoBERTa + KOL stress, distribution/CDF model, EconomicsBacktester. |
| `src/sibyl/domains/mlb/` | XGBoost win/spread/total + 12 sub-extractors (~151 features incl. Glicko-2/weather/platoon), Statcast ingest, market scanner. |
| `src/sibyl/domains/nhl/` | XGBoost + ~80 features + 5 DB tables + futures (NHLFuturesModel: Cup/conference/division MC bracket via Elo + nhl_standings). |
| `src/sibyl/domains/weather/` | Bias-corrected GFS-Ensemble (42 features, 31 members), 6 strategies (CycleSniper/HRRROverride/PairTrader/TailHarvester/PrecipTiming/WeatherMM), ForecastEx scanner. |
| `src/sibyl/domains/equities/` | LightGBM LambdaRank cross-sectional ranker (252d, IC=0.139), Claude LLM analyst, 434 features (technical+fundamental+LLM+macro+SOTA value), Polygon/FMP/SEC/UW data, ValuePortfolioBuilder, walk-forward backtester, v8 alpha levers, factor-timing + ownership-signal modules. |
| `src/sibyl/domains/futures/` | Futures domain plugin (ADR-003 Phase 1): `FuturesContractParser` matches CME `{ROOT}{year}{month-code}` (ES/MES/NQ/MNQ/RTY/M2K/YM/MYM/ZN/ZB/ZF/ZT/VX), stub `FuturesPredictionModel` (TSMOM/beta-hedge emit Signals directly, not via predict()). |
| `src/sibyl/domains/shared/` | FOMC/CPI calendar, Glicko-2 ratings, CPCV splitter, TailGAN/VAE augmentors, MacroDataProvider, GNN/LSTM/PageRank/Hawkes ranking models, JaccardDedup. |
| `src/sibyl/models/` | Model registry (JSON or PG via `SIBYL_REGISTRY_BACKEND`). Retention policy: `models/CLEANUP_POLICY.md`. |
| `src/sibyl/cli/` | Typer CLI split into 15 sub-modules. Top-level: `sibyl run/train/model/research/scan/calibrate/logs/monitor/dashboard/allocate/copy/kol/rank/report-equities/freshness/backtest/walk-forward/reconcile`. |
| `src/sibyl/research/` | Research registry (407 items, 22 categories), ResearchScout (35 sources), digest pipeline, ResearchQueue (PG, 6 ticket kinds), EquityTournament with walk-forward IC scoring. |
| `src/sibyl/serving/` | gRPC model serving (server/client/manifest/loader + .proto). |
| `src/sibyl/config/` | TOML config loader + schemas (TraderConfig, MonitorConfig, PPOTunerConfig, AllocationConfig). |
| `src/sibyl/supervisor/` | Autonomous paper-trading oversight: Watcher / Retrainer / Analyst / InterventionTracker. |
| `src/sibyl/agents/` | Trading validator, portfolio monitor, execution auditor. |
| `src/sibyl/architect/` | Autonomous supervisory daemon — wraps the supervisor with DuckDB knowledge graph + LLM reasoning + cross-domain causal loops. |
| `src/sibyl/auditing/` | Health-audit framework (shell-script aborts, config drift, swallowed-exception detection) — runs as oneshot CLI, emits JSON findings. |
| `src/sibyl/autopilot/` | Scheduled training → candidate eval → auto-promote loop. Closes the model lifecycle without operator action per ADR-005. |
| `src/sibyl/ingestion/` | Generic order-book + trade ingest → per-day parquet for LOBReplayEngine + QueuePositionModel. |
| `src/sibyl/ipc/` | File-based bridge to OCaml DX (`/tmp/sibyl-dx/*.json`). DXBridge writer/reader, Heartbeat/HaltState/Order messages. |
| `src/sibyl/llm/` | Pluggable LLM clients (Anthropic / OpenAI / Ollama) with shared `messages.create()` shape; `factory.get_llm_client()` selects via env. |
| `src/sibyl/mcp/` | MCP server exposing ops-portal API to OpenClaw / Claude sessions (sibyl_lessons, halt, clear-killswitch tools). |
| `src/sibyl/positions/` | Unified positions ledger + reconcilers (Alpaca / IBKR / Kalshi / paper) + drift policy + DriftEvaluator. PR #19 + Phase-1 lineage. |
| `src/sibyl/integrations/` | Optional: MLflow, DuckDB analytics, Prefect workflows. |
| `src/sibyl/backtesting/` | MultiDomain + WalkForwardLive + FestinaIC backtesters. |
| `src/sibyl/trading/festina/` | Festina operating-mode subpackage (ADR-002 production): ConvictionComposite, ConvictionAllocator (SLSQP), plan_orders, FestinaRunRepository, FestinaShadowPortfolio. Closes signals→composite→gate→allocator→broker loop. |
| `src/sibyl/trading/hedging/` | Deep-hedger cross-domain glue (ADR-006): HestonCalibrator (per-underlying seed from live SVI term structure), hedger_gate (fail-closed ADR-005 §5 deploy gate — shared preconditions in `learning/adr005_gate.py`), promote (staging→prod weight promotion), policy_inference (activation-aware NumPy twin of OCaml `Nn_inference`, tanh-terminal parity), registry_sync (per-underlying ModelEntry), status (dashboard summary). Drives `scripts/run_deep_hedger_cycle.py`. Plug-ins: `execution/rl_deploy_gate.py` (PPO agent shares §5 gate), `MarketMaker.policy_path` (learned skew), `options_composite` SPY hedge sleeve (`SIBYL_COMPOSITE_DEEP_HEDGE=1`). |
| `src/sibyl/chat_ops/` | OpenClaw × Telegram approval substrate. ChatActions PG queue (5 kinds × 5 statuses), ChatActionsListener (LISTEN/NOTIFY fan-out). Drives `/api/portal/chatops/*` + `chatops.html`. |
| `src/sibyl/learning/lessons.py` (+ anomaly_router/anomaly_to_ticket) | Self-improving flywheel. AnomalyToTicketSubscriber turns settlement losses / drift / flash-crash / alpha decay into research-queue tickets. LessonsStore = cross-side mac↔gmk knowledge store (migration 011). Weekly synthesizer auto-enqueues HYPOTHESIS tickets. |
| `src/sibyl/learning/kill_switch_investigator.py` | Kill-switch trip auto-investigation flywheel. Subscribes to PG `NOTIFY sibyl_kill_switch`, gathers context (related `sibyl_events`, audit-jsonl tail, paper_state, journalctl, recent fills), dispatches headless `claude --print` via `call_llm`, and on a clean diff opens a draft PR via `gh pr create`. Filter: critical reasons only (`reconciliation_escalation`, `daily_loss`, `drawdown_breach`, `consecutive_loss`, `consecutive_error`); 24h artifact-file dedup. systemd unit `sibyl-killswitch-investigator.service`. |
| `src/sibyl/db.py` | PG connection pool (SibylDatabase). |
| `src/sibyl/cache.py` | TTLCache (monotonic). |
| `src/sibyl/log_config.py` | structlog config + log_timing() context manager. |
| `deploy/` | 371 systemd units (226 system + 145 user), post-receive hook, 3 bootstraps. See `deploy/README.md`. |

## Key ABCs & Hierarchies

> Full class catalog with descriptions: `docs/KEY_CLASSES.md`

- `TradingStrategy` → DirectionalStrategy, MarketMaker, HybridStrategy, ArbitrageStrategy, StatArbStrategy, CrossExchangeArbStrategy, LongshotFaderStrategy, MeanReversionStrategy, IntraMarketMicroArbStrategy, VRPHarvestStrategy
- `MarketClient` → KalshiClient, PolymarketClient, AlpacaClient, KrakenClient, IBKRClient, PublicClient, PaperMarketClient
- `DomainPlugin` → NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- `PredictionModel` → NFLPredictionModel (XGBoost), NFLFuturesModel (Elo+MC), CryptoPredictionModel (XGBoost+BetaCal, stacker disabled, BS fallback disabled), EconomicsPredictionModel (rule-based+Bayesian), MLBPredictionModel (XGBoost), NHLPredictionModel (XGBoost), WeatherPredictionModel (GFS+CDF), EquitiesPredictionModel (XGBoost+Claude)
- `ContractParser` — maps contract IDs to domains (NFL/crypto/economics/MLB/NHL/weather patterns + Polymarket token IDs)
- `RiskManager.check_signal()` — 6-layer hierarchy: KillSwitch (vol-scaled, velocity trigger) → PositionLimits → LiquidityGate → FeatureHealth → CVaRGate → DriftGate
- `PredictionQualityGate.check()` — pre-signal quality chokepoint: data freshness, feature completeness, dead zone, expert health
- `LiveTrader.run()` — main async orchestration loop (systemd watchdog, SIGTERM/SIGUSR1)
- `SettlementBus` — pub/sub for settlement events → online learning subscribers
- `PgEventBus` — PG-backed SettlementBus wrapper: persistence in `sibyl_events`, cross-process delivery via LISTEN/NOTIFY, startup replay, cross-domain signal cache
- `BayesianExpert` — R/Stan posterior → Python prior integration base class; domain experts: EconomicsBayesianExpert (regime-switching Stan), WeatherBayesianExpert (conjugate normal-normal), EquitiesBayesianExpert (sector-regime Stan), NFLBayesianExpert, CryptoBayesianExpert, MLBBayesianExpert, NHLBayesianExpert

## Prices

All monetary values in **cents** (1-99 = 1-99% implied probability). No floats for money.

## Test Commands

```bash
# Unit tests only (default — integration excluded via addopts)
uv run pytest tests/ -q

# All tests (unit + integration, requires devdb01)
uv run pytest tests/ -o "addopts=" -q

# Integration tests only
uv run pytest -m integration -v

# Specific module
uv run pytest tests/unit/risk/ -o "addopts=" -q
uv run pytest tests/unit/trading/ -o "addopts=" -q
```

## Exchange Auth

### Kalshi
Environment variables: `KALSHI_KEY_ID`, `KALSHI_PRIVATE_KEY` (PEM inline or file path)
Auth: RSA-PSS signing via `KalshiAuth.from_env()`

### Polymarket
Environment variables: `POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`, `POLYMARKET_PASSPHRASE`, `POLYMARKET_ADDRESS`
Auth: HMAC-SHA256 (base64url-encoded secret)
**Status**: Global CLOB API integration complete but US access requires separate regulated platform (polymarket.us). User on waitlist.

### Kraken
Environment variables: `KRAKEN_API_KEY`, `KRAKEN_API_SECRET`
Auth: HMAC-SHA512 nonce-based signing via `KrakenAuth.from_env()`

### IBKR (Interactive Brokers)
Connection: Socket to IB Gateway (localhost:4001 live, 4002 paper). No env vars — Gateway handles auth after manual login.
Environment variables (optional): `IBKR_HOST`, `IBKR_PORT`, `IBKR_CLIENT_ID`, `IBKR_PAPER`, `IBKR_MONITOR_CLIENT_ID`, `IBKR_MONITOR_INTERVAL_S`
Products: Equities (SMART routing), CME futures (micro BTC/ETH), ForecastEx prediction markets (BUY-only, 3.83% APY)
Dependency: `ib_async` (optional extra: `pip install sibyl[ibkr]`)

**Production deploy on gmk** (see `MEMORY.md` for the full saga):
- Bare-metal IB Gateway 10.45 + IBC 3.23.0 under `~/.config/systemd/user/ibgateway.service`. Headless via Xvfb :99 — no Sway/X11 session needed at boot. Linger=yes makes the user manager start at boot, `WantedBy=default.target` fires the unit. ExecStart wraps `gatewaystart.sh -inline`.
- Connectivity probe at `~/.config/systemd/user/sibyl-ibkr-connectivity.service` runs `python -m sibyl.monitoring.ibkr_connectivity` every 60s, writes JSON snapshot to `/tmp/sibyl-ibkr-connectivity.json`, alerts via webhook on YELLOW (≥3 fails) / RED (≥10 fails) transitions.
- Smoke test: `uv run python scripts/test_ibkr_connection.py` for one-shot 5-stage validation.
- **Gotchas worth re-reading before touching**: paper-account password ≠ live password (separate IBKR auth backend); use `gatewaystart.sh` not `twsstart.sh`; pass `-inline` for systemd; do not retry paper logins more than 3-4 times (locks the live parent).

### Public.com
Environment variables: `PUBLIC_API_SECRET`, `PUBLIC_ACCOUNT_ID`
Auth: Bearer token via official SDK (`publicdotcom-py`), auto-refresh with 5-min buffer
Products: Equities, options (single + multi-leg), crypto, ETFs, bonds — commission-free
Dependency: `publicdotcom-py` (installed)

## Domain Plugin Development

Seven domains implemented (NFL, crypto, economics, MLB, NHL, weather, equities). To add another domain (e.g., politics):

1. Create `src/sibyl/domains/politics/`
2. Implement `PoliticsDomainPlugin(DomainPlugin)` in `plugin.py`
3. Implement `PoliticsContractParser(ContractParser)` in `parser.py`
4. Implement `PoliticsPredictionModel(PredictionModel)` in `model.py`
5. Register in `__init__.py`
6. Add `elif domain == "politics"` in `cli/factory.py:create_domain_plugin()`
7. Add tests in `tests/unit/domains/politics/`

Reference implementations: crypto (ML model), economics (rule-based), MLB/NHL (full sports pipeline with DB + features + trainer).

## Kalshi Betting — Correlated-Bet Trap

**CRITICAL:** Kalshi binary markets (NFL, NHL, MLB, NBA, NCAA) list each contest as TWO contracts, one per team. `NO on Team A` is mathematically identical to `YES on Team B` — they always settle the same. Taking both doubles exposure, doesn't diversify.

Before recommending Kalshi bets, dedupe by event_ticker (strip the trailing `-TEAM` suffix). See `.claude/rules/kalshi-betting.md` for detection pattern.

**Dedup architecture (two layers):**
1. **Scanner-level (primary)** — each domain's `contract_generator.py` calls `dedupe_binary_pairs` from `sibyl.domains.shared.binary_event_dedup`, keyed on Kalshi's `event_ticker` field + parsed metadata. Wired for **NHL, MLB, NFL** (all three).
2. **Defense-in-depth (string-level)** — `factory.py` runs `dedupe_contract_ids_by_event` from `sibyl.exchanges.kalshi.dedup` after final `contract_ids` assembly. Catches contracts whose ID alone encodes the event (currently `KXNHLGAME-`, `KXNBAGAME-`, `KXNCAA{B,FB}GAME-`). MLB/NFL contract IDs lack a date field, so they pass through this layer unchanged and rely entirely on the scanner-level fix.

**Scanners themselves still emit both sides** — `src/sibyl/domains/{nhl,mlb,nfl}/market_scanner.py` are intentionally raw. Direct callers (ad-hoc CLI, dashboards) bypass the dedup. Always go through `contract_generator` or apply dedup yourself.

## Git Commit Style

Simple commit messages. NEVER add Co-Authored-By or AI attribution headers.

## Dependencies

Core: httpx, websockets, cryptography, typer, rich, tomli, river, structlog, typing-extensions
ML/Data: xgboost, pandas, numpy, scikit-learn, pyarrow, yfinance
Deep Learning: torch (ROCm 6.4 — `pyproject.toml` uses `pytorch-rocm` index). 7 DL modules auto-detect GPU via `_get_device()`. XGBoost GPU does NOT work on AMD/ROCm — silently falls back to CPU.
Optional: anthropic, prefect, duckdb, mlflow (install separately, conflicts w/ pyarrow>=23), pybaseball, fastapi+uvicorn (dashboard extra), ib_async (IBKR extra)
Dev: pytest, ruff, mypy

## Data Ingestion

### R Scripts (`src/sibyl/domains/nfl/ingestion/`)

| Script | Tables | Source |
|--------|--------|--------|
| `ingest_pbp.R` | games, plays | nflreadr play-by-play |
| `ingest_current_season.R` | games | nflreadr schedules |
| `ingest_tracking.R` | nextgen_passing/rushing/receiving | nflreadr NextGen Stats |
| `ingest_injuries.R` | injuries, team_injury_load | nflreadr injuries |
| `ingest_coaching.R` | coaching_staff (HC) | nflreadr |
| `ingest_qbr.R` | espn_qbr | nflreadr |
| `ingest_bulk.R` | rosters_weekly, snap_counts, pfr_passing, pfr_defense, combine, depth_charts, ftn_charting, participation | nflreadr bulk |

### Database Notes

- PostgreSQL runs as Docker container `sibyl-db-1` (TimescaleDB `latest-pg16`) on localhost:**5432** (`DB_PORT_EXTERNAL` overrides the host port, default 5432; matches gmk prod). Start with `docker compose up -d db` from repo root (Docker daemon must be running). Connection settings live in `.env` (`DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD`). `sibyl db status` shows the configured connection + current alembic revision; `sibyl db migrate` applies migrations to head.
- `rosters_weekly` is the storage table; `rosters` is a VIEW aliasing `gsis_id` → `player_id`
- nflfastR writes R `logical` → PostgreSQL `boolean` (not int) — UNION queries must match types
- All R scripts use delete-season-then-insert pattern for idempotent loads
- **System tables** (migration 003): `model_registry`, `research_registry`, `paper_trading_state` (+ positions/pnl_history/tracked_orders), `allocation_state`, `sibyl_events` — shared pool via `src/sibyl/db.py` (max 5 connections)
- Backend selection: `SIBYL_REGISTRY_BACKEND=pg` enables PG for model/research registries (default: `json`)
- `sibyl_events` has AFTER INSERT trigger for auto `pg_notify()` — powers PgEventBus cross-process delivery
- Migration: `uv run alembic upgrade head` then `uv run python scripts/migrate_json_to_pg.py`

## Stats

- 967 Python source files + 39 R + 7 SQL + 6 Stan + 202 OCaml (lib+test) + 371 deploy units (226 in `deploy/systemd/` + 145 in `deploy/systemd-user/`), ~302K LOC src, ~301K LOC tests, 22 alembic migrations
- 19,902 unit tests + 613 integration tests collected (20,515 total), CI green
- Exchanges: Kalshi (live, $100), Polymarket (waitlist), Alpaca (paper), Kraken (new), IBKR/ForecastEx (new), Public.com (primary brokerage, SDK-wrapped)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- **Full codebase audit (2026-04-05 to 2026-04-10):** Claude+Gemini dual-model review of 152K LOC found 410 bugs (87 CRITICAL, 97 HIGH, 118 MEDIUM, 82 LOW). All 410 fixed across 46 commits. Audit findings in `data/audit_findings_*.md` (8 files).
- **Production models** (6): Crypto v16b (53 ft, 84.49% acc, 0.934 AUC), NFL v3 (418 ft, 61.8% acc), Equities v7 (97 ft, IC=0.139, IR=1.056, LightGBM LambdaRank 252d), Economics Bayesian v3 (15 ft, Rhat 1.004), MLB v1, NHL v1 (+ NHLFuturesModel for Cup/conference/division via Elo + 10k MC bracket), Weather v2 (bias-corrected GFS). **Shadow** (1): Equities v8c (102 ft, IC=0.112, 4-week soak vs v7 since 2026-04-23). 99 total registry: 6 prod / 1 shadow / 4 candidate / 38 experimental / 50 deprecated. Retention: `models/CLEANUP_POLICY.md`.
- **Production hardening** (load-bearing — see `docs/KEY_CLASSES.md` for details): PredictionQualityGate, should_trade fail-closed, kill switch vol scaling + velocity trigger + sibyl_events persistence (audit R-P0-1, postmortem 2026-05-13 P1 §7), settlement bus retry + cross-process trace_id (audit R-P1-1), IPC staleness hardening, shadow mode, concentration limits, DataAccessor (equities point-in-time), scale-factor caps, group Kelly hard cap, order-gateway circuit breakers, heartbeat dead-man's switch, Brier+accuracy drift monitoring, RBAC auth (fail-closed), HTTPS-only webhooks, 9-type audit trail (SIGNAL, RISK_CHECK, ORDER_SENT, ORDER_FILL, ORDER_REJECTED, SETTLEMENT, KILL_SWITCH, OPERATOR_OVERRIDE, MARKET_SNAPSHOT — all 9 wired into LiveTrader per PR #78), daily reconciliation, async settlement, recession-probability gating, regime-conditional covariance, FF5+Mom alpha orthogonalization, Garleanu-Pedersen cost-aware rebalancing.
- **Production infra** (gmk): 371 deploy units in repo (226 system-scope + 145 user-scope). User-scope is the active growth lane — newly added per-domain ingest timers, allocate timer (PR #84 follow-up), zombie-check timer (PM #13), paper-trader unit guards (PM #14), memory-pressure probe (PR #366). Install via `scripts/sync_user_units.sh` after `git pull`. Single SOT in pyproject.toml `prod` extra; drift detector at `scripts/check-deploy-extras.sh`.
- Research registry: 408 items across 22 categories
- Research scout: 35 configured sources in `configs/research_sources.toml`, 6 types (arxiv, reddit, web, github, hackernews, twitter), IDF-weighted dedup

> Full session-by-session changelog: `docs/SESSION_LOG.md`

## OCaml Sibyl-DX (Derivatives Engine)

Located in `ocaml/` — runs alongside Python via file-based IPC (`/tmp/sibyl-dx/`).

- **OCaml handles**: Pricing (BS, SVI, SABR, Heston, Rough Heston), Greeks, delta hedge, deep hedger (NN policy), vol arb, market maker (Avellaneda-Stoikov), execution (Almgren-Chriss/TWAP/VWAP)
- **Python handles**: ML signals, domain logic, model training, deep hedge training (CVaR loss)
- **Stats**: 88 lib files, 83 test files, ~1153 tests across 83 suites
- **Risk hierarchy**: Kill Switch → VPIN → LiquidityGate → Greeks Risk → Position Limits → DataQualityGate → CVaRGate → MarginGate → Execute
- **Production readiness**: Graceful shutdown (cancel orders → flatten → checkpoint → halt IPC → log), preflight connectivity checks, margin utilization gate, partial fill handling
- **Strategies**: delta hedge, deep hedger (Bühler et al. 2019, NN policy + analytical fallback), vol arb (SVI/SABR/Heston/Rough Heston), market maker (Avellaneda-Stoikov), edge harvester (IPC-fed contract edges), arb executor (cross-exchange Kalshi↔Polymarket), copy trader (Polymarket wallet mimicry via IPC leader signals)
- **Festina source writers** (`lib/trading/festina_writer.ml`, PR #160/#162): emit `${IPC_BASE_DIR}/{vol_term,vrp,stress_headroom}.json` from a calibrated SVI surface. `sibyl-dx festina-write` CLI subcommand drives the cycle. `vol_term` uses real SVI math at 30d/90d ATM; `vrp` + `stress_headroom` ship as **sign-honest proxies** (fit-residual mean / SVI wing-slope) until realized-vol feed and Heston tail simulator land. Wired to `sibyl-dx-festina-writer.timer` (22:15 ET daily), ordered Before `sibyl-festina-ocaml-scoring.service` (22:30 ET, Python consumer).
- **IV inversion fallback** (`lib/trading/live_surface.ml::effective_iv`, PR #171): when chain `c.iv = 0` (free-tier Alpaca, OPRA $99/mo gated), invert from `(c.bid + c.ask) / 2` via `Black_scholes.implied_vol` Newton-Raphson. Substrate works on free data; pairs with the spot-prices feed (`scripts/spot_prices_service.py` → `spot_prices.json`).
- **Exchange**: Deribit REST+WS+HMAC, Alpaca REST (OCC options + equity, paper/live), Kalshi REST (RSA-PSS auth), Polymarket CLOB REST (HMAC-SHA256 auth), Paper, Backtest (timeline-based)
- **Edge pipeline**: Python `edge_scanner_service.py --arb` writes edges+arbs to IPC → OCaml reads, filters, executes
- **Regime**: Two-axis regime state (direction from Python HMM via IPC × volatility from native rolling percentile), 3×3 multiplier adapter, IPC-primary with native fallback
- **Flash crash**: Composite CUSUM+VPIN+spread blow-out detector, auto-trips kill switch with 600s cooldown
- **Build**: `cd ocaml && eval $(opam env) && dune build && dune test`

## Dashboard hardening (audit 2026-05-24)

Six related changes landed this audit closeout. Future readers should
understand them as a unit:

- **`STALE_GRACE_FACTOR = 1.5`** in `src/sibyl/monitoring/ops_dashboard.py`
  applies a grace multiplier to per-source freshness thresholds.
  Daily-cadence sources stay `warn` (amber) in the 24h-36h band
  instead of jumping straight to `stale` (red) at the cadence
  boundary. Pre-fix, ~17 cells lit red every day under normal
  operation.
- **Worklist anomaly dedup** in `portal_routes.py:api_portal_worklist`
  groups anomaly lessons by `lesson.detail['dedup_key']`
  (populated by `learning/anomaly_to_ticket.py`). Cascades like the
  MLB empty-side bug stop showing 10+ near-identical rows.
- **`TradeApprovalGate` modes** (`off`/`observe`/`live`) wired into
  `LiveTrader._trade_approval_check`. `sibyl-paper-crypto.service`
  ships pinned to `observe`. Per ADR-005 §"PROMOTE auto-execution
  asymmetry" — paper→shadow is autonomous; shadow→live is gated.
- **`SettlementEvent` empty-side guard** in
  `execution/live_trader.py` infers YES for Kalshi binary contracts
  and BUY for equities when `sig_data['side']` is empty. Stops the
  MLB EXPLAIN cascade at the source.
- **`lessons_vector.health_check()`** five-state probe surfaces on
  `sibyl_lessons_search` MCP tool + `/api/portal/lessons/embeddings_status`.
- **Migration 023** — `caused_by_lesson_id` / `caused_by_ticket_id` FKs
  cross-link the flywheel (anomaly → ticket → tournament → lesson).

New dashboard endpoints from the same audit (all in `portal_routes.py`):

| Endpoint | What |
|---|---|
| `/api/portal/futures` | ADR-003 futures production-layer visibility (positions, TSMOM signals, beta-hedge target, CME roll calendar, allocation) |
| `/api/portal/dx-live` | OCaml DX vol regime + top contract edges (parsed values, not just freshness) |
| `/api/portal/festina/ocaml-outputs` | vol_term / vrp / stress_headroom values (sign-honest proxies caveat) |
| `/api/portal/rolling-ic` | Per-domain rolling Rank IC with ADR-002 0.08 trigger threshold |
| `/api/portal/calendar/24h` | Next-24h operational calendar (settlements + timers + macro events) |
| `/api/portal/lessons/embeddings_status` | LanceDB sidecar health |
| `/api/portal/deep-hedger` | Deep-hedger deploy-gate + promotion state per underlying (ADR-006); `active_path` = nn vs analytical_fallback |

New page: `/portal/futures` (nav `g u`). Updated pages: live (Portfolio
Greeks + DX live cards), festina (OCaml outputs strip), paper-trading
(multi-horizon + DX strategies tables), alpha-health (rolling IC
scorecard), tomorrow (next-24h calendar), cicd (repeat-offender panel).

**Working-as-designed footers** were added to alpha-health, paper-soak,
and tomorrow pages so future audits don't reflag the same expected-empty
states (e.g. 0 auto-promotions in 7d is by-design because the gate
requires 4 weekly lead rounds).

**Operator-side gotcha**: `git pull` on gmk is plain `git pull` (the
operator's `main` checkout already tracks `origin/main`). The
`scripts/sync_user_units.sh` script handles user-scope systemd units
after the pull; system-scope units need `sudo cp` + `sudo systemctl
daemon-reload` for unit-file updates.

## Local Development Services

**First-time Mac setup:** see [`docs/DEV_SETUP.md`](docs/DEV_SETUP.md). Short version: `cp .env.example .env && just dev-up`. The bootstrap script (`scripts/sibyl-dev-bootstrap.sh`) is idempotent — re-running is safe. `just` lists all dev recipes.

The Ops Dashboard runs as a systemd user service on the dev machine:

| Service | Unit | Port | Status |
|---------|------|------|--------|
| Ops Dashboard | `~/.config/systemd/user/sibyl-dashboard.service` | 8271 | `systemctl --user status sibyl-dashboard` |

```bash
# Management
systemctl --user start sibyl-dashboard     # Start
systemctl --user stop sibyl-dashboard      # Stop
systemctl --user restart sibyl-dashboard   # Restart after code changes
journalctl --user -u sibyl-dashboard -f    # Tail logs

# Enabled at login (WantedBy=default.target)
# Auto-restarts on failure (RestartSec=5)
# Runs: uvicorn sibyl.monitoring.ops_dashboard:_bg_app_factory --factory --host 127.0.0.1 --port 8271
```

## Subagent Patterns

**Two-phase pattern for cross-domain changes**: (1) parallel worktree agents create new files (modules, tests, R scripts); (2) sequential edits in main workspace for shared files (model.py, `__init__.py`, CLI). Worktree-isolated edits to existing files don't propagate back — only new files persist.

**Parallelize**: new files per domain, domain test suites (crypto/nfl/nhl/mlb/learning/trading are independent), R script creation, doc updates across 20+ READMEs.
**Don't parallelize**: edits to shared files — do those sequentially in main.

**Agent types**: `general-purpose`+worktree for new domain module+tests; `Explore` for codebase search; `Plan` for architecture; `code-reviewer` post-batch.

**Safety protocol** — three hooks prevent work loss:
1. `claude-worktree-guard` (WorktreeRemove): auto-commits dirty worktrees before removal.
2. `claude-subagent-checkpoint` (SubagentStop): logs agent id/type/summary to `~/.claude/plans/agent-progress.log` (survives compaction).
3. `claude-progress-writer` (PostToolUse on Bash): logs every `git commit` to the same log.

**Agent discipline** before returning from a worktree: `git add -A && git commit -m "..."`, `git push origin HEAD`, include branch+commit hash in result. After compaction, read `~/.claude/plans/agent-progress.log` to recover.

## Parallel Claude Code Sessions

Multiple concurrent Claude Code sessions on this machine share ONE git checkout by default — branch switches, staging, and `git commit` are all global. The 2026-05-14 fallout: a commit from session A landed on session B's branch with session B's files but session A's message (see `docs/parallel-sessions.md` for the postmortem). Recovery required `git commit --amend` + branch swaps.

**Use one git worktree per concurrent session.** Helpers:

| Command | Purpose |
|---|---|
| `scripts/new-claude-session.sh <tag> [base]` | Create `../sibyl-<tag>/` worktree on `claude/<tag>-YYYY-MM-DD` branch (off `main` by default). Installs the per-worktree pre-commit guard. **Sets `commit.gpgsign=false` per-worktree** so AFK Claude commits don't hang on Yubikey touch. Registers in `~/.claude/plans/active-sessions.json`. |
| `scripts/end-claude-session.sh <tag> [--pr] [--keep-branch]` | Push unpushed commits, remove the worktree, **delete the local branch** (work stays on origin), deregister. `--pr` opens a draft PR via `gh pr create`. `--keep-branch` skips the local-branch delete. Remote branch is auto-deleted by GitHub when its PR merges (`delete_branch_on_merge` enabled). |
| `scripts/install-session-hook.sh [path]` | Re-install the pre-commit guard into an existing worktree (run after guard logic changes). |
| `just pre-push` | Local mirror of CI gates: ruff check/format, mypy + pytest on the branch's diff vs `origin/main`, config validate, OpenAPI drift. ~2 min vs ~25 min waiting for CI. |
| `just session-gc [-- --apply]` | Sweep `~/.claude/plans/active-sessions.json` of dead worktree entries (terminal crash, manual `rm`). Dry-run by default; pass `-- --apply` to mutate, `-- --apply --prune-stale-branches` to also drop matching local branches. |

The pre-commit guard (`scripts/_session-guard.sh`) reads `.claude-session.json` at the worktree root and refuses commits if (a) branch ≠ session's owner branch, (b) cwd ≠ session's worktree path, (c) another session in the registry claims the same branch. Bypass with `git commit --no-verify` or `SIBYL_SESSION_GUARD_DISABLE=1`. Missing `jq` is a hard failure (was silent noop until 2026-05-17). Worktrees without `.claude-session.json` (legacy main, subagent worktrees) are unaffected.

**Signing**: `commit.gpgsign=true` on the main checkout (your own commits sign normally), `commit.gpgsign=false` inside `claude/*` worktrees. Re-sign at merge time — GitHub's squash button signs with its verified key, or `git rebase --signoff origin/main` locally before fast-forward.

Full rationale + recovery patterns: `docs/parallel-sessions.md`.

## Documentation Sync

When making code changes, keep these in sync:
- `MEMORY.md` "Active Context" section — update EVERY session end (what was done, commit, next steps)
- This `CLAUDE.md` — module map, key ABCs, exchange auth, dependencies, stats
- `docs/KEY_CLASSES.md` — full class catalog with descriptions
- `docs/SESSION_LOG.md` — implementation history and per-session changelog
- `~/.claude/projects/-home-dro-rice-sibyl/memory/MEMORY.md` — Sibyl status, test counts, key patterns
- Serena MCP memories — project_overview, task_completion_checklist, suggested_commands
- `README.md` — CLI commands, architecture description, usage examples
- `research/README.md` — research registry summary — sync against `research/categories/*.json`
- `models/README.md` — model registry summary — sync against `models/registry.json`
- Directory READMEs (20 files) — component tables, architecture diagrams, thresholds:
  - Infrastructure: `deploy/`, `configs/`, `tests/`, `scripts/`, `docs/`
  - Core systems: `src/sibyl/risk/`, `learning/`, `trading/`, `execution/`, `monitoring/`
  - Domains: `src/sibyl/domains/` (base), `nfl/`, `crypto/`, `mlb/`, `nhl/`, `weather/`, `economics/`, `shared/`
  - Exchange: `src/sibyl/markets/`, `src/sibyl/exchanges/`

A `Stop` hook automatically reminds you to check at session end. Run `/sync` for a thorough manual audit.
