# Section Audit: Markets (#markets)

**Template:** `src/sibyl/monitoring/static/portal/pages/markets.html`
**Purpose:** Data freshness + IPC state + ingestion + options proxy health
**Sidebar key:** `g k` · sidebar position 5

This section is the front-line view of the heartbeat substrate — the page where the 2026-05-13 cascade's "18 stale heartbeats" manifested.

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Data freshness grid | `/api/data-freshness` | 28 sources × stat() | **6 of 28 stale** (Fear & Greed, VIX, On-chain BTC, UW Analysts, Supervisor, Allocation) |
| IPC files grid | `/api/ipc` | `/tmp/sibyl-dx/` listing | 5 active, 1 stale (`contract_edges.json` 4d) |
| Ingestion timer | `/api/ingestion/status` | systemd timer state | `timer_active=true, next_trigger="Thu 2026-05-14 06:04:28 EDT; 18h left"` |
| Options proxy | `/api/options/status` | options proxy state | `proxy_mode=live, service_active=active, options_data_age_s=127.6, total_orders=0` |

## Code path

- `get_data_freshness` (`ops_dashboard.py:2293`) — iterates `_DATA_SOURCES` list of 28 (display_name, path, threshold_s) tuples
- `get_ipc` (`ops_dashboard.py:2244`) — reads `/tmp/sibyl-dx/`, classifies into `required` / `conditional`
- `get_ingestion_status` (`ops_dashboard.py:2747`) — shells `systemctl --user list-timers` or similar; returns next-trigger string
- `get_options_status` (`ops_dashboard.py:2671`) — reads options proxy state file

## Log emission

| Concern | Status |
|---|---|
| Stale source triggers alert | ✓ (via `scripts/data_freshness_alert.sh` — Telegram + 6h cooldown) |
| Stale source persisted to event bus | ✗ — staleness is a *read-time* computation; nothing is written |
| IPC file producer identity logged | ⚠️ — file metadata doesn't carry producer service name |
| Trace-ID | N/A — infrastructure reads |
| Freshness-alert SPOF | **CONFIRMED** — script's systemd unit has `EnvironmentFile=/etc/sibyl/env`; if unreadable, alert dies (postmortem gap C) |

## Gaps specific to Markets

1. **`_DATA_SOURCES` is the source of truth — but `ops_dashboard.py` is also where it lives.** Adding a new ingested source requires editing the dashboard's freshness map, not the ingester. Drift is structurally easy: a new ingester can ship without freshness coverage. (Mitigated by the new integration test `test_heartbeat_writer_coverage.py` — every entry must have a writer wired.)
2. **`/tmp/sibyl-dx/` writes go silent on reboot.** Files survive reboot only if writers re-emit promptly. `contract_edges.json` last written 2026-05-09 — 4 days. Either edge scanner died or its writer-side persistence was disabled. The panel surfaces "stale" but does not point at *which producer* should be restarted.
3. **`kol_signals.json` is `root:root` 0600** — siblings are `sibyl:sibyl`. Some root-running process writes there. Either fix the producer or document that the file requires root to read. The dashboard service runs as `sibyl` user, so this file may be invisible to the read path. (TODO #17)
4. **`Supervisor` heartbeat is 29h stale vs a 600s threshold** — acutely stale. Root cause: `sibyl-supervisor-watch.service` crashes on `TypeError: float() argument must be ... not NoneType` (TODO #12 — **fixed in this commit** at `watcher.py:170-189` with `is not None` guards). The freshness panel correctly reports stale but does not name the dependent unit.
5. **No producer-name annotation per source.** Operator sees "UW Analysts stale 76h" but the panel doesn't say "this writer is `sibyl-ingest-uw-analysts.timer` last fired Sun 03:00". Forces operator to grep `deploy/systemd-user/` to find the responsible unit.

## Recommendations (scoped to Markets)

- **R-MARKET-1 (P1).** Add a `responsible_unit` field per `_DATA_SOURCES` entry. Display alongside the stale indicator. One-click recovery context.
- **R-MARKET-2 (P1).** Add an independent fallback path for the freshness alert that does NOT depend on `/etc/sibyl/env`. Example: a tiny script with hard-coded Telegram bot token (sub-optimal) or a separate envvar-less heartbeat that pings a side channel. Closes postmortem gap C.
- **R-MARKET-3 (P2).** Move `_DATA_SOURCES` definition out of `ops_dashboard.py` into a per-ingester registration (e.g., each ingester module exports `(name, path, threshold_s, owning_unit)` and the dashboard collects them). Reduces structural drift.
- **R-MARKET-4 (P2).** IPC files grid: per-file expected cadence + writer service name. Allow click-through to `journalctl -u <writer>` ideally.

## Cross-link

- This page is where the 2026-05-13 outage's 18 stale heartbeats would have been most visible. It DID render the stale state correctly. What it didn't do: tell the operator that the *alerting layer* (which is supposed to notify them so they don't need to look at this page) was itself broken.
