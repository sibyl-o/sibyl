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

## Stats (as of 2026-07-24 — counts via `just stats`)
- ~1220 Python source files + 84 R (r_strategies/: 37 discoverable wave-2-P1 sleeves [35 scoring + 2 null] + shared _common.R + 3 retired) + 7 SQL + 6 Stan + 249 OCaml (lib+test) + 473 deploy units (238 system + 235 user) + 1658 test files
- ~408K LOC src, 55 alembic migrations
- **R-strategy wave-2 (#1448 Phase 0, #1466 Phase 1)**: Phase 0 fixed 3 latent promotion-gate blockers (pred_std floor rescaled to return-vol units, `model_id_for` registry-prefix fix, self-promotion-refusal fix on empty R-sleeve lineage) that had made `rstrat` shadow-promotion structurally impassable since wave-1; added `roster.toml` sidecar manifest, net-of-cost scoring, contract-v2 weights emission (`Σw·r == return` reconciliation, 1e-9), ever-tried `n_trials` floor, parallel runner (`--workers 4`), retire CLI, 2 frozen null sleeves. Phase 1 added 12 new sleeves (SSA/MSGARCH/EMD/fastICA/dtwclust/rEDM/range-vol themes; `GAS` found archived off CRAN, substituted via `rugarch`), a shared `rstrat_scaled_ew_book` timing-sleeve helper, a live 4-leg price-cache splits audit (found CRWD's pre-2023-06-29 prefix ~4× mis-scaled — OPS ticket 2368, not a split), survivor-universe leaderboard stamp. Both phases panel-reviewed pre-implementation + per-task adversarial code review. See `r_strategies/README.md`.
- **2026-07-04→08: ADR-023 fast-domain honesty layer COMPLETE (#1199..#1226).** 12 pre-registered strategy sleeves live (10 OCaml `sibyl-strat@` arms + 2 Python challengers) with per-strategy net-of-cost NAV attribution, NBBO-mid booking + forward NBBO capture, family-PSR + global-counter DSR, `control_1n` 1/N falsification backstop, circular-block-bootstrap paired tests + per-run BH-FDR (first `benjamini_hochberg` call site), observe-only PBO sidecar + structured kill criteria (staged demotion ladder, operator-gated), put-write benchmark (realized-step, live 558 rows). Falsification bar (ADR-023): paired excess over control_1n + DSR surviving global n_trials — decidable ~2026-08-19 when the 30-obs floor lifts. Also 2026-07-07: crypto vol 4-link dead chain fixed (#1217-#1222 — DVOL-based live IV, SVI/eSSVI surface features non-NaN first time ever); dx-paper T1-T3 hardening + pre-flight us_equity scoping (#1212-#1218).
- **2026-07-09: WAVE-3 shipped (#1239-#1245) + FIRST full flywheel cycle recorded.** Decision protocol LOCKED (`docs/preregistration/2026-08-19-decision-protocol.md`, #1240 — BH q=0.10 per family per direction at Aug-19/monthly looks, Gate1 BH-p<0.10 + Gate2 DSR≥0.95, preset freeze, ratio_spread ≥Aug-20). NBBO capture un-starved (#1241 fallback book fetch; 21/21 lines had been null) + §6 weekly fill-calibration harness (Fri 23:05 UTC). Futures MOP-vs-vanilla paired artifact live (#1242, Family B #3, informational-only). Watchdog crash-loop fixed (#1243 — the two 300s-tick arms had SIGABRT-looped since first deploy, 2/12 sleeves DOA; sliced inter-cycle wait, live-verified). Per-leg `filled_qty` schema (#1244, ratio_spread §7 prep, rollback-mirrored checkpoints). 7 HIGH dependabot cleared (#1245 lock-only). First-cycle evidence (§8): 12/12 sleeve series first real return rows 2026-07-09, control_1n −0.43%/10 strategies, points_written=0 (30-obs floor holding), first futures_paired.json honest at n=2. First PUBLISHED PSR/p-values ~2026-08-19.
- **2026-07-01: ALL domains wired to the ADR-021 flywheel (#1173-#1181, merged + gmk-deployed + live-verified).** Keystone #1175: ledger-driven signal-settlement re-key (weather/nhl/nfl starvation was ONE config-identity bug class; weather 0→37 settled first post-deploy cycle). Crypto = two-stage gate (#1174 backtest Δ-Brier-skill entry + #1178 live paired-Brier confirmation, advisory-first). NFL settler over the existing `games` table (#1176). Economics record-once + settleable-only universe (#1177; was ~230 dup rows/day + strike-less fictions). Futures/options strategy-PnL series into `model_performance_series` (#1179: PSR/expectancy, honesty gates, `:sim` discriminator; first points Jul 4/7 timers). Weather cold-start warm-up (#1181: one-blind-cycle-per-restart race killed). Weather book cleaned: 7 stranded June positions settled at authoritative Kalshi NO + MESM26 excised (invariant exact). Weather CRPS scorer remains operator-gated; shadow→live remains operator-gated (ADR-005).
- **🏛️ v1.0.0 GA SHIPPED 2026-06-15** (ADR-006 — all 12 C-criteria met; `just release-check` = READY; signed `v1.0.0` tag + GitHub release; gmk deployed to the release; in-tree version now `1.0.1-dev`). ADR-006 status = Met. Sentry error reporting active (`src/sibyl/observability.py`, #814, DSN-gated).\n- **v1.1 (post-GA, 2026-06-16): the autonomous merit-promotion flywheel CLOSES end-to-end.** A settlement→anomaly→hypothesis can now become a *computable* challenger that trains a real variant and can beat v7 on merit → auto-promote-to-shadow (capital still ADR-005 gated). Shipped: slice-2/3 `feature_additions` train-on-demand (#964, `tournament_registry._equities_scorer` trains a cheap variant into `models/<challenger>/`); synthesizer emits computable features (#965, new `domains/equities/feature_catalog.py` oracle = extractor∪v7, emission-time catalog validation in the hyp→tour bridge, catalog-grounded synthesizer prompt, deterministic `propose_underused_equities_features.py`); gmk cleanup (#966 — autopilot retrain/canary verified LIVE in system scope, 8 cross-scope double-fire units deduped, stale v8c soak/canary retired → drift `double_fire:0`). Canonical: `docs/ROADMAP.md` §flywheel-finish.
- **ADR-021 (2026-06-28): measurement-first flywheel — honest re-labeling + the measurement keystone.** A flywheel audit + 7-model panel found the loop earns **$0 by construction** with no way to measure model improvement (`SettlementEvent` carries no model identity; `PerModelTracker` buckets by domain not model). Phase 0 (#1107–#1114, #1116, #1117) re-labeled the "autonomous learning flywheel" as a research-generation + challenger-evaluation system, deactivated cruft (Hermes procedural-memory quarantined, LLM free-association demoted) + fail-closed the DSR/overfitting gate + replaced a fabricated psi=0.31 with a real drift signal. **Phase 1 keystone** built the first model-attributed longitudinal quality series: `learning/alpha_event_ledger.py::AlphaEventLedger` (migration 039 `alpha_event_ledger`+`model_performance_series`; two-phase `record_prediction`→`mark_settled` provenance write, #1115), `monitoring/scoreboard.py::ScoreboardSubscriber`+`compute_scoreboard` (NFL binary Brier/log-loss/ECE/rank-IC, portal `/api/portal/rolling-ic` sidecar, #1118), and `compute_scalar_bracket_scoreboard`/`ScalarBracketResult`+RPS primitives in `scoreboard_metrics.py` (crypto event-level RPS, migration 040, #1122). Phase 1 done AS INFRASTRUCTURE; 24–48h live-point validation pending. Detail: `docs/adr/021-measurement-first-flywheel.md`, handoff `session_handoff_2026-06-28_adr021-phase0-1-scoreboard`.
- ~27.6K unit + 775 integration tests (PR-gated + nightly on main tip per COR-9)
- 9 exchanges + paper: Kalshi (live), Polymarket (waitlist), Alpaca (paper), Kraken, IBKR, Public.com (primary), Tradier (equities+options, sandbox/live), Ironbeam (CME futures execution), Bybit (standalone — crypto perp/LOB capture)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities (+ futures plugin, ADR-003)
- 6 production models: NFL `nfl_lf4_20260711` (88 features, acc 0.636/AUC 0.678 — LF-v4 rebaseline, ADR-024), Crypto v16b (53 features, 84.49% acc, 0.934 AUC), Economics Bayesian v3 (15 features, Rhat 1.004), Equities v7 (97 features, IC=0.139, IR=1.056, LambdaRank 252d), MLB `mlb_20260712` (honest rebaseline, first gate-passing auto-promotion — version 0 in PG), NHL `nhl_honest_20260711` (leak-removed rebaseline, ADR-025 — version 0), Weather v2 (bias-corrected GFS). NOTE (ADR-025 §4, 2026-07-16): mlb/nhl production IDs are version 0 with ledger rows keyed model_version=0 — a real identity, not a bug (the sports promotion gate's incumbent-window check treats version≥0 as valid).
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
