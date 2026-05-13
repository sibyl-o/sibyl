# Plan — 2026-05-13 multi-domain outage: investigation, postmortem, hardening

## Context

The Ops Dashboard (gmk:8271) is showing a cascading-failure pattern:
- **Halted**: econ, crypto, NHL, MLB
- **IBKR**: red (≥10 consecutive probe failures, per `IbkrConnectivityMonitor` thresholds)
- **Heartbeats**: multiple dead data sources
- **Multiple service heartbeats**: dead

This follows the recent "Tier 1–6 resilience" hardening sweep (commits #48–#68: smartd, hw watchdog, oomd, unbound, borg backup, node_exporter, claude-invoke wrapper, etckeeper). The most likely classes of cause, in priority order:

1. **One shared dependency went south after the hardening push** (DNS via the new `unbound` install, oomd killing data-ingest workers, hw watchdog reboot, a borg backup pre-hook freezing PG, or systemd-resolved + Tailscale collision per #56 the user already saw). If a shared thing broke, that explains why econ/crypto/NHL/MLB all halted at once.
2. **IB Gateway died or got 2FA'd** — manual login expires; paper-account re-auth on a new IP path was a known foot-gun (MEMORY.md). The connectivity probe shows RED after 10 consecutive failures = 10 minutes, so a single gateway hang explains the IBKR panel and any IBKR-dependent halts.
3. **Stale data → PredictionQualityGate fails closed → trader's kill switch trips on `consecutive_errors`** (this is the cascade the system is *designed* to do). If the ingestion timers stopped (oomd, disk full, PG outage, FRED/FMP key expired) every domain that depends on those freshness gates auto-halts independently.
4. **PG container down** — `sibyl-db-1` is Docker. A Docker daemon restart from the resilience installs, or the new TimescaleDB pulled by a `latest-pg16` tag drift, takes down EVERY panel.

The investigation must distinguish (1–4) before mass-clearing halts. Clearing halts without root cause = the system relisting the same losses tomorrow.

The user explicitly asks for: (a) code investigation, (b) **panel-by-panel visual inspection** of the dashboard, (c) failure analysis + postmortem, (d) **pipeline + integration tests**, not just unit tests, (e) data tracing across the layer (ingest → feature → predict → trade), (f) audit MEMORY.md / README / Serena / TODO. We cannot reach gmk from this remote planning sandbox (no SSH, no inbound route to 192.168.1.5) — the implementer runs from the user's local box (which has SSH + Tailscale + browser access).

## Dashboard → state-source map (from code)

```
┌─────────────────────────────┐    ┌────────────────────────────────────┐
│ Panel (page → widget)       │    │ State source (file / table)        │
├─────────────────────────────┤    ├────────────────────────────────────┤
│ Live › Active halts         │◄───┤ data/kill_switches/*.halted   (1)  │
│   GET /api/portal/halts     │    │   ∪ data/paper_*_state.json   (2)  │
│                             │    │     where kill_switch.triggered    │
├─────────────────────────────┤    ├────────────────────────────────────┤
│ Live › Halted strategies #  │◄───┤ /api/risk → KillSwitch.kill_       │
│   GET /api/risk             │    │ switches[*].active (in-memory)     │
├─────────────────────────────┤    ├────────────────────────────────────┤
│ Live › Broker connectivity  │◄───┤ /tmp/sibyl-ibkr-connectivity.json  │
│   GET /api/broker/ibkr      │    │ (written by IbkrConnectivityMonitor│
│                             │    │  sibyl-ibkr-connectivity.service,  │
│                             │    │  user-scope systemd, every 60s)    │
├─────────────────────────────┤    ├────────────────────────────────────┤
│ Live › Heartbeats grid (28) │◄───┤ mtime of 28 parquet/json files     │
│   GET /api/data-freshness   │    │   listed in _DATA_SOURCES          │
│                             │    │   ops_dashboard.py:81-116          │
├─────────────────────────────┤    ├────────────────────────────────────┤
│ Live › Active traders       │◄───┤ data/paper_*_state.json mtime +    │
│   GET /api/trading          │    │ pnl_history[-1].ts age             │
├─────────────────────────────┤    ├────────────────────────────────────┤
│ Live › DX/Alpaca feeds      │◄───┤ /tmp/sibyl-dx/*.json mtimes        │
│   GET /api/ipc              │    │   (OCaml DX + Alpaca IPC files)    │
├─────────────────────────────┤    ├────────────────────────────────────┤
│ Live › Risk gates strip     │◄───┤ audit_trail RISK_CHECK events      │
│   GET /api/portal/risk-     │    │   (PG: sibyl_events / audit_log)   │
│       gates                 │    │                                    │
├─────────────────────────────┤    ├────────────────────────────────────┤
│ Live › Worklist             │◄───┤ union of halts + recs + anomalies  │
│   GET /api/portal/worklist  │    │   + failed services                │
└─────────────────────────────┘    └────────────────────────────────────┘
```

The four halts the user sees can have *different* upstream causes. Halts is the *display*; we need the per-domain `.halted` reason string + the paper state file to know which gate tripped.

## Investigation plan

### Step 1 — Establish a baseline (READ-ONLY, ~10 min)

All from the user's local box with Tailscale to gmk. Auth pattern (from `MEMORY.md:102` — both headers required):

```bash
KEY=a5864a3501654f1629764bed71222599d8477b15fedca9f18d6df93405716e2a
H1="-H Authorization: Bearer $KEY"
H2="-H X-API-Key: $KEY"
DASH=http://gmk:8271
```

1.1. **Dashboard JSON snapshot — every panel at once**, save to `/tmp/outage-snapshot-$(date -u +%FT%H%MZ).tgz` so we can diff later:

```bash
mkdir -p /tmp/outage && cd /tmp/outage
for ep in healthz risk trading data-freshness ipc \
          broker/ibkr/status options/status \
          portal/halts/active portal/risk-gates portal/worklist \
          portal/domain-health portal/alpha-funnel; do
  out=$(echo "$ep" | tr / -).json
  curl -sS $H1 $H2 "$DASH/api/$ep" -o "$out" || echo "FAIL $ep"
done
ls -la
```

1.2. **gmk service state** — single SSH:

```bash
ssh gmk '
  systemctl --user status sibyl-dashboard sibyl-ibkr-connectivity ibgateway --no-pager | head -200
  echo "----- failed services -----"
  systemctl --failed --no-pager
  systemctl --user --failed --no-pager
  echo "----- disk -----"
  df -h / /var /home
  echo "----- memory -----"
  free -h
  echo "----- oomd kills last 24h -----"
  journalctl -u systemd-oomd --since "24h ago" --no-pager | tail -50
  echo "----- pg container -----"
  docker ps --filter name=sibyl-db --format "table {{.Names}}\t{{.Status}}\t{{.RunningFor}}"
  echo "----- last 24h hard reboots -----"
  last reboot | head -10
  echo "----- halt files -----"
  ls -la /home/sibyl/sibyl/data/kill_switches/ 2>&1
  echo "----- paper state ages -----"
  for f in /home/sibyl/sibyl/data/paper_*_state.json; do
    stat -c "%Y %n" "$f" 2>/dev/null
  done | sort -n
  echo "----- IBKR probe state -----"
  cat /tmp/sibyl-ibkr-connectivity.json 2>&1 || echo "MISSING"
'
```

1.3. **PG outage check** + settlement-event histogram (the same query the `21-settlement-stream-health` routine runs — but live):

```bash
ssh gmk 'cd /home/sibyl/sibyl && .venv/bin/python -c "
from sibyl.db import get_db
db = get_db()
print(db.fetch_all(\"\"\"
  SELECT domain,
         COUNT(*) FILTER (WHERE created_at > now() - interval '\''1 hour'\'')  AS h1,
         COUNT(*) FILTER (WHERE created_at > now() - interval '\''24 hours'\'') AS h24,
         COUNT(*) FILTER (WHERE created_at > now() - interval '\''7 days'\'')   AS d7,
         MAX(created_at) AS last
  FROM sibyl_events WHERE channel = '\''settlement'\''
  GROUP BY domain ORDER BY domain
\"\"\"))
"'
```

1.4. **Visual sweep** — open `http://gmk:8271/` in browser (user provides the bearer token via header injection or query-string-token flow already configured). Take screenshots of: Live, Risk, Strategies, Models, Markets, Festina, Sports, CI/CD, Settings. Save under `docs/postmortems/2026-05-13-outage/screenshots/`. The user already shared one panel screenshot — capture the rest so the postmortem has a complete visual record.

### Step 2 — Classify each halt (~10 min)

For each of `economics`, `crypto`, `nhl`, `mlb`:

```bash
ssh gmk 'cd /home/sibyl/sibyl &&
  cat data/kill_switches/${D}.halted 2>/dev/null || echo "no halt file"
  jq ".kill_switch" data/paper_${D}_state.json 2>/dev/null || echo "no paper state"
  echo "--- last 200 lines of trader log ---"
  journalctl --user -u sibyl-paper-${D} -n 200 --no-pager | tail -100
'
```

The `.halted` file gives the reason string; map it via `src/sibyl/monitoring/decision_support.py:85` `_REASON_TO_LAYER` table: `daily_loss / drawdown / consecutive_errors / velocity_* / rolling_realized_loss`.

If the file is absent and only `kill_switch.triggered=True` is set in the paper state, the trader auto-tripped without persisting reason — that implies the kill switch fired in memory and the trader died (no graceful shutdown wrote the halt file). Match the trader exit timestamp to journalctl errors.

### Step 3 — Classify the IBKR red (~5 min)

```bash
ssh gmk '
  # Probe state
  jq . /tmp/sibyl-ibkr-connectivity.json
  echo "--- probe service log ---"
  journalctl --user -u sibyl-ibkr-connectivity -n 200 --no-pager
  echo "--- gateway service ---"
  systemctl --user status ibgateway --no-pager
  journalctl --user -u ibgateway -n 200 --no-pager
  echo "--- can the host even reach 127.0.0.1:4002? ---"
  ss -tlnp | grep -E "(4001|4002|4003|4004)"
  nc -zvw 2 127.0.0.1 4002
'
```

Four possible IBKR-red states (from `ibkr_connectivity.py:80` stage labels):
- `stage=tcp` → socket refused → gateway process down
- `stage=handshake` → ib_async timeout → gateway alive but TWS API frozen (the classic post-2FA half-state from MEMORY.md)
- `stage=accounts` → handshake OK but `managedAccounts()` empty → authed-but-broken, paper login lock from "5 retry" foot-gun
- state file missing or stale > 180s → probe service itself is down (look for oomd kill in 1.2)

### Step 4 — Classify each dead heartbeat (~10 min)

`_DATA_SOURCES` (`ops_dashboard.py:81–116`) has 28 entries. For each `stale` source in the `/api/data-freshness` JSON from step 1.1, find its writer:

```bash
# Map "stale source path" → "writer service / timer"
ssh gmk 'cd /home/sibyl/sibyl &&
  grep -rln "data/crypto/BTC_1h.parquet\|data/equities/prices\|data/equities/fundamentals\|data/equities/uw_\|data/equities/fmp_\|models/registry.json\|data/supervisor_state.json\|data/allocation.json\|data/crypto/macro_VIXCLS.parquet\|data/crypto/fear_greed\|data/crypto/onchain" deploy/systemd/ deploy/systemd-user/ scripts/ | head -50
'
```

Then for each writer:

```bash
ssh gmk '
  for U in sibyl-ingest-crypto-daily sibyl-ingest-crypto-intraday \
           sibyl-ingest-etfs sibyl-ingest-mlb sibyl-ingest-nfl \
           sibyl-feature-autopilot sibyl-ownership-sweep; do
    echo "=== $U ==="
    systemctl status "$U" --no-pager 2>&1 | head -8
    systemctl --user status "$U" --no-pager 2>&1 | head -8
    journalctl -u "$U" --since "48h ago" --no-pager 2>&1 | tail -20
  done
'
```

This is the "data tracing" the user asked for: every stale source must trace back to a specific writer with a journalctl excerpt explaining why it stopped.

### Step 5 — Cross-cutting cause check (~5 min)

The four most likely *shared* causes:

```bash
ssh gmk '
  # (a) Disk full → all writers fail silently on parquet write
  df -h /home /var/lib/docker
  du -sh /home/sibyl/sibyl/data /home/sibyl/sibyl/models /home/sibyl/sibyl/logs 2>/dev/null

  # (b) PG container — every domain reads/writes it
  docker logs sibyl-db-1 --tail 100 2>&1 | tail -30
  docker exec sibyl-db-1 pg_isready -U sibyl 2>&1

  # (c) DNS — the new unbound install (#55) may have broken outbound
  #     for FRED / FMP / Polygon / Kalshi WS
  dig +short fred.stlouisfed.org api.polygon.io api.kalshi.com
  resolvectl status | head -30

  # (d) OOMD kills — Tier 2 systemd-oomd may be reaping ingest workers
  journalctl _COMM=systemd-oomd --since "48h ago" --no-pager | grep -i kill | head -30
  journalctl -k --since "48h ago" --no-pager | grep -iE "oom-kill|out of memory" | head -20
'
```

### Step 6 — Build the timeline (~15 min)

Reconstruct what happened, in order, across these sources:

| Source | What it tells us |
| --- | --- |
| `journalctl --since "72h ago"` (gmk, all units) | Restart sequence, service deaths |
| `data/kill_switches/*.halted` mtimes | When each strategy halted |
| `sibyl_events` rows by `created_at` for `channel='settlement'` | When each domain's settlement stream stopped |
| `pnl_history[-1].ts` in each `paper_*_state.json` | Last live tick per trader |
| `/tmp/sibyl-ibkr-connectivity.json` `last_success_at` vs `last_failure_at` | When the gateway died |
| `data/freshness_alert.state` (if it exists) | When the dashboard fired the first Telegram alert |

Output a chronological table in the postmortem.

### Step 7 — Code-layer audit (in parallel with Step 1–6)

These don't need gmk; they run from the user's local checkout.

7.1. Re-read the four halt sources to confirm none silently swallow errors:
- `src/sibyl/monitoring/strategy_kill_switch.py` — halt-file writer.
- `src/sibyl/risk/kill_switch.py` — `_trigger()` reason strings.
- `src/sibyl/monitoring/decision_support.py:177` `list_active_halts()` — the merge logic. Already audited; OK.
- `src/sibyl/execution/live_trader.py` `should_trade()` fail-closed path, which feeds `consecutive_errors`.

7.2. Audit the recent resilience hardening (#48–#66) for new failure modes:
- `claude --print wrapper` (#51): does the Ollama fallback hang on a cold start and starve callers? Routines 07/08/09 migrated to it (#52).
- `unbound` (#55) + `Tailscale resolv.conf` (#56): residual DNS misroute.
- `systemd-oomd` (#53): swap-pressure thresholds — what's the current config, what's the max RSS of each `sibyl-paper-*`?
- `nightly borg backup` (#58): does the backup pre-hook take an exclusive PG lock and cause `pg_dump` to block writes?
- `node_exporter UFW rule` (#60–#61): docker-bridge firewall rule may have broken sibyl-db-1 reachability from a sibling container.

7.3. Audit MEMORY.md + README.md + Serena memory for stale items that hide a real cause (e.g. "production stats: NHL v1" but no NHL since X).

### Step 8 — Postmortem doc

Create `docs/postmortems/2026-05-13-multi-domain-outage.md` with:

1. **TL;DR** (3 lines): what broke, blast radius, root cause class.
2. **Visual evidence**: link to screenshots from Step 1.4.
3. **Timeline** (Step 6 table).
4. **Per-component RCA**: one section per halted domain + IBKR + each dead heartbeat. Each section ends with "why didn't an existing safeguard catch this?".
5. **Contributing factors**: the resilience-tier changes that landed in the 24–72h before the outage (PR numbers + 1-line per).
6. **What we already had that worked**: e.g. PredictionQualityGate correctly fail-closed → tradeoff that the cascade *was* the system working as designed.
7. **Action items** with owner + ETA, classified P0/P1/P2.
8. **Tests added** (Step 9 list).
9. **Lessons learned**: append to `MEMORY.md` under a new `### Multi-domain outage (2026-05-13)` heading.

### Step 9 — Pipeline + integration tests

The user explicitly asks for "pipeline and integration tests, not just unit tests". Concrete additions, each as its own file so they can run under `-m integration` independently:

| File | Scope |
| --- | --- |
| `tests/integration/dashboard/test_endpoint_smoke.py` | Hit every `/api/*` endpoint with the dual-auth headers against a started-in-process app; assert HTTP 200 + schema (no panel silently 5xx's). One test per panel. |
| `tests/integration/data/test_heartbeat_writer_coverage.py` | For every entry in `_DATA_SOURCES`, assert there exists a systemd unit (or scheduled script) that writes it. Prevents "we added a source to the panel and never wired the writer". |
| `tests/integration/ingest/test_e2e_per_domain.py` | One test per domain (econ/crypto/NHL/MLB/equities/weather/NFL) that runs the ingest → feature → predict path against a fixture-backed PG schema and asserts a non-zero feature vector + a probability ∈ (0,1). Marker `integration` + `slow`. |
| `tests/integration/risk/test_kill_switch_recovery.py` | Trip each `_REASON_TO_LAYER` reason, assert halt file written, paper state `kill_switch.triggered=True`, dashboard endpoint sees the halt with correct recovery_checklist. |
| `tests/integration/broker/test_ibkr_probe_states.py` | Mock the four `ProbeResult.stage` outcomes; assert the state machine transitions GREEN→YELLOW→RED at the right thresholds and the state file matches the snapshot the dashboard expects. |
| `tests/integration/settlement/test_settlement_stream_health.py` | The 21-routine SQL query against a fixture event stream; assert "stalled" classification when domain had ≥5 events in 2-7d and 0 in 24h. |

### Step 10 — Recovery actions (decided per-finding, not blanket)

Do **not** mass-clear halts. For each halt:

1. If reason is `daily_loss` / `drawdown` and the cause was a real loss → leave halted; reset on schedule via `sibyl-paper-killswitch-reset.timer`.
2. If reason is `consecutive_errors` and the cause was upstream (PG / IBKR / DNS / disk) → fix the upstream, then `POST /api/portal/clear-killswitch` with `reason=operator_cleared_via_portal&strategy=<name>`.
3. If reason is `auto_halt` (paper state but no halt file) → resolve cause, restart the trader, do NOT call clear-killswitch (no file to clear).

For IBKR red:
- `stage=tcp`: `systemctl --user restart ibgateway` (will re-attach Xvfb).
- `stage=handshake`: gateway needs full restart, NOT a probe retry — the API listener is wedged.
- `stage=accounts`: paper login locked, follow MEMORY.md recovery (do NOT retry login >3 times in a row).

For each stale heartbeat: restart its specific writer unit + verify next run succeeds. If the writer keeps failing, that's a real bug → file an action item, do not just silence the panel.

## Critical files (read or edit during implementation)

| Path | Purpose |
| --- | --- |
| `src/sibyl/monitoring/ops_dashboard.py:81-116` | `_DATA_SOURCES` — heartbeat panel sources |
| `src/sibyl/monitoring/ops_dashboard.py:194-262` | `read_paper_states()` discovery |
| `src/sibyl/monitoring/ops_dashboard.py:2627-2669` | `/api/broker/ibkr/status` impl |
| `src/sibyl/monitoring/ibkr_connectivity.py:59-280` | Probe state machine + `read_state_file` |
| `src/sibyl/monitoring/portal_routes.py:2265-2293` | `/api/portal/halts/active` |
| `src/sibyl/monitoring/decision_support.py:85-321` | Reason→layer mapping + halt context |
| `src/sibyl/monitoring/static/portal/pages/live.html` | Panel layout (the one the user screenshotted) |
| `deploy/claude-routines/21-settlement-stream-health.sh` | The settlement-stalled detector (use its SQL verbatim in Step 1.3) |
| `MEMORY.md` (root) | Append "Multi-domain outage 2026-05-13" lessons |
| `CLAUDE.md` (root) | If we add a `/postmortem` convention, document the path |

## Deliverables

1. `docs/postmortems/2026-05-13-multi-domain-outage.md` (the postmortem).
2. `docs/postmortems/2026-05-13-outage/screenshots/*.png` (visual record).
3. `tests/integration/{dashboard,data,ingest,risk,broker,settlement}/test_*.py` (six new files from Step 9).
4. `MEMORY.md` lessons-learned append.
5. Per-finding action-item commits — separate from the postmortem so the diff is reviewable.
6. PR titled `postmortem: 2026-05-13 multi-domain outage + integration test backbone` on branch `claude/investigate-system-outage-yzscI`.

## Verification

End-to-end check before declaring "fixed":

1. `curl $H1 $H2 $DASH/api/portal/halts/active` returns the strategies we *intended* to leave halted (and no others).
2. `curl $H1 $H2 $DASH/api/broker/ibkr/status` returns `state=green` with `consecutive_failures: 0` and a fresh `last_success_at`.
3. `curl $H1 $H2 $DASH/api/data-freshness | jq '.stale_count, .warn_count'` — stale_count is 0 (or every remaining stale entry has a documented reason in the postmortem).
4. `uv run pytest tests/integration -m integration -k "dashboard or ibkr or settlement or heartbeat" -q` passes against a live PG.
5. `journalctl --user -u sibyl-dashboard --since "5m ago"` — no warnings from any of the soft-fail `except` blocks (`halts/active read failed`, `risk-gates audit read failed`, `domain-health read failed`, etc.).
6. Re-open the dashboard in browser; visually confirm every panel is green or its red state is *intentional and documented*.

## Diagram — investigation flow

```mermaid
flowchart TD
    A[Step 1 — snapshot every panel + gmk service state] --> B{All four halts<br/>same root cause?}
    B -- yes (shared) --> S5[Step 5 — disk / PG / DNS / oomd]
    B -- no  --> S2[Step 2 — per-domain halt classification]
    A --> S3[Step 3 — IBKR probe stage]
    A --> S4[Step 4 — heartbeat writer tracing]
    S2 --> T[Step 6 — timeline build]
    S3 --> T
    S4 --> T
    S5 --> T
    T --> P[Step 8 — postmortem doc]
    P --> X[Step 9 — integration tests so this is caught next time]
    X --> R[Step 10 — surgical recovery, per finding]
    R --> V[Verification — green panels, tests pass]
```
