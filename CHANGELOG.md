# Changelog

All notable changes to Sibyl since the v0.2.0 baseline. Sibyl is a private,
closed-source prediction-market and equity trading system; SemVer here tracks
**operational stability** (production hardening, autonomous-operation guarantees)
rather than public API contracts.

Format inspired by [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Categories: **Added** / **Changed** / **Deprecated** / **Removed** / **Fixed**
/ **Security** / **Hardening** / **Infrastructure** / **Models**.

The v0.2.0 and v0.3.0 entries are backfilled from the GitHub release notes
(`gh release view v0.2.0` / `gh release view v0.3.0`) so this file is the
single source of truth going forward.

---

## [Unreleased]

### Changed
- **ADR renumber (2026-06-02):** resolved two number collisions — deep-hedger
  unfreeze `ADR-006 → ADR-012`, canonical paper ledger `ADR-009 → ADR-013`.
  `ADR-006` now unambiguously = v1.0 GA Readiness, `ADR-009` = cross-language
  differential testing. Added `docs/adr/README.md` (index + numbering convention).
- `pyproject.toml` → `0.4.1-dev` — restores the `docs/RELEASE.md` §6 next-`-dev`
  invariant between releases.

### Hardening
- **v1.0 GA gate de-drift (ADR-006).** Created the `incident-p0`/`incident-p1`/`P1-C`
  GitHub labels that C4/C5 query — they were absent, so those gates passed
  vacuously. Fixed C5's verification: the mtime-based `find -newer` false-tripped
  on edits to old postmortems → now a filing-date check + a since-v0.4.0-tag
  incident-issue query.

Future work. See `docs/RELEASE.md` for the release process and
`~/.claude/plans/vast-sniffing-hickey.md` for the path to v1.0.

---

## [1.0.0] — UNRELEASED (target: 30+ days after v0.4.0)

**Mechanical gate**: ADR-006 defines 12 mechanical criteria (C1–C12).
v1.0 ships when, and only when, every one is verified passing. No
marketing date. Status as of 2026-05-25 cut-prep:

- **C1** ⏳ version/tag — in-tree is `0.4.1-dev` (next-`-dev` per `docs/RELEASE.md` §6); satisfied at the cut when the release PR bumps `pyproject.toml` to `1.0.0`
- **C2** ✅ All P0 audit items closed (P0-A halt-panel PG join, P0-B
  ibgateway `Restart=always`, P0-C stat-card.js XSS via `escapeText`)
- **C3** ✅ Postmortem 2026-05-13 P1 ledger empty
- **C4** ⏳ halt re-trip — soak clock restarted 2026-05-25 after
  crypto/MLB recon+drawdown clears; needs 7d clean streak
- **C5** ⏳ 30d no-P0/P1 soak — day 9 of 30 since v0.4.0
- **C6** ✅ this entry exists
- **C7** ✅ ADR-006 accepted
- **C8** ⚠️ branch protection — GitHub Pro tier-gated on private repos
  (returns 403); see operator waiver in `TODOS.md`. Mitigation:
  pre-commit hooks + collaborator audit.
- **C9** ✅ `scripts/release.sh` executable; v0.4.0/v0.3.0/v0.2.0 cut
- **C10** ⏳ OpenAPI drift — re-verify on gmk before release tag
- **C11** ⏳ integration tests pass on devdb01 — verified at cut-prep
- **C12** ⏳ 1 shadow_production model (`equities_v8c`) ✅; Equities v7 +
  Festina + futures overlay all running; halts=0 as of 2026-05-25

### Added (since 0.4.0)

- **Cohort 3c enhancements** (#223). Phase E10 wires `data_store` into
  `CohortShadowDaemon._extract_features` for full feature parity. E11
  adds the `crypto_v16b_baseline` ChallengerSpec. E12 fits a
  `BetaCalibrator` on the held-out 20% per architecture;
  `SingleExpertPredictor` applies `transform()` after `predict_single`.
- **Tournament publisher + outcomes bridge** (#361). Closes the
  fill→soak gap: equities paper variants tag
  `TradeRecommendation(strategy=variant_name)` so the soak monitor +
  canary script see real fills.
- **5 missing domain settlers** (#375). MLB, NFL, weather, equities,
  futures now emit `SettlementEvent` on contract expiry. Flywheel
  closes for all 8 domains (was 3: crypto/nhl/economics).
- **Kill-switch auto-investigation flywheel** (#374). Trip events
  dispatch headless `claude --print` for diagnosis + draft PR via
  `LISTEN sibyl_kill_switch` PG NOTIFY channel.
- **Futures paper trading** (#378, #379). Front-month contracts
  pre-registered, `max_position_pct=0.25` for vol-targeted CTAs.
  Dashboard rolls up futures alongside other domains.
- **Cross-domain Bayesian prior sharing** (#371). Settlement events
  refine priors in adjacent domains via shared feature surfaces.
- **MU-pattern long-horizon signals** (#368/#369/#370). LeadTimeSignal
  extractor + horizon alignment scoring + Festina verdict override.
- **Production bullet-proofing Phases 1–4** (#373). Network baseline
  capture, USB borg-backup external layer (`/mnt/sibyl-external`),
  post-boot reachability probes, SSH keepalive.
- **Memory-pressure probe** (#366). PSI + MemAvailable hysteresis
  monitor with webhook alerts. Daily `sibyl-memory-pressure.timer`.
- **`--samples-cache` + `--max-samples` cohort training flags**
  (#253/#348). Avoids 54 GB OOM at full grid; sample-gen runs once,
  per-arch trainers read from parquet cache.

### Hardening (since 0.4.0)

- **Halt-panel PG join (P0-A).** `decision_support.list_active_halts`
  joins paper-state with `sibyl_events` so the read path matches the
  write path; halts no longer split-brain on restart.
- **ibgateway `Restart=always` (P0-B).** Daily IB-protocol clean-exit
  no longer bypasses systemd restart logic; postmortem 2026-05-13 §P0-3.
- **stat-card.js delta escape (P0-C).** `escapeText` on `opts.delta`
  closes the stored-XSS via operator-typed `reason` from audit trail.
- **v8c canary `Restart=on-failure` → absolute venv python** (#358).
  `uv` PATH resolution under `bash -lc` in systemd context exited 127;
  fix matches every other Sibyl unit.
- **`SIBYL_DATA_DIR` lazy resolution** (#364). `RecommendationQueue()`
  default queue dir re-evaluated per-call so test monkeypatches +
  late env loads land.

### Infrastructure (since 0.4.0)

- **8-runner gh-actions pool** (`gmk-nucbox-{1..8}`) with per-runner
  `OPAMROOT` + `OPAMTMP` to avoid cross-runner cache pollution.
- **Per-arch transient systemd units** for v17 cohort training (one
  `systemd-run --user --unit=v17-train-<arch>.service` per arch,
  `MemoryMax=30G` cap).
- **Borg external backup layer** active on `/mnt/sibyl-external`
  (916 GB ext4, automount via fstab with `nofail`).
- **Parallel-session guard** (`scripts/new-claude-session.sh` +
  branch-switch hook) — 5-worktree pool tested concurrent.

---

## [0.4.0] — 2026-05-16

**Theme:** 6-domain paper-trading system → 7-domain autonomous trading
platform with Festina equity-investing as canonical production strategy,
multi-domain fanout, OCaml derivatives engine, and full production
hardening after the 2026-05-13 multi-domain outage.

**1,915 commits, 12,236 files changed, +1.7M / -252K lines** across ~3 months.

### By the numbers

| | v0.3.0 | v0.4.0 | Δ |
|---|---|---|---|
| Domains | 6 | 7 (+Equities) | +1 |
| Exchanges | 2 (Kalshi, Polymarket) | 6 (+Alpaca, Kraken, IBKR, Public.com) | +4 |
| Python source files | 227 | 946 | +719 |
| OCaml lib+test files | 0 | 199 | +199 |
| R / SQL / Stan files | 39 / 3 / 5 | 39 / 7 / 6 | +0 / +4 / +1 |
| Source LOC | ~61K | ~302K | +241K |
| Test LOC | ~60K | ~301K | +241K |
| Unit tests collected | 4,081 | 19,902 | +15,821 |
| Integration tests | 58 | 613 | +555 |
| Risk layers | 6 | 7 (+PredictionQualityGate) | +1 |
| Alembic migrations | 7 | 19 | +12 |
| Deploy systemd units | 8 | 294 | +286 |
| ADRs | 1 | 5 | +4 |
| Models in registry | 8 | 99 | +91 |
| Audit-trail event types | 0 | 9 | +9 |
| Trained production models | 2 | 7 | +5 |
| Research items | 38 | 407 | +369 |

### Added — Equities (7th domain) + Festina operating mode (ADR-002)

The canonical production strategy as of v0.4.0:

- **Equities v7** — LightGBM LambdaRank cross-sectional ranker, 252-day horizon, 97/497 features, **Rank IC=0.139, IR=1.056**. Frozen for production; `LiveTrader(mode='production')` reads only v7.
- **Festina operating mode** (ADR-002) — Weekly Tuesday cadence, conviction composite over 6 weighted signal sources (accumulation 0.37, dark pool 0.16, analyst 0.16, options flow 0.13, fundamentals 0.13, insider 0.12), shadow portfolio for execution-alpha measurement, HOLD/WATCH/TRIM/EXIT interactive gate. Implementation: `src/sibyl/trading/festina/` subpackage with ConvictionComposite, ConvictionAllocator (SLSQP), plan_orders, FestinaRunRepository, FestinaShadowPortfolio.
- **Equities v8c shadow soak** — 102 features, IC=0.112, IR=1.106, 4-week paper validation against v7 (since 2026-04-23). Cannot auto-promote to live; requires operator `/promote_from_shadow` + full 6-metric gate.
- **20 UW API endpoints + 19 FMP endpoints** wired (institutional, ETF, insider, dark pool, options flow, analyst signals)
- **ValuePortfolioBuilder** + walk-forward backtester + factor-timing + ownership-signal modules
- **Claude LLM analyst** integration

### Added — Multi-domain fanout (ADR-004)

All 7 domains run autonomous paper-trading flywheels. Per-domain promotion gradient: paper → shadow is autonomous, shadow → live requires operator approval + 4-week soak + 100+ settlement events + manual reconciliation.

### Added — Autonomous learning loop (ADR-005)

Settlement events drive: settlement → anomaly → research_queue → tournament → leaderboard → auto-promote-to-shadow, all without daily operator supervision. Only live capital allocation requires `/promote_from_shadow`.

- `SettlementBus` → `PgEventBus` (PG-persisted, LISTEN/NOTIFY cross-process delivery, 200-event startup replay)
- `AnomalyToTicketSubscriber` — turns settlement losses / drift / flash-crash / alpha decay into research_queue tickets
- `EquityTournament` with walk-forward IC scoring
- `weekly_lessons_synthesis` (Sun 12:00 UTC) — auto-enqueues HYPOTHESIS tickets
- `LessonsStore` — cross-side mac↔gmk knowledge store (migration 011)

### Added — Futures overlay (ADR-003)

ES/MES on IBKR with TSMOM + beta overlay, phased rollout. `PortfolioOrchestrator` allocates at `futures_share=0.30` default alongside Festina at `equity_share=0.70`.

### Added — Exchanges (Alpaca, Kraken, IBKR, Public.com)

- **Alpaca** — API key auth, REST client, fractional shares, paper mode, options chain/snapshot/order
- **Kraken** — HMAC-SHA512 nonce auth, public/private rate limiting
- **IBKR** — Socket auth to IB Gateway, equities/CME futures/ForecastEx, bare-metal IB Gateway 10.45 + IBC 3.23.0 on gmk under Xvfb, IbkrConnectivityMonitor with GREEN/YELLOW/RED hysteresis
- **Public.com** — Primary brokerage, commission-free, SDK-wrapped via `publicdotcom-py`, equities/options/crypto/ETF/bonds

### Added — OCaml DX engine

199 files, 1,131 tests across 82 suites. Derivatives pricing + Greeks + edge harvesting + execution algorithms; runs alongside Python via file-based IPC at `/tmp/sibyl-dx/`.

- **Pricing**: Black-Scholes, SVI, SABR, Heston, Rough Heston
- **Strategies**: delta hedge, deep hedger (Bühler et al. 2019 NN policy + analytical fallback), vol arb, Avellaneda-Stoikov market maker, edge harvester (IPC-fed contract edges), arb executor (cross-exchange Kalshi↔Polymarket), copy trader (Polymarket wallet mimicry)
- **Exchange**: Deribit REST+WS+HMAC, Alpaca REST, Kalshi REST, Polymarket CLOB REST
- **Risk hierarchy**: Kill Switch → VPIN → LiquidityGate → Greeks Risk → Position Limits → DataQualityGate → CVaRGate → MarginGate
- **Flash crash**: Composite CUSUM+VPIN+spread blow-out detector, auto-trips kill switch with 600s cooldown
- **Regime**: Two-axis (direction × volatility) state, 3×3 multiplier adapter, IPC-primary with native fallback

### Added — ChatOps × Portal integration

- **chat_actions** PG-backed action queue (5 kinds × 5 statuses, atomic SQL guard)
- 5 Telegram approval flows (HALT/STATUS/GATE/PROMOTE/TRADE)
- voice/photo intake → research_queue
- Playwright scrapers
- 8-endpoint portal under `/api/portal/chatops/*`
- Bloomberg-density `chatops.html` (4-pane, /ws/live live updates)
- Migration 010: PG LISTEN/NOTIFY for cross-process state-change fan-out
- **OpenClaw**: Telegram bot @sibyl_gmk_bot routes to claude CLI (Max plan)

### Added — Risk hierarchy expansions

6 → 7 layers: PredictionQualityGate sits as a pre-signal quality chokepoint (data freshness, feature completeness, dead zone, expert health). Plus `should_trade` fail-closed, kill switch vol scaling + velocity trigger + sibyl_events persistence, settlement bus retry + cross-process trace_id, IPC staleness hardening, scale-factor caps, group Kelly hard cap, order-gateway circuit breakers, heartbeat dead-man's switch.

### Added — 9-type audit trail + trace_id propagation

- `AuditTrail` — Append-only `data/audit/trading_audit.jsonl`, fsync per write, 9 event types (SIGNAL, RISK_CHECK, ORDER_SENT, ORDER_FILL, ORDER_REJECTED, SETTLEMENT, KILL_SWITCH, OPERATOR_OVERRIDE, MARKET_SNAPSHOT), all wired into LiveTrader
- Trace-ID propagation: LiveTrader binds UUID per poll cycle → re-binds on fill callback → structlog `merge_contextvars` → TradeLogger auto-injects → `PgEventBus._serialize_settlement` carries trace_id through PG seam (closes audit R-P1-1)
- `LogQueryEngine` — DuckDB `read_json_auto()` over JSONL, predicate pushdown, `sibyl logs trace <id>` CLI

### Added — Production infrastructure

- **gmk NucBox** deployment: 294 deploy units (215 system + 79 user)
- **IBKR Gateway** end-to-end: bare-metal IB Gateway 10.45 + IBC 3.23.0 under Xvfb (no Sway needed); IbkrConnectivityMonitor with 60s TCP+ib_async+accounts probe + webhook + dashboard card
- **8-runner gh-runner pool** for self-hosted CI
- **Borgbackup** to TrueNAS via Tailscale (Tier 4 hardening)
- **Cloudflare Tunnel** for sibyl.oldham.io dashboard access
- **Ops dashboard** at port 8271 with two-layer Bearer+X-API-Key auth, 13 section pages, 21+ `/api/*` endpoints
- **Structured webhooks** — 8 event types
- **Daily reconciliation** at 6 AM ET
- **5-domain Bayesian experts** (R/Stan integration)

### Hardening — 2026-05-13 multi-domain outage RCA

Unattended kernel-upgrade reboot exposed 3 latent fragilities (env-file 0640→0600 perm regression, missing claude/node binaries, ibgateway clean-exit bypassing Restart=on-failure). Postmortem at `docs/postmortems/2026-05-13-multi-domain-outage.md` with 14 action items P0-P2. 6 new integration test files act as executable audit:

- `tests/integration/dashboard/test_endpoint_smoke.py`
- `tests/integration/data/test_heartbeat_writer_coverage.py`
- `tests/integration/risk/test_kill_switch_recovery.py`
- `tests/integration/broker/test_ibkr_probe_states.py`
- `tests/integration/settlement/test_settlement_stream_health.py`
- `tests/integration/ops/test_env_file_readable.py`

### Hardening — 2026-05-14 dashboard re-audit + 12 follow-up PRs

8-workstream multi-agent audit at `docs/audits/2026-05-14/`. 12 PRs closing P0/P1 items in 12 hours:

- **#87** audit deliverable; **#89 / #92 / #93** halt panel `sibyl_events` join cascade (fixed the "4 latched halts, reason=auto_halt, halted_at=null" production symptom); **#90** ibgateway Restart=always; **#94** alpha-decay time-bomb test fix; **#98** OCaml opam metadata (CI red-on-every-PR for 1+ week → green); **#101 / #102** audit cleanup + IBKR test API-drift rewrite; **#103** TODOS session entry; **#108 / #109 / #111** repo security (dep CVE bumps, Actions SHA pins, gitleaks); **#123** reconciler positions refresh (P1-C — the actual cause of daily halt re-trips since 2026-05-11)

### Security

- 5 HIGH dependabot advisories closed: urllib3 2.7.0, python-multipart 0.0.28, mako 1.3.12
- GitHub Actions SHA-pinned (21 `uses:` lines across 3 workflows)
- gitleaks pre-commit hook + CI gate (replacement for GHAS-gated secret scanning push protection)
- Settings: `delete_branch_on_merge=true`, squash-only merging

### Models — Equities v7 production + 4 candidates

- **Crypto v16b** (53 ft, 84.49% acc, 0.934 AUC)
- **NFL v3** (418 ft, 61.8% acc)
- **Equities v7** (97 ft, IC=0.139, IR=1.056, LightGBM LambdaRank 252d) — canonical production
- **Equities v8c shadow** (102 ft, IC=0.112, 4-week soak since 2026-04-23)
- **Economics Bayesian v3** (15 ft, Rhat 1.004)
- **MLB v1, NHL v1** (+ NHLFuturesModel for Cup/conference/division via Elo + 10k MC bracket)
- **Weather v2** (bias-corrected GFS, 42 features, 31 ensemble members)

99 total registry: 6 prod / 1 shadow / 4 candidate / 37 experimental / 51 deprecated. Retention policy at `models/CLEANUP_POLICY.md`.

### Documentation

- 5 ADRs (001 exception discipline, 002 Festina, 003 futures overlay, 004 multi-domain fanout, 005 autonomous learning)
- 2 audit deliverables (`docs/audits/2026-05-02/`, `docs/audits/2026-05-14/`)
- 1 outage postmortem (`docs/postmortems/2026-05-13-multi-domain-outage.md`)
- `TODOS.md` — append-only operator-visible todo list
- `docs/RELEASE.md` — release process (this release's process)
- `CHANGELOG.md` — this file
- `~/.claude/plans/vast-sniffing-hickey.md` — 0.3 → 0.4 → 1.0 path

### Deferred to v1.0 or later

Per the v1.0 acceptance criteria in `~/.claude/plans/vast-sniffing-hickey.md`:

- P0-C `settings.html` stored-XSS sweep (likely fleet-wide via `StatCard.render`)
- P1-5 `/etc/sibyl/env` split into env.secrets + env.config
- P1-8 ibgateway pre-IB-protocol-exit timer (PR #90's `Restart=always` covers the crash path only)
- ADR-006 v1.0 GA readiness criteria document
- Branch protection on `main` (requires GitHub Pro, operator decision)
- OpenAPI spec drift fix (8 routes missing from `docs/api/portal_openapi.yaml`)
- Soak window: 30+ days on gmk without P0/P1 incident

### Operator follow-ups (gmk)

- `ssh gmk; claude login` to refresh OAuth (unblocks `sibyl-daily-digest.service`)
- `borg init` on gmk (unblocks `sibyl-borg-backup.service`)

---

## [0.3.0] — 2026-02-23

**Theme:** 2-domain prototype → 6-domain production-grade trading system.
111 commits, 479 files changed, ~88K lines added.

### By the numbers

| | v0.2.0 | v0.3.0 | Δ |
|---|---|---|---|
| Domains | 2 (NFL, Crypto) | 6 (+Economics, MLB, NHL, Weather) | +4 |
| Source files | ~80 | 227 | +147 |
| Source LOC | ~25.9K | ~61K | +35K |
| Unit tests | 1,259 | 4,081 | +2,822 |
| Risk layers | 3 | 6 | +3 |
| Strategies | 5 | 8 + ensemble | +3 |
| Trained models | 2 | 8 (2 prod) | +6 |

### Added — Domains
- **Economics** — Rule-based model using 17 FRED features. Threshold-based logic; no ML required.
- **MLB** — 6 PostgreSQL tables, MLB Stats API + Statcast ingestion, 6 sub-feature extractors (~80 features), XGBoost win/spread/total models with Platt calibration.
- **NHL** — 5 PostgreSQL tables, NHL Stats API ingestion, 7 sub-feature extractors, XGBoost win/puck_line/total, Elo ratings.
- **Weather** — Bias-corrected GFS forecasts for KXHIGH/KXLOW/KXSNOW contracts. Open-Meteo + NWS, per-city/season bias correction.

### Models — Crypto evolution v2 → v6
Crypto model iterations to production at v6 (36 features, 80.8% acc, 0.893 AUC). Microstructure features (IBS, skewness, SMA cross), 5-seed diverse ensemble (XGBoost + LightGBM + CatBoost), 3-param beta calibration, DirichletStacker (ML + BS + options-implied), MetaLabeler profitability gate. Feature pipeline grew 28 → 80 features (36 surviving prune).

### Added — Online learning system
End-to-end settlement-driven loop:
- `SettlementBus` — pub/sub for settlement events with 6 subscribers
- `BayesianCalibrationTracker` — per-decile Beta posteriors
- `CalibrationDriftDetector` — ADWIN-based drift monitor
- `DriftGate` — risk layer scales positions 0.5× on calibration drift
- `PerModelTracker` — per-domain accuracy, Brier, P&L with Beta posteriors
- `BayesianRefitTrigger` — recommends model retrain when accuracy degrades
- `DirichletStacker` — online responsibility-weighted ML + BS expert combination
- `AdaptiveConformalPredictor` — online α adjustment for prediction intervals

### Added — Risk
3 → 6 layer hierarchy: KillSwitch + PositionLimits + LiquidityGate + FeatureHealth + CVaRGate + DriftGate.

### Infrastructure
8 systemd units, post-receive hook, bootstrap script, PG tuning. Git-push-to-deploy via `git push prod main` with smoke test + atomic symlink swap.

---

## [0.2.0] — 2026-02-15

**Theme:** First multi-domain release. NFL + Crypto paper-trading prototype.

### Added — Domains
- **NFL** — XGBoost game-level model (62.9% win accuracy, 0.691 AUC), Elo+Monte Carlo futures model. 19 PostgreSQL tables, 8 sub-feature extractors (418 features).
- **Crypto** — Black-Scholes digital option baseline + XGBoost ML model. 28-feature extractor, Binance OHLCV pipeline (parquet-backed).

### Added — Trading infrastructure
- **Exchanges**: Kalshi (RSA-PSS auth) + Polymarket (HMAC-SHA256 auth) — live clients + paper client.
- **Strategies**: Directional, Market Maker, Hybrid, Arbitrage, Stat Arb — domain-agnostic via DomainRegistry routing.
- **Risk**: Kill switch, drawdown monitor, position limits, feature health checks (3 layers).
- **Execution**: Paper trading with PaperPriceFeed, reconciliation, price feed.

### Quality
- 1,259 unit tests + 45 integration tests (all passing)
- mypy: 0 errors, ruff: 0 errors
- ~25.9K LOC source, ~20.4K LOC tests
