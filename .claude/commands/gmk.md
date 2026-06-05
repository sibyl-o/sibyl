Surgical deploy to gmk (NucBox) with the stale-daemon gotcha baked in.

Usage: /gmk [--full] [--restart <unit-glob>] [--dry-run]

`/deploy` is the full bootstrap; `/deploy-check` is read-only status. This is the
in-between: push → gmk pull → conditional migrate → restart ONLY what changed, so
the fleet's ADR-004 soak isn't bounced needlessly.

## Steps

1. **Confirm the branch is pushed** (gmk pulls from origin; un-pushed commits
   won't arrive):
   ```bash
   git status -sb && git log origin/main..HEAD --oneline
   ```
   On gmk, `sibyl` the bare alias means `cd ~/sibyl && git status` — emit the
   absolute venv path `/home/sibyl/sibyl/.venv/bin/sibyl` for gmk-shell commands.

2. **Pull on gmk** (plain `git pull`; back up any uncommitted gmk work FIRST —
   the shared checkout is sometimes dirty / lags main):
   ```bash
   ssh gmk 'cd ~/sibyl && git stash list && git pull --ff-only'
   ```

3. **Migrate only if migrations changed** (new code must not meet old schema):
   ```bash
   git diff --name-only origin/main..HEAD | grep -q '^migrations/' && \
     ssh gmk 'cd ~/sibyl/migrations && ~/.local/bin/uv run alembic upgrade heads' || echo "no migrations"
   ```

4. **Restart stale daemons** — REQUIRED after a bare pull (persistent daemons
   import `sibyl` once at startup and otherwise keep running old code):
   - Targeted: `ssh gmk 'systemctl --user restart <unit-glob>'` (e.g.
     `sibyl-paper-equities.service`, or `sibyl-dashboard.service` for
     portal/PAGES changes — it never auto-reloads).
   - Or the soak-safe sweep: `ssh gmk 'cd ~/sibyl && bash scripts/restart_stale_daemons.sh'`.
   - `--full`: run `scripts/deploy-local.sh --full` ON gmk (smoke → migrate →
     cascade-restart all `sibyl-*` user units). Use for a broad code change.

5. **Verify LIVE state** (not the repo's idea of it): `ssh gmk 'systemctl --user status <unit> --no-pager | head'`
   and confirm the unit's mtime / git log moved.

## Notes

- System-scope units (not user-scope) need `sudo cp` + `sudo systemctl daemon-reload`;
  `scripts/sync_user_units.sh` only handles user-scope.
- `--dry-run`: print every ssh command without executing.
- Don't retry IBKR paper logins >3–4× (locks the live parent).
