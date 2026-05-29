# Rollback runbook

**When to use this:** a deploy landed on gmk and something downstream is broken (trader crashes, dashboard 503s, paper-trader latency spike, integration tests start failing). This document covers the full rollback path, not just the trader binary.

**Prerequisite reading:** [`deploy/README.md`](../../deploy/README.md), [postmortem 2026-05-13](../postmortems/2026-05-13-multi-domain-outage.md).

## Decision tree

```
                ┌──────────────────────────┐
                │ Something is broken      │
                │ post-deploy              │
                └──────────┬───────────────┘
                           ↓
                ┌──────────────────────────┐
                │ Is it sibyl-trader.svc   │
                │ ONLY? (system binary)    │
                └──────────┬───────────────┘
                  yes ←  ↙ ↘  → no
                       ↙     ↘
            ┌─────────┐       ┌──────────────────┐
            │ Use     │       │ Did the change   │
            │ default │       │ touch shared lib │
            │ mode    │       │ / schema / model?│
            └─────────┘       └────────┬─────────┘
                                 yes ↙ ↘ no
                                    ↓    ↓
                          ┌────────────┐ ┌─────────┐
                          │ See        │ │ Use     │
                          │ "Schema or │ │ --full  │
                          │ model      │ │ mode    │
                          │ rollback"  │ └─────────┘
                          │ section    │
                          └────────────┘
```

> **DEP-1/DEP-12 (audit 2026-05-29): the live host has NO release dirs.**
> Production runs from `/home/sibyl/sibyl` via `git pull`, so rollback is by
> **git revision**, not by swapping the (dormant) `/opt/sibyl/current`
> symlink. The `deploy/rollback.sh` script below only applies to the legacy
> `/opt` pipeline and is kept for reference.

## Live rollback (git revision — use this)

Fast path. Used 90% of the time.

```bash
ssh gmk
cd /home/sibyl/sibyl
git log --oneline -10                       # find the last-good <sha>
# If the bad deploy ran a migration, downgrade FIRST (see "Schema rollback").
git reset --hard <sha>                       # or: git revert <bad-sha> for a forward fix
./scripts/deploy-local.sh                    # smoke → migrate → restart crypto + dashboard
# or, if the change touched shared code / schema affecting many units:
./scripts/deploy-local.sh --full             # cascade-restart all sibyl-* user units
```

After: verify on the dashboard `https://sibyl.oldham.io/cicd` that the system tile shows `gmk active`.

## Legacy /opt pipeline rollback (dormant)

Only if the `/opt/sibyl` release-dir pipeline is ever reactivated:

```bash
ssh gmk
sudo /opt/sibyl/current/deploy/rollback.sh          # interactive
sudo /opt/sibyl/current/deploy/rollback.sh -y        # non-interactive (DEP-7)
sudo /opt/sibyl/current/deploy/rollback.sh --full    # cascade restart
```

The script auto-discovers user-scope units matching:

- `sibyl-paper-*.service` (NFL, MLB, NHL, crypto, equities, etc.)
- `sibyl-dx-*.service` (live + paper + deribit + edge-scanner)
- `sibyl-festina-*.service` (ic-alert, scoring, etc.)
- `sibyl-copy-trader.service`
- `sibyl-equities-paper.service` + `sibyl-equities-v8c-paper.service`

So newly-added units in those patterns are picked up without editing the script.

Exit codes:
- `0` — all units active
- `1` — sibyl-trader.service failed to restart (rollback aborted before --full cascade)
- `2` — sibyl-trader active, but one or more user-scope units failed (operator must triage individually)

## Schema rollback (alembic-bound deploys)

⚠️ Code rollback **does not undo alembic migrations**. A code rollback past a migration mis-parses new columns (often as 500s, sometimes as silent data corruption).

If the deploy you're rolling back included a migration:

```bash
# Find the migration that landed with the deploy
cd /home/sibyl/sibyl
git log --oneline alembic/versions/ | head -5

# Identify the alembic revision BEFORE the bad migration
git show <bad-deploy-sha>:alembic/versions/<bad-migration>.py | grep "down_revision = "

# Downgrade to that revision FIRST, then roll back the code
(cd migrations && uv run --project .. alembic downgrade <previous-revision>)

# Now safe to roll back the code (live path)
git reset --hard <last-good-sha>
SIBYL_DEPLOY_SKIP_MIGRATE=1 ./scripts/deploy-local.sh --full   # migration already handled above
```

If the migration has no `downgrade()` body (irreversible — large data movements, drop-column with data loss), the rollback path is restore-from-borg-backup rather than alembic downgrade. See [`restore_from_borg.md`](restore_from_borg.md).

## Model rollback

If the bad deploy auto-promoted a model to production via the model registry:

```bash
# Find the previous canonical registry state
git log --oneline models/registry.json | head -5

# Restore the registry.json to the previous commit
git checkout <previous-sha> -- models/registry.json

# Restart whoever reads it
sudo -u sibyl systemctl --user restart sibyl-paper-equities.service \
                                       sibyl-paper-crypto.service \
                                       sibyl-festina-execute.service
```

(`registry.json` is the source of truth; the model files in `models/equities_v*/` are NOT deleted on a rollback. The previous version files stay on disk and the registry pointer flips back.)

## Verify after rollback

```bash
# All units active?
sudo -u sibyl systemctl --user list-units --failed 'sibyl-*'   # empty list

# Dashboard happy?
curl -sS https://sibyl.oldham.io/health/freshness | jq .       # 200 / "ok"

# Post-boot-sanity still green?
sudo -u sibyl systemctl --user start sibyl-post-boot-sanity.service
jq .overall /home/sibyl/sibyl/data/post_boot_sanity.json       # "PASS"

# Active trader logging?
journalctl -u sibyl-trader.service -n 20 --no-pager
```

If any of those reports degraded state, restore-from-borg is the next escalation. See `restore_from_borg.md`.

## Common gotchas

- **Restoring an old release whose `.venv` is stale**: releases come with their own pinned `.venv` — but if a Dependabot bump in the last 24h required a new wheel, the old release's `.venv` is missing it. Fix: re-run `uv sync --extra prod` inside the rolled-back release dir before restarting.
- **Restart=always means clean shutdown looks like a restart**: `sudo systemctl stop sibyl-trader.service` is correct; `sudo kill -9 <pid>` triggers a respawn loop. Always use systemctl.
- **--full mode + ProtectHome=yes**: if any unit silently broke with `ProtectHome=yes` (per CLAUDE.md), the cascade restart will report it as `failed`. Triage with `journalctl --user -u <unit>`.
