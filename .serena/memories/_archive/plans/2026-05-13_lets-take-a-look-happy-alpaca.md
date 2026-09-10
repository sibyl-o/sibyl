# Logging & Traceability Reconciliation Audit

## Context

Trigger: 2026-05-13 multi-domain outage (commit `376f3ce5`) plus a "shit ton of errors" surfacing on the ops dashboard. The postmortem identifies failure modes that the existing logging system did not catch in time. The user wants a repo-wide audit that cross-references **what the docs claim** about logging/traceability against **what the code actually does**, with the 2026-05-13 incident as the load-bearing test case.

Scope expansions (mid-conversation):
- **Heartbeats**: explicitly audit the data-freshness heartbeat system (18 sources, postmortem-flagged silent failure mode).
- **Live dashboard visual inspection**: hit `https://sibyl.oldham.io` with `X-API-Key: a5864a35…` (provided by user) and capture every panel's rendered state.
- **Panel-by-panel reconciliation**: for each panel — visual state + code path (handler → query → state file/PG/JSONL) + log emission (what shows up in journald/audit/JSONL when the panel updates).
- **Section coverage** (all dashboard surfaces named by user): `Live`, `Strategies`, `Risk`, `Models`, `Markets`, `Audit`, `Chatops`, `Festina`, `Sports`, `Alpha`, `Synthesis`. Each section gets:
  1. Visual snapshot (what panels render, what data shows, what 'No data'/error states surface)
  2. Code map (handler in `ops_dashboard.py`/`portal/`/templates + the data source it reads — JSON file, PG table, IPC file, JSONL log)
  3. Log emission audit (does the read path log on failure? On success? Trace-ID tagged? Visible in journald?)
  4. Gap callout (what would fail silently? Is there a heartbeat for this data source?)

The goal is a **three-way gap matrix**: doc claim ↔ code reality ↔ live runtime behavior. Verdict per row: `HOLDS` / `PARTIAL` / `BROKEN` / `MISSING DOC` / `SILENT FAILURE`. Output is a single reviewable audit document. Implementation of fixes is out of scope for this pass — the audit names the gaps so they can be triaged.

> **Credential handling**: The X-API-Key the user provided lives only in this plan file context and outgoing curl/Bash commands. It is NOT written into the final audit deliverable, NOT echoed back to the user, and NOT stored in memory. Treat as a session-bound secret.

---

## What's Already Mapped (from Phase 1 exploration)

### Logging substrate that exists in code

| Layer | Location | What it does |
|------|---------|-------|
| Structlog config | `src/sibyl/log_config.py` | Unified processor chain, JSON or console, 50MB rotating JSONL at `{log_dir}/sibyl.jsonl`, per-domain level overrides, `log_timing()` context manager |
| Trade logging | `src/sibyl/monitoring/trade_logger.py` | Structured JSONL events + `RotatingFileHandler` + `_MonitoredRotatingHandler` health flag |
| Audit trail | `src/sibyl/monitoring/audit_trail.py` | Append-only `data/audit/trading_audit.jsonl`, fsync per write, **9** event types (CLAUDE.md says "8" — drift) |
| Event bus persistence | `src/sibyl/learning/pg_event_bus.py` | `sibyl_events` table + `pg_notify` trigger + LISTEN/NOTIFY fan-out + 200-event startup replay |
| Log query | `src/sibyl/monitoring/log_query.py` (LogQueryEngine) | DuckDB `read_json_auto()` over JSONL with predicate pushdown; `sibyl logs` CLI |
| PnL/trades | `src/sibyl/monitoring/pnl_tracker.py` | Realized/unrealized + equity snapshots |
| Drift monitors | `monitoring/{psi,shap,calibration_drift_alerting,calibration_tracker,cusum_detector,alpha_decay}.py` | Per-feature/calibration/CUSUM/alpha-fade detection |
| Connectivity probe | `src/sibyl/monitoring/ibkr_connectivity.py` | TCP+ib_async+accounts probe, GREEN/YELLOW/RED hysteresis, JSON state file, webhook on transition |
| Reconciliation | `src/sibyl/execution/reconciliation.py` | Daily 6 AM ET drift check, `ReconciliationReport` w/ severity, integrates `AuditTrail` |
| OCaml side | `ocaml/lib/trading/log.ml` | Separate JSONL log file per OCaml process |
| Systemd → journald | `deploy/systemd*/` | ~20 units use `StandardOutput=journal` + `SyslogIdentifier=`; most traders rely on supervisor capture |
| Rotation | `scripts/{gh_runner_log_rotate.sh, rotate_audit_log.sh}` | Filesystem retention helpers |

### Doc claims about logging (collected from agent inventory)

| Doc | Claim | Status |
|-----|-------|--------|
| `CLAUDE.md` line 98 | "log_config.py = structlog config + log_timing()" | Accurate (module pointer) |
| `CLAUDE.md` (hardening section) | "8-type audit trail" | **DRIFT** — code has 9 event types |
| `docs/SESSION_LOG.md` D3 | "Logging — structlog centralized, trace ID propagation, DuckDB LogQueryEngine, `sibyl logs` CLI (+31 tests)" | Needs verification |
| `docs/KEY_CLASSES.md:251` | "TradeLogger: JSONL structured logging, rotation, trace ID, health monitoring" | Needs verification |
| `docs/KEY_CLASSES.md:256` | "LogQueryEngine: DuckDB JSONL querying, `sibyl logs` CLI" | Needs verification |
| `src/sibyl/monitoring/README.md` (Trace ID Injection) | "LiveTrader sets UUID trace ID per poll cycle via `structlog.contextvars.bind_contextvars(trace_id=...)`; TradeLogger reads from context → end-to-end signal-to-fill trace" | **Critical claim — needs end-to-end verification** |
| `src/sibyl/monitoring/README.md` (Health Monitoring) | "TradeLogger tracks I/O failures via `_MonitoredRotatingHandler`; `healthy` property returns False when write failures exceed threshold" | Verify the threshold and whether `healthy` is consumed anywhere |
| `deploy/README.md` | "Observability (Prometheus + Grafana, T2.1)" + journald tailing examples | Verify Prometheus/Grafana wiring still matches stated state |
| `docs/research/ops_dashboard_redesign_research.md` | "Every actuating action writes audit log" (design principle) | **BROKEN per postmortem** — kill-switch trip does not |
| `docs/postmortems/2026-05-13-multi-domain-outage.md` P1 §7 | "KillSwitch._trigger() should append a row to `sibyl_events`" | **MISSING** in code today |
| `docs/adr/002-festina-operating-discipline.md` | "Every invocation leaves an audit trail" | Verify Festina write path actually hits audit_trail.jsonl |
| `docs/adr/001-exception-discipline.md` | References 2026-04-10 silent-exception audit | Cross-check against the post-#68 `_safe_error` pattern |

### Gaps the 2026-05-13 postmortem explicitly proved exist

A. **Kill-switch trip reason black hole** — `_trigger()` writes no `sibyl_events` row → halts show `reason=auto_halt, halted_at=null`. P1 §7.
B. **EnvironmentFile permission regression undetectable at app layer** — PR #65 broke 0640→0600; 71 user units + 31 system units silently failed to start. App logging can't see pre-`ExecStart` failures.
C. **Alerting layer's own SPOF** — `sibyl-data-freshness-alert.service` itself depends on `/etc/sibyl/env`, so the page-out path was broken by the same regression.
D. **IB Gateway clean exit (`status=0`) bypasses `Restart=on-failure`** — no journal line explains the skip; probe state transitions don't carry per-stage diagnostics (tcp/handshake/accounts) into journald in a grep-friendly form.
E. **Missing `claude` / `node` / `npm` binaries at boot** — services depending on them failed silently with no pre-flight binary-existence test.
F. **Soft-fail dashboard handlers** — bare `except: return {}` patterns hide handler crashes. PR #68 (`1fce3b4d`) fixed one (`revalidations` route → `_safe_error(exc)`); how many others remain?
G. **Recovery is manual** — `scripts/recover_2026-05-13_outage.sh` codifies the fix but no `ExecStartPre` / boot hook runs it.
H. **Re-trip loop** — daily reset writes `triggered=false`; trader re-trips within seconds and overwrites the file; no audit-trail row records the cycle.

### New integration tests already added (commit 376f3ce5)

| Test | Covers |
|------|--------|
| `tests/integration/test_endpoint_smoke.py` | Every `/api/*` returns 200 + valid JSON; catches silent 5xx-ing panels |
| `tests/integration/test_heartbeat_writer_coverage.py` | Every `_DATA_SOURCES` entry has a writer wired |
| `tests/integration/risk/test_kill_switch_recovery.py` | Trip reason → halt file → PG audit row → dashboard endpoint (with XFAIL where gap remains) |
| `tests/integration/test_ibkr_probe_states.py` | GREEN/YELLOW/RED transitions, stage-label preservation |
| `tests/integration/test_settlement_stream_health.py` | 21-routine SQL stall detector against fixture events |
| `tests/integration/test_env_file_readable.py` | Every `EnvironmentFile=` is readable by the unit's runtime user (154 cases) |

These tests act as **assertive doc** — they encode the expected logging/traceability invariants in executable form.

---

## Verification results (Phase 1 complete)

### Trace-ID chain — verdict per link

| Link | Status | Evidence |
|------|--------|----------|
| LiveTrader binds `trace_id` per poll cycle | ✓ | `src/sibyl/execution/live_trader.py:~970` UUID4 hex[:12] |
| LiveTrader re-binds on fill callback | ✓ | `live_trader.py:~1139` re-binds from signal metadata |
| StreamingTrader binds on WS tick | ✓ | `streaming_trader.py:~180` |
| structlog `merge_contextvars` in processor chain | ✓ | `log_config.py:76` |
| TradeLogger auto-injects from contextvars | ✓ | `trade_logger.py:115-127` (manual extraction in `_log()`) |
| `logs/trading/trades.jsonl` populated with trace_id | ⚠️ | File exists but **0 lines** — no recent trading runs |
| **PgEventBus persists `trace_id` to `sibyl_events`** | **✗** | `pg_event_bus.py:460-472` `_serialize_settlement()` has no trace_id field; SettlementEvent dataclass has no trace_id |
| **OCaml IPC carries correlation ID** | **✗** | `src/sibyl/ipc/message.py` — MLSignal / PositionEntry / PositionLedger / HaltState / Heartbeat / RegimeIPC: none have a trace/correlation field |
| LogQueryEngine can filter by trace_id | ✓ | `log_query.py:127-136` SQL extracts `$.trace_id` or `$.metadata.trace_id` |
| `sibyl logs trace <id>` CLI works | ✓ | wired in log_query CLI |

**Verdict**: 5/6 logical hops carry trace_id within Python; **two breaks** — settlement event persistence (sibyl_events table loses signal context) and OCaml IPC boundary. The monitoring/README.md claim "end-to-end signal-to-fill tracing" is **PARTIAL** — true within Python, false across PG event bus and across OCaml process boundary.

### Heartbeat / freshness — count discrepancy + SPOF confirmed

- Postmortem says "18 stale heartbeats"; code defines **28** in `_DATA_SOURCES` (ops_dashboard.py). Postmortem count was the number that fired alerts, not total tracked. Worth clarifying in audit.
- Two parallel heartbeat systems:
  - Architect heartbeat (`src/sibyl/architect/heartbeat.py`) → `data/architect_heartbeat.json`, 5-min cadence, 10-min stale threshold
  - Trading heartbeat (`src/sibyl/monitoring/heartbeat.py`) → `/tmp/sibyl-heartbeat`, 10s rate-limited
- Freshness alert (`scripts/data_freshness_alert.sh`):
  - 30-min timer, **two-cycle gate** + 6h cooldown
  - **CONFIRMED SPOF**: systemd unit has `EnvironmentFile=/etc/sibyl/env` → if env file unreadable, entire alert layer dies (the 2026-05-13 cascade)
  - Script-level fallback exists for missing token, but NOT for unreadable env file
- Dashboard heartbeat panel rendering does **NOT** distinguish "writer crashed" from "writer running but emitting nothing" — operator must inspect log files manually

### Live state right now (curl with X-API-Key + Authorization: Bearer, both = user-provided key)

| Endpoint | State | Note |
|---|---|---|
| `/api/portal/halts/active` | `{halts:[], count:0}` | No active halts (correct after recovery) |
| `/api/portal/risk-gates` | All 7 layers: `currently_tripped=false`, `last_trip_ts=null`, `trips_recent=0` | **GAP MANIFESTING** — kill switch tripped this morning; nothing recorded |
| `/api/risk-report` | NAV $4,539.08, 275 positions, conc 1.02%, max stress loss = 15% (regime change) | Healthy |
| `/api/broker/ibkr/status` | GREEN, 79 consecutive successes since `2026-05-13T14:07:11` | Recovered from morning outage |
| `/api/data-freshness` | **stale_count=6 / total=28** | Fear&Greed 28h, VIX 28h, On-chain BTC 28h, UW Analysts 76h, Supervisor 29h vs 600s threshold (!), Allocation file missing |
| `/api/ipc` | 5 active, **1 stale** | `contract_edges.json` 4 days stale (last 2026-05-09); dashboard shows it as active file |
| `/api/portal/worklist` | empty | No operator items |
| `/api/portal/chatops/actions?status=pending` | empty | No approvals queued |
| `/api/portal/alpha-funnel` | 12 → 4 → 1 → 0 → 0 (scout→hypothesis→tournament→promotion→deprecation) | Funnel functional, no completions |
| `/api/portal/festina/details` | 4157 B | Cached run available |
| `/api/portal/domain-health` | 2540 B | All domains scored |
| `/api/audit-trail` | 6531 B for limit=20 | Audit JSONL queryable |
| `/api/strategies` | 4382 B | Strategy attribution populated |
| `/api/portal/opportunities/snapshot` | 107057 B | Kalshi NHL/MLB/NFL snapshot live |
| `/api/portal/chatops/digests?days=7` | empty | No digests in last week — flag |
| `/api/portal/chatops/scrapers` | 1 scraper (`sec_8k_recent`), last_run_ts=null, output_count=0 | **Scraper appears unused** |

### Other open items still TBD before writing

1. Sample `logs/trading/trades.jsonl` from gmk (current local sample is empty) to confirm trace_id on real records
2. Count remaining `except.*return {}` patterns after PR #68 — code-map agent flagged "minor consistency" but didn't enumerate
3. Confirm CLAUDE.md "8-type audit trail" vs code's 9 event types — call out as doc drift
4. Doc the webhook event types — confirm the "8 event types" claim from CLAUDE.md matches `monitoring/alerts.py` or wherever webhook senders live
5. Decide deliverable path + scope with user → drives the final plan structure

---

## Final plan (locked after user scope decisions)

### Step 0 — Grant Bash permission for SSH to gmk

User-approved. Via the `update-config` skill (or direct edit to `.claude/settings.local.json`), add a rule scoped narrowly:

```json
{
  "permissions": {
    "allow": [
      "Bash(ssh gmk:*)"
    ]
  }
}
```

Prefer `.claude/settings.local.json` (machine-scoped, not committed) over the global settings.

### Step 1 — Live production verification (read-only over SSH)

One batched SSH session, no writes. Capture into a local artifact file for citation in the audit. Commands:

1. `stat /etc/sibyl/env` — confirm post-recovery perms still hold
2. `ls -la /home/sibyl/sibyl/logs/trading/ && wc -l + head -2 <newest>.jsonl` — does prod trade log carry `trace_id`?
3. `tail -3 /home/sibyl/sibyl/data/audit/trading_audit.jsonl` — confirm 9-event-type audit log is live
4. `systemctl list-units --failed` + `systemctl --user list-units --failed` — any units still failed post-recovery?
5. `cat /home/sibyl/sibyl/data/architect_heartbeat.json` + `ls /tmp/sibyl-dx/` — heartbeat writer state
6. `cat /tmp/sibyl-ibkr-connectivity.json` — probe snapshot (we have HTTP API but the on-disk format is what the panel reads)
7. PG queries via the host's psql (sourced from `/etc/sibyl/env`):
   - `SELECT channel, event_type, count(*) FROM sibyl_events WHERE created_at > now() - interval '7 days' GROUP BY 1,2 ORDER BY 3 DESC`
   - `SELECT * FROM sibyl_events WHERE channel ILIKE '%kill%' OR event_type ILIKE '%halt%' ORDER BY created_at DESC LIMIT 20` — should be empty per the postmortem gap; if non-empty, KillSwitch._trigger writes somewhere undocumented

### Step 2 — Write top-level audit deliverable

Path: `docs/audits/2026-05-13/00-logging-traceability-audit.md`

Structure:
1. **Executive summary** — top 5 findings with file:line evidence and severity
2. **Methodology** — Phase 1 exploration agents, live API capture, gmk SSH evidence
3. **Logging substrate inventory** — the inventory table from this plan
4. **Doc-claim gap matrix** — every doc claim → verdict (HOLDS / PARTIAL / BROKEN / MISSING DOC / SILENT FAILURE) → evidence
5. **Trace-ID chain analysis** — 6-link verdict table; the two breaks (PgEventBus, OCaml IPC) explained
6. **2026-05-13 failure-mode coverage matrix** — each RCA component → which log layer should have caught it → did it? Cross-link section sub-docs
7. **Heartbeat & freshness assessment** — 28-source map, alert SPOF, what stale looks like on dashboard, currently-stale list
8. **Soft-fail handler sweep** — post-PR-#68 bare-except patterns remaining in portal/monitoring
9. **Cross-process traceability** — Python→PG, Python→OCaml, Python→systemd; correlation strategies
10. **Recommendations** — P0/P1/P2, each mapped to existing postmortem action items so we don't duplicate work
11. **Appendix** — grep commands, on-disk evidence excerpts, live API response snippets (sanitized)

### Step 3 — Write 11 per-section sub-docs

Path: `docs/audits/2026-05-13/{section}.md`. One per dashboard section named by user.

Common template per sub-doc:

```
# Section: <Name>

## Visual structure
- Template path (src/sibyl/monitoring/static/portal/pages/<name>.html)
- Panels enumerated (panel name + what it shows + which API it calls)
- Current live state (from this morning's snapshot; sanitized)

## Code path (panel → route → data)
- For each panel:
  - Route: <path> (file:line)
  - Handler function
  - Data source (JSON / PG / IPC / JSONL via DuckDB)
  - Error handling pattern (try/except + _safe_error? bare? logger calls?)

## Log emission
- What this section's panels log on update / failure
- Trace-ID propagation status for this section's data flow
- Journald visibility (does the relevant systemd unit log to journal?)

## Gaps specific to this section
- Silent-failure modes (what would produce 'No data' without surfacing an error)
- Missing heartbeats / freshness signals
- Specific 2026-05-13 incident lessons applicable here

## Recommendations (P0/P1/P2)
- Scoped to this section; cross-link to top-level audit recs
```

Coverage list (11): `live.md`, `strategies.md`, `risk.md`, `models.md`, `markets.md`, `audit.md`, `chatops.md`, `festina.md`, `sports.md`, `alpha-health.md`, `synthesis.md` (covers `architect.html`).

### Step 4 — Index file

Path: `docs/audits/2026-05-13/README.md` — short index linking to top-level audit + all 11 sub-docs, with one-line summary of each. Makes the audit discoverable from `docs/` browsing.

### Critical files / references (for the implementer)

| File | Why it matters |
|------|--------|
| `src/sibyl/log_config.py` | Single source of structlog config |
| `src/sibyl/monitoring/trade_logger.py:115-127` | TradeLogger contextvar merge |
| `src/sibyl/execution/live_trader.py:~970, ~1139` | Trace-ID bind sites |
| `src/sibyl/learning/pg_event_bus.py:460-472` | `_serialize_settlement()` — the trace-ID drop |
| `src/sibyl/ipc/message.py` | Python↔OCaml message types — no correlation ID |
| `src/sibyl/monitoring/audit_trail.py` | 9-event-type append-only audit (CLAUDE.md drift to 8) |
| `src/sibyl/monitoring/ops_dashboard.py` | `_DATA_SOURCES` (28 entries), all `/api/*` panel endpoints |
| `src/sibyl/monitoring/portal_routes.py` | 3,790-line portal routes module (most `/api/portal/*` handlers) |
| `src/sibyl/monitoring/static/portal/pages/*.html` | 13 section templates |
| `src/sibyl/monitoring/data_freshness.py` (or wherever `_DATA_SOURCES` is read) | Freshness logic |
| `scripts/data_freshness_alert.sh` | The SPOF alert layer |
| `deploy/systemd/sibyl-data-freshness-alert.service` | Has `EnvironmentFile=/etc/sibyl/env` (the cascade trigger) |
| `docs/postmortems/2026-05-13-multi-domain-outage.md` | The anchor incident |
| `tests/integration/test_endpoint_smoke.py`, `test_heartbeat_writer_coverage.py`, `risk/test_kill_switch_recovery.py`, `test_ibkr_probe_states.py`, `test_settlement_stream_health.py`, `test_env_file_readable.py` | New integration tests acting as executable assertions |

### Verification (how to test the audit is right)

This is a documentation-only deliverable. Verification = peer-readable + machine-verifiable evidence:
1. Every doc-claim gap-matrix row must cite a file:line. Spot-check 5 random rows by running the cited grep/read commands.
2. Each section sub-doc must list panels matching the live dashboard navigation (cross-reference `index.html` sidebar entries).
3. Top recommendations must each link to either (a) a postmortem action item ID, or (b) a specific code file:line that needs changing.
4. The audit must explicitly call out the existing integration tests that already encode the asserted invariants — these become executable proof of the audit's claims.
5. Optional follow-up: open one tracker issue per P0/P1 recommendation, linking to the audit doc.

### Discovery handling (user directive)

While writing the audit, any issue I find that is **out of the audit's documentation scope** — code bugs, missed test cases, broken endpoints, deploy-config drift, dead scrapers, stale model registry rows, etc. — gets added to the todo list (`TaskCreate`) rather than silently flagged in the audit or fixed inline. The audit doc still calls them out; the todo list ensures they don't vanish after this session.

Examples of likely out-of-scope discoveries to expect:
- `contract_edges.json` IPC file is 4 days stale (`/tmp/sibyl-dx/`) but dashboard treats it as active → bug in IPC stale-threshold or in the producer
- `sec_8k_recent` scraper exists but `last_run_ts=null, output_count=0` → either dead or never wired
- 6 stale data sources right now → may be unrelated to the outage; each gets its own root-cause todo
- Supervisor heartbeat 105946s old vs 600s threshold → urgent operational follow-up
- Likely other findings during the panel-by-panel pass

### Out of scope for this pass

- No code edits to wire `KillSwitch._trigger() → sibyl_events` (postmortem P1 §7) — that's a separate PR informed by this audit.
- No code edits to add `trace_id` to `SettlementEvent` dataclass — separate PR.
- No code edits to OCaml IPC message types — separate, deeper design effort.
- No edits to existing docs (CLAUDE.md, monitoring/README.md, deploy/README.md) to fix drift — these get *flagged* in the audit, fixes are separate.
- Pure-curl visual inspection cannot render JS; some panel-level interactions (filters, dynamic refresh) are inferred from code rather than verified visually. Audit will mark these as "inferred from code path."
