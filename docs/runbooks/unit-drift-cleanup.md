# Unit-scope drift cleanup runbook

**When to use:** the Tier-2 unit-drift gate (`scripts/check_unit_drift.sh`, see `data/unit_drift.json`) reports `orphan_installed > 0`, OR `scripts/audit_unit_drift.py` reports `double_fire > 0`.

**Why this matters:** the 2026-05-21 audit found 30 sibyl services running at BOTH user-scope AND system-scope on gmk simultaneously — literally TWO COPIES of each paper trader, ingest job, dashboard. Resource doubling, possible state conflicts on shared JSON files, mysterious latency. Single-scope canonicalization is the fix.

## Step 1 — Generate the categorization

```bash
ssh gmk
python3 /home/sibyl/sibyl/scripts/audit_unit_drift.py
jq '.summary' /home/sibyl/sibyl/data/unit_scope_audit.json
```

Five buckets:

| Bucket | Meaning | Action |
|---|---|---|
| `double_fire` | BOTH scopes enabled | **OPERATOR TRIAGE** (this runbook) |
| `canonicalize_user` | only user-scope enabled; system has unused file | Move user-scope file to repo `deploy/systemd-user/`; remove system-scope file |
| `user_only_orphan` | user-scope enabled, no system file | Move to repo `deploy/systemd-user/` (just commit a copy) |
| `safe_remove` | user disabled, system canonical | `rm ~/.config/systemd/user/<name>` then `systemctl --user daemon-reload` |
| `both_disabled` | neither enabled | Same as `safe_remove` — drop user copy |

## Step 2 — Resolve `safe_remove` + `both_disabled` (auto-scriptable)

These are unambiguous — the user-scope file is leftover from a prior refactor and the system-scope version is now canonical (or neither is enabled). Bulk-remove:

```bash
ssh gmk
jq -r '.buckets.safe_remove[].name, .buckets.both_disabled[].name' \
  /home/sibyl/sibyl/data/unit_scope_audit.json \
  | while read -r name; do
      sudo -u sibyl rm -f "/home/sibyl/.config/systemd/user/$name"
    done
systemctl --user daemon-reload
```

Re-run `audit_unit_drift.py` to confirm both buckets are now 0.

## Step 3 — Resolve `canonicalize_user` + `user_only_orphan` (operator decision)

These are units that LIVE at user-scope and should be tracked in the repo at `deploy/systemd-user/` so the unit-drift gate goes green.

For each unit:

```bash
ssh gmk
NAME=sibyl-paper-copy-trader.service   # example
diff -u "/home/sibyl/.config/systemd/user/$NAME" \
        "/home/sibyl/sibyl/deploy/systemd-user/$NAME" 2>/dev/null \
    || echo "(repo file missing)"
# If the unit on gmk is what you want kept, copy it into the repo:
cp "/home/sibyl/.config/systemd/user/$NAME" \
   "/home/sibyl/sibyl/deploy/systemd-user/$NAME"
# Then commit + push from a dev machine.
```

After committing, the next `sync_user_units.sh` run reconciles and the drift gate clears.

## Step 4 — Resolve `double_fire` (this is the tricky one)

These services are running TWICE on gmk. Before disabling either, verify which scope actually OWNS the state files / sockets / cron-effects you depend on.

Per-unit triage script:

```bash
NAME=sibyl-paper-econ-mm.service
echo "=== user-scope ==="
systemctl --user status "$NAME" --no-pager | head -10
journalctl --user -u "$NAME" --since "1 hour ago" | tail -5

echo "=== system-scope ==="
systemctl status "$NAME" --no-pager | head -10
journalctl -u "$NAME" --since "1 hour ago" | tail -5
```

Decide which to keep:

- **If user-scope is the working one** (e.g. it's been writing to `data/paper_*_state.json` for weeks, the system-scope hasn't logged useful work):

  ```bash
  # Disable the system-scope copy
  sudo systemctl stop "$NAME"
  sudo systemctl disable "$NAME"
  ```

  Then follow Step 3 to canonicalize the user-scope file in repo.

- **If system-scope is the working one**:

  ```bash
  sudo -u sibyl systemctl --user stop "$NAME"
  sudo -u sibyl systemctl --user disable "$NAME"
  rm "/home/sibyl/.config/systemd/user/$NAME"
  sudo -u sibyl systemctl --user daemon-reload
  ```

- **If you can't tell**: read the unit's `ExecStart=` in both copies. They're either identical (so picking either is fine — recommend system-scope for the cleaner deploy.conf SoT) OR they differ (which side has the recent edits in `deploy/systemd/`?).

⚠️ For paper traders specifically: stopping the wrong one mid-day may close open positions. Schedule outside market hours OR confirm the unit's state file is being written by the side you're keeping before stopping the other.

## Step 5 — Verify everything

```bash
python3 /home/sibyl/sibyl/scripts/audit_unit_drift.py
bash /home/sibyl/sibyl/scripts/check_unit_drift.sh
jq '.drift_count' /home/sibyl/sibyl/data/unit_drift.json   # should be 0
jq '.summary' /home/sibyl/sibyl/data/unit_scope_audit.json  # only legitimate buckets non-zero
```

The `/cicd` dashboard's RUNNER POOL tile + the post-boot-sanity oneshot will reflect the cleaner state on the next refresh.
