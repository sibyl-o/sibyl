# Operating Context (moved out of CLAUDE.md)

> **Provenance.** This is `CLAUDE.md` as it stood at `origin/main`
> 7f315a455 on 2026-09-09, MINUS the Module Map table (now `docs/MODULE_NOTES.md`),
> extracted MECHANICALLY by header range so every line is byte-identical to the original. Step 1 of
> `docs/process/2026-09-09-context-proposal/proposal_bootstrap_out_of_dev_hell.md`: `CLAUDE.md` was 332 lines / 75 KB
> against the documented <200-line target. This file is READ ON DEMAND — pointed at from `CLAUDE.md`,
> never auto-loaded. Nothing was deleted; the few deliberate post-extraction edits are listed at the
> bottom. If a fact here goes stale, fix it here (or in its ADR) and keep `CLAUDE.md` a pointer.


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
- **shadow** = NONE usable. The registry still carries `equities_v8_use_meta_features_2026-05-31` as `shadow_production`, but that row is a dangling label VOID (2026-09-01): the registered IC 0.158 / IR 1.221 / PBO 0.0 were measured on the RETIRED per-ticker-phase basis (ADR-028; `n_periods=148` is that basis's signature, `pbo_n_splits=0` makes the PBO vacuous), and the artifact `models/equities_v8_use_meta_features_2026-05-31` is MISSING from gmk and every surviving borg archive — unrecoverable, never re-scorable. Operator action pending: demote to `deprecated`. Corrected-basis question → `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md` (pre-registered paired retrain; never a promotion). The earlier `v8c` residualized variant was demoted 2026-05-31. Any future shadow still cannot auto-promote to live without operator approval + full gate (IC, IR, hit, corr-vs-v7, DSR, PBO).
- **v8 levers** (`residualize_target` + `rank_normalize` + `use_meta_features`, all three on simultaneously) **⚠️ PRE-ADR-028, INVALIDATED — no corrected-basis conclusion exists.** They *appeared* to degrade vs v7 (rank_ic 0.1094 / IR 0.804 / hit 0.831 on 2026-05-02) but every one of those figures sits on the per-ticker-phase basis, so "empirically degrade" is not a claim those numbers can currently support. Forensic at `docs/audits/equities_v8_levers_forensic.md`. **Keep defaults False** — as a conservative pending-retest policy, not as a supported conclusion. Ablate one-at-a-time, and score on shared-calendar cross-sections.
- **v9 candidates** (`v9_20260428`, `v9_20260430`) auto-promoted on the IC-ratio≥1.05 gate; treat as **experimental** until the full 6-metric gate passes. **⚠️ PRE-ADR-028** — that historical auto-promotion is not evidence of clearing the corrected-basis gate and needs re-scoring. (`v9_20260430` is also unverifiable in this checkout: `models/` holds `equities_v9_20260428` and `equities_v9_20260510_fmpfix`, no `_20260430` — confirm against the gmk PG registry.)
- `configs/paper_equities_v8c.toml` and `paper_equities_v14.toml` are research configs, not promotion paths. Never auto-route to a live exchange.

## Architecture

Pipeline, domain-plugin routing, and the per-exchange client layout are
derivable from the tree: see the Module Map below, `src/sibyl/markets/README.md`
(ABCs), `src/sibyl/exchanges/` (one dir per venue), and `docs/KEY_CLASSES.md`.
Non-obvious auth/product quirks per venue live in `.claude/rules/exchanges.md`.

## Module Map

> Moved verbatim to `docs/MODULE_NOTES.md` (2026-09-09) — the hand-maintained per-package notes. The package INDEX (`docs/MODULE_MAP.md`) is generated by `scripts/gen_module_map.py` from PR #2169 and carries no prose.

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

**Risk `*_pct` fields are FRACTIONS, not whole percents** (#1859/#1863). Both risk paths read them raw — OCaml `config.ml` does a bare `Float.of_string` with no `/100` and `position_limits.ml` multiplies equity by the value directly; `config/schema.py` agrees. 14 OCaml-consumed `configs/paper_*.toml` nonetheless shipped `8.0`/`40.0`/`70.0`, so the dx position and exposure caps were 800%-7000% and **never bound** — survivable in review only because both conventions sit inside one `[risk]` block (`max_position_pct = 8.0` two lines from a genuinely-fractional `max_daily_loss_pct = 0.03`). Guarded by `scripts/check_risk_pct_units.py` (deliberately an ALLOWLIST, not a `*_pct` name pattern — `min_options_divergence_pct` really is a percentage), wired into `just pre-push` and CI.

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
- **System tables** (migration 003): `model_registry`, `research_registry`, `paper_trading_state` (+ positions/pnl_history/tracked_orders), `allocation_state`, `sibyl_events` — shared pool via `src/sibyl/db.py` (default `max_connections = 16`, `DB_MAX_CONNECTIONS`, `db.py:114`; `SibylDatabase.from_env()` builds a second pool — only `get_db()` is the singleton; the old "max 5" here was stale, corrected 2026-09-09)
- Backend selection: `SIBYL_REGISTRY_BACKEND=pg` enables PG for model/research registries (default `json`). **gmk prod runs `pg`** (ADR-011 cutover 2026-06-02): PG is SoT, `models/registry.json` gitignored + regenerated via `sibyl model export-json`, flywheel no longer commits it (closes prod-`main` divergence); live-order path is `model_dir`-pinned (registry-independent). Backfill `scripts/migrate_json_to_pg.py` carries `dl_expert` tags + coerces research priority 1-5 (migration `033`). Runbook: `docs/runbooks/adr011-registry-pg-cutover.md`. **Paper SPORTS configs follow the registry** (#1050): `model_dir = "@production"` resolves via `factory._resolve_model_dir` → `get_production(domain).path`, so a `sports_promotion` gate flip actually reaches the flywheel (equities keeps its explicit pin for live-safety). NFL paper config name is UNDERSCORE `/etc/sibyl/paper_nfl.toml` (vs hyphen `paper-mlb.toml`) — verify the ExecStart name before `sudo cp`.
- `sibyl_events` has AFTER INSERT trigger for auto `pg_notify()` — powers PgEventBus cross-process delivery
- Migration: `uv run alembic upgrade head` then `uv run python scripts/migrate_json_to_pg.py`

## Stats

> Counts drift fast — treat as a snapshot. Audit history, production-hardening enumeration, and infra growth detail live in `docs/SESSION_LOG.md`; load-bearing hardening internals in `docs/KEY_CLASSES.md`.

- ~1348 Python src + 85 R (r_strategies/, 37 discoverable + 3 retired + shared helper) + 7 SQL + 6 Stan + 255 OCaml + 500 deploy units, ~478K LOC src, 69 alembic migrations (incl. 056-059 the incident-management chain + 060 the `alpha_event_ledger` partial index backing the scoreboard's partition pre-filter, #1594 + 039 `alpha_event_ledger`/`model_performance_series` + 040 scoreboard RPS + 046 `weather_crps_scoreboard` + 048 strategy PSR/expectancy columns — the ADR-021 measurement scoreboard, now spanning forecast-skill AND strategy-PnL paradigms)
- ~37.4K unit (collected) + 1025 integration tests (38,471 total; the default `addopts` deselects the integration marker), CI green
- Exchanges: Kalshi (live, $100), Polymarket (waitlist), Alpaca (paper), Kraken, IBKR/ForecastEx, Public.com (primary, SDK-wrapped), Tradier (equities+options, sandbox/live), Ironbeam (CME futures execution), Bybit (standalone — crypto perp/LOB capture)
- 7 domains: NFL, Crypto, Economics, MLB, NHL, Weather, Equities
- **Production models** (6, was 7 — MLB has NO production model since 2026-08-08) — *registry-`production` = the model `@production` resolves for paper trading, **NOT a live-validation claim**; the metrics below are TRAINING/holdout in-sample numbers. ADR-021's `model_performance_series` is the live-validation SoT and currently shows ~zero live-confirmed (measurement starved). Equities' `live_gate_mode` is bound `mandatory` (the five other live-gated domains — crypto/economics/nfl/mlb/nhl — run `advisory`; weather is outside LIVE_GATE_DOMAINS. See the ADR-023 row), and live routing stays operator-gated, so none auto-promote to live without a live-settled paired comparison at statistical power.*: Crypto v16b (53 ft, 84.49% holdout acc), NFL `nfl_lf4_20260711` (88 ft, 63.6% holdout acc, AUC 0.678 — promoted 2026-07-11, supersedes v4/92ft; PG-registered `production`, artifact lives on gmk only, not in this checkout), Equities v7 (97 ft, **training** Rank IC=0.0474, IR=1.331 over 50 periods × 431 names — the ADR-028 2026-08-04 rebaseline; the retired 0.139/1.056 pair is preserved in `models/equities_v7/metadata.json` under `invalidated_metrics_pre_2026_08_04`, LightGBM LambdaRank 252d), Economics Bayesian v3, NHL `nhl_honest_20260711` (the `NHLFuturesModel` bracket simulator ships inside the NHL plugin and is **not** a separate registry entry — do not count it as a seventh), Weather v2. **MLB has no production model:** `mlb_20260712` was REVOKED 2026-08-08 (PG `deprecated`) after FAILING its pre-registered ADR-025 look-1 verdict at n=100/100 — Δ+0.0139 excess vs market (bar +0.01) AND Brier 0.2592 > the 0.25 ceiling, both legs. The first completed pre-registered promotion verdict in the system's life; post-mortem #1764. `get_production("mlb")` now returns None, so `/etc/sibyl/paper-mlb.toml` is deliberately PINNED to the artifact path rather than `@production` (an unresolvable sentinel would crash-loop the paper book). PR #1765's `paper_config_follows_registry` audit check fires the moment a successor promotes, so the pin cannot be silently forgotten. *(NHL — and MLB before its revocation — are the ADR-025 §4 honest rebaselines, registered at **version 0** — a real identity, not a bug: their ledger rows key `model_version=0` and the sports promotion gate's incumbent-window check treats version≥0 as valid. Re-verified against the gmk PG registry 2026-08-08; the artifacts live on gmk only, like NFL's.)* **Shadow** (0 usable): the registry still carries `equities_v8_use_meta_features_2026-05-31` as shadow_production but it is label VOID (2026-09-01; artifact lost, retired-basis metrics — see `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`); the canary has reported "missing ic for shadow" daily since 2026-06-29 (shadow age 13 wks). Retention: `models/CLEANUP_POLICY.md`.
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

**Where files go** — new code lives under the `src/sibyl/<subsystem>` that owns the concern (see `docs/MODULE_MAP.md` for the package index, `docs/MODULE_NOTES.md` for the notes). A new domain → `domains/<name>/` (follow "Domain Plugin Development"). Tests mirror source: `tests/unit/<subsystem>/`. One-off scripts → `scripts/`; reusable operator/MCP tooling → `tools/`. Alembic migrations → `migrations/versions/`. Generated artifacts (`reports/`, `data/`, `models/*.json`, `renv/`) are tool-owned — never hand-edit.

**Directory READMEs are threshold-based, not universal.** Add a README when a directory is a *subsystem*: ≥3 collaborating modules, non-obvious architecture, operational thresholds/knobs, or an ABC + implementations. Do **not** add one for leaf / IO / data-fetcher dirs (`*/data`, `*/features`, `serving/proto`), thin wrappers, or single-purpose packages already covered by one Module Map row — those are documented by the Module Map + `docs/KEY_CLASSES.md`, not a duplicate stub. A README that would only restate its Module Map line should not exist.

**README shape** (match the existing ones): one-line purpose → component table (`| File | Purpose |`) → architecture / data-flow → operative thresholds & gotchas → "See also". Templates: `src/sibyl/monitoring/README.md`, `src/sibyl/risk/README.md`.

**When you add a subsystem README, register it** in the Documentation Sync list below so `/sync` and the `Stop` hook keep it current.

## Documentation Sync

When making code changes, keep these in sync:
- **Stats lines are GENERATED — don't hand-edit them.** The numeric Stats in `CLAUDE.md` (the Stats-section `deploy/` bullet + the `~N Python src …` bullet) and `README.md` (Stats table + Deployment line) are regenerated from the live repo by `just stats-fix` (`scripts/sync_stats.py --apply`). Run it on `/sync` + the weekly hygiene sweep; `just stats` (`--check`) reports drift and fails on a missing stat anchor (a doc reformat that orphans a rule — guarded by `tests/unit/scripts/test_sync_stats.py`).
- **`r_strategies/README.md`'s sleeve-roster tables are GENERATED — don't hand-edit them.** Theme-grouped `| File | Edge | Specialist package |` tables between `<!-- BEGIN/END GENERATED ROSTER -->` markers are regenerated from `r_strategies/roster.toml`'s `edge`/`pkg` fields by `just rstrat-roster-fix` (`scripts/sync_rstrat_roster.py --apply`). Edit the TOML, then run the fix — `just rstrat-roster` (`--check`) reports drift. `CONTRACT.md`'s per-wave tables stay separately hand-maintained (a different axis: shipping history, not theme).
- `MEMORY.md` (auto-memory index) — one-line pointer per memory file, updated per session; cold detail offloads to Serena `handoff/_archive/` per the offload convention (never `@import`)
- `CLAUDE.md` — since the 2026-09-09 cut it holds only pointers + the rules that must fire; the curated module notes live in `docs/MODULE_NOTES.md` (the generated package index is `docs/MODULE_MAP.md`) and everything else that used to be inline lives in THIS file (`docs/OPERATING_CONTEXT.md`) — keep both current. Three sections were trimmed to lazy-loading by #1560 and now live elsewhere — keep THOSE in sync too: exchange auth (env vars, per-venue gotchas) → `.claude/rules/exchanges.md` (path-scoped, loads on `src/sibyl/exchanges/**`/`markets/**`); dashboard operative knobs → `src/sibyl/monitoring/CLAUDE.md`; domain-plugin how-to → the `add-domain-plugin` skill
- `docs/KEY_CLASSES.md` — full class catalog with descriptions
- `docs/SESSION_LOG.md` — implementation history and per-session changelog
- `WORKLOG.md` + `TODOS.md` (repo root) — `/sync` Layer 5 owns both alongside SESSION_LOG: append/update the CURRENT ISO week in WORKLOG per its format contract (areas/shipped/decisions/incidents/state), and cross-link each newly-checked TODOS item with `→ WORKLOG <week_start>` (the ISO Monday the work SHIPPED, i.e. the PR merge date — not today) plus a `(closes TODOS <CODE>)` citation in that week's `shipped` bullet. Never reorganize past weeks; backfilling a missed citation is allowed.
- `~/.claude/projects/<project-slug>/memory/MEMORY.md` (`-Users-dro-rice-sibyl` on mac, `-home-dro-rice-sibyl` on gmk) — Sibyl status, test counts, key patterns
- Serena MCP memories — project_overview, task_completion_checklist, suggested_commands
- `README.md` — CLI commands, architecture description, usage examples
- `research/README.md` — research registry summary — sync against `research/categories/*.json`
- `models/README.md` — model registry summary — sync against `uv run sibyl model list`, NOT `models/registry.json`: under the ADR-011 PG backend that file is gitignored and regenerated (`sibyl model export-json`), so it is absent locally and on gmk and reading it silently audits nothing
- `.serena/project.yml` — `language_servers` (the real key name; there is no `languages`), `initial_prompt` (stats / model versions / exchange list), `ignored_paths`, and `ignored_memory_patterns: ["_archive/.*"]` (`/sync` Layer 9)
- The OTHER context stores `/sync` Layer 6 reconciles toward Serena rather than forking a 4th copy: `.remember/` buffers (now/today/recent/archive), `.serena/memories/_archive/plans/_index.md` (legacy pre-SDD plan archive — moved under the ignored `_archive/` pattern 2026-09-09; live plans are `docs/superpowers/plans/`), and `.claude/handoff/<date>/`
- Directory READMEs (56 files; threshold-based per "Project Organization") — component tables, architecture diagrams, thresholds:
  - Infrastructure: `deploy/`, `configs/`, `tests/`, `scripts/`, `docs/`, `migrations/`, `tools/`, `skills/`, `data/`, `ocaml/`, `r_strategies/` (R flywheel challengers + `CONTRACT.md`)
  - Core systems: `src/sibyl/risk/`, `learning/`, `trading/`, `execution/`, `monitoring/`
  - Domains: `src/sibyl/domains/` (base), `nfl/`, `crypto/`, `mlb/`, `nhl/`, `weather/`, `economics/`, `equities/`, `shared/`, `nfl_props/`
  - Exchange: `src/sibyl/markets/`, `src/sibyl/exchanges/`
  - Subsystems (Module Map rows): `src/sibyl/agents/`, `architect/`, `auditing/`, `autopilot/`, `backtesting/`, `chat_ops/`, `cli/`, `config/`, `dispatch/`, `ipc/`, `llm/`, `mcp/`, `optim/`, `positions/`, `serving/`, `supervisor/` — plus newer `compat/`, `doctor/`, `ingestion/`, `integrations/`, `models/`, `ocaml/`, `orchestration/`, `pricing/`, `push/`, `tracking/`, `trading/basis/`, and `src/sibyl/research/` (distinct from the repo-root `research/README.md` above)

A `Stop` hook automatically reminds you to check at session end. Run `/sync` for a thorough manual audit.

---

**Deliberate edits made at extraction (the rest was byte-identical to `origin/main` `CLAUDE.md`, 2026-09-09, when extracted; the file has been maintained by hand since, and `git log -- docs/OPERATING_CONTEXT.md` is the change record):**

1. Title line replaced by this file's title + provenance header; the Module Map section body replaced by a one-line pointer to `docs/MODULE_NOTES.md`.
2. Database Notes → System tables: pool size corrected from the stale "max 5" to the measured `max_connections = 16` + the `from_env()` second-pool fact.
3. Documentation Sync: the `CLAUDE.md` bullet rewritten to describe the post-cut split; the `.serena/memories/plans/_index.md` pointer follows the folder's move to `_archive/plans/`.
4. Project Organization: "(see the Module Map)" → "(see `docs/MODULE_MAP.md` for the package index, `docs/MODULE_NOTES.md` for the notes)".

The two GENERATED stats lines (the `deploy/` row and the `~N Python src …` bullet) still live in `CLAUDE.md`, where `scripts/sync_stats.py` regenerates them; the copies in the Stats section above are frozen at extraction time and are NOT regenerated — read `CLAUDE.md` for the live numbers.
