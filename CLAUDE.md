# CLAUDE.md — Sibyl: Prediction Market Trading System

## Serena

At the start of every session, activate Serena for code intelligence:
```
call mcp__plugin_serena_serena__activate_project with project="sibyl"
```
Use Serena's symbolic tools (`find_symbol`, `get_symbols_overview`, `find_referencing_symbols`) for navigating the 1000+-file codebase instead of grepping entire files.

## Overview

Sibyl started as a domain-agnostic prediction-market trading system — a fork of the Kalshi trading modules from nfl-analytics, redesigned to support any binary contract market. **Equities v7** (LightGBM LambdaRank cross-sectional ranker, Rank IC=**0.0474** / IR 1.331 — the **ADR-028** 2026-08-04 rebaseline onto real shared-calendar cross-sections; the widely-quoted 0.139 was an artifact of per-ticker phase sampling and is retired) is the canonical primary production strategy, run under the **Festina operating mode** (weekly cadence, conviction composite, shadow portfolio, HOLD/WATCH/TRIM/EXIT gate). Per **ADR-004 (2026-05-09)** the production surface is now multi-domain — non-equity domains may promote to live routing via a per-domain gate. Per **ADR-005 (2026-05-10)** the settlement → anomaly → research_queue → tournament → leaderboard → auto-promote-to-shadow loop runs on cron; live capital allocation requires explicit `/promote_from_shadow` sign-off. **Honest framing (ADR-021, 2026-06-28):** this is a research-generation + challenger-evaluation system, not yet a value-producing "autonomous learning flywheel" — its actuation half (auto-promotion flips a registry *label* nothing on the live order path reads) and its measurement half (shadow-soak metrics; starved per-domain settlement streams) are incomplete, so the loop earns **$0 by construction** (the surface is 99% paper). See `docs/adr/021-measurement-first-flywheel.md`. Per **ADR-003 (2026-05-02)** centrally-cleared futures sit as a parallel production layer above the equity book.

## Strategic Direction (see `docs/adr/012-deep-hedger-unfreeze.md`, `005-autonomous-multi-domain-learning.md`, `004-multi-domain-fanout.md`, `003-futures-overlay-layer.md`, `002-festina-operating-discipline.md`)

- **Primary production**: Equities v7 factor model + Festina operating mode. Engineering attention budgets favor v7 features, v8/v9 challengers, the Festina executor.
- **Multi-domain production (ADR-004)**: All 7 domains (NFL, MLB, NHL, Weather, Economics, Crypto, Equities) run per-domain paper-trading + challenger-evaluation loops. Per-domain promotion to live routing is gradient — paper → shadow auto-promotes a registry label, shadow → live requires operator `/promote_from_shadow` plus the ADR-004 §7 criteria (4-week paper soak, 100+ settlement events, manual reconciliation). No domain is live-routed today (the surface is 99% paper).
- **Research/challenger loop (ADR-005, honestly re-labeled by ADR-021)**: Settlement events drive anomaly→ticket→tournament→shadow-promotion on cron. This is a **research-generation + challenger-evaluation system, not (yet) a value-producing autonomous learning flywheel** — actuation (the auto-promoted `shadow_production` label has no live-order consumer) and measurement (incomplete shadow-soak metrics, starved per-domain settlement streams) are unfinished, so the loop earns **$0 by construction**. The generative machinery is real; the *claim* that it "gets smarter and trades on it" is corrected in `docs/adr/021-measurement-first-flywheel.md`. PPO RL execution agent and OCaml deep hedger NN training are explicitly deferred until ≥5 diverse DL experts ship (DirichletStacker re-enable threshold).
- **Fast-domain flywheel honesty layer (ADR-023, `docs/adr/023-flywheel-fast-domain-honesty-layer.md`)**: closes the ADR-021 actuation/measurement gap for crypto. Phase 0 (#1199/#1201) = per-strategy options sleeve-NAV attribution (`trading/sleeves/`) so dx-paper strategies sharing one Alpaca account get individual PSR series. Phase 1 (#1202/#1203) = in-process `ShadowForecaster` (`execution/shadow_forecaster.py`) that scores a domain's `shadow_production` model on production's own tick/context and records under its own identity — enabling `scoreboard_pairs.py::crypto_paired_comparison_ledger`'s perfect same-tick paired RPS. That ledger comparator is wired into `live_confirmation`'s gate (#1205, merged 2026-07-05); the DEFAULT `live_gate_mode` is `mandatory` (equities bound explicitly), but **crypto/economics/nfl/mlb/nhl are per-domain `advisory`** (autopilot.toml — a deliberate calibration posture; verified 2026-08-05, correcting an earlier "BOUND mandatory" claim here). #35 caveat: with the v18 density OFF the crypto bracket ladder is a pure lognormal with no learned parameters, so shadow-vs-production pairing is vacuous (Δ≡0) — the comparator now refuses numerically identical sets (`NUMERICAL_IDENTITY_REASON`) instead of auto-passing. Wave-3 pre-registration protocol: `docs/preregistration/2026-08-19-decision-protocol.md` (#1240).
- **Futures overlay (ADR-003)**: ES/MES on IBKR with TSMOM + beta overlay, in phased rollout. Allocated via `PortfolioOrchestrator` at a configurable `futures_share` (default 0.30) alongside Festina at `equity_share` (default 0.70).
- **OCaml DX engine**: Greeks library + edge harvester for equity-option overlays (covered calls on holds, cash-secured puts on watches). Standalone retail options market-taking remains retired per ADR-002 §1's microstructure argument.
- **Deep hedger cross-domain rollout (ADR-012)**: OCaml `Deep_hedger` NN unfrozen behind a fail-closed deploy gate (mirrors ADR-005 §5, `src/sibyl/trading/hedging/`). **No production weights ship until the gate passes** — OCaml + Python `EquityIndexBetaHedge` run analytical baselines until then (one JSON artifact, two hosts). `SIBYL_DEEP_HEDGER_BYPASS_GATE=1` for offline experiments. Detail: ADR-012 + `docs/KEY_CLASSES.md`.
- **Overlays off by default (2026-05-24 consolidation, prose in `docs/SESSION_LOG.md`)**: long-horizon MU override (`horizon_alignment.py` + `lead_time_signal.py`, PRs #368-370); cross-domain Bayesian priors (`cross_domain_priors.py`, 3 bridges, `docs/runbooks/cross_domain_priors.md`, PR #371); memory-pressure probe (`monitoring/memory_pressure.py` + `sibyl-memory-pressure.{service,timer}`, PR #366).
- **Revisit triggers**: see ADR-005 §Revisit triggers and ADR-002's preserved trigger (v7 rolling Rank IC < 0.08 for 2 quarters, or new retail venue with inside-quote fills). ⚠️ **That 0.08 is not interpretable on the shared-calendar basis.** ADR-028 rebaselined v7 to 0.0474 — below the floor — so as written the trigger would classify normal corrected-basis performance as decay as soon as the required two-quarter window exists. (Stated as the observable, deliberately: *why* 0.08 was originally chosen is not recorded, so "restate it on the new basis" may not even be the right remedy — the gate may need replacing rather than rescaling.) Do not evaluate the legacy 0.08; restatement is an ADR-028 follow-up.

### Equities model version policy

> **⚠️ ADR-028 (2026-08-04, PR #1644) invalidated every equities metric below that was computed before the 2026-08-04 rebaseline — Rank IC, IR and hit-rate alike.** `EquitiesModelTrainer._build_feature_matrix` sampled dates positionally *inside* the per-ticker loop, so the "cross-sections" a cross-sectional ranker trained and scored on held a median ~27 names out of 439. Those numbers are kept only for provenance and are individually tagged below. Rebaselined on real shared-calendar cross-sections: **v7 reports 0.0474 / IR 1.331** (deployed artifact, 50 periods × 431 names) and the **promotion gate bar is 0.0563 / IR 1.88** (v7's recipe retrained on the corrected basis — deliberately NOT the artifact's own number, which would be a second fictional bar in the opposite direction).
>
> **Which number do you compare a challenger against? The GATE BAR — 0.0563 / IR 1.88.** `0.0474 / IR 1.331` is the deployed artifact's measured performance and is for *reporting* only; it is never the promotion threshold. The gate is deliberately HARDER than beating what is deployed, so do not "simplify" the two into one number later.
>
> See `docs/adr/028-equities-cross-section-rebaseline.md` + `models/equities_v7/metadata.json` (`invalidated_metrics_pre_2026_08_04`). (IR *rose* while IC fell because full 431-name cross-sections are far more stable per period, even though per-period IC dropped — that is expected, not a second anomaly.)

- **v7** = canonical production. Frozen. `LiveTrader(mode='production')` reads only v7.
- **shadow** = the current `shadow_production` model — now `equities_v8_use_meta_features` (IC=0.158, IR=1.221, PBO=0.0); the earlier `v8c` residualized variant was demoted. Paper soak vs v7; cannot auto-promote to live without operator approval + full gate (IC, IR, hit, corr-vs-v7, DSR, PBO).
- **v8 levers** (`residualize_target` + `rank_normalize` + `use_meta_features`, all three on simultaneously) **⚠️ PRE-ADR-028, INVALIDATED — no corrected-basis conclusion exists.** They *appeared* to degrade vs v7 (rank_ic 0.1094 / IR 0.804 / hit 0.831 on 2026-05-02) but every one of those figures sits on the per-ticker-phase basis, so "empirically degrade" is not a claim those numbers can currently support. Forensic at `docs/audits/equities_v8_levers_forensic.md`. **Keep defaults False** — as a conservative pending-retest policy, not as a supported conclusion. Ablate one-at-a-time, and score on shared-calendar cross-sections.
- **v9 candidates** (`v9_20260428`, `v9_20260430`) auto-promoted on the IC-ratio≥1.05 gate; treat as **experimental** until the full 6-metric gate passes. **⚠️ PRE-ADR-028** — that historical auto-promotion is not evidence of clearing the corrected-basis gate and needs re-scoring. (`v9_20260430` is also unverifiable in this checkout: `models/` holds `equities_v9_20260428` and `equities_v9_20260510_fmpfix`, no `_20260430` — confirm against the gmk PG registry.)
- `configs/paper_equities_v8c.toml` and `paper_equities_v14.toml` are research configs, not promotion paths. Never auto-route to a live exchange.

## Architecture

Pipeline, domain-plugin routing, and the per-exchange client layout are
derivable from the tree: see the Module Map below, `src/sibyl/markets/README.md`
(ABCs), `src/sibyl/exchanges/` (one dir per venue), and `docs/KEY_CLASSES.md`.
Non-obvious auth/product quirks per venue live in `.claude/rules/exchanges.md`.

## Module Map

> Full class catalog with descriptions: `docs/KEY_CLASSES.md`. Rows below are one-line purpose summaries; consult KEY_CLASSES.md for the per-class breakdown.

| Module | Purpose |
|--------|---------|
| `src/sibyl/markets/` | MarketClient ABC + Order/Position dataclasses + paper client. |
| `src/sibyl/exchanges/` | One directory per venue (Kalshi, Polymarket, Alpaca, Kraken, IBKR/ForecastEx, Public.com, Tradier, Ironbeam, Bybit), each with its client + an `auth.py` `from_env()` factory. Per-venue env vars and the non-obvious auth/product quirks live in `.claude/rules/exchanges.md` (path-scoped, auto-loads on `src/sibyl/exchanges/**`/`markets/**`). `kalshi/dedup.py` = `BinaryPortfolio`/`EventId`/`BracketExposure`, the structural types that make a double-sided bet on one event unrepresentable. |
| `src/sibyl/trading/` | 10+ strategies, Kelly/portfolio allocators (HRP, BlackLitterman, Entropy Pooling, CEM), regime tactics, market-makers, alpha orthogonalizer, cost-aware rebalancer. Festina subpackage = ADR-002 production loop. `futures/` subpackage = the ADR-003 overlay engine room (`tsmom_strategy.py`, `equity_index_beta_hedge.py`, `macro_regime_overlay.py`, `mop_signal.py`, `paired_executor.py`) — distinct from the `domains/futures/` contract-parsing plugin. `basis/` subpackage (CLI `sibyl basis-harvest`; the strategy/PSR name is `basis_harvest`, the package path is NOT) = US-legal CME cash-and-carry paper sleeve (spec `docs/superpowers/specs/2026-07-03-basis-harvest-design.md`): pure planner + fail-closed orchestrator, PSR series `basis_harvest_paper_book:sim`, pre-registered evidence bar. Phase-4/5 sleeve stack (ADR-023, #1223–#1225): `sleeves/manifest.py` (fail-closed pre-registration, RESERVED_NAMES = control_1n/benchmark_putwrite) + `sleeves/options_sleeve.py` (net-of-cost NAV ledger — per-side cost debit is the SOLE spread model, NBBO-mid booking for quoted single-leg lines) + `sleeves/kill_criteria.py` (observe-only, operator-gated per ADR-023 §3-D4) + `sibyl-strat@.service` template + `scripts/seed_strategy_sleeves.py` (see docs/runbooks/phase4_seed_dormant_strategies.md). `crypto_rv_overlay` subpackage (ADR-023 Phase-C, #1422/#1437) = US-legal paper-only Kalshi crypto scalar-bracket RV-overlay taker + shadow-proof soak: pure taker gates `rules.py` (`TakerDecision`) + stateful `as_state.py` (`JumpZTracker`/`AsStateTracker`/`CooldownTracker`), `fills.py` (`PendingFill`/`FillResult`), `settlement.py` (`OpenLeg`/`SettledLeg`), `ledger.py`, `market_context.py`, `paired_stats.py`, and a durable `SamplerState` (`sampler.py` + `open_leg_store.py` JSON sidecar for cross-cycle pickoff); driven by `scripts/run_crypto_rv_soak.py` + `sibyl-crypto-rv-soak.service`. |
| `src/sibyl/risk/` | 6-layer risk hierarchy (KillSwitch → PositionLimits → LiquidityGate → FeatureHealth → CVaRGate → DriftGate; two optional sub-layers insert between PositionLimits and Liquidity — VPIN toxicity gate, opt-in, and the futures-only Margin gate, ADR-003), prediction-quality gate, drawdown predictor, stress generator. `multi_leg_option_limits.py` = net-Greeks cap per `leg_group_id` (options correlated-bet trap); `greeks_stress.py` = vol-space stress (IV-spike/smile-rotation/term-shift/corr-break) + hedging-efficiency gate (deep-hedger D4 prereq). |
| `src/sibyl/execution/` | TradeExecutor + LiveTrader, smart/multi-venue routers, Almgren-Chriss/Kyle-lambda schedulers, fill/queue models, RL execution agent (PPO), copy-trade executor. `option_execution_engine.py` = Intent-Ack consumer (idempotency/TTL/stale-spot/risk gates, injected ports, never-silent acks); `option_intent_ports.py` wires its ports to KillSwitch + multi-leg net-Greeks + canonical-book spot. `shadow_forecaster.py` = ADR-023 Phase 1 in-process `ShadowForecaster` (#1202/#1203): record-only, runs a domain's `shadow_production` model on production's OWN tick/context via the `set_shadow_forecaster` seam in `trading/directional.py`/`hybrid.py` (+ `SignalEnsembleStrategy` forward), stamps the shadow's explicit `(model_id, model_version)` identity into the alpha event ledger via a direct `record_prediction` call (never through `LiveTrader._record_alpha_prediction`), fail-soft/never-blocks production. `crypto_bracket_fields.py` = shared scalar-bracket geometry + horizon-bucket helpers lifted out of `live_trader.py` so the production record path and the shadow forecaster stamp IDENTICAL bracket fields. `options_trade_log.py` = shared append-only writer for `data/options_trades.jsonl` (order-response + FillTracker terminal-fill entries), replayed by the sleeves ledger. |
| `src/sibyl/monitoring/` | PnL/trade logger + alerts, calibration audit, drift monitors (PSI/SHAP/ADWIN/conformal), flash-crash detector, IBKR connectivity probe, ops dashboard (port 8271, two-layer auth), structured webhooks. `feature_starvation.py` = observe-only tripwire (#1061): result-shape detection of the starved 0.5/conf-0 stub at the directional/hybrid score chokepoint (reads-never-mutates, fail-soft, NOT on the risk path), surfaced read-only at `/api/portal/feature-starvation`. `scoreboard.py`/`scoreboard_metrics.py` = ADR-021 measurement scoreboard (#1115/#1118/#1122): a `ScoreboardSubscriber` on the settlement bus computes per-`(model, version)` longitudinal quality series off the `alpha_event_ledger` rows — binary Brier/log-loss/ECE/rank-IC for nfl/mlb/nhl (`compute_scoreboard`) + crypto event-level RPS (`compute_scalar_bracket_scoreboard`, lower-is-better) with bootstrap CIs, plus strategy-PnL points (`persist_strategy_series_point`, #1179: futures PSR / options CSP expectancy, fail-closed honesty gates, `:sim` discriminator — now also fed by the per-strategy options sleeves, `trading/sleeves/scoring.py`, domain "options") — persists to `model_performance_series` (PG SoT) + mirrors the headline to `data/<domain>/rolling_ic.jsonl` (the `/api/portal/rolling-ic` reader, ZERO portal change); separates SIGNAL (the model) from EXECUTED (the fills), fail-soft off the settle path. `measurement_health.py` = ADR-021 observe-only measurement invariants (#1134/#1138): `measurement_health()` runs cardinality/reemission/accounting/freshness/**stale_open** checks over `model_performance_series` vs the ledger (reads-never-mutates, fail-soft), surfaced read-only at `/api/portal/measurement-health`. `jsonl_rotation.py` = size/age rotation for the append-only JSONL ledgers (validator decisions 14d/96MiB tail, outcomes 45d/160MiB, RV-soak traded-rows-pinned; fail-closed gzip-verify-then-replace, archives at `data/archive/<stem>/`; `scripts/rotate_jsonl.py` + `sibyl-jsonl-rotate.timer` 04:20 UTC; `load_outcomes` + the recorder join are archive-aware so no gate window shrank). `scoreboard_pairs.py::crypto_paired_comparison_ledger` (#1202) = ledger-backed crypto paired comparator keyed on the FULL `(model_id, model_version)` tuple (the pre-existing `_crypto_paired_comparison` pairs on `validator_outcomes.jsonl` by `model_id` ALONE, which can't tell two versions of one model_id apart) — event-level RPS over the alpha-ledger rows the Phase-1 shadow forecaster populates with perfect same-tick pairing; self-comparison guard on the full tuple, `source="alpha_ledger"` provenance stamp. Wired into `live_confirmation`'s gate via PR #1205 (merged 2026-07-05); gate-mode reality + the #35 vacuity caveat: see the ADR-023 row above. `incident_*.py` (14 modules, #1467/#1474/#1475/#1478/#1528/#1544/#1550) = the GitHub-issue-flood-control incident pipeline: `incident_ingress.py` (severity allowlist — `risk_breach` dropped at ingress) → `incident_signature.py`/`incident_store.py` (signature coalescing + TTL close) → `incident_github.py`/`incident_slack.py`/`incident_slack_actions.py` (issue/Slack surfacing + operator actions) → `incident_reconcile.py` (closes stale rows) → `incident_digest.py` (P1c.1: one 9am Slack digest replacing per-window recurrence spam — pure builder + read-only PG snapshot, never writes incident state, next-9am snooze on mute; #1620 adds the ADR-026 **release-clock watchdog**: `load_release_clocks` folds row counts / systemd `ActiveState` / file mtimes into six accrual clocks — Kalshi real-money leg FIRST, M2 control_1n, M4 MLB, look-defect status, dead-producer flags, arms-down assertion — an UNKNOWN never renders OK, and a populated clocks snapshot DEFEATS empty-day suppression so the digest always posts). `account_binding.py` (#1582, board #44) = the **external oracle**: every other check reads the system's own state, so on 2026-07-29 every component agreed and they were all wrong together — this one asks the BROKER which account each unit's credentials authenticate to. `effective_env_file` encodes systemd's last-`EnvironmentFile=`-wins rule (why a drop-in works on the live unit and is a silent no-op on a dormant twin); discovery = manifest ∪ loaded dx-family units so `UNDECLARED_UNIT` is reachable (its first live run caught `sibyl-dx-kernel` on Festina's account → #1623). Driven by `scripts/audit_account_bindings.py` + `sibyl-account-binding-audit.{service,timer}` (08:30 ET). |
| `src/sibyl/learning/` | Online learning loop (SettlementBus → calibration → drift → re-fit). Stacking ensembles (Dirichlet/CatBoost/RegimeMOE/Neural). Bayesian R/Stan. Conformal predictors. Feature store. `alpha_event_ledger.py` = ADR-021 Phase-1 provenance keystone (#1115): `AlphaEventLedger` two-phase PG write (migration 039) that finally ties a *settlement* back to the `(model_id, model_version)` that produced the *prediction* — `record_prediction` mints/stamps `prediction_id`/`feature_set_id` onto `Signal.metadata` at decision time (incl. unfilled WATCH/HOLD names), `mark_settled` back-fills on resolve (replay-deduped, `is_backtest`-dropped, gross-vs-net honest with NULL-cost-never-zero); feeds `monitoring/scoreboard.py`. `settlement_reconciler.py` = M5 aged-open backstop (ADR-026): daily `sibyl-settlement-reconciler.timer` back-fills ledger rows the live settle sweep missed — cache replay (`data/settled_crypto_results.jsonl`) → one bounded Kalshi bulk-API attempt (`/markets?tickers=` + `/events/{ticker}`; 404 = authoritative rotated-out) → quarantine-with-reason ONLY for API-checked contracts (`reconciler:api_lost_pre_capture`); provenance-stamped `settle_reason=reconciler_cache\|reconciler_api`, deliberately NO price-derived settlement (quarantine can only make a model look worse — the safe direction for a promotion gate). |
| `src/sibyl/domains/nfl/` | NFL plugin: XGBoost + Elo + futures MC simulator + nflfastR (R) ingestion. |
| `src/sibyl/domains/crypto/` | Crypto plugin: 223-feature extractor (incl. S5b `lob_cex_*` forward-accruing CEX LOB family — Kraken spot capture via `sibyl-lob-capture`, NaN before the daemon's first enable; Bybit is US-geo-blocked), 12-expert DirichletStacker (disabled), BS+ML hybrid, options-implied calc, SVI+eSSVI vol surface (live TTL-cached serve-time fit + options-implied bracket priors, `implied_density.py`), BAW American pricer, deep hedger, RAG/chart-vision/on-chain LLM analyzers. `density_v18.py` = flag-gated Student-t density (`V18Density`, gate `SIBYL_CRYPTO_V18_DENSITY`, params dir `SIBYL_CRYPTO_V18_PARAMS_DIR`/`models/crypto_v18`): vol-scaled Student-t survival, fail-safe swap for `lognormal_p_above` (Phase-A −35%/−50% near-money KXBTCD calibration vs lognormal), default OFF in `model.py`. |
| `src/sibyl/domains/crypto/data/` | OHLCV / derivatives / macro / on-chain / sentiment fetchers, parquet store, dollar/volume/tick-imbalance bar aggregators. |
| `src/sibyl/domains/economics/` | Rule-based + Bayesian (R/Stan) hybrid, 83 extractor features (15 consumed by the production Bayesian v3 model) from 26 FRED series, 10 Kalshi contract prefixes, FOMC RoBERTa + KOL stress, distribution/CDF model, EconomicsBacktester. |
| `src/sibyl/domains/mlb/` | XGBoost win/spread/total + 12 sub-extractors (~151 features incl. Glicko-2/weather/platoon), Statcast ingest, market scanner. |
| `src/sibyl/domains/nhl/` | XGBoost + ~80 features + 5 DB tables + futures (NHLFuturesModel: Cup/conference/division MC bracket via Elo + nhl_standings). |
| `src/sibyl/domains/weather/` | Bias-corrected GFS-Ensemble (42 features, 31 members), 6 strategies (CycleSniper/HRRROverride/PairTrader/TailHarvester/PrecipTiming/WeatherMM), ForecastEx scanner. `ladder_cache.py` = W-c batch seam (#1392): per-cycle registry of each event's full strike ladder (weather's `_SCANNED_MARKETS` analog, generation-counter invalidated) so `model._coherent_ladder_probability` runs the tested PAVA `enforce_monotonicity` over all sibling strikes and emits a coherent (CRPS-scoreable) exceedance ladder — the trader eagerly `build_from_contracts` before the predict loop. `nws_fetcher.py::_maybe_iem_fallback` (#1390) = IEM ASOS daily-archive fallback for aged (>=5d) observations api.weather.gov has rotated out (same station/METAR basis, provenance-stamped, fail-closed). |
| `src/sibyl/domains/equities/` | LightGBM LambdaRank cross-sectional ranker (252d; rebaselined training Rank IC=0.0474, gate bar 0.0563 — ADR-028), Claude LLM analyst, 434 features (technical+fundamental+LLM+macro+value), Polygon/FMP/SEC/UW data, ValuePortfolioBuilder, walk-forward backtester, v8 alpha levers, factor-timing + ownership modules. `feature_catalog.py` = computable-feature oracle (extractor ∪ v7 trained names) that grounds the synthesizer's auto-generated challengers so flywheel-emitted `feature_additions` are materializable, not formula-DSL fictions. |
| `src/sibyl/domains/futures/` | Futures domain plugin (ADR-003 Phase 1): `FuturesContractParser` matches CME `{ROOT}{year}{month-code}` (ES/MES/NQ/MNQ/RTY/M2K/YM/MYM/ZN/ZB/ZF/ZT/VX), stub `FuturesPredictionModel` (TSMOM/beta-hedge emit Signals directly, not via predict()). |
| `src/sibyl/domains/shared/` | FOMC/CPI calendar, Glicko-2 ratings, CPCV splitter, TailGAN/VAE augmentors, MacroDataProvider, GNN/LSTM/PageRank/Hawkes ranking models, JaccardDedup. |
| `src/sibyl/models/` | Model registry (JSON or PG via `SIBYL_REGISTRY_BACKEND`). Retention policy: `models/CLEANUP_POLICY.md`. |
| `src/sibyl/cli/` | Typer CLI split into 36 sub-modules. **Sub-command groups** (26 `add_typer` sub-apps): `sibyl audit/autopilot/chatops/config/copy/db/dispatch/doctor/equities/festina/kill-switches/kol/lessons/logs/mcp/model/monitor/optimize/options/paper/rec/research/risk/rl-train/status/supervisor`. **Bare top-level commands** include `run/train/backtest/walk-forward/rank/report-equities/score-equities-v7/freshness/calibrate/allocate/dashboard/markets/architect/basis-harvest/put-write/soak/ingest/fetch-data/validator-outcomes`. There is **no** `sibyl scan` (it is `sibyl model scan`) and **no** `sibyl reconcile` — verify against `sibyl --help` before citing a command. |
| `src/sibyl/research/` | Research registry (408 items, 22 categories), ResearchScout (35 sources), digest pipeline, ResearchQueue (PG, 8 ticket kinds), EquityTournament with walk-forward IC scoring. The equities flywheel now closes end-to-end (#963/#964/#965): the synthesizer emits computable `feature_additions` (grounded by `equities/feature_catalog.py`) and `tournament_registry.py` trains those challengers on-demand at score time (slice 2/3) instead of scoring every challenger as the parent baseline. `strategy_tournament.py` = PSR/DSR-scored `StrategyTournament` (+ Futures/Commodity) for continuous-PnL strategies (ADR-015 flywheel); hedgers scored on CVaR-reduction-vs-baseline. |
| `src/sibyl/serving/` | gRPC model serving (server/client/manifest/loader + .proto). |
| `src/sibyl/ocaml/` | `kernel.py::DxKernel` (ADR-007) — the SYNCHRONOUS-call complement to the file-based `ipc/` bridge: JSON-RPC to a warm `sibyl-dx serve` engine over a private stdio subprocess, or via `$SIBYL_DX_KERNEL_SOCK` a fleet-shared `sibyl-dx-kernel.service` Unix-domain socket. |
| `src/sibyl/config/` | TOML config loader + schemas (TraderConfig, MonitorConfig, PPOTunerConfig, AllocationConfig). |
| `src/sibyl/supervisor/` | Autonomous paper-trading oversight: Watcher / Retrainer / Analyst / InterventionTracker. |
| `src/sibyl/agents/` | Trading validator, portfolio monitor, execution auditor. |
| `src/sibyl/architect/` | Autonomous supervisory daemon — wraps the supervisor with DuckDB knowledge graph + LLM reasoning + cross-domain causal loops. |
| `src/sibyl/auditing/` | Health-audit framework (shell-script aborts, config drift, swallowed-exception detection) — runs as oneshot CLI, emits JSON findings. `checks/models.py::check_paper_configs_follow_registry` (#1765, registered under `check_id="paper_config_follows_registry"` — singular id, plural function, both correct) audits the LIVE fleet's paper configs against the registry: a config must carry a `@production`-class sentinel **iff** the domain has a resolvable model. Catches all three ways that wire breaks — a severed wire (pinned while a production model exists, so promotion-gate flips never reach the daemon), an unresolvable sentinel (crash-loops the book on next restart), and a pin to a path that no longer exists. `_live_config_path` reads the config from the unit's own ExecStart, not a guessed filename — gmk carries twin `paper-mlb.toml`/`paper_mlb.toml` files with opposite semantics and only ExecStart says which one is live. |
| `src/sibyl/autopilot/` | Scheduled training → candidate eval → auto-promote loop. Closes the model lifecycle without operator action per ADR-005. `sports_promotion.py` (#1049) = SPORTS candidate→production gate (Δacc≥+0.01 ∧ ΔAUC≥+0.015 ∧ Brier-not-worse on a trustworthy OOS holdout, fail-closed; paper-autonomous per ADR-005; + ADR-025 §4 min-incumbent-window precondition #1374/#1375); exposed as `sibyl model auto-promote <domain> [--candidate] [--dry-run]` and run by `retrain_sports_weekly.sh` after each versioned retrain. `live_secondary.py` (ADR-025 §4, #1374/#1389) = the live-secondary promotion check — `evaluate_forward_gate` (checkpointed market-paired excess vs anchor, auto-revoke), `evaluate_market_baseline` (deployed look-1), `reduce_pregame_events` + `make_nhl_game_start_resolver` (MLB parses start from ticker; NHL resolves from `nhl_games.game_start_utc` via full `contract_id`); driven by `scripts/check_mlb_live_secondary.py --baseline market\|forward --domain mlb\|nhl`. |
| `src/sibyl/optim/` | GEPA-style reflective prompt optimizer + reusable evolve→constraint-gate→draft-PR harness (`StringConstantsArtifact`, `ReflectiveMutator`, `optimize()` Pareto loop, fail-closed `gates` + `SIBYL_OPTIM_BYPASS_*`, `pr_writer.draft_pr_from_diff` shared w/ kill_switch_investigator). `rewards/` wires 4 artifacts (equities-analyst/fed-statement/explain/sec-scout). CLI `sibyl optimize`. Detail: `docs/KEY_CLASSES.md`. |
| `src/sibyl/ingestion/` | Generic order-book + trade ingest → per-day parquet for LOBReplayEngine + QueuePositionModel. |
| `src/sibyl/ipc/` | File-based bridge to OCaml DX (`/tmp/sibyl-dx/*.json`). DXBridge writer/reader, Heartbeat/HaltState/Order messages + the `OptionIntent`/`OptionAck` Intent-Ack wire contract (byte-for-byte OCaml↔Python parity, ADR-012 addendum). `book_state.py` = canonical position-book manager (one writer, atomic+monotonic, Greeks-derived-on-read, SequenceGapError); `book_seed.py` = synthetic D0 opener seed. Plus `r_bridge.py` (warm Rscript JSON-RPC worker, ADR-008). The synchronous-CALL complement is `src/sibyl/ocaml/kernel.py::DxKernel` (ADR-007): JSON-RPC to a warm `sibyl-dx serve` engine over a private stdio subprocess or, via `$SIBYL_DX_KERNEL_SOCK`, a fleet-shared `sibyl-dx-kernel.service` Unix-domain socket. |
| `src/sibyl/llm/` | Pluggable LLM clients (Anthropic / OpenAI / Ollama) with shared `messages.create()` shape; `factory.get_llm_client()` selects via env. |
| `src/sibyl/mcp/` | MCP server exposing ops-portal API to OpenClaw / Claude sessions (sibyl_lessons, halt, clear-killswitch tools). |
| `src/sibyl/positions/` | Unified positions ledger + reconcilers (Alpaca / IBKR / Kalshi / paper) + drift policy + DriftEvaluator. PR #19 + Phase-1 lineage. |
| `src/sibyl/integrations/` | Optional: MLflow, DuckDB analytics, Prefect workflows. |
| `src/sibyl/backtesting/` | MultiDomain + WalkForwardLive + FestinaIC backtesters. `winprob.py` = shared win-probability result types (`WinProbReport`/`winprob_metrics`) for the NFL/NHL/MLB autopilot backtesters (F11). WalkForwardLive `_load_data` fails loudly for PG-backed domains (nfl/mlb/nhl/economics) instead of silently globbing empty parquet. |
| `src/sibyl/trading/festina/` | Festina operating-mode subpackage (ADR-002 production): ConvictionComposite, ConvictionAllocator (SLSQP), plan_orders, FestinaRunRepository, FestinaShadowPortfolio. Closes signals→composite→gate→allocator→broker loop. ADR-020 live-routing gate stack: `live_hwm.py` (drawdown vs HWM) + `sleeve_nav.py` (festina-ISOLATED sleeve NAV — replays `get_fills` through PnLTracker so `--additive` commingling can't false-trip the drawdown gates; separate `festina_sleeve_hwm.json`). |
| `src/sibyl/trading/hedging/` | Deep-hedger cross-domain glue (ADR-012): HestonCalibrator, hedger_gate (fail-closed ADR-005 §5), promote, policy_inference (NumPy twin of OCaml `Nn_inference`), registry_sync, status. Drives `scripts/run_deep_hedger_cycle.py`. Full breakdown: `docs/KEY_CLASSES.md`. |
| `src/sibyl/trading/sleeves/` | Per-strategy options sleeve-NAV attribution (Phase 0 of the fast-domain flywheel, #1199/#1201). The OCaml dx-paper strategies share ONE Alpaca paper account (no broker-level per-strategy PnL), so `OptionsSleeveLedger`/`SleeveState` replay the strategy-tagged `data/options_trades.jsonl` (shared writer `execution/options_trade_log.py`) into per-strategy cash+position state — integer cents, NAV = capital_base + cash + Σ(qty × mark), cost-basis-convention-free (mirrors `festina/sleeve_nav.py`'s argument, no FIFO lot engine needed). `mark_sleeve`/`nav_cents` mark to live quotes; `returns_writer.py` appends daily NAV → JSONL returns; `scoring.py::score_sleeve`/`persist_sleeve_point` feed `model_performance_series` (domain "options", metric_kind psr, sim=True). Driven by `scripts/write_options_sleeve_returns.py` + `sibyl-options-sleeves.{service,timer}`. |
| `src/sibyl/chat_ops/` | OpenClaw × Telegram approval substrate. ChatActions PG queue (5 kinds × 5 statuses), ChatActionsListener (LISTEN/NOTIFY fan-out). Drives `/api/portal/chatops/*` + `chatops.html`. |
| `src/sibyl/learning/lessons.py` (+ anomaly_router/anomaly_to_ticket) | Self-improving flywheel. AnomalyToTicketSubscriber turns settlement losses / drift / flash-crash / alpha decay into research-queue tickets. LessonsStore = cross-side mac↔gmk knowledge store (migration 011). Weekly synthesizer auto-enqueues HYPOTHESIS tickets. |
| `src/sibyl/learning/kill_switch_investigator.py` | Kill-switch trip auto-investigation flywheel: PG `NOTIFY sibyl_kill_switch` → gather context → headless `claude --print` → draft PR. Critical reasons only, 24h dedup. Unit `sibyl-killswitch-investigator.service`. Injects prior playbooks for the trip signature (empty store ⇒ byte-identical prompt); no-match + no-fix → OPS_TICKET. Detail: `docs/KEY_CLASSES.md`. |
| `src/sibyl/learning/playbook_store.py` (+ playbook_vector/trajectory_index/playbook_bridges/operator_model/curated_playbooks) | Hermes-inspired **procedural memory**. PlaybookStore = distilled diagnose→fix→verify playbooks keyed by `signature` (migration 025). Weekly `scripts/playbook_synthesis.py` (a script, not a `learning/` module) distills from resolved trajectories, auto-deprecates <0.3, exports high-score SKILL.md. `curated_playbooks.py` = version-controlled baseline playbooks surfaced by `lookup_by_signature` as a fallback when PG holds none — closes the `kill_switch_no_playbook` gap for structurally un-distillable trip classes (e.g. crypto `drawdown` scalar-bracket concentration, mlb `daily_loss` correlated-bet doubling + miscalibration, crypto `daily_loss` bracket concentration + model miscalibration); curated entries carry no PG id so they're never scored/deprecated and a real distilled playbook always wins. OperatorModel = advisory PROMOTE approval profile (never auto-confirms — ADR-005 sign-off preserved). Cross-domain transfer via `playbook_bridges.toml` (off by default). All fail-soft, off hot path. Detail: `docs/KEY_CLASSES.md`. |
| `src/sibyl/dispatch/` | Autonomous-dev dispatch loop: PG-backed work queue (SKIP LOCKED), `claude_resilient` rate-limit-resilient runner, `automerge` safe-path classifier, `pr_merge_consumer`, idle-time `reconcile`, the event-driven `notify_listener` (LISTEN `dispatch_tasks_changed`) behind `sibyl-dispatch-listener.service`, and `draft_sweep` (daily `sibyl dispatch sweep-drafts` timer: escalates stale/scope-overlapping dispatch DRAFT PRs — drafts are invisible to automerge+reconcile, the OPS #2146→#2160 rot class; observe-only). CLI: `sibyl dispatch`. |
| `src/sibyl/db.py` | PG connection pool (SibylDatabase). |
| `src/sibyl/build.py` | Which git SHA did THIS process import? Daemons import the package once at startup, so a `git pull` changes nothing until a restart — the answer has to live in the emitted DATA. `build_sha()` resolves env → stamp file → git (display/diagnostics). `build_sha_pinned()` is **env-only**, for the MEASUREMENT path: the fallbacks describe the CHECKOUT, so a daemon still on build A would otherwise start writing B into the append-only options trade log the instant a deploy rewrote the stamp (matches the OCaml writer, which reads the env with no fallback). `build_provenance()` carries `source` so the over-claim caveat travels with the value. Artifacts are written by `scripts/lib/build_stamp.sh` — ONE writer, shared by `deploy-local.sh` and `restart_stale_daemons.sh` — and verified against `/proc/<pid>/environ` by deploy-local's postcondition. |
| `src/sibyl/cache.py` | TTLCache (monotonic). |
| `src/sibyl/log_config.py` | structlog config + log_timing() context manager. Calls `init_sentry()` at the end, so every daemon that configures logging gets Sentry from one gated call. |
| `src/sibyl/observability.py` | Sentry init + secret scrubbing, deliberately split out of `log_config` so the security-critical scrubber stays a pure, isolated, unit-testable function. `init_sentry` is idempotent, DSN-gated, fail-soft — a missing `sentry-sdk` or unset `SENTRY_DSN` must never crash a trading daemon. |
| `src/sibyl/claude_cli.py` | Claude Code CLI backend as a drop-in for `anthropic.Anthropic`. **CLI mode is the DEFAULT** — it shells out to the `claude` binary and bills the operator's Claude Code subscription, so there is zero per-invocation API cost; `SIBYL_CLAUDE_BACKEND=api` opts back into the per-call SDK. Matches the SDK's `messages.create()` shape so callers are unchanged. |
| `src/sibyl/llm_budget.py` | Centralized LLM spend tracker every Claude-calling module checks before an API call. Three independent layers, any one tripping ⇒ heuristic fallback: `total_budget_usd` lifetime ceiling, `monthly_limit_usd` pace control, `daily_limit_usd` burst protection. Spend persists to JSON so budgets survive restarts; windows are UTC calendar dates, not monotonic timers. |
| `src/sibyl/event_dispatch.py` | Shared primitives for event-triggered Claude dispatchers — `scripts/{ci_fail,festina_review,killswitch_event}_dispatch.py` all want the same shape (build manifest → dedup on a stable key → detach a `claude` worker subprocess → optional Telegram fan-out); only the trigger and prompt are caller-specific. |
| `src/sibyl/pricing/` | Black-Scholes pricing primitives (`bs.py`) — Python-side analytic option pricer. |
| `src/sibyl/push/` | APNs push notifications (iOS companion app): client, notifier, device store, PnL digest. |
| `src/sibyl/orchestration/` | Prefect/flow orchestration entrypoints (`flows.py`). |
| `src/sibyl/tracking/` | MLflow experiment-tracking hook (`mlflow_hook.py`). |
| `src/sibyl/compat/` | Copy-on-write guard (`cow_guard.py`) — defensive shared-state isolation. |
| `src/sibyl/security/` | Repo/CI secret-leak hardening (2026-07-26, #1464, follow-up to the #1435 CryptoCompare-key leak). `fixture_lint.py` = secret-named-assignment lint for test fixtures (catches a real credential hardcoded on a `*_key`/`*_token`/`*_secret` field; placeholder prefixes like `TESTONLY_`/`your_`/`${VAR}` pass). `secret_canary.py` = provider-agnostic canary that greps a working tree for the actual LIVE values of known env-var credentials (belt-and-suspenders to gitleaks' pattern rules); trusted-context-only (post-merge/self-hosted), never a PR-authored job. |
| `src/sibyl/doctor/` | (#1609) Read-only INTERROGATIVE machinery — `sibyl doctor` asks the live fleet and the live data what is true right now (distinct from `audit`, which checks the repo/config for drift). `probe.py` is the contract: `Finding.measured` is REQUIRED (raw values with units) and every conclusion drawn goes in `inferred`, rendered under a different label — a probe cannot report "3.5 GB/hour" without also showing the RSS and uptime it divided (the 2026-07-31 memory-incident lesson encoded in the interface). `Severity.ERROR` ranks ABOVE `CRITICAL` (a broken instrument means you cannot rule the fire out); unattended runs page only on CRITICAL/ERROR (`--strict` for deploy gates). 3 probes (`probes/{units,capacity,ledger}.py`) built LAZILY via `all_probes()` — a diagnostic must never become an import-time dependency of `sibyl run`. CLI: `cli/doctor_cli.py`. |
| `deploy/` | 486 systemd units (239 system + 247 user), post-receive hook, 3 bootstraps. See `deploy/README.md`. |

## Key ABCs & Hierarchies

Full class catalog with descriptions: `docs/KEY_CLASSES.md`. The two orderings
you cannot read off the class list, because they are enforced contracts rather
than inheritance:

- `RiskManager.check_signal()` runs a FIXED 6-layer ladder — KillSwitch →
  PositionLimits → LiquidityGate → FeatureHealth → CVaRGate → DriftGate.
  Reordering or skipping a layer is a bug (the OCaml twin makes it a compile
  error via `gated.ml`).
- `PredictionQualityGate.check()` is the pre-signal chokepoint (data freshness,
  feature completeness, dead zone, expert health) and runs BEFORE the ladder.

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

Per-venue env vars, auth classes, and the non-obvious gotchas (IBKR gmk
deploy saga, Tradier's shared sandbox/live host, Ironbeam's fail-safe DEMO
default, Polymarket's US-access block) live in `.claude/rules/exchanges.md`,
which loads automatically when you touch `src/sibyl/exchanges/**` or
`src/sibyl/markets/**`. All auth classes use the `from_env()` factory.

## Domain Plugin Development

Seven domains implemented (NFL, crypto, economics, MLB, NHL, weather,
equities). The step-by-step for adding another — required files, the
`cli/factory.py` registration that is easy to miss, and which existing domain
to copy — is the `add-domain-plugin` skill.

## Kalshi Betting — Correlated-Bet Trap

**CRITICAL:** Kalshi binary markets (NFL, NHL, MLB, NBA, NCAA) list each contest as TWO contracts, one per team. `NO on Team A` is mathematically identical to `YES on Team B` — they always settle the same. Taking both doubles exposure, doesn't diversify.

Before recommending Kalshi bets, dedupe by event_ticker (strip the trailing `-TEAM` suffix). See `.claude/rules/kalshi-betting.md` for detection pattern.

**Dedup architecture (two layers):**
1. **Scanner-level (primary)** — each domain's `contract_generator.py` calls `dedupe_binary_pairs` from `sibyl.domains.shared.binary_event_dedup`, keyed on Kalshi's `event_ticker` field + parsed metadata. Wired for **NHL, MLB, NFL** (all three).
2. **Defense-in-depth (string-level)** — `factory.py` runs `dedupe_contract_ids_by_event` from `sibyl.exchanges.kalshi.dedup` after final `contract_ids` assembly. Catches contracts whose ID alone encodes the event (currently `KXNHLGAME-`, `KXNBAGAME-`, `KXNCAA{B,FB}GAME-`). MLB/NFL contract IDs lack a date field, so they pass through this layer unchanged and rely entirely on the scanner-level fix.

**Structural type (preferred for new code, PR #660):** `BinaryPortfolio` (`exchanges/kalshi/dedup.py`), keyed on an `EventId` `NewType`, makes a double-sided bet on one event *unrepresentable* — `BinaryPortfolio.from_signals(...)` is the dedup-as-constructor and `add()` collides on `EventId`. `BracketExposure` is the DISTINCT scalar-bracket case (crypto/weather partitions: multiple legs legal, one joint exposure unit). The legacy `dedupe_*` filters stay for back-compat; new order paths should build a `BinaryPortfolio`.

**Scanners themselves still emit both sides** — `src/sibyl/domains/{nhl,mlb,nfl}/market_scanner.py` are intentionally raw. Direct callers (ad-hoc CLI, dashboards) bypass the dedup. Always go through `contract_generator`, build a `BinaryPortfolio`, or apply dedup yourself.

## Git Commit Style

Simple commit messages. NEVER add Co-Authored-By or AI attribution headers.

**Multi-line / backtick bodies → use a file, never inline.** A commit or PR body with backticks, `$`, or newlines passed inline (`git commit -m "…"`, `gh pr create --body "…"`) gets mangled by the shell — backticks become command substitution. Write the body with the Write tool, then `git commit -F <file>` / `gh pr create --body-file <file>`.

**Run `gh pr create` from inside the worktree** (or pass `--head claude/<tag>-<date>`) — from the primary checkout it targets the wrong branch. `end-claude-session.sh --pr` cd's correctly; prefer it.

**Committing from a worktree no longer needs an env prefix.** `git -C <worktree> …` and `cd <worktree> && git …` are recognized by `_claude_git_pretool.sh` as worktree operations and allowed directly; only true primary-checkout mutations are blocked (reserve `SIBYL_ALLOW_MAIN_GIT=1` for deliberate main maintenance like a `git pull` on the primary).

## Before pushing

Run `just pre-push` before every push — it's the full local mirror of CI (ruff, mypy + pytest on the branch diff, config validate, OpenAPI/guard drift) and turns a ~25-min red CI cycle into a ~2-min local one. This is **proactive guidance** (best-effort).

The **enforced backstop** is two-layer, so a missed `just pre-push` can't ship red:
- **`pre-push` git hook** (`scripts/_session-prepush-gate.sh`, installed per-worktree by `new-claude-session.sh`) runs the *fast* ruff subset (lint + format) on every `git push` in seconds — the most common CI red, blocked before it reaches CI. Fail-open (never wedges a push on infra); bypass with `git push --no-verify`. Deliberately not the full gate (no pytest/mypy/OCaml — that'd be a multi-minute push blocker and would double-run the autodev worker).
- **CI** runs the complete gate on every PR; merge requires green.

Pattern: CLAUDE.md/guidance = "I should"; a hook = the harness *guarantees* it. Use both — see also the `_claude_git_pretool.sh` worktree-remove guard (Rule 0) + `_session-guard.sh` pre-commit.

## Dependencies

The dependency and extras lists live in `pyproject.toml`. The two facts that
file will NOT tell you:

- **torch** installs from the `pytorch-rocm` index on linux (ROCm 6.4, plus
  `pytorch-triton-rocm`); plain torch on darwin. `learning/device.py` is the
  canonical shared device resolver, but **6 DL modules still carry their own
  private `_get_device()` copy** — `learning/multi_task.py`,
  `learning/discrete_tokenizer.py`, `learning/transformer_expert.py`,
  `learning/temporal_contrastive.py`, `domains/crypto/fincast_expert.py`,
  `domains/crypto/diffusion_model.py`. The de-duplication `device.py` was
  written for is unfinished, so a device-policy change must be made in seven
  places, not one.
- **XGBoost GPU does not work on AMD/ROCm** — it silently falls back to CPU, so
  a "GPU" training run there is really a CPU run.

## Data Ingestion

### R Scripts (`src/sibyl/domains/nfl/ingestion/`)

Script names and their per-script table mappings are in that directory. The
one non-derivable invariant: **every R ingestion script uses
delete-season-then-insert**, so loads are idempotent and a re-run is safe.

### Database Notes

- PostgreSQL runs as Docker container `sibyl-db-1` (TimescaleDB `latest-pg16`) on localhost:**5432** (`DB_PORT_EXTERNAL` overrides the host port, default 5432; matches gmk prod). Start with `docker compose up -d db` from repo root (Docker daemon must be running). Connection settings live in `.env` (`DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD`). `sibyl db status` shows the configured connection + current alembic revision; `sibyl db migrate` applies migrations to head.
- `rosters_weekly` is the storage table; `rosters` is a VIEW aliasing `gsis_id` → `player_id`
- nflfastR writes R `logical` → PostgreSQL `boolean` (not int) — UNION queries must match types
- All R scripts use delete-season-then-insert pattern for idempotent loads
- **System tables** (migration 003): `model_registry`, `research_registry`, `paper_trading_state` (+ positions/pnl_history/tracked_orders), `allocation_state`, `sibyl_events` — shared pool via `src/sibyl/db.py` (max 5 connections)
- Backend selection: `SIBYL_REGISTRY_BACKEND=pg` enables PG for model/research registries (default `json`). **gmk prod runs `pg`** (ADR-011 cutover 2026-06-02): PG is SoT, `models/registry.json` gitignored + regenerated via `sibyl model export-json`, flywheel no longer commits it (closes prod-`main` divergence); live-order path is `model_dir`-pinned (registry-independent). Backfill `scripts/migrate_json_to_pg.py` carries `dl_expert` tags + coerces research priority 1-5 (migration `033`). Runbook: `docs/runbooks/adr011-registry-pg-cutover.md`. **Paper SPORTS configs follow the registry** (#1050): `model_dir = "@production"` resolves via `factory._resolve_model_dir` → `get_production(domain).path`, so a `sports_promotion` gate flip actually reaches the flywheel (equities keeps its explicit pin for live-safety). NFL paper config name is UNDERSCORE `/etc/sibyl/paper_nfl.toml` (vs hyphen `paper-mlb.toml`) — verify the ExecStart name before `sudo cp`.
- `sibyl_events` has AFTER INSERT trigger for auto `pg_notify()` — powers PgEventBus cross-process delivery
- Migration: `uv run alembic upgrade head` then `uv run python scripts/migrate_json_to_pg.py`

## Stats

> Counts drift fast — treat as a snapshot. Audit history, production-hardening enumeration, and infra growth detail live in `docs/SESSION_LOG.md`; load-bearing hardening internals in `docs/KEY_CLASSES.md`.

- ~1270 Python src + 85 R (r_strategies/, 37 discoverable + 3 retired + shared helper) + 7 SQL + 6 Stan + 249 OCaml + 486 deploy units, ~432K LOC src, 62 alembic migrations (incl. 056-059 the incident-management chain + 060 the `alpha_event_ledger` partial index backing the scoreboard's partition pre-filter, #1594 + 039 `alpha_event_ledger`/`model_performance_series` + 040 scoreboard RPS + 046 `weather_crps_scoreboard` + 048 strategy PSR/expectancy columns — the ADR-021 measurement scoreboard, now spanning forecast-skill AND strategy-PnL paradigms)
- ~29.6K unit (collected) + 817 integration tests (30,417 total; the default `addopts` deselects the integration marker), CI green
- Exchanges: Kalshi (live, $100), Polymarket (waitlist), Alpaca (paper), Kraken, IBKR/ForecastEx, Public.com (primary, SDK-wrapped), Tradier (equities+options, sandbox/live), Ironbeam (CME futures execution), Bybit (standalone — crypto perp/LOB capture)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- **Production models** (6, was 7 — MLB has NO production model since 2026-08-08) — *registry-`production` = the model `@production` resolves for paper trading, **NOT a live-validation claim**; the metrics below are TRAINING/holdout in-sample numbers. ADR-021's `model_performance_series` is the live-validation SoT and currently shows ~zero live-confirmed (measurement starved). Equities' `live_gate_mode` is bound `mandatory` (the five other live-gated domains — crypto/economics/nfl/mlb/nhl — run `advisory`; weather is outside LIVE_GATE_DOMAINS. See the ADR-023 row), and live routing stays operator-gated, so none auto-promote to live without a live-settled paired comparison at statistical power.*: Crypto v16b (53 ft, 84.49% holdout acc), NFL `nfl_lf4_20260711` (88 ft, 63.6% holdout acc, AUC 0.678 — promoted 2026-07-11, supersedes v4/92ft; PG-registered `production`, artifact lives on gmk only, not in this checkout), Equities v7 (97 ft, **training** Rank IC=0.0474, IR=1.331 over 50 periods × 431 names — the ADR-028 2026-08-04 rebaseline; the retired 0.139/1.056 pair is preserved in `models/equities_v7/metadata.json` under `invalidated_metrics_pre_2026_08_04`, LightGBM LambdaRank 252d), Economics Bayesian v3, NHL `nhl_honest_20260711` (the `NHLFuturesModel` bracket simulator ships inside the NHL plugin and is **not** a separate registry entry — do not count it as a seventh), Weather v2. **MLB has no production model:** `mlb_20260712` was REVOKED 2026-08-08 (PG `deprecated`) after FAILING its pre-registered ADR-025 look-1 verdict at n=100/100 — Δ+0.0139 excess vs market (bar +0.01) AND Brier 0.2592 > the 0.25 ceiling, both legs. The first completed pre-registered promotion verdict in the system's life; post-mortem #1764. `get_production("mlb")` now returns None, so `/etc/sibyl/paper-mlb.toml` is deliberately PINNED to the artifact path rather than `@production` (an unresolvable sentinel would crash-loop the paper book). PR #1765's `paper_config_follows_registry` audit check fires the moment a successor promotes, so the pin cannot be silently forgotten. *(NHL — and MLB before its revocation — are the ADR-025 §4 honest rebaselines, registered at **version 0** — a real identity, not a bug: their ledger rows key `model_version=0` and the sports promotion gate's incumbent-window check treats version≥0 as valid. Re-verified against the gmk PG registry 2026-08-08; the artifacts live on gmk only, like NFL's.)* **Shadow** (1): Equities v8_use_meta_features (**training** IC=0.158, IR=1.221, PBO=0.0, meta-features; soak vs v7 — v8c residualized variant demoted). ⚠️ *That shadow IC was measured on the pre-ADR-028 per-ticker-phase basis, same defect as v7's retired 0.139 — it is NOT comparable to v7's rebaselined 0.0474 and must be re-scored on shared-calendar cross-sections before any promotion read.* Retention: `models/CLEANUP_POLICY.md`.
- Research registry: ~408 items / 22 categories; ResearchScout: 35 sources in `configs/research_sources.toml`, IDF-weighted dedup

> Full session-by-session changelog: `docs/SESSION_LOG.md`

## OCaml Sibyl-DX (Derivatives Engine)

`ocaml/` — derivatives kernel alongside Python via file-based IPC (`/tmp/sibyl-dx/`) + synchronous `DxKernel` JSON-RPC. **OCaml handles** pricing (BS/SVI/SABR/Heston/Rough Heston), Greeks, delta + deep hedger (Bühler NN + analytical fallback), vol arb, Avellaneda-Stoikov MM, Almgren-Chriss execution, edge/arb/copy executors. **Python handles** ML signals, domain logic, training (incl. deep-hedge CVaR loss). Risk: KillSwitch → VPIN → Liquidity → Greeks → PositionLimits → DataQuality → CVaR → Margin → Execute — the per-signal ladder is **phantom-type-enforced** (`gated.ml`: `execute_checked`/`to_order` accept only a fully-staged `_ cvar_checked t`, so skipping/reordering a gate is a compile error; PR #660). Festina writers (`festina_writer.ml`) emit `{vol_term,vrp,stress_headroom}.json` (vol_term = real SVI; vrp/stress_headroom = sign-honest proxies); IV-inversion fallback (`live_surface.ml::effective_iv`) when chain IV=0. Exchanges: Deribit/Alpaca/Kalshi/Polymarket/Paper/Backtest. Build: `cd ocaml && eval $(opam env) && dune build && dune test`.

Full detail (strategies, regime adapter, flash-crash detector, edge pipeline, exchange auth): **`ocaml/README.md`**.

## Dashboard hardening — operative knobs

Moved to `src/sibyl/monitoring/CLAUDE.md` (loads when working under
`src/sibyl/monitoring/`): `STALE_GRACE_FACTOR`, `TradeApprovalGate` modes,
boot-composite endpoints, the `synthesis` page rename, and the rule that a new
portal route MUST be registered in `docs/api/portal_openapi.yaml`.

**Deploy gotcha (stays here — it is not monitoring-specific):** `git pull` on
gmk is plain `git pull`; `scripts/sync_user_units.sh` syncs user-scope units;
system-scope units need `sudo cp` + `sudo systemctl daemon-reload`.
**Persistent daemons (dispatch-listener, dashboard, paper-*) import `sibyl`
once at startup — a bare `git pull` leaves them on stale code.** A post-merge
hook (`scripts/install_post_merge_hook.sh`, install once on gmk) auto-restarts
stale daemons after a pull via `scripts/restart_stale_daemons.sh` (staggered,
soak-safe, defers to `deploy-local.sh` when migrations change).

## Local Development Services

**First-time Mac setup:** see [`docs/DEV_SETUP.md`](docs/DEV_SETUP.md). Short version: `cp .env.example .env && just dev-up` (bootstrap `scripts/sibyl-dev-bootstrap.sh` is idempotent). `just` lists all dev recipes.

Ops Dashboard runs as systemd user service `sibyl-dashboard.service` on port 8271 (enabled at login, auto-restart). Manage via `systemctl --user {start,stop,restart} sibyl-dashboard`; tail with `journalctl --user -u sibyl-dashboard -f`. **Restart after code changes** — it does not auto-reload on `git pull`.

## Subagent Patterns

**Two-phase for cross-domain changes**: (1) parallel worktree agents create NEW files (modules/tests/R); (2) sequential edits in main for SHARED files (model.py, `__init__.py`, CLI) — worktree edits to existing files don't propagate back, only new files persist. **Parallelize** new files / independent domain test suites / R scripts / multi-README docs; **don't parallelize** shared-file edits. **Agent types**: `general-purpose`+worktree (new module+tests), `Explore` (search), `Plan` (architecture), `code-reviewer` (post-batch). **Safety hooks**: `claude-worktree-guard` auto-commits dirty worktrees on removal; `claude-subagent-checkpoint` + `claude-progress-writer` log agent summaries / commits to `~/.claude/plans/agent-progress.log` (survives compaction — read it to recover). **Discipline** before returning from a worktree: commit + `git push origin HEAD` + report branch+hash.

## Parallel Claude Code Sessions

Concurrent sessions share ONE git checkout by default (branch/stage/commit all global) → cross-session commit bleed (2026-05-14 postmortem). **Rule: one git worktree per session — never work in the shared main checkout.** The `sibyl` shell alias is worktree-first; the PreToolUse guard (`scripts/_claude_git_pretool.sh`) makes the primary checkout fully git-read-only — denies branch switch + all index/history mutation (`add`/`commit`/`merge`/`rebase`/`stash`/…) *including commits to `main`*; predicate is "is this the primary worktree?" (branch-name-agnostic). `worktree add`/`fetch`/`pull`/`status`/`log`/`diff` stay allowed. Helpers:

| Command | Purpose |
|---|---|
| `sibyl <tag>` (shell alias) | **Default entry.** `new-claude-session.sh <tag>` → cd worktree → launch claude. `sibyl` alone → throwaway `claude --worktree`; `sibyl -m` → read-only main. |
| `scripts/new-claude-session.sh <tag> [base]` | Create `../sibyl-<tag>/` worktree on `claude/<tag>-DATE` (off `main`). Installs pre-commit + pre-push guards, sets per-worktree `commit.gpgsign=false`, registers in active-sessions.json. |
| `scripts/end-claude-session.sh <tag> [--pr] [--keep-branch]` | Push, remove worktree, delete local branch (work stays on origin), deregister. `--pr` opens a draft PR. |
| `just pre-push` | Local CI mirror: ruff check/format + mypy/pytest on the branch diff + config/OpenAPI/guard drift. ~2 min vs ~25 min CI. |
| `just session-gc [--apply]` | Sweep dead worktree entries from active-sessions.json. |

**Escape vars — per-command, NEVER export globally** (a leaked export silently disables all protection): `SIBYL_SESSION_GUARD_DISABLE=1` (master kill-switch) and `SIBYL_ALLOW_MAIN_GIT=1 <git cmd>` (deliberate main maintenance). The pre-commit guard (`_session-guard.sh`) also refuses commits on a branch/cwd mismatch (bypass `--no-verify`). Signing: `gpgsign=true` on main, `false` in `claude/*` worktrees (re-sign at squash-merge). Guard regression test: `scripts/test-session-guards.sh` (in `just pre-push` + CI).

Full rationale, guard internals, escape-var detail, recovery patterns: **`docs/parallel-sessions.md`**.

## Project Organization

**Where files go** — new code lives under the `src/sibyl/<subsystem>` that owns the concern (see the Module Map). A new domain → `domains/<name>/` (follow "Domain Plugin Development"). Tests mirror source: `tests/unit/<subsystem>/`. One-off scripts → `scripts/`; reusable operator/MCP tooling → `tools/`. Alembic migrations → `migrations/versions/`. Generated artifacts (`reports/`, `data/`, `models/*.json`, `renv/`) are tool-owned — never hand-edit.

**Directory READMEs are threshold-based, not universal.** Add a README when a directory is a *subsystem*: ≥3 collaborating modules, non-obvious architecture, operational thresholds/knobs, or an ABC + implementations. Do **not** add one for leaf / IO / data-fetcher dirs (`*/data`, `*/features`, `serving/proto`), thin wrappers, or single-purpose packages already covered by one Module Map row — those are documented by the Module Map + `docs/KEY_CLASSES.md`, not a duplicate stub. A README that would only restate its Module Map line should not exist.

**README shape** (match the existing ones): one-line purpose → component table (`| File | Purpose |`) → architecture / data-flow → operative thresholds & gotchas → "See also". Templates: `src/sibyl/monitoring/README.md`, `src/sibyl/risk/README.md`.

**When you add a subsystem README, register it** in the Documentation Sync list below so `/sync` and the `Stop` hook keep it current.

## Documentation Sync

When making code changes, keep these in sync:
- **Stats lines are GENERATED — don't hand-edit them.** The numeric Stats in `CLAUDE.md` (the module-map `deploy/` row + the `~N Python src …` bullet) and `README.md` (Stats table + Deployment line) are regenerated from the live repo by `just stats-fix` (`scripts/sync_stats.py --apply`). Run it on `/sync` + the weekly hygiene sweep; `just stats` (`--check`) reports drift and fails on a missing stat anchor (a doc reformat that orphans a rule — guarded by `tests/unit/scripts/test_sync_stats.py`).
- **`r_strategies/README.md`'s sleeve-roster tables are GENERATED — don't hand-edit them.** Theme-grouped `| File | Edge | Specialist package |` tables between `<!-- BEGIN/END GENERATED ROSTER -->` markers are regenerated from `r_strategies/roster.toml`'s `edge`/`pkg` fields by `just rstrat-roster-fix` (`scripts/sync_rstrat_roster.py --apply`). Edit the TOML, then run the fix — `just rstrat-roster` (`--check`) reports drift. `CONTRACT.md`'s per-wave tables stay separately hand-maintained (a different axis: shipping history, not theme).
- `MEMORY.md` (auto-memory index) — one-line pointer per memory file, updated per session; cold detail offloads to Serena `handoff/_archive/` per the offload convention (never `@import`)
- This `CLAUDE.md` — module map, key ABCs (pointer to `docs/KEY_CLASSES.md`), dependencies, stats. Three sections were trimmed to lazy-loading by #1560 and now live elsewhere — keep THOSE in sync too: exchange auth (env vars, per-venue gotchas) → `.claude/rules/exchanges.md` (path-scoped, loads on `src/sibyl/exchanges/**`/`markets/**`); dashboard operative knobs → `src/sibyl/monitoring/CLAUDE.md`; domain-plugin how-to → the `add-domain-plugin` skill
- `docs/KEY_CLASSES.md` — full class catalog with descriptions
- `docs/SESSION_LOG.md` — implementation history and per-session changelog
- `~/.claude/projects/<project-slug>/memory/MEMORY.md` (`-Users-dro-rice-sibyl` on mac, `-home-dro-rice-sibyl` on gmk) — Sibyl status, test counts, key patterns
- Serena MCP memories — project_overview, task_completion_checklist, suggested_commands
- `README.md` — CLI commands, architecture description, usage examples
- `research/README.md` — research registry summary — sync against `research/categories/*.json`
- `models/README.md` — model registry summary — sync against `uv run sibyl model list`, NOT `models/registry.json`: under the ADR-011 PG backend that file is gitignored and regenerated (`sibyl model export-json`), so it is absent locally and on gmk and reading it silently audits nothing
- `.serena/project.yml` — `language_servers` (the real key name; there is no `languages`), `initial_prompt` (stats / model versions / exchange list), `ignored_paths`, and `ignored_memory_patterns: ["_archive/.*"]` (`/sync` Layer 9)
- The OTHER context stores `/sync` Layer 6 reconciles toward Serena rather than forking a 4th copy: `.remember/` buffers (now/today/recent/archive), `.serena/memories/plans/_index.md`, and `.claude/handoff/<date>/`
- Directory READMEs (57 files; threshold-based per "Project Organization") — component tables, architecture diagrams, thresholds:
  - Infrastructure: `deploy/`, `configs/`, `tests/`, `scripts/`, `docs/`, `migrations/`, `tools/`, `skills/`, `data/`, `ocaml/`, `r_strategies/` (R flywheel challengers + `CONTRACT.md`)
  - Core systems: `src/sibyl/risk/`, `learning/`, `trading/`, `execution/`, `monitoring/`
  - Domains: `src/sibyl/domains/` (base), `nfl/`, `crypto/`, `mlb/`, `nhl/`, `weather/`, `economics/`, `equities/`, `shared/`
  - Exchange: `src/sibyl/markets/`, `src/sibyl/exchanges/`
  - Subsystems (Module Map rows): `src/sibyl/agents/`, `architect/`, `auditing/`, `autopilot/`, `backtesting/`, `chat_ops/`, `cli/`, `config/`, `dispatch/`, `ipc/`, `llm/`, `mcp/`, `optim/`, `positions/`, `serving/`, `supervisor/` — plus newer `compat/`, `doctor/`, `ingestion/`, `integrations/`, `models/`, `ocaml/`, `orchestration/`, `pricing/`, `push/`, `tracking/`, `trading/basis/`, and `src/sibyl/research/` (distinct from the repo-root `research/README.md` above)

A `Stop` hook automatically reminds you to check at session end. Run `/sync` for a thorough manual audit.
