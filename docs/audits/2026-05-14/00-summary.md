# Dashboard Re-Examination — 2026-05-14 — Summary

**Audit window**: 2026-05-13 → 2026-05-14 (12 PRs since postmortem anchor `376f3ce5`).
**Predecessors**: `docs/audits/dashboard_2026-05-02/` + `docs/audits/2026-05-13/`.
**Live anchor**: gmk, 2026-05-14 17:41 UTC; snapshots at `./snapshots/`.

## Headline

**The 2026-05-13 outage's primary symptom is reproduced exactly today.** Production dashboard surfaces **4 latched halts** (Economics / Crypto / NHL / MLB) with `reason=auto_halt`, `halted_at=null` — the *same* domains, *same* pattern as the postmortem snapshot. PR #71 successfully wrote 5 `trip` rows to `sibyl_events` last week, but the read path at `/api/portal/halts/active` was never re-pointed to join them. **The postmortem's P1 §7 fix landed half. The split-brain is still on production.**

## Top 5 findings

| # | Finding | Severity | Workstream | Anchor |
|---|---|---|---|---|
| 1 | **Halt panel split-brain** — write path lands (PR #71), read path stale. `decision_support.list_active_halts` (`decision_support.py:177`) reads `.halted` files + paper-state bool but never joins `sibyl_events.trip`. Same 4 latched halts as May 13. | **P0** | W2 | `02-halt-panel-split-brain.md` |
| 2 | **`ibgateway.service` Restart=on-failure still wrong** in deploy tree (`deploy/systemd/ibgateway.service:26`). Clean daily IB-protocol exit (`status=0/SUCCESS`) keeps bypassing it. Will cause another 9.5h outage at next 03:44 UTC restart. Postmortem P0-3 — **MISSING**. | **P0** | W1 | `01-postmortem-action-status.md` §P0-3 |
| 3 | **Stored-XSS in `settings.html` via `StatCard.render.delta`** — `stat-card.js:32-42` writes `delta` arg via `root.innerHTML` with zero escaping; `settings.html:178-181` passes operator-typed `reason` from audit trail. Same vector class May-2 audit closed in worklist/lessons; new instance, separate file. | **P0** | W4 | `04-new-surface-cicd-settings.md` §C-4 |
| 4 | **Integration test backbone has 25 regressions hiding real coverage** — 11 ERRORS in `test_ibkr_probe_states.py` (kwarg drift), 12 FAIL in `test_endpoint_smoke.py` (fixture reads `SIBYL_API_KEY`, code reads `SIBYL_DASHBOARD_TOKEN`), 2 FAIL in `test_settlement_stream_health.py` (NOT NULL constraint). The executable audit PR #69 introduced is **silently passing despite testing nothing**. | **P1** | W5 | `05-integration-tests-status.md` |
| 5 | **CLAUDE.md stats block is wrong on 8 of 10 dimensions** — integration tests claimed 391 vs actual 612 (+56%), unit tests 18,967 vs 19,370, OCaml files 199 vs 832, deploy units 264 vs 244 (direction reversed). PR #76 fixed 3 items it explicitly targeted, untouched the rest; no `scripts/sync_stats.py` exists. | **P2** | W6 | `06-doc-drift-recheck.md` §5 |

## Gap matrix (claim ↔ code ↔ runtime)

| Claim | Code reality | Runtime evidence | Verdict |
|---|---|---|---|
| "KillSwitch trips write to `sibyl_events`" (postmortem P1 §7) | PR #71 wired `KillSwitch._persist_trip → PgEventBus.publish_kill_switch` (`kill_switch.py` + `pg_event_bus.py`) | 5 `trip` rows in last 7d on gmk ✅ | **HOLDS** |
| "Halts panel surfaces trip reason" (recovery_checklist text) | `list_active_halts` reads only `.halted` files + paper-state bool (`decision_support.py:177`) — never queries `sibyl_events` | 4 halts on production with `reason=auto_halt`, `halted_at=null` 🚨 | **BROKEN** |
| "9-type audit trail wired to LiveTrader" (PR #78) | All 9 event types call `audit_trail.append` from `live_trader.py` after PR #78 | `trading_audit.jsonl` tail shows recent rows ✅ | **HOLDS** |
| "Trace ID propagates end-to-end" (`monitoring/README.md`) | Python side ✓; PG event bus ✓ post-PR-#71; OCaml IPC still no correlation field | `sibyl_events.trace_id` populates on recent rows ✅ Python-only | **PARTIAL** (OCaml IPC deferred per May 13) |
| "Every actuating action writes audit log" (`ops_dashboard_redesign_research.md`) | `clear_killswitch`, `halt_strategy` both call `audit_trail.append` (verified by W4) | Audit-trail tail shows operator overrides ✅ | **HOLDS** |
| "CSP `unsafe-inline` removed; all scripts nonced" (May 2 audit recommendation) | `_stamp_csp_nonce` applied to all pages, including new `cicd.html`/`settings.html` | Live CSP header captured: no `unsafe-inline` ✅ | **HOLDS** |
| "Integration test backbone covers postmortem actions" (PR #69) | 6 test files exist | 25 tests broken by fixture drift; only 4/14 postmortem actions actually covered 🚨 | **BROKEN** (test-vs-code drift) |
| "CLAUDE.md statistics accurate" (`docs/SESSION_LOG.md` D3) | Stats block hardcoded, no auto-sync | 8/10 dimensions wrong; integration test count off by +56% | **STILL BROKEN** |
| "OpenAPI spec is source of truth for portal contract" (May 2 audit) | `scripts/check_portal_api_drift.py` flags 8 routes missing from `portal_openapi.yaml` | Drift is pre-existing baseline, not regression from #70-#81 | **PARTIAL** (pre-existing) |
| "Mutating endpoints behind chatops approval" (May 2 architectural rec) | `halt-strategy` + `clear-killswitch` are *operator* direct levers, not chatops kinds (per `chat_ops/actions.py:VALID_KINDS`) | Working as designed — no regression | **HOLDS (with explicit exception)** |

## P0 / P1 / P2 action list

### P0 — must fix this week

- **P0-A** Halt panel `list_active_halts` join. ~50 LOC in `src/sibyl/monitoring/decision_support.py:177`. Recommendation: **Option A** (LEFT JOIN `sibyl_events` latest `trip` per domain). Maps to postmortem **P1-7 read half**.
  - Files: `decision_support.py`, 1 new integration test, update `recovery_checklist` text
  - Bonus: also surfaces `threshold`, `current_value`, `exceeded_pct`, `trace_id` (currently missing)
- **P0-B** `deploy/systemd/ibgateway.service:26` — change `Restart=on-failure` → `Restart=always`. Maps to postmortem **P0-3**.
  - Files: 1 systemd unit; reload + restart on gmk
- **P0-C** `settings.html` stored-XSS in `StatCard.render.delta`. Patch `stat-card.js:32-42` to escape `delta` like every other render path, OR enumerate all callers and refuse non-string `delta`. Likely **fleet-wide audit** because the same primitive renders in `live.html`, `risk.html`, `models.html`.
  - Files: `static/portal/components/stat-card.js`, plus sweep of all `StatCard.render` callers

### P1 — fix this iteration

- **P1-A** Integration test fixture regressions:
  1. `tests/integration/broker/test_ibkr_probe_states.py` — replace `green_at_consecutive_successes` kwarg with `warning_threshold` / `critical_threshold`
  2. `tests/integration/test_endpoint_smoke.py` fixture — set `SIBYL_DASHBOARD_TOKEN` not `SIBYL_API_KEY`
  3. `tests/integration/settlement/test_settlement_stream_health.py` — add `event_type` to fixture INSERTs (NOT NULL)
- **P1-B** Postmortem P1-5 env split (separate `/etc/sibyl/env.secrets` from `/etc/sibyl/env.config`) — **MISSING**
- **P1-C** Postmortem P1-6 kill-switch re-trip-on-restart loop — **MISSING**. No code change, no test. The reset script keeps writing `triggered=false` and the trader keeps re-tripping within seconds. Likely root cause: drawdown computed from stale baseline + zombie process (per postmortem 1b). Needs root-cause investigation + a regression test.
- **P1-D** Postmortem P1-8 daily ibgateway restart timer — **MISSING**. Even with P0-B (Restart=always) the IB-protocol daily exit is a graceful event; an explicit 30-min-before-restart timer would prevent the gateway from being in mid-bounce when traders try to connect.
- **P1-E** Operator follow-up: `claude` CLI OAuth re-auth on gmk (`ssh gmk; claude login`) — unblocks `sibyl-daily-digest.service` (failing since 2026-05-12)
- **P1-F** Operator follow-up: `sibyl-borg-backup.service` repo not initialized — `Repository /home/sibyl/backups/borg-repo does not exist`. Run `borg init` per Tier 4 plan in `.serena/memories/plans/2026-05-12_lets-take-a-look-magical-mountain.md`.

### P2 — backlog

- **P2-A** Sync CLAUDE.md stats block — add `scripts/sync_stats.py` that updates the numeric block from `git grep -c | wc -l` / `pytest --collect-only`; wire to a pre-commit hook or weekly timer.
- **P2-B** OpenAPI spec drift — 8 routes missing from `portal_openapi.yaml`. Pre-existing baseline, not a regression. Add to `scripts/check_portal_api_drift.py` CI gate.
- **P2-C** Postmortem P2-9, P2-10, P2-11, P2-12 — all **MISSING**. Re-prioritize after P0/P1 land.
- **P2-D** Integration test coverage — add tests for postmortem actions P1-5, P1-6, P1-8 (currently uncovered)
- **P2-E** `monitoring/README.md:82` — `healthy` property claim; code has `is_healthy` (drift)
- **P2-F** ADR-002 §71 "every invocation leaves audit trail" — Festina doesn't use AuditTrail at all (uses `FestinaRunRepository` + sibyl_events). Either fix the doc or wire AuditTrail.
- **P2-G** PR #76 introduced its own drift: "3 of 9 audit events wired" became false 14 min later when PR #78 landed. CLAUDE.md line removed in P2-A above.

## What this audit verified is OK (don't re-check)

- **Auth boundary**: Cloudflare Access + Bearer middleware fail-closed; all 9 auth-bypass smokes returned 401. CSP `unsafe-inline` absent; per-process nonce present.
- **IBKR connectivity**: recovered from May 13 outage; GREEN with 1841 consecutive successes; probe + alerting working as designed.
- **Data freshness**: recovered; 0/28 stale today vs 18/28 on May 13. All ingest timers caught up.
- **Live risk hierarchy**: all 7 layers `currently_tripped=false`, `trips_recent=0`. Engine state is healthy — only the persisted-state read path is wrong.
- **`AuditTrail` 9-event-type wiring**: PR #78 closes the May-13 "only 3/9 wired" gap.
- **`SettlementEvent.trace_id`** propagation across the PG event-bus seam: PR #71 closes one of the two May-13 trace-ID breaks.
- **CSP nonces** on `cicd.html` and `settings.html`: present and matching the response header.
- **Mutating-endpoint architecture**: `halt-strategy` + `clear-killswitch` are intentionally direct operator levers (not chatops kinds); audit trail logs every invocation.

## Cross-workstream throughlines

1. **Write-path-only fixes recur**. PR #71 wrote trip events but didn't update the read path. PR #78 wrote audit events but the dashboard panel for them is read-only (no UI surface to filter by event type yet). PR #80 fixed the canary write path but the freshness panel didn't get re-pointed to the new mtime source. **Pattern**: when fixing observability, *always* verify the read path consumes the new write.
2. **Test fixtures drift faster than code**. The integration test backbone PR #69 added is exactly the kind of executable assertion the audit wanted — but it's silently broken because no one ran it after the SUT changed names (`SIBYL_API_KEY` → `SIBYL_DASHBOARD_TOKEN`). **Pattern**: integration test fixtures need a smoke run in CI on every PR that touches the SUT.
3. **The 4 latched halts are the same 4 latched halts**. Economics / Crypto / NHL / MLB latched on May 11 04:02 EDT during the kernel reboot, latched again on May 13, latched today. Same domains every time. The "zombie process detector" action (P1-13) shipped (per W1) but the underlying re-trip loop (P1-6) didn't, so the latch keeps reasserting. **The audit's main job is to surface that this is recurring, not residual.**
4. **PR #76 was a docs-only triage that left more drift than it removed**. Fixed 3 explicitly-named items; left 8 untouched; introduced 4 new drift items same day. The audit-driven doc-fix workflow needs to be exhaustive, not surgical.

## Open questions for follow-up

- Should the halt panel fix (P0-A) also re-write the recovery_checklist text? Currently says "no .halted file means reason wasn't persisted" — after fix, message should explain that PG event-bus is the source of truth.
- The zombie process detector (W1 says LANDED via `7f480c8f`) — is it actually preventing the re-trip loop, or only alerting on it? W7 snapshots suggest the latch is still asserting, which would mean detector ships but root cause unfixed.
- Settings.html XSS sweep — what's the right scope: just settings.html, or fleet-wide audit of every `StatCard.render` caller across 13 pages?
