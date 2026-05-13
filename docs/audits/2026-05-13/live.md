# Section Audit: Live (#live)

**Template:** `src/sibyl/monitoring/static/portal/pages/live.html`
**Purpose:** Operator command center — single screen for "is anything on fire right now"
**Sidebar key:** `g l` · sidebar position 1

This section is the load-bearing dashboard for the 2026-05-13 outage class of incidents. It is where the operator looked first that morning.

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Operator worklist | `/api/portal/worklist` | risk state + recommendation queue + anomaly lessons via `/tmp/sibyl-dx/` | empty (0 items) |
| Active halts | `/api/portal/halts/active` | `data/kill_switches/*.halted` JSON + paper-state files | empty (0 halts) |
| Stat strip (NAV / Day P&L / Halts / Recs) | aggregates `/api/trading` + `/api/risk` + `/api/portal/recommendations` | paper_*_state.json + risk state | NAV $4,539.08, 0 halts |
| Active traders | `/api/trading` | paper_*_state.json (mtime-cached) | populated (4.5MB response) |
| DX / Alpaca feeds | `/api/ipc` | `/tmp/sibyl-dx/` listing | 5 active, **1 stale** (`contract_edges.json` 4d old) |
| Broker connectivity | `/api/broker/ibkr/status` | `IbkrConnectivityMonitor` state file at `/tmp/sibyl-ibkr-connectivity.json` | GREEN, 119 consecutive successes |
| Trade tape | WebSocket `/ws/live` | process-local event bus fan-out | not observed in this audit pass |
| Risk gates | `/api/portal/risk-gates` | audit-trail JSONL (RISK_CHECK events for 7 layers) | **ALL layers `last_trip_ts=null`** despite outage |
| Heartbeats grid | `/api/data-freshness` | 28 sources, file mtime check | **6 of 28 stale** |
| Grafana embeds | `/api/portal/grafana-embeds` | Grafana panel URLs | not inspected this pass |

## Code path

Two-file split:
- `src/sibyl/monitoring/ops_dashboard.py` — read-only "panel" endpoints (`/api/trading`, `/api/risk`, `/api/data-freshness`, `/api/ipc`, `/api/broker/*`, etc.)
- `src/sibyl/monitoring/portal_routes.py` — portal-namespaced endpoints (`/api/portal/*`, includes interactive actions); 3,790-line module

Key handlers backing the Live page:
- `api_portal_worklist` (`portal_routes.py:3016`) — try/except → logs warning, continues with what it has
- `api_portal_halts_active` (`portal_routes.py:2265`) — try/except → returns empty list on error + `logger.warning`
- `api_portal_risk_gates` (`portal_routes.py:2184`) — reads `data/audit/trading_audit.jsonl` for RISK_CHECK + KILL_SWITCH rows
- `get_data_freshness` (`ops_dashboard.py:2293`) — iterates `_DATA_SOURCES` (28 entries), `stat()` each path, classifies
- `get_ibkr_status` (`ops_dashboard.py:2627`) — reads `/tmp/sibyl-ibkr-connectivity.json`; returns "unavailable" if missing

## Log emission

| Concern | Status |
|---|---|
| Routes log on failure | ✓ (typed `except`, `logger.warning` with sanitized exc) |
| Routes log on success | ✗ (read-only reads silent — by design; high cardinality otherwise) |
| Trace-ID propagation | N/A — these are dashboard reads, not request-scoped business events |
| journald visibility | ✓ via `sibyl-dashboard.service` `StandardOutput=journal` |

## Gaps specific to Live

1. **Risk gates panel is structurally a false negative.** The data source (`audit-trail JSONL` filtered for `RISK_CHECK` and `KILL_SWITCH` event types) is empty for the latter — the audit trail has 3,192 `OPERATOR_OVERRIDE` rows and zero of either targeted type. KillSwitch trips on 2026-05-11 and 2026-05-13 morning **happened**, are logged in `trades.jsonl` as `kill_switch` events (10 total), but neither the audit JSONL nor PG `sibyl_events` knows about them. The panel reports "no recent trips" because the source it reads from never received the data. **This is the postmortem's gap A manifesting in the panel that exists specifically to show kill-switch state.**
2. **DX feed panel does not distinguish "stale because writer is dead" from "stale because feature paused."** `contract_edges.json` 4 days old shows as one of "5 active, 1 stale"; operator cannot tell whether `edge_scanner_service.py` crashed, was disabled, or has nothing to write.
3. **Operator worklist relies on `/tmp/sibyl-dx/` IPC files for anomaly lessons.** If `/tmp` is cleared (reboot) before the architect daemon repopulates, the worklist is empty even when there genuinely are anomalies. No fallback to PG `sibyl_events`.
4. **No "failed unit" panel.** Three currently-failed units (`sibyl-supervisor-watch`, `sibyl-ingest-crypto-intraday`, `sibyl-lessons-daily-synth`) are invisible on Live. Only the operator running `systemctl list-units --failed` sees them. *Direct cause* of the 29h stale `Supervisor` heartbeat.

## Recommendations (scoped to Live)

- **R-LIVE-1 (P0).** Risk-gates panel must show trips after R-P0-1 (audit-trail → `sibyl_events` wiring) lands. Until then, add a banner: "kill-switch trip history may be incomplete — see audit trail for operator overrides." See top-level audit §9 R-P0-1.
- **R-LIVE-2 (P1).** Add a "Failed Units" panel: query `systemctl list-units --failed` (system + user scope) via a small JSON-emitting service. The 3 currently-failed units would all surface. See top-level R-P2-3.
- **R-LIVE-3 (P2).** DX feed panel: per-file "writer name" and "expected cadence" annotations so an operator can quickly identify *which* producer to investigate when a file goes stale.
- **R-LIVE-4 (P2).** Heartbeat panel: three-state staleness (writer-dead / writer-empty / file-missing). See top-level R-P2-5.

## Cross-link

- 2026-05-13 outage: this section's `Active halts` + `Risk gates` panels were the operator's first stop during the cascade. They rendered the correct state (4 halts visible, recovery_checklist populated) but the underlying *audit trail* of why the halts triggered was empty. The visual surface was correct; the depth-of-context was not.
