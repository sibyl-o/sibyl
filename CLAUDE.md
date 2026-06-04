# CLAUDE.md — Sibyl: Prediction Market Trading System

## Serena

At the start of every session, activate Serena for code intelligence:
```
call mcp__plugin_serena_serena__activate_project with project="sibyl"
```
Use Serena's symbolic tools (`find_symbol`, `get_symbols_overview`, `find_referencing_symbols`) for navigating the 1037-file codebase instead of grepping entire files.

## Overview

Sibyl started as a domain-agnostic prediction-market trading system — a fork of the Kalshi trading modules from nfl-analytics, redesigned to support any binary contract market. **Equities v7** (LightGBM LambdaRank cross-sectional ranker, Rank IC=0.139) is the canonical primary production strategy, run under the **Festina operating mode** (weekly cadence, conviction composite, shadow portfolio, HOLD/WATCH/TRIM/EXIT gate). Per **ADR-004 (2026-05-09)** the production surface is now multi-domain — non-equity domains may promote to live routing via a per-domain gate. Per **ADR-005 (2026-05-10)** the learning loop is autonomous: settlement → anomaly → research_queue → tournament → leaderboard → auto-promote-to-shadow runs without operator intervention; only live capital allocation requires explicit `/promote_from_shadow` sign-off. Per **ADR-003 (2026-05-02)** centrally-cleared futures sit as a parallel production layer above the equity book.

## Strategic Direction (see `docs/adr/012-deep-hedger-unfreeze.md`, `005-autonomous-multi-domain-learning.md`, `004-multi-domain-fanout.md`, `003-futures-overlay-layer.md`, `002-festina-operating-discipline.md`)

- **Primary production**: Equities v7 factor model + Festina operating mode. Engineering attention budgets favor v7 features, v8/v9 challengers, the Festina executor.
- **Multi-domain production (ADR-004)**: All 7 domains (NFL, MLB, NHL, Weather, Economics, Crypto, Equities) run autonomous paper-trading flywheels. Per-domain promotion to live routing is gradient — paper → shadow is autonomous, shadow → live requires operator `/promote_from_shadow` plus the ADR-004 §7 criteria (4-week paper soak, 100+ settlement events, manual reconciliation).
- **Autonomous learning (ADR-005)**: Settlement events drive anomaly→ticket→tournament→shadow-promotion without daily operator supervision. PPO RL execution agent and OCaml deep hedger NN training are explicitly deferred until ≥5 diverse DL experts ship (DirichletStacker re-enable threshold).
- **Futures overlay (ADR-003)**: ES/MES on IBKR with TSMOM + beta overlay, in phased rollout. Allocated via `PortfolioOrchestrator` at a configurable `futures_share` (default 0.30) alongside Festina at `equity_share` (default 0.70).
- **OCaml DX engine**: Greeks library + edge harvester for equity-option overlays (covered calls on holds, cash-secured puts on watches). Standalone retail options market-taking remains retired per ADR-002 §1's microstructure argument.
- **Deep hedger cross-domain rollout (ADR-012)**: OCaml `Deep_hedger` NN unfrozen behind a fail-closed deploy gate mirroring ADR-005 §5 (`src/sibyl/trading/hedging/`). **No production weights ship until the gate passes** — until then OCaml + Python `EquityIndexBetaHedge` run analytical baselines (no-regression invariant). One JSON artifact, two hosts (OCaml hedges crypto + equity-option books; Python modulates the ES beta overlay). `SIBYL_DEEP_HEDGER_BYPASS_GATE=1` for offline experiments. Detail: see ADR-012 (filed as ADR-006, renumbered) + Module Map row + `docs/KEY_CLASSES.md`.
- **Overlays off by default (2026-05-24 consolidation, prose in `docs/SESSION_LOG.md`)**: long-horizon MU override (`horizon_alignment.py` + `lead_time_signal.py`, PRs #368-370); cross-domain Bayesian priors (`cross_domain_priors.py`, 3 bridges, `docs/runbooks/cross_domain_priors.md`, PR #371); memory-pressure probe (`monitoring/memory_pressure.py` + `sibyl-memory-pressure.{service,timer}`, PR #366).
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
| `src/sibyl/trading/` | 10+ strategies, Kelly/portfolio allocators (HRP, BlackLitterman, Entropy Pooling, CEM), regime tactics, market-makers, alpha orthogonalizer, cost-aware rebalancer. Festina subpackage = ADR-002 production loop. |
| `src/sibyl/risk/` | 6-layer risk hierarchy (KillSwitch → PositionLimits → VPIN → Liquidity → FeatureHealth → CVaR → DriftGate), prediction-quality gate, drawdown predictor, stress generator. |
| `src/sibyl/execution/` | TradeExecutor + LiveTrader, smart/multi-venue routers, Almgren-Chriss/Kyle-lambda schedulers, fill/queue models, RL execution agent (PPO), copy-trade executor. |
| `src/sibyl/monitoring/` | PnL/trade logger + alerts, calibration audit, drift monitors (PSI/SHAP/ADWIN/conformal), flash-crash detector, IBKR connectivity probe, ops dashboard (port 8271, two-layer auth), structured webhooks. |
| `src/sibyl/learning/` | Online learning loop (SettlementBus → calibration → drift → re-fit). Stacking ensembles (Dirichlet/CatBoost/RegimeMOE/Neural). Bayesian R/Stan. Conformal predictors. Feature store. |
| `src/sibyl/domains/nfl/` | NFL plugin: XGBoost + Elo + futures MC simulator + nflfastR (R) ingestion. |
| `src/sibyl/domains/crypto/` | Crypto plugin: 209-feature extractor, 12-expert DirichletStacker (disabled), BS+ML hybrid, options-implied calc, SVI+eSSVI vol surface, BAW American pricer, deep hedger, RAG/chart-vision/on-chain LLM analyzers. |
| `src/sibyl/domains/crypto/data/` | OHLCV / derivatives / macro / on-chain / sentiment fetchers, parquet store, dollar/volume/tick-imbalance bar aggregators. |
| `src/sibyl/domains/economics/` | Rule-based + Bayesian (R/Stan) hybrid, 65 features from 22 FRED series, 10 Kalshi contract prefixes, FOMC RoBERTa + KOL stress, distribution/CDF model, EconomicsBacktester. |
| `src/sibyl/domains/mlb/` | XGBoost win/spread/total + 12 sub-extractors (~151 features incl. Glicko-2/weather/platoon), Statcast ingest, market scanner. |
| `src/sibyl/domains/nhl/` | XGBoost + ~80 features + 5 DB tables + futures (NHLFuturesModel: Cup/conference/division MC bracket via Elo + nhl_standings). |
| `src/sibyl/domains/weather/` | Bias-corrected GFS-Ensemble (42 features, 31 members), 6 strategies (CycleSniper/HRRROverride/PairTrader/TailHarvester/PrecipTiming/WeatherMM), ForecastEx scanner. |
| `src/sibyl/domains/equities/` | LightGBM LambdaRank cross-sectional ranker (252d, IC=0.139), Claude LLM analyst, 434 features (technical+fundamental+LLM+macro+value), Polygon/FMP/SEC/UW data, ValuePortfolioBuilder, walk-forward backtester, v8 alpha levers, factor-timing + ownership modules. |
| `src/sibyl/domains/futures/` | Futures domain plugin (ADR-003 Phase 1): `FuturesContractParser` matches CME `{ROOT}{year}{month-code}` (ES/MES/NQ/MNQ/RTY/M2K/YM/MYM/ZN/ZB/ZF/ZT/VX), stub `FuturesPredictionModel` (TSMOM/beta-hedge emit Signals directly, not via predict()). |
| `src/sibyl/domains/shared/` | FOMC/CPI calendar, Glicko-2 ratings, CPCV splitter, TailGAN/VAE augmentors, MacroDataProvider, GNN/LSTM/PageRank/Hawkes ranking models, JaccardDedup. |
| `src/sibyl/models/` | Model registry (JSON or PG via `SIBYL_REGISTRY_BACKEND`). Retention policy: `models/CLEANUP_POLICY.md`. |
| `src/sibyl/cli/` | Typer CLI split into 35 sub-modules. Top-level groups: `sibyl run/train/model/research/scan/calibrate/logs/monitor/dashboard/allocate/copy/kol/rank/report-equities/freshness/backtest/walk-forward/reconcile/db/rec/kill-switches/autopilot/mcp/audit/dispatch/festina/paper/equities/optimize/config`. |
| `src/sibyl/research/` | Research registry (408 items, 22 categories), ResearchScout (35 sources), digest pipeline, ResearchQueue (PG, 8 ticket kinds), EquityTournament with walk-forward IC scoring. |
| `src/sibyl/serving/` | gRPC model serving (server/client/manifest/loader + .proto). |
| `src/sibyl/config/` | TOML config loader + schemas (TraderConfig, MonitorConfig, PPOTunerConfig, AllocationConfig). |
| `src/sibyl/supervisor/` | Autonomous paper-trading oversight: Watcher / Retrainer / Analyst / InterventionTracker. |
| `src/sibyl/agents/` | Trading validator, portfolio monitor, execution auditor. |
| `src/sibyl/architect/` | Autonomous supervisory daemon — wraps the supervisor with DuckDB knowledge graph + LLM reasoning + cross-domain causal loops. |
| `src/sibyl/auditing/` | Health-audit framework (shell-script aborts, config drift, swallowed-exception detection) — runs as oneshot CLI, emits JSON findings. |
| `src/sibyl/autopilot/` | Scheduled training → candidate eval → auto-promote loop. Closes the model lifecycle without operator action per ADR-005. |
| `src/sibyl/optim/` | GEPA-style reflective prompt optimizer + reusable evolve→constraint-gate→draft-PR harness. `StringConstantsArtifact` (AST-locate prompt constants → git patch), `ReflectiveMutator`, `optimize()` Pareto loop, `gates` (diff-size/semantic/fitness/tests, fail-closed + `SIBYL_OPTIM_BYPASS_*`), `pr_writer.draft_pr_from_diff` (shared with kill_switch_investigator), `runner.run_optimization`. `rewards/` wires 4 artifacts: equities-analyst (Rank IC), fed-statement (directional Spearman), explain (LLM-judge), sec-scout (event-study). CLI: `sibyl optimize list/build-panel/prompt`. |
| `src/sibyl/ingestion/` | Generic order-book + trade ingest → per-day parquet for LOBReplayEngine + QueuePositionModel. |
| `src/sibyl/ipc/` | File-based bridge to OCaml DX (`/tmp/sibyl-dx/*.json`). DXBridge writer/reader, Heartbeat/HaltState/Order messages. Plus `r_bridge.py` (warm Rscript JSON-RPC worker, ADR-008). The synchronous-CALL complement is `src/sibyl/ocaml/kernel.py::DxKernel` (ADR-007): JSON-RPC to a warm `sibyl-dx serve` engine over a private stdio subprocess or, via `$SIBYL_DX_KERNEL_SOCK`, a fleet-shared `sibyl-dx-kernel.service` Unix-domain socket. |
| `src/sibyl/llm/` | Pluggable LLM clients (Anthropic / OpenAI / Ollama) with shared `messages.create()` shape; `factory.get_llm_client()` selects via env. |
| `src/sibyl/mcp/` | MCP server exposing ops-portal API to OpenClaw / Claude sessions (sibyl_lessons, halt, clear-killswitch tools). |
| `src/sibyl/positions/` | Unified positions ledger + reconcilers (Alpaca / IBKR / Kalshi / paper) + drift policy + DriftEvaluator. PR #19 + Phase-1 lineage. |
| `src/sibyl/integrations/` | Optional: MLflow, DuckDB analytics, Prefect workflows. |
| `src/sibyl/backtesting/` | MultiDomain + WalkForwardLive + FestinaIC backtesters. |
| `src/sibyl/trading/festina/` | Festina operating-mode subpackage (ADR-002 production): ConvictionComposite, ConvictionAllocator (SLSQP), plan_orders, FestinaRunRepository, FestinaShadowPortfolio. Closes signals→composite→gate→allocator→broker loop. |
| `src/sibyl/trading/hedging/` | Deep-hedger cross-domain glue (ADR-012): HestonCalibrator, hedger_gate (fail-closed ADR-005 §5), promote, policy_inference (NumPy twin of OCaml `Nn_inference`), registry_sync, status. Drives `scripts/run_deep_hedger_cycle.py`. Full breakdown: `docs/KEY_CLASSES.md`. |
| `src/sibyl/chat_ops/` | OpenClaw × Telegram approval substrate. ChatActions PG queue (5 kinds × 5 statuses), ChatActionsListener (LISTEN/NOTIFY fan-out). Drives `/api/portal/chatops/*` + `chatops.html`. |
| `src/sibyl/learning/lessons.py` (+ anomaly_router/anomaly_to_ticket) | Self-improving flywheel. AnomalyToTicketSubscriber turns settlement losses / drift / flash-crash / alpha decay into research-queue tickets. LessonsStore = cross-side mac↔gmk knowledge store (migration 011). Weekly synthesizer auto-enqueues HYPOTHESIS tickets. |
| `src/sibyl/learning/kill_switch_investigator.py` | Kill-switch trip auto-investigation flywheel: PG `NOTIFY sibyl_kill_switch` → gather context → headless `claude --print` → draft PR. Critical reasons only, 24h dedup. Unit `sibyl-killswitch-investigator.service`. Injects prior playbooks for the trip signature (empty store ⇒ byte-identical prompt); no-match + no-fix → OPS_TICKET. Detail: `docs/KEY_CLASSES.md`. |
| `src/sibyl/learning/playbook_store.py` (+ playbook_vector/trajectory_index/playbook_bridges/operator_model) | Hermes-inspired **procedural memory**. PlaybookStore = distilled diagnose→fix→verify playbooks keyed by `signature` (migration 025; `trade` kind = advisory conditioner context). `scripts/playbook_synthesis.py` (weekly `sibyl-playbook-synthesis.timer`) distills them from resolved trajectories, recomputes success scores, auto-deprecates below 0.3, exports high-score SKILL.md (OpenClaw/agentskills.io interop). OperatorModel = transparent Honcho-analog approval profile annotated onto PROMOTE requests (advisory, never auto-confirms — ADR-005 sign-off preserved). Cross-domain transfer via `playbook_bridges.toml` (per-bridge 4-week soak, off by default). All fail-soft, off the trader hot path, env/flag-gated. |
| `src/sibyl/dispatch/` | Autonomous-dev dispatch loop: PG-backed work queue (SKIP LOCKED), `claude_resilient` rate-limit-resilient runner, `automerge` safe-path classifier, `pr_merge_consumer`, idle-time `reconcile`, and the event-driven `notify_listener` (LISTEN `dispatch_tasks_changed`) behind `sibyl-dispatch-listener.service`. CLI: `sibyl dispatch`. |
| `src/sibyl/db.py` | PG connection pool (SibylDatabase). |
| `src/sibyl/cache.py` | TTLCache (monotonic). |
| `src/sibyl/log_config.py` | structlog config + log_timing() context manager. |
| `deploy/` | 396 systemd units (220 system + 176 user), post-receive hook, 3 bootstraps. See `deploy/README.md`. |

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

## Before pushing

Run `just pre-push` before every push — it's the full local mirror of CI (ruff, mypy + pytest on the branch diff, config validate, OpenAPI/guard drift) and turns a ~25-min red CI cycle into a ~2-min local one. This is **proactive guidance** (best-effort).

The **enforced backstop** is two-layer, so a missed `just pre-push` can't ship red:
- **`pre-push` git hook** (`scripts/_session-prepush-gate.sh`, installed per-worktree by `new-claude-session.sh`) runs the *fast* ruff subset (lint + format) on every `git push` in seconds — the most common CI red, blocked before it reaches CI. Fail-open (never wedges a push on infra); bypass with `git push --no-verify`. Deliberately not the full gate (no pytest/mypy/OCaml — that'd be a multi-minute push blocker and would double-run the autodev worker).
- **CI** runs the complete gate on every PR; merge requires green.

Pattern: CLAUDE.md/guidance = "I should"; a hook = the harness *guarantees* it. Use both — see also the `_claude_git_pretool.sh` worktree-remove guard (Rule 0) + `_session-guard.sh` pre-commit.

## Dependencies

Core: httpx, websockets, cryptography, typer, rich, tomli, river, structlog, typing-extensions, pydantic, pyarrow, orjson, pyyaml, curl-cffi, urllib3, sdnotify
ML/Data: xgboost, pandas, numpy, scikit-learn, yfinance
Deep Learning: torch (ROCm 6.4 on linux via the `pytorch-rocm` index + `pytorch-triton-rocm`; plain torch on darwin). 7 DL modules auto-detect GPU via `_get_device()`. XGBoost GPU does NOT work on AMD/ROCm — silently falls back to CPU.
Optional extras (pyproject `optional-dependencies`): claude (anthropic), nfl, prefect, orchestration, duckdb, mlb (pybaseball), crypto-ml, deep, fomc-nlp, rl, dashboard (fastapi+uvicorn), visual-audit, openclaw, ibkr (ib_async), public (publicdotcom-py), db, ops, serving, rag, prod, dev
Dev: pytest, ruff, mypy

## Data Ingestion

### R Scripts (`src/sibyl/domains/nfl/ingestion/`)

NFL ingestion via nflreadr R scripts (`ingest_{pbp,current_season,tracking,injuries,coaching,qbr,bulk}.R`) → games/plays/nextgen/injuries/rosters/snap_counts/etc. Per-script table mapping in `src/sibyl/domains/nfl/ingestion/`. All use delete-season-then-insert (idempotent).

### Database Notes

- PostgreSQL runs as Docker container `sibyl-db-1` (TimescaleDB `latest-pg16`) on localhost:**5432** (`DB_PORT_EXTERNAL` overrides the host port, default 5432; matches gmk prod). Start with `docker compose up -d db` from repo root (Docker daemon must be running). Connection settings live in `.env` (`DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD`). `sibyl db status` shows the configured connection + current alembic revision; `sibyl db migrate` applies migrations to head.
- `rosters_weekly` is the storage table; `rosters` is a VIEW aliasing `gsis_id` → `player_id`
- nflfastR writes R `logical` → PostgreSQL `boolean` (not int) — UNION queries must match types
- All R scripts use delete-season-then-insert pattern for idempotent loads
- **System tables** (migration 003): `model_registry`, `research_registry`, `paper_trading_state` (+ positions/pnl_history/tracked_orders), `allocation_state`, `sibyl_events` — shared pool via `src/sibyl/db.py` (max 5 connections)
- Backend selection: `SIBYL_REGISTRY_BACKEND=pg` enables PG for model/research registries (default: `json`). **gmk production runs `pg`** as of the ADR-011 Phase-1 cutover (2026-06-02): the registry source of truth is PostgreSQL, `models/registry.json` is gitignored + regenerated on demand via `sibyl model export-json`, and the flywheel no longer commits it to gmk's `main` (closes the prod-`main` divergence). Models still live on disk and the live-order path is `model_dir`-pinned (registry-independent). Backfill via `scripts/migrate_json_to_pg.py` carries `dl_expert` tags (the ADR-005 gate stays at its real count) and coerces research `priority` to the 1-5 range (migration `033`). Runbook: `docs/runbooks/adr011-registry-pg-cutover.md`.
- `sibyl_events` has AFTER INSERT trigger for auto `pg_notify()` — powers PgEventBus cross-process delivery
- Migration: `uv run alembic upgrade head` then `uv run python scripts/migrate_json_to_pg.py`

## Stats

> Counts drift fast — treat as a snapshot. Audit history, production-hardening enumeration, and infra growth detail live in `docs/SESSION_LOG.md`; load-bearing hardening internals in `docs/KEY_CLASSES.md`.

- ~1058 Python src + 42 R + 7 SQL + 6 Stan + 223 OCaml + 396 deploy units (220 system / 176 user), ~342K LOC src, 36 alembic migrations
- ~22K unit (collected) + 613 integration tests, CI green
- Exchanges: Kalshi (live, $100), Polymarket (waitlist), Alpaca (paper), Kraken, IBKR/ForecastEx, Public.com (primary, SDK-wrapped)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- **Production models** (6): Crypto v16b (53 ft, 84.49% acc), NFL v3 (418 ft, 61.8% acc), Equities v7 (97 ft, IC=0.139, IR=1.056, LightGBM LambdaRank 252d), Economics Bayesian v3, MLB v2, NHL v1 (+ NHLFuturesModel), Weather v2. **Shadow** (1): Equities v8_use_meta_features (IC=0.158, IR=1.221, PBO=0.0, meta-features; soak vs v7 — v8c residualized variant demoted). Retention: `models/CLEANUP_POLICY.md`.
- Research registry: ~408 items / 22 categories; ResearchScout: 35 sources in `configs/research_sources.toml`, IDF-weighted dedup

> Full session-by-session changelog: `docs/SESSION_LOG.md`

## OCaml Sibyl-DX (Derivatives Engine)

Located in `ocaml/` — runs alongside Python via file-based IPC (`/tmp/sibyl-dx/`).

- **OCaml handles**: Pricing (BS, SVI, SABR, Heston, Rough Heston), Greeks, delta hedge, deep hedger (NN policy), vol arb, market maker (Avellaneda-Stoikov), execution (Almgren-Chriss/TWAP/VWAP)
- **Python handles**: ML signals, domain logic, model training, deep hedge training (CVaR loss)
- **Risk hierarchy**: Kill Switch → VPIN → LiquidityGate → Greeks Risk → Position Limits → DataQualityGate → CVaRGate → MarginGate → Execute. Production readiness: graceful shutdown, preflight checks, margin gate, partial fills.
- **Strategies**: delta hedge, deep hedger (Bühler et al. 2019, NN policy + analytical fallback), vol arb (SVI/SABR/Heston/Rough Heston), market maker (Avellaneda-Stoikov), edge harvester (IPC-fed contract edges), arb executor (cross-exchange Kalshi↔Polymarket), copy trader (Polymarket wallet mimicry via IPC leader signals)
- **Festina source writers** (`lib/trading/festina_writer.ml`): emit `{vol_term,vrp,stress_headroom}.json` from a calibrated SVI surface via `sibyl-dx festina-write`. `vol_term` is real SVI math; `vrp` + `stress_headroom` are **sign-honest proxies** until realized-vol + Heston tail land. Detail in `docs/SESSION_LOG.md`.
- **IV inversion fallback** (`lib/trading/live_surface.ml::effective_iv`): when chain `c.iv = 0` (free Alpaca, OPRA gated), invert IV from mid via Newton-Raphson; pairs with `spot_prices.json` (`scripts/spot_prices_service.py`).
- **Exchange**: Deribit REST+WS+HMAC, Alpaca REST (OCC options + equity, paper/live), Kalshi REST (RSA-PSS auth), Polymarket CLOB REST (HMAC-SHA256 auth), Paper, Backtest (timeline-based)
- **Edge pipeline**: Python `edge_scanner_service.py --arb` writes edges+arbs to IPC → OCaml reads, filters, executes
- **Regime**: Two-axis regime state (direction from Python HMM via IPC × volatility from native rolling percentile), 3×3 multiplier adapter, IPC-primary with native fallback
- **Flash crash**: Composite CUSUM+VPIN+spread blow-out detector, auto-trips kill switch with 600s cooldown
- **Build**: `cd ocaml && eval $(opam env) && dune build && dune test`

## Dashboard hardening — operative knobs

Full 2026-05-24 audit-closeout narrative (6 changes + new endpoints/pages + WAD footers) is in `docs/SESSION_LOG.md`. Still-operative knobs:

- **`STALE_GRACE_FACTOR = 1.5`** (`src/sibyl/monitoring/ops_dashboard.py`) keeps daily-cadence sources `warn` (amber) in the 24h-36h band instead of `stale` (red) at the cadence boundary.
- **`TradeApprovalGate` modes** (`off`/`observe`/`live`) in `LiveTrader._trade_approval_check`; `sibyl-paper-crypto.service` pinned to `observe` (ADR-005 PROMOTE asymmetry: paper→shadow autonomous, shadow→live gated).
- New endpoints (all `portal_routes.py`): `/api/portal/{futures,dx-live,festina/ocaml-outputs,rolling-ic,calendar/24h,lessons/embeddings_status,deep-hedger}`. New page `/portal/futures` (nav `g u`).
- **Operator gotcha**: `git pull` on gmk is plain `git pull`; `scripts/sync_user_units.sh` syncs user-scope units; system-scope units need `sudo cp` + `sudo systemctl daemon-reload`. **Persistent daemons (dispatch-listener, dashboard, paper-*) import `sibyl` once at startup — a bare `git pull` leaves them on stale code.** A post-merge hook (`scripts/install_post_merge_hook.sh`, install once on gmk) now auto-restarts stale daemons after a pull via `scripts/restart_stale_daemons.sh` (staggered, soak-safe, defers to `deploy-local.sh` when migrations change).

## Local Development Services

**First-time Mac setup:** see [`docs/DEV_SETUP.md`](docs/DEV_SETUP.md). Short version: `cp .env.example .env && just dev-up` (bootstrap `scripts/sibyl-dev-bootstrap.sh` is idempotent). `just` lists all dev recipes.

Ops Dashboard runs as systemd user service `sibyl-dashboard.service` on port 8271 (enabled at login, auto-restart). Manage via `systemctl --user {start,stop,restart} sibyl-dashboard`; tail with `journalctl --user -u sibyl-dashboard -f`. **Restart after code changes** — it does not auto-reload on `git pull`.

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

**One git worktree per concurrent session — never work in the shared main checkout.** The `sibyl` shell alias is worktree-first, and the PreToolUse guard makes the main checkout git-read-only (see below). Helpers:

| Command | Purpose |
|---|---|
| `sibyl <tag>` (shell alias, `~/.zshrc`) | **Default entry point.** Runs `new-claude-session.sh <tag>`, then `cd`s into the worktree and launches `claude` — one isolated session in one command. `sibyl` alone → throwaway native `claude --worktree`; `sibyl -m`/`--main` → read-only main checkout. |
| `scripts/new-claude-session.sh <tag> [base]` | Create `../sibyl-<tag>/` worktree on `claude/<tag>-YYYY-MM-DD` branch (off `main` by default). Installs the per-worktree pre-commit guard. **Sets `commit.gpgsign=false` per-worktree** so AFK Claude commits don't hang on Yubikey touch. Registers in `~/.claude/plans/active-sessions.json`. |
| `scripts/end-claude-session.sh <tag> [--pr] [--keep-branch]` | Push unpushed commits, remove the worktree, **delete the local branch** (work stays on origin), deregister. `--pr` opens a draft PR via `gh pr create`. `--keep-branch` skips the local-branch delete. Remote branch is auto-deleted by GitHub when its PR merges (`delete_branch_on_merge` enabled). |
| `scripts/install-session-hook.sh [path]` | Re-install the pre-commit guard into an existing worktree (run after guard logic changes). |
| `just pre-push` | Local mirror of CI gates: ruff check/format, mypy + pytest on the branch's diff vs `origin/main`, config validate, OpenAPI drift. ~2 min vs ~25 min waiting for CI. |
| `just session-gc [-- --apply]` | Sweep `~/.claude/plans/active-sessions.json` of dead worktree entries (terminal crash, manual `rm`). Dry-run by default; pass `-- --apply` to mutate, `-- --apply --prune-stale-branches` to also drop matching local branches. |

The pre-commit guard (`scripts/_session-guard.sh`) reads `.claude-session.json` at the worktree root and refuses commits if (a) branch ≠ session's owner branch, (b) cwd ≠ session's worktree path, (c) another session in the registry claims the same branch. Bypass with `git commit --no-verify` or `SIBYL_SESSION_GUARD_DISABLE=1`. Missing `jq` is a hard failure (was silent noop until 2026-05-17). Worktrees without `.claude-session.json` (legacy main, subagent worktrees) are unaffected.

**Main checkout is fully git-read-only for sessions (PreToolUse, 2026-05-29/30).** `scripts/_claude_git_pretool.sh` is the **single enforcement layer** — the only hook that can actually block a tool call. From the **primary** worktree it denies branch switches and **all** index/history mutation (`add`/`reset`/`commit`/`merge`/`rebase`/`stash`/`cherry-pick`), *including commits to `main`* — so `sibyl -m` is genuinely read-only and every real edit happens in a worktree. The predicate is **branch-name-agnostic** — "is this the primary worktree?" (`git rev-parse --git-dir == --git-common-dir`), not a `claude/*` glob (closing the 2026-05-29 hole where a `claude/…` branch renamed to a bare name slipped past the prefix check). `git worktree add`, `fetch`, `pull`, `status`, `log`, `diff` stay allowed, so the worktree workflow + inspection work normally.

- **Two escape vars only**: `SIBYL_SESSION_GUARD_DISABLE=1` (master kill-switch — turns off *every* guard) and `SIBYL_ALLOW_MAIN_GIT=1 <git cmd>` (targeted, for deliberate main maintenance). ⚠️ `SIBYL_SESSION_GUARD_DISABLE` is a per-command escape, **not** something to export globally — if it leaks from your launching shell it silently disables all protection; `session_start_assert.sh` now warns loudly when it's set process-wide.
- **Legacy guards retired** (`sibyl-branch-guard.sh`, `sibyl-session-enter-guard.sh`) — subsumed by the read-only-main pretool + the worktree-default `sibyl` alias. Run `scripts/retire_legacy_guards.sh` once after this merges (removes their global registrations, idempotent + reversible).
- **Regression test**: `scripts/test-session-guards.sh` (26 cases, hermetic) — wired into `just pre-push` + the CI `workflow-lint` job so the guards can't silently rot.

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
