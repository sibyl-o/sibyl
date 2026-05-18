# Generic outage recovery

Use this when the dashboard is dark, a paper trader is wedged, a halt won't
clear, or the morning routine reports `flags: TIMER_FAILS` / `ENV_PERMS_DRIFT`
/ `STALE_ARTIFACTS`. The 2026-05-13 multi-domain outage script
(`scripts/recover_2026-05-13_outage.sh`) is the worked example referenced
at the end; sections here generalize each fix into a triage step.

> **Before you start.** Run on gmk as `sibyl`. All steps are read-only
> until the explicit `FIX` callouts. Never `--no-verify` a commit during a
> live outage. Never push to a branch other than `main` unless you know
> exactly why.

---

## 1. Triage — what's actually broken?

```bash
# What systemd thinks is wrong
systemctl --failed                                # system-scope
systemctl --user --failed                         # user-scope (paper traders, runners, dashboard)

# Recent errors across the user pipeline
journalctl --user --since '-1 hour' --priority=err --no-pager

# Recent errors across system services (Docker, postgres, IB Gateway)
sudo journalctl --since '-1 hour' --priority=err --no-pager

# Is the dashboard alive at all?
curl -fsS http://127.0.0.1:8271/health && echo OK
curl -fsS https://sibyl.oldham.io/health && echo OK   # external probe (A2)
```

If `systemctl --user --failed` is empty AND `/health` returns 200, the
problem is probably data freshness or model staleness, not infra. Jump
to §6 (stale heartbeats).

---

## 2. Env-perms check (catches PR #65-class drift)

The single most common silent failure: `/etc/sibyl/env` perms drift to
`0600` and every user-scope unit fails `EnvironmentFile: Permission
denied` before `ExecStart` fires.

```bash
# Manual one-shot check
sudo bash /home/sibyl/sibyl/scripts/check_env_files_readable.sh

# What the timer-driven check is seeing
systemctl --user status sibyl-env-readable.service
journalctl --user -u sibyl-env-readable.service --since '-1 day' --no-pager
```

**FIX** (if perms drifted):

```bash
sudo chown root:sibyl /etc/sibyl/env
sudo chmod 0640 /etc/sibyl/env
sudo systemctl --user start sibyl-env-readable.service   # re-verify
```

Then re-trigger failed units (§5).

---

## 3. Service state audit

Cross-reference `docs/runbooks/gmk-resilience.md` for the per-service
inventory (what should be running, what each unit does). For an outage in
the middle of a domain (e.g. "crypto paper trader is dead but the rest
are fine"), use:

```bash
# Detailed status for one unit
systemctl --user status sibyl-paper-crypto.service --no-pager -l

# Last 200 log lines for that unit
journalctl --user -u sibyl-paper-crypto.service -n 200 --no-pager
```

Common patterns:

- **`Result: watchdog`** — the unit's watchdog timer expired (no `sd_notify`
  heartbeat in time). Either the process is hung on I/O or the watchdog
  interval needs raising. Restart the unit; if it recurs within 24h,
  investigate the I/O path.
- **`Active: failed (Result: exit-code)`** with exit code 1: ordinary
  Python exception; read the traceback in the journal.
- **`Active: activating (auto-restart)`** in a loop: crash-loop. Stop the
  unit (`systemctl --user stop`), fix the underlying issue, then start.

---

## 4. Paper-trader halt clear

If a kill switch tripped (drawdown breach, reconciliation escalation, or
operator-triggered halt), the trader will sit halted until the halt is
cleared. The halt state is in `data/kill_switches/<strategy>.halted` AND
mirrored to PostgreSQL (audit R-P0-1).

```bash
# Read API key from env
source /etc/sibyl/env
KEY="$SIBYL_API_KEY"
DASH="http://127.0.0.1:8271"

# List active halts with reasons
curl -fsS -H "X-API-Key: $KEY" "$DASH/api/portal/halts/active" | jq

# Clear one halt (REASON is logged into audit trail — be specific)
STRATEGY="Crypto"
REASON="operator_cleared_after_2026-05-XX_investigation"
curl -fsS -X POST -H "X-API-Key: $KEY" \
    "$DASH/api/portal/clear-killswitch?reason=$REASON&strategy=$STRATEGY"
```

**Do not clear without a reason.** The reason string lands in the audit
trail and is referenced from the postmortem.

---

## 5. Restart failed units

```bash
# Reset failed state on every failed user unit (timer fires will retry)
mapfile -t FAILED < <(systemctl --user --failed --no-legend --plain | awk '{print $1}')
for unit in "${FAILED[@]}"; do
    systemctl --user reset-failed "$unit"
done

# Hard restart specific paper traders
systemctl --user restart 'sibyl-paper-*'   # all paper traders
systemctl --user restart sibyl-dashboard   # if dashboard wedged

# Verify
systemctl --user --failed
```

---

## 6. IBKR + IB Gateway

IB Gateway is the slowest moving piece. Three patterns of failure:

1. **Process dead** — `systemctl --user status ibgateway` shows inactive.
2. **Process alive, port unbound** — `ss -tlnp | grep :4002` returns
   nothing.
3. **Process alive, port bound, no orders flowing** — `journalctl --user
   -u ibgateway` shows `Connection state changed to: NOT_CONNECTED`.

```bash
systemctl --user status ibgateway.service --no-pager -l
ss -tlnp | grep :4002         # paper port
ss -tlnp | grep :4001         # live port

# Restart (regular case)
systemctl --user restart ibgateway.service

# Emergency: kill + restart (Gateway sometimes wedges its Java)
systemctl --user kill -s SIGKILL ibgateway.service
systemctl --user start ibgateway.service

# Wait for port bind (up to 60s)
for i in $(seq 1 60); do
    ss -tlnp 2>/dev/null | grep -q ":4002 " && { echo "bound after ${i}s"; break; }
    sleep 1
done
```

**Caveats from MEMORY.md (worth re-reading before touching):**

- Paper-account password ≠ live password. Wrong env → live auth backend → up to 3 failures → login lockout on the live parent account.
- Use `gatewaystart.sh`, not `twsstart.sh`.
- Pass `-inline` for systemd.

PR #136's pre-restart timer covers the regular case automatically; the
above is for emergencies.

---

## 7. Stale heartbeat triage

Components emit heartbeats to the `heartbeat` table; the dead-man's
switch (audit R-P0-1) trips if a component stops reporting.

```bash
source /etc/sibyl/env
psql -c "
    SELECT component, last_seen, NOW() - last_seen AS stale_for
    FROM heartbeat
    WHERE last_seen < NOW() - INTERVAL '15 min'
    ORDER BY last_seen ASC
"
```

For each stale component:

- `paper_trader_<domain>` → `systemctl --user restart sibyl-paper-<domain>`
- `dx_engine` → `systemctl --user restart sibyl-dx-engine`
- `online_learning` → `systemctl --user restart sibyl-online-learning`
- `ingest_<domain>` → next timer fire will refresh; if no recovery in 1
  cycle, manually `systemctl --user start sibyl-ingest-<domain>`

---

## 8. Reconciliation drift

If `psql -c "SELECT * FROM lessons WHERE kind LIKE 'reconciliation_%'
ORDER BY ts DESC LIMIT 5"` shows recent failures, or a
`reconciliation_escalation` halt is present:

```bash
# Read the last 5 daily reconcile reports
ls -la data/reconciliation/equities_alpaca/ | tail -10
cat data/reconciliation/equities_alpaca/$(date -u +%F).json | jq

# Compare ledger to broker
sibyl positions reconcile --target equities_alpaca --dry-run

# Force-fix (small quantity only — guarded by reconciliation_auto_fix_max_qty)
sibyl positions reconcile --target equities_alpaca --auto-fix
```

Don't clear a `reconciliation_escalation` halt without manual verification
that the ledger now matches the broker. See A3 in the v1.0 GA plan.

---

## 9. After the dust settles

1. **Capture lessons.** Use `_lib_lessons.sh` patterns to write a row:
   `psql -c "INSERT INTO lessons (kind, summary, detail, domain, ts)
   VALUES ('outage_recovery', '2026-05-XX recovery', '...', 'meta', NOW())"`
2. **If it's a new failure class**, write a postmortem
   (`docs/postmortems/2026-05-XX-<topic>.md`) following the May 13 template.
3. **If it's a known class**, append a one-liner to this runbook.

---

## Worked example — 2026-05-13 multi-domain outage

`scripts/recover_2026-05-13_outage.sh` walks 6 fixes:

1. Restore `/etc/sibyl/env` to `0640 root:sibyl` — §2 above.
2. Patch `ibgateway.service` Restart= directive — one-time fix.
3. Restart IB Gateway, wait for :4002 bind — §6 above.
4. Reinstall `claude` CLI if missing — environment recovery.
5. `daemon-reload` + reset failed user units — §5 above.
6. Clear 4 stuck paper-trader halts (Economics, Crypto, NHL, MLB) — §4 above.

Reading order: postmortem
(`docs/postmortems/2026-05-13-multi-domain-outage.md`) → script →
this runbook.

---

## Related

- `docs/postmortems/2026-05-13-multi-domain-outage.md`
- `docs/runbooks/gmk-resilience.md`
- `docs/runbooks/restore-from-backup.md`
- `docs/SECRETS.md`
- `scripts/check_env_files_readable.sh`
- `scripts/recover_2026-05-13_outage.sh` (the worked example)
