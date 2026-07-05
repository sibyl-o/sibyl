# Sibyl — Project Overview

## Purpose
Sibyl is a **domain-agnostic prediction market trading system** that pivoted in ADR-002 (2026-04-18) to disciplined weekly equity value investing as its production thrust. Domain-plugin architecture remains; prediction-market trading is now research-substrate, not live-routed.

## Architecture
```
Pipeline: MarketData → Strategy → RiskManager → TradeExecutor → Exchange
                                                      ↓
                                    PnLTracker ← DrawdownMonitor
                                         ↓
                                  TradeLogger + AlertManager
```

### Festina Operating Mode (ADR-002, production thrust)
Weekly Tuesday cadence, value-investing discipline:
1. `sibyl festina backfill-autofit` (Tue 02:00 ET, systemd) — walks 18mo of `festina_runs`, joins to T+90d excess returns vs SPY, snapshots per-source IC stats into `festina_source_stats`
2. `sibyl festina run` (Tue 09:00 ET, systemd) — fires sources (equities_v7 LambdaRank, accumulation, UW dark-pool/insider/options-flow), conviction composite blends them, persists `festina_runs` + shadow portfolio
3. `sibyl festina gate` — interactive HOLD/WATCH/TRIM/EXIT operator review, writes `operator_override` JSONB
4. `sibyl festina allocate --run-id LATEST` — long-only convex QP (scipy SLSQP) producing target weights with sector caps, cardinality, turnover penalty
5. `sibyl festina execute --paper` — diff target weights vs `PublicClient.get_positions()`, idempotent ledger keyed on `(run_id, ticker, side)`, reduce-only sells, sells-before-buys

### Domain Plugin System
- `DomainPlugin` ABC → `PredictionModel` + `ContractParser`
- Contracts routed via `ContractParser.can_handle()`
- Seven domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities

### Exchange Abstraction
- `markets/` — ABCs (MarketClient, Order, Position)
- `exchanges/kalshi/` — Kalshi (RSA-PSS auth)
- `exchanges/polymarket/` — Polymarket (HMAC-SHA256, US access via polymarket.us)
- `exchanges/alpaca/` — Alpaca (API key, fractional shares, paper/live, options)
- `exchanges/kraken/` — Kraken (HMAC-SHA512 nonce)
- `exchanges/ibkr/` — IBKR TWS (socket to IB Gateway, equities/CME futures/ForecastEx)
- `exchanges/public/` — Public.com (SDK-wrapped, primary brokerage, commission-free, Festina executor target)
- `markets/paper_client.py` — Paper trading (exchange-agnostic)

## Key Design Decisions
- **Prices in cents**: 1-99¢ = 1-99% implied probability, all P&L in integer cents
- **No scipy at the Festina layer**: pure-Python `_stats.rank_correlation`/`average_ranks` shared across autofit + composite-IC backtest. scipy.optimize used only for allocator SLSQP.
- **PEP 517 src layout**: `src/sibyl/` prevents accidental local imports
- **Pure planner / impure CLI split** for multi-collaborator features (Festina-validated): planner is pure, returns data; CLI does I/O
- **TOML config**: Cascade `/etc/sibyl/config.toml` → `~/.config/sibyl/` → `./sibyl.toml` → explicit path → `SIBYL_CONFIG` env
- **systemd ready**: LiveTrader sd_notify watchdog, SIGTERM/SIGUSR1 handlers

## Stats (as of 2026-07-05 — fast-domain flywheel Phase 0+1 shipped: options sleeves + in-process shadow forecaster)
- ~1179 Python source files + 50 R + 7 SQL + 6 Stan + 235 OCaml (lib+test) + 432 deploy units (232 system / 200 user) + 1488+ test files
- ~393K LOC src, 50 alembic migrations
- ~26.5K unit tests (collected) + 722 integration tests, CI green
- **🏛️ v1.0.0 GA SHIPPED 2026-06-15** (ADR-006 — all 12 C-criteria met; `just release-check` = READY; signed `v1.0.0` tag + GitHub release; gmk deployed to the release; in-tree version now `1.0.1-dev`). ADR-006 status = Met. Sentry error reporting active (`src/sibyl/observability.py`, #814, DSN-gated).
- **v1.1 (post-GA, 2026-06-16): the autonomous merit-promotion flywheel CLOSES end-to-end.** A settlement→anomaly→hypothesis can now become a *computable* challenger that trains a real variant and can beat v7 on merit → auto-promote-to-shadow (capital still ADR-005 gated). Shipped: slice-2/3 `feature_additions` train-on-demand (#964, `tournament_registry._equities_scorer` trains a cheap variant into `models/<challenger>/`); synthesizer emits computable features (#965, new `domains/equities/feature_catalog.py` oracle = extractor∪v7, emission-time catalog validation in the hyp→tour bridge, catalog-grounded synthesizer prompt, deterministic `propose_underused_equities_features.py`); gmk cleanup (#966 — autopilot retrain/canary verified LIVE in system scope, 8 cross-scope double-fire units deduped, stale v8c soak/canary retired → drift `double_fire:0`). Canonical: `docs/ROADMAP.md` §flywheel-finish.
- **ADR-021 (2026-06-28): measurement-first flywheel — honest re-labeling + the measurement keystone.** A flywheel audit + 7-model panel found the loop earns **$0 by construction** with no way to measure model improvement (`SettlementEvent` carries no model identity; `PerModelTracker` buckets by domain not model). Phase 0 (#1107–#1114, #1116, #1117) re-labeled the "autonomous learning flywheel" as a research-generation + challenger-evaluation system, deactivated cruft (Hermes procedural-memory quarantined, LLM free-association demoted) + fail-closed the DSR/overfitting gate + replaced a fabricated psi=0.31 with a real drift signal. **Phase 1 keystone** built the first model-attributed longitudinal quality series: `learning/alpha_event_ledger.py::AlphaEventLedger` (migration 039 `alpha_event_ledger`+`model_performance_series`; two-phase `record_prediction`→`mark_settled` provenance write, #1115), `monitoring/scoreboard.py::ScoreboardSubscriber`+`compute_scoreboard` (NFL binary Brier/log-loss/ECE/rank-IC, portal `/api/portal/rolling-ic` sidecar, #1118), and `compute_scalar_bracket_scoreboard`/`ScalarBracketResult`+RPS primitives in `scoreboard_metrics.py` (crypto event-level RPS, migration 040, #1122). Detail: `docs/adr/021-measurement-first-flywheel.md`, handoff `session_handoff_2026-06-28_adr021-phase0-1-scoreboard`.
- **Fast-domain flywheel Phase 0+1 (2026-07-04/05, #1199/#1201/#1202/#1203):** starts closing the ADR-021 actuation/measurement gap for crypto. Phase 0 = per-strategy options sleeve-NAV attribution (`trading/sleeves/`: `OptionsSleeveLedger`/`SleeveState`, `mark_sleeve`/`nav_cents`, `scoring.py::score_sleeve`) replaying the strategy-tagged `data/options_trades.jsonl` (shared writer `execution/options_trade_log.py`, threaded through `FillTracker`) into per-strategy `model_performance_series` PSR points (domain "options"). Phase 1 = in-process `ShadowForecaster` (`execution/shadow_forecaster.py`, panel-reviewed "ADR-023" Option B — no formal ADR doc yet) that scores a domain's `shadow_production` model on production's own tick/context under its own ledger identity, plus `monitoring/scoreboard_pairs.py::crypto_paired_comparison_ledger` (full `(model_id, model_version)`-keyed paired RPS). DEPLOYED to gmk + live-verified (shadow identity `crypto_20260704_1900` accruing vs `crypto_v16b`); gate-wiring into `live_confirmation`'s mandatory gate is **PR #1205, still OPEN, not merged**. See handoff `session_handoff.md`.
- 7 exchanges + paper: Kalshi (live), Polymarket (waitlist), Alpaca (paper), Kraken, IBKR, Public.com (primary), Bybit, Tradier
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities (+ futures plugin, ADR-003)
- 6 production models: NFL v4 (92 features, 62.5% holdout acc, AUC 0.677 — promoted 2026-06-21, supersedes v3/418ft), Crypto v16b (53 features, 84.49% acc, 0.934 AUC), Economics Bayesian v3 (15 features, Rhat 1.004), Equities v7 (97 features, IC=0.139, IR=1.056, LambdaRank 252d), MLB v2, NHL v1, Weather v2 (bias-corrected GFS)
- Equities v8_use_meta_features SHADOW_PRODUCTION (IC=0.158, IR=1.221, PBO=0.0, meta-features; soak vs v7 — v8c residualized variant demoted)
- Research registry: 408 items across 22 categories (342 implemented, 65 proposed, 1 superseded)
- Model registry: PG-backed since ADR-011 cutover (registry.json gitignored, NOT in repo; ~148 models in PG); 57 model dirs on disk
- Migrations 004-007 add Festina tables: `festina_runs`, `festina_shadow_positions`, `festina_composite_stats`, `festina_source_stats`
- MCP servers: public (brokerage, ~19 tools), expert-panel (Gemini/OpenAI/Codex), firecrawl, finnhub, alphavantage, massive
- OCaml sibyl-dx: pricing/Greeks/vol arb/market making, Deribit+Alpaca+Kalshi+Polymarket exchanges (kept as Greeks library for equity options overlays per ADR-002)
- Non-indexed languages (no LSP — use `read_file` directly):
  - **SQL** (7 files): `docker/04-system.sql`, `domains/nfl/ingestion/schema.sql`, `domains/nhl/schema.sql`, `domains/mlb/schema.sql`, `domains/mlb/ingestion/schema_boxscores.sql` + 2 newer tables
  - **Stan** (6 files): `domains/economics/bayesian/regime_switching.stan`, `domains/economics/bayesian/single_regime_distributional.stan`, `domains/economics/bayesian/regime_switching_distributional.stan`, `domains/equities/bayesian/equities_sector_regime.stan`, `domains/mlb/bayesian/mlb_hierarchical.stan` + 1 newer model
  - **Proto** (1 file): `src/sibyl/serving/proto/sibyl_serving.proto` (gRPC model serving definition)
