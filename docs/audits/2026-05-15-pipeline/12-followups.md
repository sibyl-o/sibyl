# 12 — Phase B follow-ups

Each item sized **XS / S / M / L** (≤30 min · ≤2h · ≤1d · >1d). Each gets its own PR. Numbered for cross-reference.

## Programmatic checks (extend `sibyl.auditing.checks/`)

| # | Title | Check module | Size | Catches |
|---|---|---|---|---|
| 1 | OCaml-Festina source artifact existence | new `auditing/checks/festina_sources.py` | **S** | Detects when vol_term/vrp/stress_headroom artifacts are stale or empty so `ConvictionComposite.score` doesn't silently degrade to 7-source. |
| 2 | Per-domain tournament liveness | new `auditing/checks/flywheel.py` | **M** | Flags domains with `>=100` settlement events but no `XxxTournament` class or no leaderboard updates in 14d. Drives the "missing tournament" gap. |
| 3 | Per-domain ingestion-to-model wiring | new `auditing/checks/domains.py` | **M** | Each domain: latest data parquet in `data/<d>/` is `<7d` old · trainer was last run `<30d` ago · model in registry has `status in {production, shadow_production, candidate}`. |
| 4 | Anomaly publisher coverage | new `auditing/checks/anomaly.py` | **S** | Drift/alpha-decay/regime publishers wired to `PgEventBus` (currently only `flash_crash` + settlement). Per `learning/anomaly_to_ticket.py:33-35` docstring. |
| 5 | ChatActions table & LISTEN/NOTIFY trigger | new `auditing/checks/chat_ops.py` | **S** | DB-level check that migration 010's `trg_chat_actions_notify` exists and fires (test row → check NOTIFY queue). |
| 6 | Claude routine ROI freshness | new `auditing/checks/routines.py` | **S** | Each of 23 routines: at least 1 successful run in expected cadence window (cron diff < 1.5× cadence). |
| 7 | Routine 20 slot | extend `auditing/checks/routines.py` | **XS** | Either fill the gap or document the retirement. |
| 8 | Festina source weight ramp | extend `auditing/checks/festina_sources.py` | **S** | `autofit_weights()` last-run output for each source; alert if weight has been clamped at 0 for >30d (likely emitter dead). |
| 9 | Routine budget vs Anthropic cap | new `auditing/checks/llm_budget.py` | **S** | Per-day LLM-cost routine count vs documented 15/day cap. |
| 10 | Sports dedup direct-caller guard | extend `auditing/checks/runtime.py` | **S** | Trace any direct `market_scanner.scan()` call outside `contract_generator.py` — bypasses scanner-level dedup. |

## Code fixes (one PR each)

| # | Title | Where | Size | Source |
|---|---|---|---|---|
| 11 | JSON↔PG registry consistency script | `scripts/check_registry_consistency.py` | **S** | T1 in `04-model-training.md` — economics models all deprecated in JSON, paper-econ running. |
| 12 | `scripts/sync_stats.py` to keep CLAUDE.md "Stats" line in sync | `scripts/sync_stats.py` + Stop hook | **S** | T2 in `04-model-training.md`, 2026-05-14 audit F5 |
| 13 | Per-domain `paper_soak_progress` panel | `monitoring/portal_routes.py` + `static/portal/pages/...` | **M** | D2 in `07-domains.md` — operator can't see ADR-004 §7 progress |
| ~~14~~ | ~~Settlement → /ws/live bridge for fill events~~ | ~~wire `PgEventBus` settlement subscriber → `bus.publish_sync`~~ | ~~**S**~~ | ~~C3 from 2026-05-02 audit, still partially open~~ — **CLOSED** by prior work at `monitoring/ops_dashboard.py:1689` (`SettlementToLiveBridge` implements SettlementSubscriber → `live_bus.publish_sync`); regression test added in PR-E4 |
| 15 | OCaml-side IPC writers for vol_term / vrp / stress_headroom | `ocaml/lib/trading/live_surface.ml:write_to_ipc` (does not exist) | **L** | FE1 in `06-festina-equities.md`, ADR-002 Bucket #15 |
| 16 | Futures paper service wired | `deploy/systemd*/sibyl-paper-futures.service` + `configs/paper_futures.toml` + `cli/factory.py` registration | **M** | FE2 in `06-festina-equities.md`, ADR-003 Phase 1 unblocker |
| ~~17~~ | ~~Atomic halt write (mirror `clear_halt`)~~ | ~~`risk/strategy_kill_switch.py:144`~~ | ~~**XS**~~ | ~~C4 from 2026-05-02 audit~~ — **CLOSED** by prior work at `monitoring/strategy_kill_switch.py:152-155` (audit-doc lookup pointed at wrong path); regression test added in PR-D1 |
| 18 | Pane manifest ↔ FastAPI route drift check | `scripts/check_panes_against_routes.py` | **S** | DB6 in `08-dashboard.md` |
| ~~19~~ | ~~`TRADE` kind audit~~ | ~~`chat_ops/actions.py:42`~~ | ~~**XS**~~ | ~~OC1 in `09-openclaw-chatops.md` — find any caller; deprecate or document~~ — **CLOSED** by PR-D1: TRADE has an active producer at `execution/trade_approval.py:159-164` (`TradeApprovalGate.check`) for live-order approval gating; audit was wrong. Producer/consumer documented in `chat_ops/actions.py` `VALID_KINDS` comment; regression tests added |
| 20 | StatCard XSS fix | `static/portal/components/stat-card.js:32-42` | **S** | DB2 in `08-dashboard.md`, 2026-05-14 PR #87 finding #3 |
| 21 | Weather in `.last_check` sweep | `weather/market_scanner.py` + freshness config | **S** | D2 in `02-data-layer.md` |
| 22 | `feature_schema.json` per model | `domains/base.py` + each `trainer.py` | **M** | F3 in `03-feature-extraction.md` — catches predict-time schema drift |
| 23 | `sibyl equities feature-count --model <id>` CLI | `cli/equities_cli.py` | **XS** | F1 in `03-feature-extraction.md` |
| ~~24~~ | ~~Grafana proxy FastAPI auth~~ | ~~`monitoring/portal_routes.py` Grafana mount~~ | ~~**S**~~ | ~~C2 from 2026-05-02 audit~~ — **CLOSED** by prior work at `monitoring/portal_grafana_proxy.py:244-291` (HTTP + WS routes both gate on `Role.ANALYST`, accept api_key via header/query/cookie); regression test added in PR-E4 |
| 25 | `@app.on_event` → `lifespan` migration | `monitoring/ops_dashboard.py:2441/2475/2501/2532` | **S** | H5 from 2026-05-02 audit |

## Strategic items (separate planning, not single-PR)

| # | Title | Notes |
|---|---|---|
| 26 | Per-domain tournament runners (crypto first) | The biggest missing piece — ADR-005's autonomous loop is equities-only today. Crypto tournament substrate exists with 1 baseline; needs the 5 differentiated v17 challengers + per-challenger inference. Then weather/economics/sports each need their own. Per-domain target: own `XxxTournament` class with domain-specific IC/Brier metrics. |
| 27 | Routine consolidation review | 23 routines is a lot. Some may overlap (13+14 daily/weekly synthesis; 18+04 pnl rollups). Quarterly review against `routine_outcome` lesson volume. |
| 28 | Cross-machine pairing (Mac side) | Operator action documented in `docs/openclaw/cross-machine-pairing.md`. Not a code PR. |
| 29 | gmk worktree cleanup | 24 dangling `worktree-agent-*` branches per 2026-05-10 inventory. Operator runs `scripts/end-claude-session.sh <tag>` for each. |
| 30 | PG-backed dedup state for AnomalyToTicketSubscriber | W2 in `05-flywheel.md` — restart clears the budget. May want PG persistence for cross-process consistency, despite the documented "fresh start is a feature" stance. |

## Severity rollup

- **BLOCK_DEPLOY** items: 2 (T1 economics registry; W1/D3 per-domain tournament missing)
- **WARN** items: 11 (FE1/FE2 Festina sources + futures runtime; DB1/DB2 dashboard XSS + Grafana auth; CR1 routine budget; OC1 TRADE kind; D2 weather freshness; F1/F2 feature schema; T2 stats drift; CR1 routine budget vs cap)
- **INFO** items: 18 (rest)

## Ordering hint

If picking one PR/week, suggested sequence:
1. **#11** (registry consistency) — verifies the economics finding is real
2. **#1** (Festina source artifact check) — closes the longest-running stub
3. **#2** (per-domain tournament liveness) — paves the way for #26
4. **#3** (per-domain ingestion-to-model) — closes the seam audit gap
5. **#15** (OCaml writers) — biggest leverage on equities Festina
6. **#16** (futures paper service) — unlocks ADR-003 Phase 1
7. Remaining checks (#4-#10) batched in a single Phase-B-checks PR
8. Code fixes (#14/#17/#18/#19/#20/#22-#25) one PR each, low-risk
9. **#26** (per-domain tournaments) as a larger 4-week project
