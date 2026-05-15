# 08 — Dashboard (sibyl.oldham.io)

Updated panel-by-panel truthfulness. Builds on the prior audits (2026-05-02 / 2026-05-13 / 2026-05-14); this section reports current state and flags items resolved between then and audit anchor `c0f8ebf`.

## Prior-audit issues — current status

### 2026-05-02 audit (`docs/audits/dashboard_2026-05-02/00_summary.md`)

| # | Finding (2026-05-02) | Current status (2026-05-15) |
|---|---|---|
| **C1** | XSS chain via CSP `unsafe-inline` × audit.html unescaped × `/halt-strategy` strategy charset | Per 2026-05-14 audit "CSP `unsafe-inline` absent; nonces in place on new pages". Closed for new pages; verify cross-page coverage. |
| **C2** | Grafana sub-path proxy no FastAPI auth | Not in 2026-05-14 verified-OK list. **Still open.** |
| **C3** | Settlement → /ws/live pipeline doesn't exist in code | Partial: `ChatActions(event_hook=bus.publish_sync)` wired at `ops_dashboard.py:1658, 1722, 2447` — chat actions reach /ws/live. **No PgEventBus settlement subscriber feeds bus.publish_sync for fill events.** Still partially open. |
| **C4** | Non-atomic halt writes | Per 2026-05-14 "all 7 layers `currently_tripped=false`, `trips_recent=0`" — write path didn't manifest in production after PRs #71/#78. Mirror `clear_halt` atomic pattern in `strategy_kill_switch.py:144` — still open as a defense-in-depth fix. |
| **C5** | Model registry split-brain (JSON vs PG) | **Confirmed live (T1 in `04-model-training.md`)** — economics models are all `deprecated` in JSON, paper-economics service is running. Phase B item #11. |
| **H1-H10** | WS/CSP/queries quality fixes | 2026-05-14 verifies CSP nonces in place on new pages; H2 (ws/live replay) and H5 (`@app.on_event` deprecation) status not re-verified — leave on Phase B punch list. |

### 2026-05-13 audit (`docs/audits/2026-05-13/`)

| # | Finding (2026-05-13) | Current status |
|---|---|---|
| **R-P0-1** | KillSwitch trips never reach `sibyl_events` | **Closed by PR #71** (`bcdc3f76`). `_persist_trip` at `risk/kill_switch.py:600`. |
| **R-P1-1** | trace_id missing on SettlementEvent / `_serialize_settlement` | **Closed by PR #71.** `SettlementEvent` carries `trace_id`. |
| **R-P1-2** | correlation_id missing on Python↔OCaml IPC | Status unclear; check `ipc/message.py` + `ocaml/lib/ipc/message.ml`. |
| **R-P1-3** | 9-event audit trail only writing 1 type | **Closed by PR #78.** AuditTrail wired onto LiveTrader. All 9 event types appear in `audit_trail.py` (lines 133, 157, 175, 199, 217, 238, 282, 318, 337). Verify last 7d of `data/audit/trading_audit.jsonl` on gmk for actual write coverage. |
| **R-MARKET-1** | `.last_check` sidecar not propagated to dashboard | **Closed by PR #82 + #84.** sidecar pattern + responsible-unit annotation. |
| **R-FEST-1** | `festina_run_overdue` banner missing | **Closed by PR #85.** |
| **R-LIVE-1** | Risk-gates banner | **Removed PR #75** — wiring verified end-to-end on gmk. |

### 2026-05-14 audit (PR #87)

| # | Finding | Current status |
|---|---|---|
| 1 | Halt-panel split-brain `decision_support.list_active_halts` | **Closed by PRs #89 + #92 + #93.** PR #89 added the LEFT JOIN, #92 fixed lowercase domain normalization, #93 mapped `reconciliation_escalation` halt reason. Verify on prod with `curl /api/portal/halts/active`. |
| 2 | `ibgateway.service:26` Restart=on-failure | **Closed by PR #90** (`fix(ibkr): ibgateway Restart=always for IB daily clean exit`). |
| 3 | Stored-XSS in `settings.html` via `StatCard.render.delta` | **Not yet closed.** Phase B item. |
| 4 | Integration test backbone — 25 regressions | PR #94 fixes the `alpha_decay_watcher` time-bomb sub-case. Broader fixture sweep still open. |
| 5 | CLAUDE.md stats drift | Verified again here: 98 models vs claimed 93 (+5); etc. Phase B item: `scripts/sync_stats.py`. |

## Dashboard panel inventory + truthfulness

`configs/dashboard_panes.yml` declares the registry panel checks (input to `auditing/checks/dashboard.py`). Pane IDs follow `<page>.<widget>` shape.

| Page | Pane | Source-of-truth | Verdict |
|---|---|---|---|
| `live` | `worklist` | `monitoring/decision_support.list_active_halts` | **TRUTH** (post-PR #89/#92/#93) |
| `live` | `risk_gates` | `monitoring/portal_routes.api_portal_risk_gates` | **TRUTH** (post-PR #75 wiring) |
| `live` | `broker` | paper-state JSON + IBKR connectivity probe | **TRUTH** |
| `live` | `heartbeats` | IPC tmpfs + `monitoring/heartbeat.py` | **TRUTH** |
| `strategies` | attribution + halt/resume | `monitoring/strategy_attribution.py` | **TRUTH** |
| `risk` | VaR / CVaR / stress scenarios | `risk/correlation_stress.py` + `risk/stress_scenarios.py` | **STALE** — per 2026-05-13 `risk.md` "stress scenarios static" |
| `models` | registry | `monitoring/portal_routes.api_portal_models` reads `models/registry.json` | **PLACEHOLDER risk** — JSON-vs-PG split-brain (C5) |
| `markets` | freshness | `.last_check` sidecars + canary | **TRUTH** (post-PR #80/#82/#84) |
| `markets` | IPC | `/tmp/sibyl-dx/*.json` | **TRUTH** |
| `markets` | ingestion canary | per-ticker AAPL.parquet → newest-sibling mtime | **TRUTH** (post-PR #80) |
| `audit` | event browser | `data/audit/trading_audit.jsonl` | **TRUTH for SIGNAL/RISK_CHECK/ORDER_*/KILL_SWITCH/OPERATOR_OVERRIDE** (post-PR #78 wired all 9 event types); remaining 3 types (SETTLEMENT / MARKET_SNAPSHOT) still placeholder writers per CLAUDE.md |
| `chatops` | approval queue | `chat_actions` PG | **TRUTH** |
| `chatops` | intake | `data/intake/*` | **TRUTH** |
| `chatops` | scrapers | `data/scrapers/*` | **TRUTH** |
| `chatops` | digests | `data/digests/*` | Per 2026-05-13 `chatops.md` "Empty digests panel = upstream synthesizer broken" — verify post-PR fixes |
| `chatops` | lessons | PG `lessons` | **TRUTH** |
| `festina` | runs + composite + sources | `festina_runs` PG + composite_stats + source_stats | **TRUTH** (post-PR #85 banner) |
| `sports` | NHL/MLB/NFL Kalshi opps | per-domain market_scanner output | **TRUTH** (dual-layer dedup verified) |
| `alpha-health` | discovery funnel | `monitoring/alpha_funnel.py` | **STALE** per 2026-05-13 `alpha-health.md` "Black-box score; no funnel-stall alert" |
| `synthesis` / `architect` | architect state | `architect/*` | Per 2026-05-13 `synthesis.md` "Both halves of the autonomous learning loop are silently broken today" — verify status |
| `settings` | CICD + env | `monitoring/portal_routes.api_portal_cicd` | **XSS RISK** — PR #87 finding #3 still open |

## Auth & access

Two-layer auth (per `MEMORY.md` "Ops dashboard authentication 2026-05-09"):
1. Outer Bearer middleware (`monitoring/ops_dashboard.py:1765`) — `SIBYL_DASHBOARD_TOKEN`
2. Per-route role (`monitoring/auth.py`) — `SIBYL_DASHBOARD_{ADMIN,ANALYST,PUBLIC}_KEY`

Both env vars live in `/etc/sibyl/env` (group `sibyl`, mode 0640). PR #69 added `tests/integration/ops/test_env_file_readable.py`; PR #95 (open) adds boot-time `sibyl-env-readable.service`.

## Cloudflare tunnel + Grafana

`sibyl.oldham.io` → Cloudflare Tunnel → port 8271 on gmk loopback. Grafana sub-path mounted; **per C2 above, the proxy has no FastAPI Bearer/role check.** Single point of failure = Cloudflare Access.

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| DB1 | WARN | C2 (Grafana proxy no FastAPI auth) and C3 (settlement → /ws/live partial) from 2026-05-02 audit are still open. Both are tracked Phase B. | `monitoring/portal_routes.py` |
| DB2 | WARN | Settings page XSS via `StatCard.render.delta` (PR #87 finding #3) not closed in the merged PR window. Phase B item. | `static/portal/components/stat-card.js:32-42`, `pages/settings.html:178-181` |
| DB3 | INFO | Halt-panel split-brain — the 2026-05-14 P0 — IS closed in main (commits `efae390` / `9710051` / `c0f8ebf`). Quick verifier: `curl /api/portal/halts/active` on gmk should show non-null `reason` for any tripped domain. | `monitoring/decision_support.py:191-252` |
| DB4 | INFO | Audit-trail event type coverage went from 1/9 (May 13) → 9/9 in code (audit_trail.py). Per CLAUDE.md "remaining 6 are placeholder writers" — PR #78 wired RISK_CHECK / KILL_SWITCH / OPERATOR_OVERRIDE actively. Other 6 types' actual write coverage needs a sample from `data/audit/trading_audit.jsonl` on gmk. | `monitoring/audit_trail.py`, PR #78 |
| DB5 | INFO | The `R-LIVE-1` risk-gates banner was REMOVED in PR #75 (`docs(ui)`) because wiring was verified end-to-end. Good closure pattern: only banner when there's an open issue. | PR #75 |
| DB6 | WARN | Dashboard pane count and authoritative manifest live in `configs/dashboard_panes.yml`. No `scripts/check_panes_against_routes.py` ensures every yml-listed pane has a matching FastAPI route. Phase B item #18. | `configs/dashboard_panes.yml`, `monitoring/portal_routes.py` |
