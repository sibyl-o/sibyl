# Patches awaiting operator apply

GitHub Apps without the `workflows` permission can't push changes to
`.github/workflows/*.yml`. When the v1.0 GA companion plan
(`/root/.claude/plans/here-is-a-draft-zesty-sparrow.md`) shipped
workflow changes via Claude Code on the web, those changes were
serialized to patches in this directory for the operator to apply
manually.

## How to apply

```bash
# From the repo root, with a clean working tree:
git apply docs/patches/<patch>.patch

# Stage + commit + push (these need workflows permission, which the
# operator has but a GitHub App doesn't).
git add .github/workflows/
git commit -m "ci: apply <patch> from companion v1.0 GA work"
git push
```

## Patch inventory

### `ci-workflows-A1-A11-A12.patch`

Workflow changes from the v1.0 GA companion plan:

- **A1b/c** (`ci.yml`): the `integration:` job's `uv sync` now installs
  `--extra crypto-ml` (provides lightgbm) so
  `test_equities_v5b_pipeline.py` can re-enable. Cache key bumped from
  `venv-…-dev-dashboard-db-*` to `venv-…-dev-dashboard-db-ml-*` to avoid
  restoring a pre-A1b cache without lightgbm. `--ignore=` lines for
  `test_equities_v5b_pipeline.py` and `test_deployment_configs.py`
  removed (v6→v7 assertion drift fixed in the latter).
- **A11 H2** (`ci.yml`): the `test:` (unit, sharded) and `integration:`
  jobs run two passes — `-m 'not serial'` under `-n 2` xdist, then
  `-m 'serial' -n 0` single-worker. Exit-code 5 (no serial tests in a
  shard) is tolerated.
- **A12** (`test.yml`): new lint step
  `Alembic destructive-migration lint (A12)` running
  `scripts/check_migration_safety.py`. Refuses
  `op.drop_table`/`drop_column`/`drop_index`/`drop_constraint` and
  `alter_column(nullable=False)` without a `# SAFETY: ...`
  justification within 5 lines above the call. Also detects multi-head
  alembic chains (PR #158 regression class).

All other changes from the companion plan landed in their respective
batch commits (`a8e277b`, `0a992d0`, `09a0282`) — they don't touch
`.github/workflows/` and pushed cleanly.
