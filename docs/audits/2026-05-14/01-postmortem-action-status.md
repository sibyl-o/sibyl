# Postmortem action-item status ledger — 2026-05-13 multi-domain outage

## Context

Workstream W1 of the 2026-05-14 dashboard audit. The 2026-05-13 multi-domain outage postmortem (`docs/postmortems/2026-05-13-multi-domain-outage.md`) enumerates **14 action items** (P0×4, P1×4, P2×6 — re-numbered 1–14 in the postmortem with one duplicate-`13` for the zombie detector and one unnumbered-after-the-fact `14`). Commits scanned: `840e7656` (postmortem landing, PR #69) through HEAD `ffa4f890` — that window contains all four "Tier-1/2 hardening" PRs (#70/#71/#73/#78) plus the zombie-check timer PR (`7f480c8f`).

**Summary verdict (updated 2026-06-09, v1.0 GA C3 closure): 10 LANDED, 4 MISSING (all P2), 0 PARTIAL.**
*(Original 2026-05-14 verdict: 8 LANDED, 1 PARTIAL, 5 MISSING.)* Every P0
and P1 row is now LANDED — the table rows below carry the closing PR refs
with re-verified evidence. The four open P2 rows (9/10/11/12) are tracked
as v1.1 commitments per ADR-006 §C2/C3.

> Historical note (2026-05-14): the most impactful gap at audit time was
> **P1 §7 PARTIAL** — write path wired (`bcdc3f76` PR #71 + `f9e5ff19` PR #73
> persisting trip rows to `sibyl_events`) but `/api/portal/halts/active`
> still read only `.halted` files via `list_active_halts`, so the dashboard
> showed `reason=auto_halt, halted_at=null` despite 5 fresh `trip` rows in
> PG. Closed by the PR #89/#92/#93 read-path join (see row P1-7).

## Status table

| ID | Description (1-line) | Status | Evidence (commit / file:line) | Residual gap |
|----|----------------------|--------|-------------------------------|--------------|
| P0-1 | Restore `/etc/sibyl/env` to `0640 root:sibyl` | LANDED | `scripts/recover_2026-05-13_outage.sh:31-41` — one-shot operator action codified in recovery script; no code change required | No durable runtime test (covered by integration test P2-10 stub) |
| P0-2 | Reinstall `claude` CLI on gmk | LANDED | `scripts/recover_2026-05-13_outage.sh:70-81` — operator action codified | No claude-binary smoke service (item P2-11 still MISSING) |
| P0-3 | Restart `ibgateway.service` + add `Restart=always` | LANDED (2026-05-14, PR #90) | `2742805d` PR #90 edits the canonical unit: `deploy/systemd/ibgateway.service` now has `Restart=always` (re-verified at line 30 on 2026-06-09) | None |
| P0-4 | Operator-clear 4 stuck halts via portal | LANDED | `scripts/recover_2026-05-13_outage.sh:99-108` — uses pre-existing `POST /api/portal/clear-killswitch` endpoint | None — operator action only |
| P1-5 | Backup env split (`/etc/sibyl/env.backup-only`) | LANDED (2026-06-09, PR #817) | `deploy/scripts/install_env_split.sh` seeds the 0600 root:root mirror; `/usr/local/bin/sibyl-backup` refreshes it sync-on-backup + `--exclude /etc/sibyl/env`; `check_env_perms.sh` enforces both invariants every 5 min; gmk backup run verified (archive carries `env.backup-only`, not the runtime copy) | None — restore runbooks document the recreate-runtime-copy step |
| P1-6 | Investigate kill-switch re-trip-on-restart loop | LANDED (2026-06-06, PRs #300/#668/#806) | Investigated to root cause and fixed in three layers: PR #300 suppresses re-trip spam + binds recon-escalation trace_ids (`live_trader.py:1583-1629`); PR #668 identifies the `reconciliation_escalation` false-positive class and adds auto-clear; PR #806 fixes the auto-clear being dead across restarts (KillSwitch dropped `trigger_reason` in the checkpoint round-trip → `last_trigger_reason=None` → latch stuck — the 19h NHL/Weather episode). Deployed gmk 2026-06-06; trading resumed; regression test added | None — halts now self-clear when reconciliation recovers |
| P1-7 | Persist kill-switch trigger reason on every trip (sibyl_events + dashboard read) | LANDED (2026-05-14/16, PRs #71/#73/#78 write + #89/#92/#93 read) | Write path: `bcdc3f76` PR #71 (`kill_switch.py` writes to `event_bus.publish_kill_switch` + `audit_trail.log_kill_switch`); `f9e5ff19` PR #73 threads `event_bus + audit_trail + domain` through `factory.py`. Read path: `efae390b` PR #89 (+#92/#93) — `decision_support.list_active_halts` joins `sibyl_events` trip rows; 2026-05-21 audit confirms `reason`/`layer`/`halted_at`/`threshold`/`current_value`/`exceeded_pct`/`recovery_checklist` all populated. PR #806 later hardened the checkpoint round-trip (see P1-6) | None |
| P1-8 | Auto-restart IB Gateway daily via `ibgateway-daily-restart.timer` | LANDED (2026-05-16, PR #136) | `ce408e1e` PR #136 adds `deploy/systemd-user/sibyl-ibgateway-pre-restart.{service,timer}` — OnCalendar daily 03:14 UTC, `Persistent=true`, proactively bounces the gateway ahead of IB's mandatory restart window | None |
| P2-9 | Wire `IbkrConnectivityMonitor` to auto-restart on red transition | MISSING | `src/sibyl/monitoring/ibkr_connectivity.py:325-383` only fires webhook on transition; `_compose_alert` returns text + severity; no `subprocess.run(["systemctl", "--user", "restart", "ibgateway"])` call | Probe correctly detects + alerts but does not act |
| P2-10 | `sibyl-env-readable.service` boot check | MISSING | No deploy unit `sibyl-env-readable.*` exists; `git log -S sibyl-env-readable` returns nothing; only integration test `tests/integration/ops/test_env_file_readable.py` exists (catches PR-time regressions, not boot-time) | Boot-time assertion never wired |
| P2-11 | `claude` + node + npm + psql + docker boot smoke-test service | MISSING | No `sibyl-claude-smoke.service` (or similar) under `deploy/systemd-user/`; `git log -S claude_smoke -S "claude.*smoke"` returns no commits | Binary-disappearance failure mode still invisible until next routine fires |
| P2-12 | Postmortem-from-snapshot tooling (`scripts/outage_snapshot.sh`) | MISSING | `scripts/outage_snapshot.sh` does not exist; `git log -S outage_snapshot` returns only `840e7656` (postmortem) and `4979c70f` (unrelated freshness sidecar) | Next outage starts from scratch on snapshot collection |
| P1-13 | Zombie process detector (boot + hourly) | LANDED | `scripts/zombie_check.sh` (added in PR #69 `840e7656`) + `deploy/systemd-user/sibyl-zombie-check.{service,timer}` (added in `7f480c8f` PR-of-record) — OnBootSec=2min + OnUnitActiveSec=1h | Operator one-time enable required (`systemctl --user enable --now`); not in `sync_user_units.sh` autostart list |
| P2-14 | Block paper-trader startup outside `/home/sibyl/sibyl/` | LANDED | All 8 `deploy/systemd-user/sibyl-paper-*.service` files set `WorkingDirectory=/home/sibyl/sibyl` and `ExecStart=/home/sibyl/sibyl/.venv/bin/sibyl ...` (canonical absolute path). The `/opt/sibyl/current/` rogue-binary scenario is structurally blocked because zombie processes can't be reborn under systemd's cgroup with this path. | No explicit ExecStartPre `[ "$PWD" = "/home/sibyl/sibyl" ]` belt-and-suspenders — relies on systemd cgroup enforcement only |

## PARTIAL detail

### P1-7 — Persist kill-switch trigger reason

**What landed.** `bcdc3f76` (PR #71) added `KillSwitch._trigger()` writes to two persistence stores: `audit_trail.log_kill_switch(...)` at `src/sibyl/risk/kill_switch.py:641-654` and `event_bus.publish_kill_switch(reason, value, threshold, equity_at_trigger_cents, peak_equity_cents, positions_open, orders_open, domain, trace_id)` at `kill_switch.py:656-675`. Both are wrapped in defensive try/except so a persistence failure cannot block the trip. `f9e5ff19` (PR #73) then plumbed the kwargs end-to-end through `factory.build_full_trader → create_risk_manager → RiskManager → KillSwitch` (`src/sibyl/cli/factory.py:2100-2125`). Integration test was de-xfailed in `tests/integration/risk/test_kill_switch_recovery.py:92-150` and now passes via spy stores.

**What is missing.** The dashboard never learned to read `sibyl_events`. `/api/portal/halts/active` (`src/sibyl/monitoring/portal_routes.py:2265-2293`) delegates to `list_active_halts` in `src/sibyl/monitoring/decision_support.py:177`, which still reads only `data/kill_switches/{strategy}.halted` files (the "preferred" source per the docstring) and `paper_*_state.json kill_switch.triggered` (the synthesized `auto_halt` fallback). Per the audit plan, gmk has 5 `trip` rows in `sibyl_events` over the last 7d that the panel cannot surface. The xfail at `tests/integration/risk/test_kill_switch_recovery.py:212-215` (`test_trip_writes_halt_file`) is the operative reminder — the halt-file write path was never added either, so `.halted` files don't appear on the auto-trip path that PR #71/#73 cover. Two complementary fixes are needed: (a) `KillSwitch._trigger` should write `data/kill_switches/{domain}.halted`, **or** (b) `decision_support.list_active_halts` should query `sibyl_events` channel=`kill_switch` (last 24h) and emit `HaltContext` rows with the real reason/threshold/value.

## MISSING detail

### P0-3 — `Restart=always` in `ibgateway.service`

The recovery script applies the fix at runtime (`scripts/recover_2026-05-13_outage.sh:48-56`) by `sed`-editing the deployed file on gmk, but `deploy/systemd/ibgateway.service:26` in main is still `Restart=on-failure`. Next deploy-from-scratch (or a `sync_user_units.sh` overwrite) regresses the live unit. **Fix needed:** edit `deploy/systemd/ibgateway.service:26` and ship a one-line commit. (The unit lives under `deploy/systemd/` not `deploy/systemd-user/`, so the file currently in main is what'll be deployed.)

### P1-5 — Backup env split

The postmortem prescribes splitting `/etc/sibyl/env` into `0640 root:sibyl` runtime + `/etc/sibyl/env.backup-only` `0600 root:root` for borg-as-root. No commit exists; no install script writes the split file. **Fix needed:** ship `deploy/scripts/install_env_split.sh` that creates `/etc/sibyl/env.backup-only`, points `sibyl-backup.service` at it, and a pre-commit lint that rejects PRs touching `/etc/sibyl/env` perms.

### P1-6 — Kill-switch re-trip-on-restart loop

The deepest bug — the postmortem dedicated a full paragraph to it. Hypothesis (a/b/c) was filed as a separate ticket per the postmortem, but no code change in `src/sibyl/risk/kill_switch.py`, `scripts/paper_killswitch_daily_reset.py`, or `src/sibyl/execution/live_trader.py` since `840e7656` addresses re-trip. The reset script (`paper_killswitch_daily_reset.py:100-124`) still rebaselines but does not freeze the trader for N minutes — re-trip remains possible on first equity update. **Fix needed:** add a `cooloff_until_ts` field to the checkpoint, refuse trips while inside cooloff, and have the reset script set it to `now() + 5min`.

### P1-8 — Daily IB Gateway restart timer

No file matches `ibgateway-daily-restart.*`. The postmortem prescribed proactive restart 15min before IB's mandatory daily window. **Fix needed:** ship `deploy/systemd-user/ibgateway-daily-restart.{service,timer}` with `OnCalendar=23:45 America/New_York`.

### P2-9 — IBKR connectivity probe auto-restart

`IbkrConnectivityMonitor._compose_alert` (`src/sibyl/monitoring/ibkr_connectivity.py:364-383`) returns a tuple of `(message, severity)` and is consumed only by `notifier.notify` (`ibkr_connectivity.py:352-360`). No code calls `systemctl --user restart ibgateway` on the `green → red` transition. **Fix needed:** extend `_maybe_alert` to invoke `subprocess.run([...], check=False)` when `new == STATE_RED and prev != STATE_RED and stage == "tcp"`, gated by a `--auto-restart` flag or env var to keep the unit-test path clean.

### P2-10 — `sibyl-env-readable.service`

The integration test at `tests/integration/ops/test_env_file_readable.py` catches the PR-time class of failure (perm regression before merge), but there is no boot-time service that re-asserts every `EnvironmentFile=` referenced by `sibyl-*.service` is readable by its target user. **Fix needed:** ship `deploy/systemd-user/sibyl-env-readable.service` as a `Type=oneshot` that runs at boot (`OnBootSec=15s`), iterates units via `systemctl --user show -p EnvironmentFiles`, stats each, and Telegram-alerts on any unreadable.

### P2-11 — Boot-time external-binary smoke test

No service runs `claude -p --output-format text "echo OK"` at boot. Same for `node`, `npm`, `psql`, `docker`. **Fix needed:** `deploy/systemd-user/sibyl-binary-smoke.{service,timer}` running at user-manager startup that hits each binary once and Telegram-alerts on missing/error.

### P2-12 — Postmortem-from-snapshot tooling

The dashboard panel JSONs were collected by hand into `docs/postmortems/2026-05-13-outage/snapshots/` during the 2026-05-13 RCA. A scripted version (`scripts/outage_snapshot.sh`) does not exist. **Fix needed:** ship the script that curls every panel listed in §Visual evidence + the journals named in the timeline, tarred into `/tmp/outage-YYYYMMDDTHHMM.tgz`.

## Cross-reference to integration tests

| Action ID | Test under `tests/integration/` | Status |
|-----------|-------------------------------|--------|
| P0-1 | (none — perm fix is operator-only) | — |
| P0-2 | (none — install fix is operator-only) | — |
| P0-3 | (none — systemd unit edit) | — |
| P0-4 | (none — clearing halts is operator action) | — |
| P1-5 | (none — backup split is operator + install script) | — |
| P1-6 | (none — open bug, no test yet) | — |
| P1-7 | `tests/integration/risk/test_kill_switch_recovery.py` — `test_trip_writes_audit_row` (active), `test_trip_persistence_failures_dont_propagate` (active), `test_late_bound_persistence_via_setters` (active). **Xfail still active**: `test_trip_writes_halt_file` at line 212 (`@pytest.mark.xfail(reason="P1 action item 7 — halt file is only written by some paths")`). NOT a xfail-to-xpass candidate yet — the halt-file write path was not implemented; only the audit + bus persistence was. The xfail is genuinely waiting on a code change that hasn't shipped. |
| P1-8 | (none — could add a `tests/integration/ops/test_ibgateway_restart_timer.py` parsing the timer's `OnCalendar=`) | — |
| P2-9 | `tests/integration/broker/test_ibkr_probe_states.py` exists (covers state transitions) but does NOT assert any side-effect on `systemctl restart`. Could be extended with a spy-subprocess. | — |
| P2-10 | `tests/integration/ops/test_env_file_readable.py` exists (catches PR-time regressions). The boot-time mirror is what's missing. | — |
| P2-11 | (none — could add `tests/integration/ops/test_external_binary_resolution.py`) | — |
| P2-12 | (none — script-existence check is trivial) | — |
| P1-13 | (none — could add `tests/integration/ops/test_zombie_detector.py` invoking the bash script with a fake `ps` fixture) | — |
| P2-14 | `tests/integration/test_deployment_configs.py` includes parametrized service checks. WorkingDirectory enforcement is implicitly tested by systemd at runtime; no Python-level test pins the canonical absolute-path ExecStart. | — |

### Settlement / heartbeat / endpoint tests (not action-items but shipped with the postmortem PR)

| File | Covers postmortem Component | Notes |
|------|------------------------------|-------|
| `tests/integration/dashboard/test_endpoint_smoke.py` | "panel that doesn't 200" regression | Catches §Visual evidence-style mismatches |
| `tests/integration/data/test_heartbeat_writer_coverage.py` | §Component 5 — every `_DATA_SOURCES` entry has a writer | Now joined by `test_last_check_sidecar.py` (PR #82 `5b023c67`) which decouples ingest-verification from data freshness |
| `tests/integration/settlement/test_settlement_stream_health.py` | "0 events in 24h" silent failure | Per `840e7656` description |

## Verdict roll-up

- **LANDED (8):** P0-1, P0-2, P0-4, P1-13, P2-14 fully wired; plus the write-path half of P1-7 via `bcdc3f76`/`f9e5ff19`/`e74e11d3` is verifiably running on gmk (5 `trip` rows in the last 7d).
- **PARTIAL (1):** P1-7 — write path live, read path stale.
- **MISSING (5):** P0-3 (deploy tree not updated), P1-5, P1-6, P1-8, and all four P2 ops items 9/10/11/12 minus 14 — that's 5 distinct unaddressed action items.
- **SUPERSEDED (0):** None.

The unfixed cluster falls into two categories: (1) **systemd unit/deploy-tree changes** (P0-3, P1-8, P2-9, P2-10, P2-11) — all small, each ~10-line commits; (2) **deeper engineering** (P1-5 env split needs an install script + backup re-wire; P1-6 re-trip loop needs a cooloff field on the kill switch state + reset-script update; P1-7 read-path needs either a halt-file writer in `_trigger` or a `sibyl_events` consumer in `decision_support`). Category 1 should ship today; category 2 deserves its own PR each with a focused integration test.
