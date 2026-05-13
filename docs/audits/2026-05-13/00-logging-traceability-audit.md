# Sibyl Logging & Traceability Audit — 2026-05-13

**Author:** Claude (post-2026-05-13 multi-domain outage reconciliation pass)
**Trigger:** Postmortem `docs/postmortems/2026-05-13-multi-domain-outage.md` + dashboard error reports
**Method:** Three-way reconciliation — doc claims ↔ code reality ↔ live production state on gmk
**Status:** Read-only audit. Fixes are out of scope; recommendations link to existing postmortem action items where they exist.

---

## 0. TL;DR

Sibyl has a thorough logging *substrate* (structlog config, append-only audit JSONL, PG event bus with LISTEN/NOTIFY, drift monitors, connectivity probes, OCaml-side JSONL) and a good *observability* surface (the ops portal at `sibyl.oldham.io`). What it does not have is end-to-end **traceability** — the ability to follow a single failure mode through the layers and prove that every layer logged it.

Five findings dominate, with empirical evidence from prod on gmk:

1. **Kill-switch trips never reach `sibyl_events` (PG).** `trades.jsonl` on gmk has 10 `kill_switch` events; the PG `sibyl_events` table has **0 kill/halt rows ever**. The dashboard's `/api/portal/risk-gates` correctly reports `last_trip_ts=null` because the trip never landed where the panel reads from. This is the postmortem's gap A, manifesting in production right now (verified 2026-05-13 16:07 UTC).
2. **The 9-event audit trail is being used as a 1-event store.** `data/audit/trading_audit.jsonl` on gmk holds **3,192 `OPERATOR_OVERRIDE` events** and **zero** of `SIGNAL`, `RISK_CHECK`, `ORDER_SENT`, `ORDER_FILL`, `ORDER_REJECTED`, `SETTLEMENT`, `KILL_SWITCH`, `MARKET_SNAPSHOT`. Docs claim the audit covers actuating actions; code claims 9 event types; reality is one. (`CLAUDE.md` says "8-type"; code defines 9.)
3. **Trace-ID propagation is 4/6 hops, not 6/6.** Doc claim ("end-to-end signal-to-fill") is **PARTIAL**. Within Python the chain works: `LiveTrader` binds `trace_id` per cycle (verified — 2,583 of 18,844 lines in prod `trades.jsonl` carry one), `TradeLogger` merges contextvars, `LogQueryEngine` filters by it. But `PgEventBus._serialize_settlement()` drops the field entirely and OCaml IPC messages have no correlation ID. Cross-process traceability fails at both seams.
4. **6 of 28 data sources are stale right now**, including `Supervisor` at 29h vs a **600 s threshold** and `UW Analysts` at 76h. The freshness-alert script is in 6-hour cooldown (5,397 s into 21,600 s), so the operator has not been paged. The dashboard panel shows red but cannot say *why* a writer is stale.
5. **Three currently-failing units are silently logging-only.** `sibyl-supervisor-watch` (TypeError on `NoneType` predicted_prob — **fix landing in this commit**), `sibyl-ingest-crypto-intraday` (stale CLI flag `--source`), `sibyl-lessons-daily-synth` (claude+ollama fallback chain broken). None of these show up in any Sibyl-application surface — only in `systemctl list-units --failed`. The dashboard has no "failed unit" panel.

**Severity P0 (the audit's top recommendation):** Implement postmortem Action P1 §7 — make `KillSwitch._trigger()` write to `sibyl_events`. Until then the dashboard's risk-gate panel is structurally unable to show trip history; the panel is a *false negative*, not just empty.

---

## 1. Methodology

**Phase 1 (read-only exploration).** Three parallel `Explore` subagents:
- Mapped the logging substrate in `src/` (structlog config, audit trail, event bus, drift monitors, OCaml log.ml, systemd journald wiring).
- Inventoried every `.md` in the repo containing logging-related claims (CLAUDE.md, monitoring/README, KEY_CLASSES, ADRs, postmortems, research docs).
- Cross-referenced the 2026-05-13 postmortem against the substrate to identify gaps.

**Phase 2 (panel-by-panel + live inspection).** Two parallel agents + direct curl:
- Mapped every dashboard panel to its FastAPI route (`portal_routes.py`, `ops_dashboard.py`) and data source.
- Confirmed heartbeat coverage (28 sources, two parallel heartbeat systems).
- Verified trace-ID claim end-to-end with grep evidence.
- Pulled live JSON from `https://sibyl.oldham.io` (X-API-Key + Bearer auth, both = same user-provided key) for 22 endpoints.

**Phase 3 (production ground-truth).** Read-only SSH session to gmk:
- `stat /etc/sibyl/env`, `ls /home/sibyl/sibyl/logs/trading/`, `tail /home/sibyl/sibyl/data/audit/trading_audit.jsonl`.
- `systemctl list-units --failed` (system + user scope) + `systemctl status` on the three failing units.
- `psql` against the production PG instance for `sibyl_events` histograms.
- Python histogram of `trades.jsonl` event types (18,832 lines on gmk) and `trace_id` presence (2,583 hits).

All evidence cited in this audit was collected within a single one-hour window on 2026-05-13 between 15:00–16:10 UTC. Live state is timestamped against this window; PG queries are all-time histograms where indicated.

---

## 2. Logging substrate inventory

| Layer | Location | What it does | Verified on gmk |
|------|---------|-------|----|
| Structlog config | `src/sibyl/log_config.py` | Unified processor chain (incl. `merge_contextvars`), JSON or console, 50 MB rotating JSONL at `{log_dir}/sibyl.jsonl`, per-domain level overrides, `log_timing()` context manager | ✓ |
| Trade event log | `src/sibyl/monitoring/trade_logger.py` (`_log()` at L115–127) | Structured JSONL with rotation; auto-merges `trace_id` + `cycle` from contextvars | ✓ (18,844 lines on gmk, 2,583 with trace_id) |
| Settlement log | `logs/trading/settlements.jsonl` | Side-channel settlement record (separate from event bus) | ✓ (72 events since 2026-05-09) |
| Audit trail | `src/sibyl/monitoring/audit_trail.py` | Append-only `data/audit/trading_audit.jsonl`, fsync per write; **9** event types defined | ⚠️ Only `OPERATOR_OVERRIDE` ever written (3,192 of 3,192) |
| Event bus persistence | `src/sibyl/learning/pg_event_bus.py` | `sibyl_events` table + `pg_notify` trigger; LISTEN/NOTIFY fan-out; 200-event startup replay | ⚠️ Only 87 rows all-time (85 settlement + 2 festina) |
| Log query | `src/sibyl/monitoring/log_query.py` (`LogQueryEngine`) | DuckDB `read_json_auto()` over JSONL, predicate pushdown; `sibyl logs` CLI; supports `trace()` filter | ✓ (filter SQL extracts `$.trace_id` or `$.metadata.trace_id`) |
| PnL/equity | `src/sibyl/monitoring/pnl_tracker.py` | Realized/unrealized, equity snapshots | ✓ (`equity_snapshot` = 16,248 / 18,832 trades.jsonl events) |
| Drift monitors | `psi_monitor.py`, `shap_monitor.py`, `calibration_drift_alerting.py`, `calibration_tracker.py`, `cusum_detector.py`, `alpha_decay.py` | Per-feature / per-model drift | not exercised in this audit (no recent retraining trace) |
| Connectivity probe | `src/sibyl/monitoring/ibkr_connectivity.py` | TCP + ib_async + accounts probe; GREEN/YELLOW/RED hysteresis; JSON state file; webhook on transition | ✓ (`/tmp/sibyl-ibkr-connectivity.json` healthy, 119 consecutive successes) |
| Reconciliation | `src/sibyl/execution/reconciliation.py` | Daily 6 AM ET; `ReconciliationReport` w/ severity; integrates `AuditTrail` | not observed running this morning (no reconciliation events in audit) |
| OCaml side | `ocaml/lib/trading/log.ml` | Separate JSONL log per OCaml process; 10 event kinds | not sampled in this pass |
| Systemd → journald | `deploy/systemd*/` | ~20 units use `StandardOutput=journal`; most traders rely on supervisor capture | ✓ (failed-unit logs visible via `journalctl`) |
| Heartbeat (architect) | `src/sibyl/architect/heartbeat.py` → `data/architect_heartbeat.json` | 5-min cadence, 10-min stale | ✗ File does not exist on gmk — see §10 TODO |
| Heartbeat (trading) | `src/sibyl/monitoring/heartbeat.py` → `/tmp/sibyl-heartbeat` | 10s rate-limited liveness ping | not directly inspected this pass |
| Data-freshness alert | `scripts/data_freshness_alert.sh` + `deploy/systemd-user/sibyl-data-freshness-alert.{service,timer}` | 30-min timer; **two-cycle gate** + 6h cooldown; Telegram delivery | ✓ (currently in cooldown — 5,397 / 21,600 s) |

---

## 3. Doc-claim gap matrix

Verdict legend: **HOLDS** (matches code + prod) · **PARTIAL** (true in some configurations) · **BROKEN** (contradicted by code or prod) · **DRIFT** (doc and code disagree on number/path/name) · **SILENT FAILURE** (no logging path exists for the failure mode the doc implies is observable).

| # | Doc | Claim | Verdict | Evidence |
|---|------|-------|---------|----------|
| 1 | `CLAUDE.md` (module map line 98) | `log_config.py = structlog config + log_timing()` | HOLDS | Module exists; processor chain confirmed at `log_config.py:76` (`merge_contextvars`) |
| 2 | `CLAUDE.md` (production hardening list) | "8-type audit trail" | **DRIFT** | `audit_trail.py` defines **9** event types (`SIGNAL, RISK_CHECK, ORDER_SENT, ORDER_FILL, ORDER_REJECTED, SETTLEMENT, KILL_SWITCH, OPERATOR_OVERRIDE, MARKET_SNAPSHOT`) |
| 3 | `CLAUDE.md` (Database Notes) | "PostgreSQL runs on localhost:**5433**" | **DRIFT** | Prod `/etc/sibyl/env` on gmk: `DB_PORT=5432` |
| 4 | `docs/SESSION_LOG.md` D3 | "structlog centralized, trace ID propagation, DuckDB LogQueryEngine, `sibyl logs` CLI (+31 tests)" | PARTIAL | Structlog ✓, DuckDB LogQueryEngine ✓, CLI ✓; trace ID propagation **PARTIAL** — fails at PgEventBus + OCaml IPC (see §4) |
| 5 | `docs/KEY_CLASSES.md:251` | "TradeLogger: JSONL structured logging, rotation, trace ID, health monitoring" | HOLDS | All four confirmed; `_log()` at L115–127 merges contextvars; `_MonitoredRotatingHandler` flips `healthy` on threshold-exceeding write failures |
| 6 | `docs/KEY_CLASSES.md:256` | "LogQueryEngine: DuckDB JSONL querying, `sibyl logs` CLI" | HOLDS | `log_query.py:127–136` filter SQL; `trace()` method works |
| 7 | `src/sibyl/monitoring/README.md` §Trace ID Injection | "LiveTrader sets UUID trace ID per poll cycle via `bind_contextvars`; TradeLogger reads from context → end-to-end signal-to-fill trace" | **PARTIAL** | Within Python: HOLDS. Across PG event bus (`SettlementEvent` has no trace_id field) and across OCaml IPC: BROKEN. See §4 |
| 8 | `src/sibyl/monitoring/README.md` §Health Monitoring | "TradeLogger tracks I/O failures; `healthy` returns False when threshold exceeded" | HOLDS | But — no consumer of `healthy` was traced in this pass; the flag may not feed an alert |
| 9 | `deploy/README.md` §Observability | "Observability (Prometheus + Grafana, T2.1)" + journald tailing examples | not verified | Prometheus/Grafana wiring on gmk not inspected in this pass — separate audit `docs/audits/2026-05-01-grafana-audit.md` already covered |
| 10 | `docs/research/ops_dashboard_redesign_research.md` | "Every actuating action writes audit log" (design principle) | **BROKEN** | Prod `trading_audit.jsonl` has ONLY `OPERATOR_OVERRIDE`. Eight other event types are *defined* but no caller writes them. KillSwitch trips do not write here. |
| 11 | `docs/postmortems/2026-05-13-multi-domain-outage.md` P1 §7 | "KillSwitch._trigger() should append a row to `sibyl_events`" | **MISSING** | `KillSwitch._trigger()` does not call `PgEventBus.publish()`; verified by zero kill rows in `sibyl_events` ever |
| 12 | `docs/adr/002-festina-operating-discipline.md` | "Every invocation leaves an audit trail" | **SILENT FAILURE** | Festina runs write to a separate `festina_runs` table and to `sibyl_events` (`festina.run_completed` × 2 in 7 days). They do **not** write to `data/audit/trading_audit.jsonl` despite the ADR's phrasing. Not wrong, but ambiguous — the doc and the audit-trail mechanism don't match. |
| 13 | `docs/adr/001-exception-discipline.md` | References 2026-04-10 silent-exception audit | HOLDS | The discipline is being applied — PR #68 added `_safe_error(exc)`, used in 9+ sites; all `except` blocks observed are *typed* (OSError/JSONDecodeError/etc), not bare |
| 14 | `CLAUDE.md` (audit trail list) | "8 audit event types" listed in production hardening | **DRIFT** | Code = 9; CLAUDE.md = 8 (same drift as #2 from a different angle) |
| 15 | `CLAUDE.md` (webhook section) | "structured webhooks (8 event types)" | not verified | Webhook event-type enumeration not checked against `monitoring/alerts.py` in this pass — flagged for follow-up |

---

## 4. Trace-ID chain analysis (the central traceability promise)

The chain `LiveTrader → log emission → JSONL → settlement persistence → cross-process → cross-language` has **six logical hops**. The doc claim is "end-to-end signal-to-fill." Verdict per hop:

| Hop | Status | Evidence |
|------|--------|----------|
| LiveTrader binds `trace_id` per poll cycle | ✓ | `src/sibyl/execution/live_trader.py:~970` — `uuid.uuid4().hex[:12]` bound with `cycle`, `contract_id` |
| LiveTrader re-binds from signal metadata on fill | ✓ | `live_trader.py:~1139` |
| StreamingTrader binds on WS tick | ✓ | `streaming_trader.py:~180` |
| structlog `merge_contextvars` injects into all events | ✓ | `log_config.py:76` (shared processor chain for both structlog and stdlib) |
| `TradeLogger._log()` auto-merges contextvars into JSONL | ✓ | `trade_logger.py:115–127` (manual `get_contextvars()` for `trace_id`, `cycle`) |
| **`logs/trading/trades.jsonl` carries `trace_id` in prod** | ✓ | **2,583 / 18,844 lines have `trace_id`** on gmk; sample signal event: `"trace_id": "34393f90511d", "cycle": 1` |
| **`PgEventBus` persists `trace_id` to `sibyl_events`** | ✗ | `pg_event_bus.py:460–472` `_serialize_settlement()` returns `{contract_id, predicted_prob, outcome, realized_pnl_cents, side, domain, settled_at}` — no `trace_id`. `SettlementEvent` dataclass itself has no field for it. |
| **OCaml IPC carries correlation ID** | ✗ | `src/sibyl/ipc/message.py` — `MLSignal`, `PositionEntry`, `PositionLedger`, `HaltState`, `Heartbeat`, `RegimeIPC` all lack any trace/correlation field |
| LogQueryEngine can filter by `trace_id` | ✓ | `log_query.py:127–136` |
| `sibyl logs trace <id>` CLI works | ✓ | wired |

**Operational consequence.** Within a single Python process you can `sibyl logs trace 34393f90511d` and pull every JSONL event tagged with that trace ID — signal, risk decision, order, fill — all on one ID. But the moment a settlement event flows through the PG event bus to another process (e.g., the supervisor watcher, calibration tracker, learning loop), that ID is gone. There is no way to ask "what trace produced this settlement?" except by joining on `(contract_id, time window)`, which is fuzzy.

Across the OCaml IPC boundary the situation is worse: a signal Python emits as MLSignal does not carry the trace ID, so any subsequent OCaml-side action (delta hedge, deep-hedge order) cannot be linked back without process-level wall-clock correlation.

**Verdict on doc claim:** PARTIAL. `monitoring/README.md` should be tightened to say "end-to-end **within Python process boundary**" until the two cross-process gaps are filled. Adding `trace_id` to `SettlementEvent` (one field) and to the four bidirectional IPC messages (one field each) closes the chain.

---

## 5. 2026-05-13 outage — failure-mode coverage matrix

For each RCA component in the postmortem: was there a log layer that *could* have caught it? Did it?

| RCA component | Could be caught by | Caught in prod? | Reason for miss |
|---|---|---|---|
| A. Kill-switch trip reason black hole | `audit_trail.AuditTrail.log_kill_switch()` + `PgEventBus.publish(channel=kill_switch)` | **No** (postmortem verified; audit re-verified — 0 PG rows ever) | `KillSwitch._trigger()` calls neither |
| B. `EnvironmentFile` permission regression | systemd journal | Yes (technically) | But no application-layer alert reads `journalctl` for "EnvironmentFile: Permission denied"; humans had to look |
| C. Freshness-alert SPOF on `/etc/sibyl/env` | Independent alert path | No | Alert script + service both load env file; no fallback |
| D. IB Gateway clean exit (`status=0`) | Restart policy + probe transition handler | Probe caught (RED transition logged) | But probe state transition is *informational*, not actionable; no auto-restart wired |
| E. Missing `claude` / `node` / `npm` binary at boot | systemd unit pre-flight | No | No `ExecStartPre` check that wrappers exist; failure surfaces only on first invocation |
| F. Soft-fail dashboard handlers | Per-route exception logger + `_safe_error` | **Partially** (PR #68 added `_safe_error` to 9 routes; ~12 typed-except routes still return `{}`/`[]` without surfacing to a UI alert) | Defense-in-depth incomplete; logger.warning fires but no panel shows handler-error counts |
| G. Recovery is manual | Boot-time hook | No | `scripts/recover_2026-05-13_outage.sh` runs only when operator invokes it |
| H. Re-trip loop after reset | Audit-trail row per trip | No | Same as A — `_trigger()` doesn't persist |

The strongest *positive* observation is that the panels themselves rendered correctly during the cascade — `HaltContext.recovery_checklist` pointed the operator at the missing audit-trail row, which is exactly the right behavior when the data is missing.

---

## 6. Heartbeats & freshness — current state

Two parallel heartbeat systems exist (see substrate table). The 28-source data-freshness map is read by the dashboard at `/api/data-freshness` and rendered on `live.html`. **Current state on gmk (2026-05-13 ~16:00 UTC), 6 stale of 28:**

| Source | Age | Threshold | Mode |
|---|---|---|---|
| Fear & Greed | 28h | 24h | writer dead or rate-limited |
| VIX (FRED) | 28h | 24h | writer dead or rate-limited |
| On-chain (BTC) | 28h | 24h | writer dead |
| UW Analysts | 76h | 24h | **writer dead 3+ days** |
| Supervisor | 29h | **10 min** | acutely stale (29h vs 600s threshold) — this is the `sibyl-supervisor-watch` failure (TypeError, §10 TODO #12) |
| Allocation | n/a | — | file missing |

The freshness alert has been in 6-hour cooldown for 90 minutes (5,397 / 21,600 s). It will fire at the next 30-min tick after cooldown expires *if* stale_count is still > 0 across two consecutive polls.

**Gap on the dashboard panel:** the "stale" indicator is binary. The operator cannot tell from the panel whether (a) the writer service is dead, (b) the writer is alive but emitting nothing, or (c) the file was never written. The distinction matters for triage. The dashboard currently lumps all three into "stale."

**Architect heartbeat:** the `architect_heartbeat.json` file referenced by `src/sibyl/architect/heartbeat.py` **does not exist on gmk**. Either the architect daemon isn't running in prod or the path drifted. See TODO #18.

---

## 7. Soft-fail handler sweep (post-PR #68)

PR #68 (`1fce3b4d`) introduced `_safe_error(exc)` and applied it to the revalidations route. Sweeping the codebase post-#68:

**Used `_safe_error(exc)`** (the recommended pattern — returns `{ok: False, error: <sanitized>}`):
- `portal_routes.py:1508, 1551, 1607, 1683, 1742, 2034, 2048, 2320, 2418, 2473` — 10+ call sites, healthy adoption.

**Returns `{}` or `[]` on typed exception with a `logger.warning` first** (defensible but invisible to UI):
- `portal_routes.py:417` — audit read fallback (`logger.warning(...); return []`)
- `portal_routes.py:920–928` — workspace fallback read
- Several read-side endpoints that intentionally degrade gracefully

**Bare `except: return {}` patterns** (the dangerous kind): none found in the sample. Every catch observed in `portal_routes.py` is typed (`OSError`, `json.JSONDecodeError`, `ValueError`, `TimeoutError`, `HTTPException`, `RuntimeError`). This is a meaningful improvement vs the 2026-04-10 silent-exception audit baseline.

**What's still missing:** there is no UI surface for handler-error counts. If `/api/portal/festina/details` fails 50 times an hour with a `logger.warning`, the operator sees a working panel with empty data, not "this endpoint is erroring." Recommendation R-MED-1 below.

---

## 8. Cross-process traceability assessment

Three boundaries; verdict for each:

**Python → Python (in-process).** `structlog.contextvars` carries the bound trace_id through every logger call. JSONL writes preserve it. `LogQueryEngine` queries it. **Solid.**

**Python → Python (cross-process via PG event bus).** `PgEventBus` is the only mechanism for cross-process delivery. `_serialize_settlement()` does not include `trace_id`. Even if a downstream subscriber (calibration tracker, learning loop) wanted to correlate its action with the originating signal, it cannot — it has only `(contract_id, settled_at)` to work with. **Broken at this seam.**

**Python → OCaml (file IPC at `/tmp/sibyl-dx/`).** Messages are typed Python dataclasses serialized to JSON, read by OCaml. None of the 6 message types (`MLSignal`, `PositionEntry`, `PositionLedger`, `HaltState`, `Heartbeat`, `RegimeIPC`) carry a `trace_id` or `correlation_id`. OCaml writes its own JSONL via `ocaml/lib/trading/log.ml`, with no shared identifier. **Broken at this seam.**

**Python → systemd → journald.** Application-level logs flow into journald via `StandardOutput=journal` on ~20 units. The trace_id is *in the JSONL output* and therefore in journald for those units; `journalctl -u <unit> | grep "trace_id"` works. But pre-`ExecStart` systemd failures (the 2026-05-13 env-file regression) cannot carry a trace_id by construction — they don't have one. Recommendation: alerting on systemd-level failures should be a separate path that *does not* depend on the application starting.

---

## 9. Recommendations

Severity legend: **P0** (data integrity / observability blocker) · **P1** (closes a postmortem action item) · **P2** (drift / hygiene).

### P0
- **R-P0-1.** Wire `KillSwitch._trigger()` to `PgEventBus.publish(channel="kill_switch", event_type="trip", payload={reason, threshold, value, domain, layer})`. *Maps to postmortem Action P1 §7.* Without this, the entire risk-gates dashboard panel is structurally a false negative.

### P1
- **R-P1-1.** Add `trace_id: str | None = None` to `SettlementEvent` and have `_serialize_settlement()` include it. Closes the cross-process trace-ID seam. *No existing postmortem action item.*
- **R-P1-2.** Add a `correlation_id` field to all 6 Python↔OCaml IPC message types and have `LiveTrader` thread the current contextvar trace_id into emitted MLSignals. Closes the cross-language trace-ID seam. *No existing action item.*
- **R-P1-3.** Either write the other 8 audit event types or remove them. The current "9 types defined, 1 used" is misleading docs. *Per `ops_dashboard_redesign_research.md` design principle.* Logging `SIGNAL`/`RISK_CHECK`/`ORDER_*` to the audit trail in addition to `trades.jsonl` would also provide a settlement-time corroboration of the postmortem-required kill-switch logging.
- **R-P1-4.** Add per-stage diagnostic context to `IbkrConnectivityMonitor` log lines so journald carries `"probe=red stage=tcp"` vs `"probe=red stage=accounts"`. *Maps to postmortem implicit gap, not currently an explicit action.*

### P2
- **R-P2-1.** Resolve `CLAUDE.md` ↔ code drift: "8-type audit trail" → "9-type"; "localhost:**5433**" → "localhost:**5432**".
- **R-P2-2.** Soften `monitoring/README.md` trace-ID-propagation claim from "end-to-end signal-to-fill" to "end-to-end **within Python process boundary**; cross-process and cross-language correlation pending."
- **R-P2-3.** Add a "Failed Units" panel to the dashboard's `Live` section, fed by `systemctl list-units --failed` (system + user scope). Make currently-failing units visible without the operator running `systemctl`.
- **R-P2-4.** Add a "Handler Error Rate" widget on each section page that counts `logger.warning("...failed: %s", exc)` events from the section's routes over the last hour. Surfaces the soft-fail / empty-response cases that PR #68's `_safe_error` would otherwise hide.
- **R-P2-5.** Differentiate stale-cell semantics on the data-freshness panel: writer dead / writer running but empty / file missing. Three CSS classes instead of one.
- **R-P2-6.** Add `ExecStartPre=/usr/bin/test -x /home/sibyl/.local/bin/claude` to every unit that depends on the `claude` wrapper, with an alternative fallback if the binary is missing. *Maps to postmortem Action P2 §11.*

---

## 10. Out-of-scope discoveries (filed as TODOs)

Per user directive, anything found during this audit that is **out of the audit's documentation scope** has been filed as a task. As of audit time:

| # | Issue | Severity |
|---|-------|----------|
| 12 | `sibyl-supervisor-watch.service` crashes with `TypeError: float() argument must be ... not NoneType` on `predicted_prob=None` | **FIXED in this commit** (`src/sibyl/supervisor/watcher.py:170-189` — coerces `predicted_prob`/`realized_pnl_cents`/`settled_at` with `is not None` guards before `float()`/`int()`/`fromisoformat()`) |
| 13 | `sibyl-ingest-crypto-intraday.service`: ExecStart uses `--source ohlcv_5m` but CLI no longer accepts `--source` | P1 (intraday crypto data not ingesting) |
| 14 | `sibyl-lessons-daily-synth.service`: claude CLI exits 1 + ollama qwen2.5:7b times out — fallback chain broken | P2 (lessons synthesizer down) |
| 15 | `CLAUDE.md` says DB port 5433; prod is 5432 | P3 (doc drift) |
| 16 | `data/audit/trading_audit.jsonl` has only `OPERATOR_OVERRIDE` events; 8 of 9 audit event types never emitted | P1 (covered by R-P1-3 in this audit) |
| 17 | `/tmp/sibyl-dx/kol_signals.json` is `root:root 0600` (siblings are `sibyl:sibyl`) — writer running as root | **Root cause identified** in postmortem Component 1b (same commit): tournament zombies from defunct `/opt/sibyl/current/` running as root. Zombie-detector script (`scripts/zombie_check.sh`) lands in this commit; ongoing fix tracked by postmortem actions 13/14 |
| 18 | `data/architect_heartbeat.json` doesn't exist on gmk despite `src/sibyl/architect/heartbeat.py` claiming to write it | P2 |
| 19 | `etckeeper.service` failing (long-standing) — `/etc` git tracking broken | P3 (not Sibyl but masks config drift) |
| 20 | 1,165 `risk_breach` events in `trades.jsonl` over ~3 days (~1 per 4 minutes) — noisy gate or genuine? | P2 (worth investigating) |
| 21 | 10 `kill_switch` events in `trades.jsonl` never reach PG `sibyl_events` — confirms R-P0-1 empirically | P0 (same as R-P0-1, kept as standalone TODO for engineering tracking) |

See full task list with `TaskList` (IDs 12–21).

---

## 11. Per-section deep-dives

Each of the 11 dashboard sections has its own audit in this directory:

- [`live.md`](./live.md) — operator command center; halts, worklist, broker connectivity, heartbeats
- [`strategies.md`](./strategies.md) — strategy attribution, halt/resume actions
- [`risk.md`](./risk.md) — VaR, stress scenarios, equity curves, per-strategy risk
- [`models.md`](./models.md) — registry, status filter, age
- [`markets.md`](./markets.md) — data freshness grid, IPC state, ingestion status, options proxy
- [`audit.md`](./audit.md) — audit-trail browser (currently fed by 1-event-type data)
- [`chatops.md`](./chatops.md) — pending approvals, intake voice/photo, scrapers, digests, lessons
- [`festina.md`](./festina.md) — Festina run details, verdict distribution, composite IC, source weights
- [`sports.md`](./sports.md) — per-domain (NHL/MLB/NFL) opportunity snapshot
- [`alpha-health.md`](./alpha-health.md) — stagnation scorecard, discovery funnel
- [`synthesis.md`](./synthesis.md) — covers `architect.html` (Grafana-embedded synthesis state)

Each sub-doc follows the template: *Visual structure → Code path → Log emission → Gaps → Recommendations.*

---

## 12. Appendix — evidence excerpts

### A. Production trace_id sample from `logs/trading/trades.jsonl` on gmk

```json
{"timestamp": "2026-05-10T20:15:32.981036+00:00", "event": "signal",
 "data": {"contract_id": "KXMLBGAME-26MAY131310LAACLE-CLE", "side": "no",
          "quantity": 50, "price_cents": 28, "edge_cents": 9,
          "model_prob": 0.4076, "confidence": 0.551, "strategy": "directional",
          "risk_approved": true, "risk_layer": "all_passed",
          "metadata": {"top_features": {}, "gross_edge_cents": 13,
                       "net_edge_cents": 9, "round_trip_cost_cents": 4},
          "trace_id": "34393f90511d", "cycle": 1}}
```

### B. `trades.jsonl` event distribution on gmk (18,832 lines)

| Event | Count | Note |
|---|---|---|
| `equity_snapshot` | 16,248 | 86% of volume — pure heartbeat |
| `signal` | 1,249 | trace_id present |
| `risk_breach` | 1,165 | high; TODO #20 |
| `fill` | 84 | trace_id present (re-bound from signal) |
| `order` | 84 | |
| `kill_switch` | 10 | **never reaches PG sibyl_events** — TODO #21 |
| `settlement` | 4 | (most settlements live in side-channel `settlements.jsonl`) |

### C. `data/audit/trading_audit.jsonl` event distribution on gmk (3,192 lines)

| Event | Count |
|---|---|
| `OPERATOR_OVERRIDE` | 3,192 |
| (all 8 other event types) | 0 |

### D. PG `sibyl_events` all-time histogram on gmk

```
   channel    |      event_type       | count |  first     | last
--------------+-----------------------+-------+------------+------------
 settlement   | settlement            |    85 | 2026-04-30 | 2026-05-13
 cross_domain | festina.run_completed |     2 | 2026-05-05 | 2026-05-12
```

87 events total, all-time. Zero kill/halt rows ever.

### E. Recent OPERATOR_OVERRIDE rows from audit trail (today, 14:08 UTC)

```
{"timestamp":"2026-05-13T14:08:59.460386+00:00","event_type":"OPERATOR_OVERRIDE","contract_id":"","override_type":"kill_switch_manual","reason":"clear Crypto: operator_cleared_after_2026-05-11_reboot_cascade","context":{"action":"clear","strategy":"Crypto","cleared":true}}
{"timestamp":"2026-05-13T14:08:59.695800+00:00","event_type":"OPERATOR_OVERRIDE","contract_id":"","override_type":"kill_switch_manual","reason":"clear NHL: operator_cleared_after_2026-05-11_reboot_cascade","context":{"action":"clear","strategy":"NHL","cleared":true}}
{"timestamp":"2026-05-13T14:08:59.930713+00:00","event_type":"OPERATOR_OVERRIDE","contract_id":"","override_type":"kill_switch_manual","reason":"clear MLB: operator_cleared_after_2026-05-11_reboot_cascade","context":{"action":"clear","strategy":"MLB","cleared":true}}
```

The operator's manual clear is logged. The automatic trip that necessitated the clear was not.

### F. Verification commands (reproducible)

```bash
# Trace-ID presence in prod
ssh gmk 'grep -c trace_id /home/sibyl/sibyl/logs/trading/trades.jsonl; wc -l /home/sibyl/sibyl/logs/trading/trades.jsonl'

# Audit event-type histogram
ssh gmk 'python3 -c "import json; from collections import Counter; c=Counter(); [c.update([json.loads(l).get(\"event_type\",\"?\")]) for l in open(\"/home/sibyl/sibyl/data/audit/trading_audit.jsonl\")]; print(c)"'

# PG sibyl_events histogram
ssh gmk 'PGPASSWORD="$DB_PASSWORD" psql -h 127.0.0.1 -p 5432 -U sibyl -d sibyl -c "SELECT channel, event_type, count(*) FROM sibyl_events GROUP BY 1,2 ORDER BY 3 DESC"'

# Failed units
ssh gmk 'systemctl list-units --failed --no-pager; systemctl --user list-units --failed --no-pager'

# Live dashboard panel state (requires both X-API-Key and Authorization: Bearer set to the dashboard token)
curl -sS https://sibyl.oldham.io/api/portal/risk-gates -H "X-API-Key: $TOKEN" -H "Authorization: Bearer $TOKEN" | jq
```
