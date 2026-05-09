# Plan: Phase 2 — Automation, OpenClaw↔Claude integration, gmk compute, dashboard verification

## Context

Phase 1 of the dashboard rebuild shipped (Live, Strategies, Risk pages now show decision-grade data; visual audit infrastructure in place; per-page severity drove Stage A/B fixes). Operator now wants the next phase to focus on five interlocking themes:

1. **Automation** — broaden + harden the operational layer (less manual baby-sitting).
2. **OpenClaw ↔ Claude integration** — re-enable LLM-driven routines on gmk via claude-cli (Max plan, free) that were disabled in the 2026-04-30 Anthropic-billing crisis.
3. **gmk compute utilization** — the box has 16 cores, 50 GiB free RAM, 622 GiB free disk, and idle stretches between trading runs. Use it.
4. **Dashboard improvement** — finish Phase 1 (Festina extension, header bar, components) and start Phase 2 (six remaining pages).
5. **Visual inspection + end-to-end verification — explicitly crucial.** Hourly visual audit, regression detection, smoke tests for halt flow / retrain chain / auto-promote chain.

**Hard constraint (parallel session)**: Another agent is working on equities altdata wedges 4A–4D (BLS employment / AIS shipping / USPTO patents fetchers + integration) with a **4-week verification window**. This plan must develop **adjacent** to that work — strictly avoid:
- `src/sibyl/domains/equities/` (their territory)
- Equities trainer pipeline + retrain scripts
- Modifying `models/registry.json` or training artifacts
- Any change that would force a fresh equities retrain or invalidate v8c shadow / v9 candidate metrics

Read-only consumers of equities data (Festina display, model-list display) are fine; this plan stays on the operational + dashboard side of the line.

## Progress so far (preserved from Phase 1, on origin/main)

- `59124b93` decision_support.py + HaltContext + `/api/portal/halts/active`
- `7de13ac4` Live page Active-halts widget
- `bcd157aa` Dual-source halt detection (paper_state + halt files)
- `0650fee3` scripts/dashboard_visual_audit.py (Playwright headless audit)
- `aaf5a2f9` Live page 6 fixes (livefeed cascade, halts drift, fuse.js bundle, Day P&L, hide empty recs)
- `a3d06d07` anomaly-subscriber test isolation
- `ad89d6c1` /sync stats refresh
- `3d65cfd8` tightened Day-PnL helper + audit ERR_ABORTED filter
- `bd79deb3` audit cross-origin localStorage filter
- `d559f83b` Strategies page ARMED-vs-HALTED drift + null PnL
- `6ae99458` Risk page real numbers + stress scenarios + domain exposure
- `5adfb05d` alerts: TimeoutStopSec 30s + warmup 60s

**Latest audit run** (post-fixes): 10 ok / 0 warn / 0 error across all 10 pages.

## Workstreams (5)

### WS-1 — Visual audit hardening (PRIORITY: visual inspection)

Make the audit a regression-detection tool, not just a snapshot generator.

**Additions to `scripts/dashboard_visual_audit.py`:**
- **Per-element assertions**: inject `page.locator(...)` queries per pane to verify specific cells render with expected types (e.g., `live` page must have `≥3` rows in `[data-widget-id=live-halts]` while `count > 0`; risk page must have `≥4` rows in `[data-widget-id=risk-scenarios]`).
- **Run-to-run severity diff**: take two audit dirs (`--baseline data/dashboard-audit/<old-ts>` + current run), compute per-page severity delta. Promote ok→warn or warn→error to a top-level finding.
- **Baseline persistence**: optional `--write-baseline` flag persists current run as `data/dashboard-audit/baseline/` (symlink). Subsequent runs diff against it automatically unless `--no-baseline-diff`.
- **PG persistence**: write each run summary to a new `dashboard_audits` table (timestamp + per-page severity + key counters). `/api/portal/audit-trends` endpoint reads it for a Synthesis-page widget.

**New systemd timer (gmk):**
- `sibyl-dashboard-audit-hourly.timer` + `.service`: runs the audit script via the SSH-tunnel-on-gmk pattern (or directly against `127.0.0.1:8271`) every hour. On regression (severity worsens vs baseline), emits a Telegram alert via `scripts/lib/telegram_notify.sh`.

**Critical files to add/modify:**
- `scripts/dashboard_visual_audit.py` (~200 LOC additions: assertions, baseline diff, PG write)
- `scripts/dashboard_audit_runner.sh` (NEW — wrapper that the systemd timer fires)
- `deploy/systemd/sibyl-dashboard-audit-hourly.service` + `.timer` (NEW)
- `alembic/versions/<next>_dashboard_audits.py` (NEW migration — small table)
- `tests/unit/scripts/test_dashboard_visual_audit.py` (NEW — assertion logic + diff logic)

### WS-2 — End-to-end integration & verification (PRIORITY: e2e testing)

Synthetic flows that exercise the OPERATIONAL stack (no equities pipeline touched).

**Three smoke flows, each runs nightly + on-demand:**

1. **Halt-via-chat-ops smoke**: programmatically `request(kind=HALT, strategy=paper_test)` via `ChatActions`, auto-confirm via test fixture, then audit the dashboard. Assert: Live page Active-halts widget shows `paper_test` within 5s, recovery_checklist non-empty, clear button present. Then auto-clear; audit re-renders with widget hidden.

2. **Decision-support consistency smoke**: probe the four key endpoints (`/api/risk`, `/api/portal/halts/active`, `/api/strategies`, `/api/status`) and assert cross-endpoint consistency (header HALTS == worklist halt rows == strategies-with-halted-true count). This is the same drift class that has caught us twice already.

3. **Dashboard ⇄ trading-state echo**: read `data/paper_*_state.json` directly, then read `/api/trading`, compare equity_cents + halted state. Catches drift between disk-state and API.

**No equities, no festina-specific, no retrain-trigger smoke** (those are inside the wedge-4 verification window).

**Critical files:**
- `tests/integration/dashboard/test_halt_flow_e2e.py` (NEW)
- `tests/integration/dashboard/test_decision_support_consistency.py` (NEW)
- `tests/integration/dashboard/test_paper_state_api_echo.py` (NEW)
- `scripts/run_dashboard_e2e.sh` (NEW — runs the three smoke flows + emits a digest to Telegram)
- `deploy/systemd/sibyl-dashboard-e2e-nightly.service` + `.timer` (NEW — runs at 03:00 ET)

### WS-3 — Dashboard rebuild continuation (Phase 1 finish + Phase 2 prep)

**Phase 1 finishers** — small, high-leverage:
- **Festina page extension** — Top Movers Since Last Run + Execute Simulation widgets. **Read-only** consumers of `festina_composite_stats` table; do NOT modify Festina core, scoring, or write paths. Safe vs the equities verification window.
- **Header bar redesign** — replace `HALTS N · RECS N` with `ALERT (highest unresolved finding) · NEXT (operator's most urgent decision)`. Pulls from existing `/api/portal/worklist`. JS-only.
- **Component extraction** — `HaltCard.js` + `ExposureCell.js` + `DrillThrough.js` lifted from inline templates in live.html / strategies.html / risk.html. Pure refactor; no behavior change.

**Phase 2 starters** — six remaining pages, ranked by user-visible value:
- **Models page** (READ-ONLY against `models/registry.json`): metric-aware rendering already shipped; add prod-vs-shadow IC trend + last-train age + promotion-eligibility flag. **Carefully avoid** any write path that would interfere with v8c-shadow / v9-candidate metrics.
- **Markets page**: cross-reference data freshness with strategy dependents (`/api/portal/markets/dependents` — new endpoint, static config + paper_states join, READ-ONLY).
- **Audit page**: drop hardcoded `event_type=OPERATOR_OVERRIDE` filter; surface the 8 real event types (kill_switch_trip, autopilot_*, risk_breach, anomaly_detected, ingestion_failed, RISK_CHECK, sec_alert).
- **ChatOps + Synthesis + Settings**: tighten existing widgets, no major rebuilds.

**Critical files:**
- `src/sibyl/monitoring/static/portal/pages/festina.html` (extend)
- `src/sibyl/monitoring/static/portal/index.html` (header bar)
- `src/sibyl/monitoring/static/portal/components/HaltCard.js` + `ExposureCell.js` + `DrillThrough.js` (NEW)
- `src/sibyl/monitoring/static/portal/pages/{models,markets,audit,chatops,architect,settings}.html` (incremental)
- `src/sibyl/monitoring/portal_routes.py` (+`/api/portal/markets/dependents`, +`/api/portal/festina/movers`, +`/api/portal/audit/operator-visible` — all read-only)
- `src/sibyl/monitoring/decision_support.py` (+`compute_movers_since`, `audit_filtered_events`)

### WS-4 — OpenClaw + claude-cli routine expansion

**Re-enable LLM-driven gmk routines via claude-cli** (Max plan auth on gmk = free; the 2026-04-30 billing crisis was Anthropic-plugin-specific and doesn't apply here).

**New systemd-timer-driven routines** (each is a shell script that calls `claude --print < prompt.md` and posts the result via Telegram or to PG `lessons` store):

1. `sibyl-llm-anomaly-explainer` (every 15 min) — when an anomaly lesson lands without operator action in 30 min, generate a one-line explanation + suggested verdict via Claude, write a `kind=anomaly_explanation` lesson + Telegram nudge.
2. `sibyl-llm-daily-briefing` (06:30 ET, market open prep) — read the worklist + recent halts + top movers + macro snapshot, generate a 5-line operator briefing, post to Telegram before market open.
3. `sibyl-llm-weekly-synthesis-extension` — already exists (`13-weekly-lessons-synthesis.sh`); extend prompt to include dashboard regressions detected by WS-1 audit timer.
4. `sibyl-llm-routine-failure-watcher` (10 min) — when any timer service goes into `failed` state, generate a one-line root-cause explanation from journal tail + Telegram alert. Replaces silent failures.

**Critical files:**
- `scripts/llm_anomaly_explainer.sh` (NEW)
- `scripts/llm_daily_briefing.sh` (NEW)
- `scripts/llm_routine_failure_watcher.sh` (NEW)
- `prompts/anomaly_explainer.md` + `prompts/daily_briefing.md` + `prompts/routine_failure.md` (NEW)
- `deploy/systemd/sibyl-llm-*.{service,timer}` (NEW × 3)

**Reuses**:
- `scripts/lib/telegram_notify.sh` (already in repo, idiomatic)
- `LessonsStore` (already exists; we just write new `kind` values)
- claude-cli installed on gmk + `~/.claude/` Max plan auth

### WS-5 — gmk compute utilization (idle-time work)

**Saturate idle stretches with non-equities work** — three workloads, each gated to "trading hours off" (21:00–06:00 ET) so they don't compete with daytime systems:

1. **ResearchQueue drainage acceleration** — currently 160 queued tickets, 5/week throughput. Bump producer cadence (`10-research-producer.sh`) from "3× weekly" to "daily off-hours". Bump tournament-runner (`09-research-tournament.sh`) from Sat-only to nightly. Stays inside the existing flywheel (does NOT produce equities-specific tickets while wedge 4 is in flight; producer filter list).

2. **Continuous walk-forward audit** — overnight job that runs walk-forward IC re-computation for ALL non-equities domains (NHL, MLB, Crypto, Weather, Economics) and writes results to `audit_trail.jsonl` + `lessons` store. Replaces the manual "let's check IC stability" question.

3. **Audit framework continuous run** — Phase-B `sibyl audit pipeline` + `sibyl audit dashboard` run hourly via systemd timer (already used by WS-1 for dashboard; add the pipeline-side audit too). Findings flow to PG and to Telegram on regression.

**Critical files:**
- `scripts/walk_forward_audit_nightly.sh` (NEW — uses existing `WalkForwardLiveBacktester` from `src/sibyl/backtesting/`, filtered to non-equities domains)
- `deploy/systemd/sibyl-walk-forward-nightly.{service,timer}` (NEW — 02:00 ET)
- `deploy/systemd/sibyl-pipeline-audit-hourly.{service,timer}` (NEW)
- Update `scripts/openclaw_research_producer.sh` to (1) bump cadence and (2) filter out equities ticket kinds while the verification window is open

## Sequencing

1. **WS-1 first** (visual audit hardening) — gives us the regression net for everything else. ~2 days.
2. **WS-2 in parallel with WS-3 finishers** (header bar + components + Festina extension) — independent surfaces. ~3 days combined.
3. **WS-4** (LLM routines) — once WS-1's regression-alerting pattern is proven (so we know how to wire LLM-driven jobs into Telegram + lessons). ~2 days.
4. **WS-5** (gmk compute saturation) — last, because it depends on WS-1 + WS-2 to verify the increased load doesn't degrade dashboard responsiveness. ~2 days.
5. **Phase 2 dashboard pages (WS-3 continued)** — interleaved across the 4-week window, one page per few days.

Total horizon: roughly **2 weeks of active work**, then continuous improvement during the equities verification window.

## Critical files (rolled-up)

### NEW
- `scripts/dashboard_audit_runner.sh`
- `scripts/run_dashboard_e2e.sh`
- `scripts/walk_forward_audit_nightly.sh`
- `scripts/llm_anomaly_explainer.sh` + `llm_daily_briefing.sh` + `llm_routine_failure_watcher.sh`
- `prompts/anomaly_explainer.md` + `daily_briefing.md` + `routine_failure.md`
- `src/sibyl/monitoring/static/portal/components/HaltCard.js` + `ExposureCell.js` + `DrillThrough.js`
- `tests/integration/dashboard/test_halt_flow_e2e.py` + `test_decision_support_consistency.py` + `test_paper_state_api_echo.py`
- `tests/unit/scripts/test_dashboard_visual_audit.py`
- `alembic/versions/<next>_dashboard_audits.py`
- `deploy/systemd/sibyl-dashboard-audit-hourly.{service,timer}` + `sibyl-dashboard-e2e-nightly.{service,timer}` + `sibyl-walk-forward-nightly.{service,timer}` + `sibyl-pipeline-audit-hourly.{service,timer}` + `sibyl-llm-*.{service,timer}` (×3)

### MODIFIED
- `scripts/dashboard_visual_audit.py` (assertions + baseline diff + PG persistence)
- `src/sibyl/monitoring/portal_routes.py` (+3 new read-only endpoints)
- `src/sibyl/monitoring/decision_support.py` (+`compute_movers_since` + `audit_filtered_events`)
- `src/sibyl/monitoring/static/portal/index.html` (header bar)
- `src/sibyl/monitoring/static/portal/pages/festina.html` + `audit.html` + `markets.html` + `models.html`
- `scripts/openclaw_research_producer.sh` (cadence bump + equities filter)

### REUSED (do NOT duplicate)
- `scripts/lib/telegram_notify.sh` — Telegram dispatch
- `src/sibyl/learning/lessons.py:LessonsStore` — for LLM routine outputs
- `src/sibyl/auditing/checks/dashboard.py` — Phase B audit framework
- `src/sibyl/backtesting/walk_forward_live.py` — walk-forward replay
- `src/sibyl/chat_ops/actions.py:ChatActions` — for halt-flow e2e fixture
- `scripts/dashboard_visual_audit.py` — already-shipped Playwright driver

### EXPLICITLY OUT OF SCOPE (parallel-session territory)
- `src/sibyl/domains/equities/**` (wedges 4A–4D)
- Equities trainers (`scripts/retrain_equities*.sh`, `train_equities.py`)
- `models/equities_*` directories — DO NOT register new entries while v8c shadow / v9 candidate metrics are accumulating
- New equities altdata fetchers / feature integrations
- Anything that would force an equities retrain or invalidate the 4-week verification window

## Verification

```bash
# 1. New unit + integration tests pass
uv run pytest tests/unit/scripts/test_dashboard_visual_audit.py -v
uv run pytest tests/integration/dashboard/ -m integration -v

# 2. Visual audit catches injected regression
# (smoke: temporarily break a page → audit reports severity drop with diff context)
uv run python scripts/dashboard_visual_audit.py \
  --baseline data/dashboard-audit/<known-good> \
  --pages live --settle-ms 6000

# 3. New LLM routines fire end-to-end (manual one-shot via systemd)
ssh gmk 'systemctl --user start sibyl-llm-anomaly-explainer.service; \
  journalctl --user -u sibyl-llm-anomaly-explainer.service -n 30'

# 4. Phase-B audit stays green for new endpoints
uv run sibyl audit dashboard --json | jq '.totals'
# expect: 0 block_deploy

# 5. Halt-flow e2e smoke against gmk
uv run python tests/integration/dashboard/test_halt_flow_e2e.py
# expect: halt appears within 5s, clear within 5s, screenshots saved

# 6. Pipeline audit nightly catches non-equities domain drift without
#    touching equities artifacts
ssh gmk 'systemctl --user start sibyl-walk-forward-nightly.service; \
  journalctl --user -u sibyl-walk-forward-nightly.service -n 50'
```

## Verification of the constraint (no equities interference)

Before any commit lands:
1. `git diff --name-only origin/main` MUST NOT include any path under `src/sibyl/domains/equities/` or `models/equities_*` or `scripts/retrain_equities*`.
2. New systemd timers MUST be filtered to non-equities domains in their script bodies.
3. Any `/api/portal/*` endpoint that joins to `models/registry.json` MUST be read-only (no writes; no triggering retrain).
4. Run `git log origin/main..HEAD --stat` and visually confirm equities paths are absent.

## Outcome (definition of done for Phase 2)

When all five workstreams ship:
- **Visual audit runs hourly on gmk** and Telegram-alerts on regression. Dashboard regressions surface within 60 minutes max instead of waiting for the operator to notice.
- **Three e2e smoke flows run nightly** — halt-flow / decision-support consistency / paper-state-API echo — and post a digest. The "we shipped a fix that caused another bug" failure mode is caught the morning after.
- **All 10 dashboard pages** render decision-grade content (not just the 3 Phase-1 ones). Header bar shows ALERT + NEXT instead of HALTS + RECS counts.
- **gmk's idle compute is saturated** with non-equities walk-forward audit + research-queue drainage + pipeline audit, all gated to off-hours so trading isn't impacted.
- **Four LLM-driven routines** fire on gmk via claude-cli (anomaly explanation, daily briefing, routine-failure root cause, weekly synthesis) — restoring the LLM layer that the billing crisis took offline.
- **Equities verification window is preserved** — zero changes under `src/sibyl/domains/equities/` or `models/equities_*`.
