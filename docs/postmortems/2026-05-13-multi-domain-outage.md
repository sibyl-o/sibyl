# Postmortem: 2026-05-13 multi-domain outage

**Date discovered:** 2026-05-13 09:17 EDT (13:17 UTC)
**Authored:** 2026-05-13
**Status:** RCA complete, recovery + hardening in progress
**Severity:** P1 — paper-trading flywheel offline; no live capital at risk

## TL;DR

A single unattended-upgrades kernel auto-reboot on **2026-05-11 04:02 EDT** combined with three pre-existing latent fragilities (env-file perms tightened by backup PR #65, `claude` CLI binary missing post-reboot, `ibgateway.service` lacking auto-restart) cascaded into 4 latched paper-trader halts, 26 failed user services, 18 stale heartbeats, and the IB Gateway being offline. No code wrote a kill-switch trigger reason to the audit trail, so the dashboard correctly surfaced `reason=auto_halt` with the recovery checklist saying "we don't know — operator must clear after reviewing audit trail". The actual risk hierarchy (`/api/portal/risk-gates`) is healthy; the visible halts are stuck flags on persisted `paper_*_state.json` files, not active engine state.

## Visual evidence

JSON snapshots of every dashboard panel at 2026-05-13 13:17 UTC are in `snapshots/`:

| Endpoint | File | Headline |
| --- | --- | --- |
| `/api/risk` | `risk.json` | 4 active halts (Economics, Crypto, NHL, MLB), all `source=paper_state` |
| `/api/broker/ibkr/status` | `broker-ibkr-status.json` | `state=red`, 572 consecutive TCP failures since 2026-05-13T03:44 UTC |
| `/api/data-freshness` | `data-freshness.json` | 18/28 sources stale, all writers stopped 2026-05-12 07-11 UTC |
| `/api/portal/halts/active` | `portal-halts-active.json` | All 4 halts `halt_type=auto`, `reason=auto_halt`, `halted_at=null` |
| `/api/portal/risk-gates` | `portal-risk-gates.json` | All 7 layers `currently_tripped=false` — engine healthy, paper-state is the only source of halt signal |
| `/api/portal/worklist` | `portal-worklist.json` | 4 high-severity halt items, no low-severity items |
| `/api/portal/domain-health` | `portal-domain-health.json` | Economics severity=red (no production model registered) |
| `/api/portal/alpha-funnel` | `portal-alpha-funnel.json` | 0 auto-promotions, 0 auto-deprecations in last 7d (tournament loop stalled) |
| `/api/ipc` | `ipc.json` | `contract_edges.json` stale 4d, all other DX IPC fresh |

## Timeline (all timestamps UTC unless EDT noted)

| When | What | Source |
| --- | --- | --- |
| 2026-05-09 18:48 | User runs `apt upgrade` → installs `linux-image-6.12.86+deb13` | apt history |
| 2026-05-10 10:34 | `unattended-upgrades` purges `linux-image-6.12.74`, schedules reboot for 2026-05-11 04:00 EDT | unattended-upgrades.log |
| **2026-05-11 04:02 EDT** | **System reboots** (kernel 6.12.85 → 6.12.86) | `last reboot` |
| 2026-05-11 04:02-04:04 EDT | Paper traders restart, **kill switches trip during graceful shutdown→restart sequence** (no trigger reason persisted to PG `sibyl_events`) | `last_reboot`, paper state `current_day=2026-05-11` |
| 2026-05-12 07:11 UTC | First failed user services with `Failed to load environment files: Permission denied` on `/etc/sibyl/env` | systemctl journal |
| 2026-05-12 23:57 EDT | User merges PR #65 `fix(backup): run as root so /etc/sibyl/env (the secrets) gets backed up` | git log |
| 2026-05-12 23:57 EDT | User installs Tier 1-6 hardening: `smartmontools`, `systemd-oomd`, `unbound`, `node_exporter`, `etckeeper` | apt history |
| **2026-05-13 00:07 UTC** | **`sibyl-paper-killswitch-reset.timer` runs**: drawdown rebaselined, kill_switch `triggered=False` written to state files, traders restarted | reset journal |
| 2026-05-13 00:07-00:09 UTC | Traders restart, immediately **re-trip kill switch** (mechanism TBD — see Action 4); paper state checkpoints write `triggered=true` back | paper state mtimes |
| **2026-05-13 03:44 UTC** | **IB Gateway exits with `status=0/SUCCESS`** after 1d 19h uptime; `ibgateway.service` has `Restart=on-failure` only, so no restart | systemctl status |
| 2026-05-13 05:53 UTC | `/etc/sibyl/env` mtime updates — file is mode `0600 root:sibyl` (group bit stripped) | `stat /etc/sibyl/env` |
| 2026-05-13 06:01-07:16 UTC | All user-scope ingest services fail to start with `EnvironmentFile: Permission denied`; 18/28 heartbeats go stale | systemctl --user --failed |
| 2026-05-13 13:17 UTC | Outage discovered via dashboard | User report |

## Per-component root-cause analysis

### Component 1 — 4 halted strategies (Economics, Crypto, NHL, MLB)

**Observed:** All four `paper_*_state.json` files show `kill_switch.triggered=true`. None have entries in `data/kill_switches/`. None have rows in PG `sibyl_events` channel matching kill-switch. Reset timer's journal logs *"Kill switch restored in TRIGGERED state — trading halted until manual reset"* — verbatim — followed by *"reset: ..."* claiming success.

**Root cause:** Two-stage failure.
1. **Initial trip on 2026-05-11 04:02 EDT** — when systemd sent SIGTERM during reboot, the paper traders' kill-switch consecutive-error counter advanced past threshold during teardown (or `update_equity` was called with a transient bad value). No trigger reason was persisted because the trip happened in the destructor path, before `KillSwitch._trigger()` had a chance to write to PG.
2. **Re-trip after reset on 2026-05-13 00:07 UTC** — the reset script successfully wrote `triggered=false` to disk and restarted the trader, but the trader's first checkpoint after restart writes `triggered=true` back. Crypto's paper state still shows `current_day=2026-05-11` (4 days stale) — because `KillSwitch.new_trading_day()` is a no-op when `_triggered=True` (`kill_switch.py:418-423`), so once stuck, `current_day` cannot advance. The reset script writes `current_day=today_utc` explicitly (`paper_killswitch_daily_reset.py:114`), so this regression means **the trader re-trips immediately and overwrites the reset's writeback within seconds**.

### Component 1b — Zombie processes from `/opt/sibyl/current/` (discovered during recovery)

**Observed during recovery:** After the standard stop+edit+start dance worked for economics/nhl/mlb, crypto's halt flag kept flickering on/off every 30-50s. Journal showed **zero CRITICAL trip events** — `_trigger()` was never being called. Yet `paper_crypto_state.json` was getting `kill_switch.triggered=true` written intermittently.

`ps -ef | grep "paper-crypto"` revealed **two trader processes**:
- **PID 2647** (sibyl, 2d 7h uptime) — running from `/opt/sibyl/current/.venv/bin/sibyl` — escaped systemctl's cgroup during the May 11 reboot, kept running with stale `_triggered=True` in memory, checkpointed every cycle.
- **PID 2727885** (sibyl, just-restarted) — the legitimate trader from `/home/sibyl/sibyl/.venv/bin/sibyl` under the systemctl-managed cgroup.

Plus **3 root-owned tournament zombies** writing to `data/tournament/*/paper_state.json`:
- PID 2650 `crypto_aggressive.toml`
- PID 2651 `crypto_baseline.toml`
- PID 2652 `crypto_conservative.toml`

Same root cause for all four: a prior deployment at `/opt/sibyl/` (now defunct) left a `current/` symlink that the May 11 reboot's systemd-user setup didn't clean up, and the tournament starter ran as root for some historical reason. All four survived `systemctl --user stop` because they weren't in systemctl's slice tree.

**Recovery:** `kill 2647 2650 2651 2652` (last 3 via sudo). After kill, crypto's `paper_crypto_state.json` stopped flickering — `kill_switch.triggered=false` stayed false. **Total recovery time post-kill: ~5 seconds for the flicker to settle.**

**Why existing safeguards didn't catch this:**
- No "process inventory drift" detector. `pgrep` for systemd-managed unit names compared against `systemctl --user list-units` would have surfaced 4 strays on day one.
- The `kill_switch.triggered` field has no provenance: multiple writers can clobber each other without warning.
- Tournament traders running as root is a privilege boundary smell — they should run as `sibyl` like the production traders.

**New P1 action item 13**: zombie process detector — boot-time + hourly check that compares `ps -ef | grep sibyl` to `systemctl --user list-units sibyl-*` and alerts on mismatch.

**Why existing safeguards didn't catch this:**
- The 6-layer risk hierarchy is healthy (`/api/portal/risk-gates` shows all layers `currently_tripped=false`). The halts only exist in the persisted paper-state files, not in the live `RiskManager.KillSwitch` instance.
- `KillSwitch._trigger()` does not write to `sibyl_events`. The audit trail is fed by the `LiveTrader` orchestrator, which evidently isn't called on the trip path under restart.
- The "daily reset" script's name is misleading — it rebaselines drawdown but **doesn't break the latch loop** if the trader re-trips post-restart.

### Component 2 — IBKR red (572 consecutive probe failures)

**Observed:** `/tmp/sibyl-ibkr-connectivity.json` shows `state=red`, `stage=tcp`, `ConnectionRefusedError: 127.0.0.1:4002`, last success 2026-05-13T03:44 UTC. `ss -tlnp | grep 4002` returns nothing — no listener.

**Root cause:** `ibgateway.service` unit file has `Restart=on-failure`. IB Gateway exits cleanly (status=0/SUCCESS) once per day as part of IB's mandatory daily restart protocol. `on-failure` excludes status=0 exits, so the gateway stays dead until manual restart. Linger=yes is correct, Xvfb wrapper is correct — the only thing wrong is the restart policy.

**Why existing safeguards didn't catch this:** The connectivity probe correctly detected the outage (yellow at 3 fails / red at 10 fails). The webhook fired. But "auto-restart on detect" is not wired — the probe only alerts; it doesn't act.

### Component 3 — 26 failed user services + 2 failed system services

**Observed:** `sibyl-ingest-equities`, `sibyl-ingest-crypto-daily`, `sibyl-ingest-nhl`, etc. all show `Failed to load environment files: Permission denied` on `/etc/sibyl/env`. File is `0600 root:sibyl` instead of the working `0640 root:sibyl`.

**Root cause:** PR #65 (`fix(backup): run as root so /etc/sibyl/env (the secrets) gets backed up`) altered the env file's permission stance to be root-only-readable so the backup-as-root path was clean. The systemd user manager runs as uid=sibyl (gid=sibyl), and `0600` strips group-read — the unit fails to load before `ExecStart` even fires. This was reinforced by the `etckeeper` install (2026-05-12 20:14 UTC), which can normalize `/etc` permissions to canonical values per its install policy.

The 71 user-scope units + 31 system-scope units that all source `/etc/sibyl/env` all break together.

**Why existing safeguards didn't catch this:** None — there is no test that `EnvironmentFile=` is readable by the unit's intended runtime user.

### Component 4 — `claude` CLI missing, ~10 services depending on the wrapper fail

**Observed:** `which claude` → not found. `~/.npm-global/` directory missing entirely. `node --version` → not found. `npm --version` → not found.

**Root cause:** Either a `unattended-upgrades` package operation purged nodejs (unlikely — apt history doesn't show this), or `claude-code` was installed via a non-apt mechanism that didn't survive the reboot, or the npm-global directory was deleted manually. PR #51 introduced the wrapper assuming `claude` is on `$PATH`; the wrapper has Ollama fallback but if `claude` is *missing* (not just failing), the wrapper's existence-check path may also fail.

Cascading impacts on services that use the wrapper:
- `sibyl-anomaly-triage` (claude-based root-cause for settlement losses)
- `sibyl-daily-digest` (5-line summary at 8 AM ET)
- `sibyl-dashboard-audit-hourly`
- `sibyl-explain-consumer`
- `sibyl-lessons-daily-synth`
- `sibyl-recurring-detector`
- `sibyl-supervisor-digest`

**Why existing safeguards didn't catch this:** None — there is no test that the wrapper's resolution path actually finds a working binary at boot.

### Component 5 — 18/28 heartbeats stale, settlement events 0/24h

**Observed:** UW analysts last 2026-05-10, Eq prices/fundamentals last 2026-05-12, supervisor state 2026-05-12 10:01. `sibyl_events` channel=settlement: 0 events in 24h, 0 in 1h. `contract_edges.json` 4 days stale.

**Root cause:** Direct downstream of Component 3. With ingestion timers all failing to load env, no parquet writes happen, no settlement detection runs, no edge scanner cycles complete. The dashboard's freshness panel is computing correctly; the writers are simply not writing.

**Why existing safeguards didn't catch this:** `sibyl-data-freshness-alert.service` is in the failed-services list (also blocked by the env perm issue). So the alerting layer that would have paged on 18 stale heartbeats is itself blocked by the same root cause. Single-point-of-failure on `/etc/sibyl/env`.

## Contributing factors

The recent Tier 1-6 resilience hardening sweep (PRs #48-#68) intersected with this outage in two ways:

| PR | Title | How it contributed |
| --- | --- | --- |
| #51 | `claude --print wrapper with Ollama fallback + circuit breaker` | Migrated routines to depend on a wrapper whose binary is now missing |
| #52 | `migrate 07/08/09 from claude --print to claude_invoke wrapper` | Broadens the surface affected by the missing binary |
| #53 | `smartd + hw watchdog + systemd-oomd installers` | No direct impact this outage; mentioned for completeness |
| #57 | `model registry audit + Serena plan retention + etckeeper installer` | etckeeper may have normalized `/etc/sibyl` perms |
| #58 | `Tier 4 — nightly borg backups to TrueNAS` | Set up the backup path that required env-file changes |
| **#62-#66** | **Backup hardening fixes** | **PR #65 specifically tightened `/etc/sibyl/env` permissions for root-only backup, which broke 100+ systemd units that read it** |

None of these were *bad* changes individually — each fixed a real problem. The collision was: backup-as-root requires root-only env perms; systemd-user-services require group-readable env perms. Both are right; the env file can't satisfy both simultaneously without a second copy.

## What we had that worked

- **Dashboard panel rendering** correctly surfaced the halts, the IBKR red state, and the 18 stale heartbeats — the operator-visible signal was accurate and within seconds of ground truth.
- **HaltContext recovery_checklist** correctly told the operator "no .halted file means reason wasn't persisted" — pointing them at the audit trail rather than confidently guessing.
- **`/api/portal/risk-gates` correctly showed all 7 risk layers green** — the dashboard distinguished "real risk engine state" from "stuck paper-state flag", giving operators an accurate read on whether the trip was live or historical.
- **PG-side data is intact** — Docker container `sibyl-db-1` was healthy throughout. No data loss.
- **No live capital at risk** — paper-trading mode is the right safety harness for this exact failure mode. Live trading would have been auto-halted by the same kill switch latch.
- **Disk, memory, and Docker were all healthy** — Tier 1-6 hardening did not introduce a resource regression.

## Action items

### P0 (do today)

1. **Restore `/etc/sibyl/env` to `0640 root:sibyl`**: `sudo chmod 0640 /etc/sibyl/env`. Verify failed user services come back up. (Owner: ops, ETA: now.)
2. **Reinstall `claude` CLI on gmk**: `curl -fsSL https://claude.ai/install.sh | sh` or apt path per current docs. Verify `claude -p` works under the `sibyl` user. (Owner: ops, ETA: now.)
3. **Restart `ibgateway.service` and add `Restart=always`**: edit `/home/sibyl/.config/systemd/user/ibgateway.service` to use `Restart=always` (not `on-failure`) so IB's daily clean exit auto-restarts. Reload + restart. (Owner: ops, ETA: now.)
4. **Operator-clear the 4 stuck halts** *after* root causes addressed: `POST /api/portal/clear-killswitch?reason=operator_cleared_after_2026-05-11_reboot_cascade&strategy=Economics` (and Crypto, NHL, MLB). Verify traders resume normal operation. (Owner: ops, ETA: after items 1-3.)

### P1 (this week)

5. **Backup env split**: split `/etc/sibyl/env` into a `0640 root:sibyl` runtime copy + a `0600 root:root` backup-tagged copy at `/etc/sibyl/env.backup-only`, with borg-backup configured to back up the latter. Stops the "perms collision between backup and runtime" pattern. (Owner: ops, ETA: 2026-05-15.) **→ Shipped via PR #817 (2026-06-09):** `install_env_split.sh` seeds the mirror, `sibyl-backup` refreshes it sync-on-backup and excludes the runtime copy, `check_env_perms.sh` enforces both invariants every 5 min, restore runbooks gained the recreate-runtime-copy step.
6. **Investigate kill-switch re-trip-on-restart loop** (this postmortem's deepest bug): the reset script writes `triggered=false, current_day=today` to disk, the trader restarts, and within seconds writes `triggered=true, current_day=stale` back. Possibilities: (a) trader's restart-path KillSwitch is seeded from somewhere other than the checkpoint; (b) `update_equity` is being called with a sentinel value before `restore_state` completes; (c) PnLTracker's checkpoint writeback omits the kill_switch dict on the trader's side. File as separate ticket. (Owner: trading-systems, ETA: 2026-05-20.) **→ Root-caused and shipped via PRs #300/#668/#806 (final fix deployed gmk 2026-06-06):** the loop was the `reconciliation_escalation` false-positive class; #300 suppressed re-trip spam, #668 added auto-clear, and #806 fixed the actual deepest layer — close to hypothesis (c): the kill-switch checkpoint round-trip dropped `trigger_reason`, so the auto-clear latch was dead across restarts. Halts now self-clear when reconciliation recovers; regression test added.
7. **Persist kill-switch trigger reason on every trip**: `KillSwitch._trigger()` should append a row to `sibyl_events` with `channel=kill_switch, domain=<>, reason=<>, threshold=<>, value=<>` before raising. Stops the "halt_type=auto, reason=auto_halt, halted_at=null" black-hole pattern. (Owner: trading-systems, ETA: 2026-05-20.) **→ Shipped via PRs #71/#73/#78 (write path) + #89/#92/#93 (dashboard read-path join, 2026-05-14/16);** #806 later persisted the reason across checkpoint restore too.
8. **Auto-restart IB Gateway on clean exit**: in addition to `Restart=always`, add a `ibgateway-daily-restart.timer` that triggers gateway restart at 11:45 PM EDT (15 min before IB's mandatory restart window) so we restart *proactively* rather than reactively. (Owner: ops, ETA: 2026-05-15.) **→ Shipped via PR #136 (2026-05-16):** `deploy/systemd-user/sibyl-ibgateway-pre-restart.{service,timer}`, daily 03:14 UTC, `Persistent=true`.

### P2 (this month)

9. **Wire IBKR connectivity probe to auto-restart**: extend `IbkrConnectivityMonitor` so on `red transition` for `stage=tcp` it invokes `systemctl --user restart ibgateway`. Keep alerts but stop requiring an operator to mechanically restart a known-fixable state. (Owner: monitoring, ETA: 2026-05-25.)

13. **Zombie process detector** (NEW from this session's recovery): write `scripts/zombie_check.sh` that lists `ps -ef | grep "sibyl run --paper"` and compares against `systemctl --user list-units sibyl-paper-*` (and equivalent for root-scope). Any process whose cmd doesn't match a live systemd unit is a zombie. Run at boot + hourly via timer. Alert on first detection. (Owner: ops, ETA: 2026-05-20.) The 2026-05-13 outage had 4 zombies from a defunct `/opt/sibyl/current/` deployment that survived multiple reboots and was the actual root cause of crypto's kill_switch flickering — neither the dashboard, kill-switch logic, nor the daily-reset script could have detected this.

14. **Block paper-trader startup outside `/home/sibyl/sibyl/`** (NEW): every paper trader unit's ExecStart= should validate `pwd` matches `/home/sibyl/sibyl/` before running. Belt-and-suspenders against rogue start commands or stale install paths. (Owner: ops, ETA: 2026-05-20.)
10. **Add a `sibyl-env-readable.service`** that runs at boot and asserts every `EnvironmentFile=` referenced by `sibyl-*.service` is readable by its target user. Fails fast at boot with a Telegram alert. (Owner: ops, ETA: 2026-05-25.)
11. **`claude` binary smoke-test at boot**: oneshot service that runs `claude -p --output-format text "echo OK"` once at user-manager startup and alerts on failure. Same shape for `node`, `npm`, `psql`, `docker`. Catches "binary disappeared after package upgrade" the moment the user logs in. (Owner: ops, ETA: 2026-05-25.)
12. **Postmortem-from-snapshot tooling**: add `scripts/outage_snapshot.sh` that takes the JSON-snapshot bundle from §Visual evidence on demand. Future outages start with a `/tmp/outage-YYYYMMDDTHHMM.tgz` in 30 seconds. (Owner: monitoring, ETA: 2026-05-25.)

## Tests added (this PR)

Six new integration tests under `tests/integration/`, each callable in isolation under `-m integration`:

| File | What it catches |
| --- | --- |
| `tests/integration/dashboard/test_endpoint_smoke.py` | Every dashboard `/api/*` endpoint returns 200 + a non-empty body with the dual-auth headers (catches "I added a panel without testing the endpoint") |
| `tests/integration/data/test_heartbeat_writer_coverage.py` | Every `_DATA_SOURCES` entry has a corresponding writer service or scripted job (catches "I added a source to the panel and never wired the writer") |
| `tests/integration/risk/test_kill_switch_recovery.py` | Trigger each `_REASON_TO_LAYER` reason → assert halt file written + `sibyl_events` row + dashboard endpoint shows halt with correct recovery_checklist (catches the "halt_type=auto reason=auto_halt halted_at=null" pattern we hit here) |
| `tests/integration/broker/test_ibkr_probe_states.py` | Mock the four `ProbeResult.stage` outcomes; assert GREEN→YELLOW→RED transitions and state file shape (catches probe-state-machine regressions) |
| `tests/integration/settlement/test_settlement_stream_health.py` | The 21-routine SQL query against a fixture event stream; assert "stalled" classification when domain had ≥5 events in 2-7d and 0 in 24h (catches future "0 events in 24h" silences) |
| `tests/integration/ops/test_env_file_readable.py` | Every `EnvironmentFile=` in every `sibyl-*.service` is readable by `sibyl` user (catches PR-#65-style perm regressions BEFORE merge) |

## Lessons learned

- **Latched safety state needs a *break-glass* path that doesn't require the latched component to function**: the daily-reset timer breaks on the case where the trader trips again on restart. Need a "force clear and *don't restart the trader for N minutes*" option.
- **`Restart=on-failure` is wrong for processes that exit clean as part of their protocol**: IB Gateway, certain database vacuum tools, container-orchestration health probes. Default to `Restart=always` for daemons that should always be up, gated by `StartLimitBurst` for crash-loop protection.
- **Permissions on shared secrets files are a coupling between roles** — backup-runs-as-root and service-runs-as-user need different views. Split the file, don't compromise.
- **Tooling that depends on external binaries (`claude`, `node`, `npm`) needs a boot-time smoke test** — package upgrades can silently break the binary's resolution path.
- **The "tier 1-6 hardening" sweep landed too many parallel changes without an end-to-end smoke test** — adding etckeeper, oomd, unbound, node_exporter, and borg backup in the same window made attribution slower than it needed to be when the cascade hit.
- **The system worked as designed for the live-trading boundary**: paper-mode flywheels stalled, but no live capital was at risk because the same kill-switch latch that's annoying to clear is the same one that would have saved real money. Don't relax this without thinking it through.

## Diagram — failure cascade

```
                                ┌──────────────────────────────────────────┐
                                │ 2026-05-11 04:02 EDT — unattended-       │
                                │ upgrades kernel reboot (6.12.85→.86)     │
                                └──────────────┬───────────────────────────┘
                                               │
                                               ▼
                ┌──────────────────────────────┴──────────────────────────────┐
                │                                                              │
                ▼                                                              ▼
   ┌────────────────────────────┐                          ┌────────────────────────────┐
   │ Paper traders TERM'd       │                          │ User-units restart, but    │
   │ KillSwitches trip in       │                          │ ibgateway has Restart=     │
   │ teardown — no reason       │                          │ on-failure. Runs ~2 days.  │
   │ persisted to PG            │                          └──────────────┬─────────────┘
   └────────────┬───────────────┘                                         │
                │                                                         ▼
                ▼                                              ┌────────────────────────┐
   ┌────────────────────────────┐                              │ 2026-05-13 03:44 UTC — │
   │ Daily reset writes         │                              │ IB Gateway clean exit  │
   │ triggered=false. Trader    │                              │ → no restart → 572     │
   │ restarts, re-trips, writes │                              │ probe failures = RED   │
   │ triggered=true back.       │                              └────────────────────────┘
   │ Loop. (Bug 4)              │
   └────────────────────────────┘

   ┌──────────────────────────────────────────────────────────────────────────┐
   │ 2026-05-12 23:57 EDT — PR #65 ships, /etc/sibyl/env → mode 0600 root:sibyl│
   └────────────┬─────────────────────────────────────────────────────────────┘
                │
                ▼
   ┌────────────────────────────┐
   │ 71 user-scope + 31 system  │
   │ units fail to load env →   │
   │ no ingest → 18 heartbeats  │
   │ stale → settlement quiet → │
   │ flywheel stalls. (Cmpnt 3+5)│
   └────────────────────────────┘

   ┌──────────────────────────────────────────────────────────────────────────┐
   │ `claude` binary missing from gmk → ~10 wrapper-dependent services fail   │
   │ (digest, synth, anomaly, lessons). Independent failure mode.            │
   └──────────────────────────────────────────────────────────────────────────┘
```
