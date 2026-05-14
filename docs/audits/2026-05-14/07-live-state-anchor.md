# W7 — Live-State Evidence Anchor (2026-05-14)

## 1. Capture timestamp

- **Started**: `2026-05-14T22:00:55Z` (UTC)
- **Finished**: `2026-05-14T22:01:09Z` (UTC) — single batched SSH session against `gmk` → `http://127.0.0.1:8271`
- **Auth**: `Authorization: Bearer <SIBYL_DASHBOARD_TOKEN>` + `X-API-Key: <same>` (token read from `/etc/sibyl/env`, never written to disk)
- **Sanitization applied**: IBKR account IDs (`DU…`), email addresses, 32+ char hex/b64 tokens → `[REDACTED-*]`. Numeric values, timestamps, halt reasons, NAV figures preserved.

## 2. Host state

| Property | Value |
|---|---|
| `uptime` (gmk) | `18:01:09 up 3 days, 13:58, 3 users, load average: 7.35, 4.87, 3.68` |
| Boot anchor | Same kernel boot as 2026-05-11 04:02 EDT — **no reboot since postmortem** |
| Failed system units | `sibyl-borg-backup.service` (1) — borg repo never initialized after Tier-4 landing |
| Failed user units | `sibyl-daily-digest.service` (1) — claude CLI auth still invalid (same as 2026-05-12 incident) |
| Data freshness | `total=28, stale_count=0, warn_count=0` — clean |
| IPC | `active_files=5, stale_files=1` (`contract_edges.json` — 5d 8h old, edge-scanner not running) |
| Position count | `277` open across all paper books |
| Total PnL | `$88,342.36` (equities $88,181 dominates, crypto $-594, nhl $-13, mlb +$123, economics +$646) |

## 3. Panel-by-panel state table

All 18 endpoints returned **HTTP 200**. All JSONs validate (`jq empty` passes for 20/20 .json files).

| Endpoint | Status | Key fields | Drift vs 2026-05-13 |
|---|---|---|---|
| `/api/portal/halts/active` | 200 | 4 active halts (Economics/Crypto/NHL/MLB), all `reason=auto_halt`, all `halted_at=null`, ages 11–43s | **SAME PATTERN** — identical 4-halt split-brain. Halt-panel still serves cosmetic auto_halt with no event-bus join. |
| `/api/portal/risk-gates` | 200 | All 7 layers `currently_tripped=false, trips_recent=0` | **SAME** — live RiskManager healthy; split-brain vs halts panel confirmed both days |
| `/api/data-freshness` | 200 | `total=28, stale=0, warn=0` | **RECOVERED** — May 13 had 18/28 stale; today 0 stale |
| `/api/broker/ibkr/status` | 200 | `state=green`, 1841 consecutive successes, last failure `2026-05-13T14:07:11Z` | **RECOVERED** — May 13 was `state=red`, 572 consecutive failures, gateway down |
| `/api/portal/worklist` | 200 | 4 high-severity halt items (one per halted domain) | **SAME** — derived from halts panel; will clear when W2 fix lands |
| `/api/portal/domain-health` | 200 | 7 domains: economics=red (no prod model), equities=yellow (model_age 32d, drought 7d), 5 green | **SAME shape**, equities `model_age_days` 31→32 (incremented one day; v7 still frozen) |
| `/api/portal/alpha-funnel` | 200 | scout 12 → hyp 3 → tourn 4 → promo 0 → deprec 0 | **SHIFT** — hypothesis 4→3, tournament_runs 1→4 (tournament backlog drained 3x) |
| `/api/ipc` | 200 | 5 active, 1 stale (`contract_edges.json` age 462,795s = 5d 8h) | **SAME** — contract-edges scanner has been dead since 2026-05-09, no change |
| `/api/portal/festina/details` | 200 | run_id=10, run_at=2026-05-12T13:04Z (2.37d ago), 304 tickers, 4 sources; verdict mix HOLD=43/TRIM=137/EXIT=64/WATCH=60; next 2026-05-19T13:00Z | NEW endpoint (not in May-13 snapshot set) — fresh, no staleness |
| `/api/audit-trail?limit=20` | 200 | 20 MARKET_SNAPSHOT events only (TTWO/STE/MSFT/CPRT/POOL/CHD/SYK/FDS/AXON/BR/CMG/CDW…); no KILL_SWITCH or HALT_CLEAR rows in window | NEW endpoint — confirms PR #78 wiring landed but **no kill-switch trip events surfaced** in the visible window |
| `/api/strategies` | 200 | 12 strategies; 4 halted (paper_economics/crypto/mlb/nhl); paper_equities open=8, unrealized $-84.51 | NEW endpoint — halted flags consistent with `/halts/active` |
| `/api/portal/opportunities/snapshot` | 200 | 3 domains: mlb=125, nhl=12, nfl=0; `last_updated` present | NEW endpoint — populated |
| `/api/portal/chatops/digests?days=7` | 200 | `digests=[], count=0` | NEW endpoint — empty for 7 days (daily-digest service failing) |
| `/api/portal/chatops/scrapers` | 200 | 1 scraper (`sec_8k_recent`), `last_run_ts=null, output_count=0` | NEW endpoint — scraper never ran |
| `/api/risk-report` | 200 | port val $4,464.53; max stress loss $670.80 (Regime Change); pos_count=277; 4 scenarios | NEW endpoint — populated, no VaR yet (var_95=0 / var_99=0) |
| `/api/risk` | 200 | `kill_switch_active=true`, 13 entries (9 inactive + 4 active matching halts panel); pos=277; ipc 5 active / 1 stale | **SAME** — duplicates halts panel data |
| `/api/portal/lessons` | 200 | 200 lessons returned (count=200); most recent `2026-05-14T22:00:33Z`, source=`auto:positions-reconcile` | NEW endpoint — actively writing |
| `/api/status` | 200 | total_pnl_cents=8,834,236; 955 trades; 277 positions; halts=4; 6 prod models / 109 total; ipc 5/1 | NEW endpoint — totals match per-strategy aggregation |

### Auxiliary captures

| File | Content |
|---|---|
| `ibkr-connectivity-on-disk.json` | `state=green`, 1841 consecutive successes, account redacted; aligns with `/api/broker/ibkr/status` |
| `architect-heartbeat.json` | **file missing on gmk** at `/home/sibyl/sibyl/data/architect_heartbeat.json` — recorded as error stub |
| `failed-user-units.txt` | `sibyl-daily-digest.service loaded failed failed Sibyl daily ops digest (Telegram 5-line summary at 8 AM ET)` |
| `failed-system-units.txt` | `sibyl-borg-backup.service loaded failed failed Sibyl borgbackup snapshot (data + models + configs + pg_dump)` |
| `host-uptime.txt` | `18:01:09 up 3 days, 13:58, 3 users, load average: 7.35, 4.87, 3.68` |

## 4. Drift highlights (top 5 changes vs 2026-05-13 outage snapshots)

| # | Signal | May 13 outage | May 14 today | Verdict |
|---|---|---|---|---|
| 1 | **IBKR Gateway** | `state=red`, 572 consecutive failures, gateway TCP refused (`Errno 111`) | `state=green`, 1841 consecutive successes, last failure `2026-05-13T14:07Z` | **RECOVERED** — gateway restarted ~14:07 UTC on 2026-05-13, has been green for ~31h |
| 2 | **Data freshness** | 18/28 sources stale | 0/28 stale, 0 warn | **RECOVERED** — ingest timers caught up |
| 3 | **Active halts (4-domain latch)** | Economics+Crypto+NHL+MLB halted, all `reason=auto_halt`, `halted_at=null` | Economics+Crypto+NHL+MLB halted, all `reason=auto_halt`, `halted_at=null` | **SAME** — the halt-panel split-brain identified in postmortem §7 is **still live**. PR #71 wired the write path (KillSwitch → sibyl_events) but the read path still serves cosmetic auto_halt with no event-bus join. **This is the canonical finding for the audit.** |
| 4 | **Risk gates (live engine)** | All 7 layers `currently_tripped=false, trips_recent=0` | Identical | **SAME** — confirms the split-brain hypothesis: live engine is healthy, halts come from paper-state `kill_switch.triggered` bool flips, not from the live `KillSwitch` layer |
| 5 | **Alpha funnel** | scout 12 → hyp 4 → tourn 1 | scout 12 → hyp 3 → tourn 4 | **SHIFT** — tournament runs 1→4 (research loop processing the hypothesis backlog); promotions still 0 |

Other notable invariants:
- IPC `contract_edges.json` has been stale for 5d 8h on both dates → **WORSE/UNTOUCHED** (edge-scanner service is dead, not flagged in either snapshot but visible here)
- `sibyl-daily-digest` and `sibyl-borg-backup` failures predate the postmortem and remain → out-of-scope ops backlog
- `architect_heartbeat.json` is missing — no May 13 file to compare against; likely never written

## 5. Snapshot index

All files live under `docs/audits/2026-05-14/snapshots/`. 23 files total (18 API JSON + 2 disk JSON + 3 .txt).

| File | One-line description |
|---|---|
| `api-portal-halts-active.json` | 4 latched halts, all `auto_halt`, no `halted_at` — primary evidence for halt-panel split-brain |
| `api-portal-risk-gates.json` | 7 live RiskManager layers, all clean — contradicts halts panel |
| `api-data-freshness.json` | 28 sources, 0 stale — full ingest recovery |
| `api-broker-ibkr-status.json` | IBKR green, 1841 successes — recovered from May 13 red state |
| `api-portal-worklist.json` | 4 high-severity halt clear actions — derived from halts panel |
| `api-portal-domain-health.json` | 7 domains: 5 green, equities yellow (drought), economics red (no prod model) |
| `api-portal-alpha-funnel.json` | 7-day research conversion: 12→3→4→0→0 |
| `api-ipc.json` | 5 active + 1 stale (`contract_edges.json` 5d 8h old) |
| `api-portal-festina-details.json` | Festina run 10 (2026-05-12), 304 tickers, verdict mix, next run 2026-05-19 |
| `api-audit-trail.json` | Last 20 events — all MARKET_SNAPSHOT; no kill-switch trips surfaced |
| `api-strategies.json` | 12 paper strategies; 4 halted match halts panel |
| `api-portal-opportunities-snapshot.json` | mlb=125 / nhl=12 / nfl=0 contracts |
| `api-portal-chatops-digests.json` | 7-day digest count = 0 (digest service failing) |
| `api-portal-chatops-scrapers.json` | 1 scraper (sec_8k_recent), never run |
| `api-risk-report.json` | $4,464 portfolio, $670 max stress loss, 4 scenarios |
| `api-risk.json` | Mirror of halts via `kill_switches[]`; 277 positions; ipc 5/1 |
| `api-portal-lessons.json` | 200 most-recent lessons, latest `2026-05-14T22:00:33Z` |
| `api-status.json` | Totals: $88,342 PnL, 955 trades, 277 positions, 4 halts |
| `ibkr-connectivity-on-disk.json` | Probe sidecar file at `/tmp/sibyl-ibkr-connectivity.json` — green |
| `architect-heartbeat.json` | Stub recording missing file at `/home/sibyl/sibyl/data/architect_heartbeat.json` |
| `failed-user-units.txt` | `sibyl-daily-digest.service` failed |
| `failed-system-units.txt` | `sibyl-borg-backup.service` failed |
| `host-uptime.txt` | `up 3 days, 13:58`, load 7.35/4.87/3.68 |

## Sanitization audit

- `grep -E '(DU[A-Z0-9]+|U[0-9]{6,})' snapshots/*.json` → 0 hits after final patch (initial pattern `DU\d+` missed `DUQ819212`; corrected to `DU[A-Z0-9]+`)
- `grep -E '@[a-z]+\.[a-z]{2,}' snapshots/*.json` → 0 hits
- No 32+ char hex/b64 strings remain that aren't pre-known event hashes (festina config_hash `10f3aa864fa81c29` is 16-char and explicitly safe; sample `id`s preserved)
