# Migrations

Alembic root for Sibyl's PostgreSQL schema. Sibyl uses raw `psycopg2` (no SQLAlchemy ORM), so every migration is a hand-written `op.execute()` SQL script with explicit `upgrade()` / `downgrade()`. Linear revision chain `001 → 074` (72 revision files, numbers 066 and 068 unused, one head, 2026-10-03; the component table below catalogs `001`-`036` only, and each later revision documents itself in its module docstring); each table this catalog defines is the system-of-record for the registries, ledgers, Festina runs, chat-approval queue, and learning-loop substrate that the application reads through `src/sibyl/db.py`.

## Running migrations

```bash
uv run alembic -c migrations/alembic.ini upgrade head        # apply all pending
uv run alembic -c migrations/alembic.ini current             # show current revision
uv run alembic -c migrations/alembic.ini history             # list all migrations
uv run alembic -c migrations/alembic.ini downgrade -1        # roll back one step
uv run alembic -c migrations/alembic.ini upgrade head --sql  # offline — emit SQL to stdout, no connection
uv run alembic -c migrations/alembic.ini revision -m "desc"  # scaffold a new migration
```

The `sibyl db migrate` CLI wraps `upgrade head`; `sibyl db status` prints the configured connection + current revision.

## How it connects

```
                    env.py :: _get_url()  (first match wins)
                              │
        1. $DATABASE_URL ─────┤   operator override, highest priority
                              │
        2. SibylDatabaseConfig.from_env().to_url()
           (only if any DB_HOST/DB_PORT/DB_NAME/DB_USER is set)
                              │   ← same .env path the app reads, UNIFIES alembic + app
                              │
        3. alembic.ini sqlalchemy.url  (postgresql://sibyl:sibyl@localhost:5432/sibyl)
                              │
                              ▼
              alembic versions/*.py  (op.execute raw SQL)
                              │
                              ▼
                  PostgreSQL (TimescaleDB pg16)
                              │
                              ▼
        scripts/migrate_json_to_pg.py  (one-time JSON → PG backfill into 003 tables)
```

`env.py` sets `target_metadata = None` (no ORM autogenerate) and uses `pool.NullPool`. Migration `file_template = %(rev)s_%(slug)s` produces the `NNN_slug.py` naming in `versions/`.

## Component table

| File / Module | Purpose |
|---------------|---------|
| `alembic.ini` | Alembic config: `script_location = .`, `file_template`, default `sqlalchemy.url`, logging. Run with `-c migrations/alembic.ini`. |
| `env.py` | Environment driver. `_get_url()` resolves DB URL ($DATABASE_URL → `SibylDatabaseConfig.from_env()` → ini default); offline/online runners; ORM-free (`target_metadata = None`). |
| `script.py.mako` | Template for new revisions — emits `op`-based `upgrade()` / `downgrade()` stubs with typed `revision`/`down_revision` identifiers. |
| `versions/001_initial_schema.py` | Initial MLB + NHL tables (all `CREATE TABLE IF NOT EXISTS`, safe over a `schema.sql`-seeded DB). |
| `versions/002_add_audit_indexes.py` | Audit indexes for standings / rosters / skater lookups. |
| `versions/003_registries_and_state.py` | Core system tables: model & research registries, paper-trading state, allocation state, `sibyl_events` event bus. Target of the JSON→PG backfill. |
| `versions/004_festina_runs.py`–`007_festina_source_stats.py` | Festina (ADR-002): runs table, shadow recommendation ledger, composite-level IC stats, per-source quarterly autofit stats. |
| `versions/017_festina_source_stats_horizon.py` | Widen `festina_source_stats` PK from `(source)` to `(source, horizon_days)` (adds `horizon_days INT DEFAULT 90`) so a 30d partial-IC snapshot can coexist with the authoritative 90d row during cold-start. |
| `versions/022_festina_shadow_pnl.py` | Festina shadow P&L tracker: `festina_shadow_pnl` joins shadow verdicts/composite scores to realized dollar returns, one row per `(run_id, ticker, cohort, horizon_days)` (FK → `festina_runs`), separating composite vs `equities_v7_baseline` cohorts. |
| `versions/008_research_queue.py` | Ticket-driven idle-compute research loop queue. |
| `versions/009_chat_actions.py`, `010_chat_actions_notify.py` | Telegram approval/halt/gate/promote action queue + PG `LISTEN/NOTIFY` cross-process fan-out. |
| `versions/011_lessons.py`, `023_caused_by_fks.py`, `025_playbooks.py` | Learning-loop substrate: cross-side lessons store, `caused_by` FKs linking lessons ↔ research_queue, distilled procedural playbooks. |
| `versions/012_nhl_edge_tracking.py` | NHL EDGE puck/skater tracking tables (alpha-discovery wedge). |
| `versions/013_instrument_upgrade.py` | Instrument upgrade — Phase 0 of futures expansion (ADR-003). |
| `versions/014_positions_ledger.py`, `029_positions_ledger_mark.py` | Unified positions ledger + later `mark_cents` MTM column (ADR-013 / dashboard audit C1). |
| `versions/015_trades_with_attribution.py` | Centralized trades table with per-trade attribution. |
| `versions/016…`, `030…` (broker CHECK widen) | Add `ibkr` / `public` to the `positions_ledger.broker` CHECK constraint. |
| `versions/018_model_revalidations.py` | Model revalidation verdicts (Stream 7b). |
| `versions/019_dispatch_tasks.py` | PG-backed multi-agent dispatch task fan-out queue (SKIP LOCKED). |
| `versions/020_anomaly_dedup.py` | Dedup + rate-window state for `AnomalyToTicketSubscriber`. |
| `versions/021_chat_actions_alert_kind.py`, `036_chat_actions_pr_kind.py` | Widen `chat_actions.kind` CHECK (add `ALERT`, then `PR`) via drop+recreate as a strict superset. |
| `versions/024_device_tokens.py` | Standalone `device_tokens` table for the sibyl-iOS APNs push subsystem — registered via `POST /api/portal/devices`, one row per token, marked inactive on APNs 410 (Unregistered). |
| `versions/026_research_queue_kinds.py`, `027_…reclaim_index.py`, `033_research_priority_5.py` | Research-queue CHECK realign with `VALID_KINDS`, stale-claim reclaim partial index, priority-5 backlog tier. |
| `versions/028_paper_ledger_events.py` | Append-only paper-trading ledger event log (ADR-013 phase 2, shadow). |
| `versions/031_model_registry_status_check.py`, `032_model_registry_tags.py` | Widen `model_registry.status` CHECK to `VALID_STATUSES`; add `tags` column (ADR-011 Phase 1). |
| `versions/034_broker_balances.py`, `035_portfolio_nav_history.py` | `broker_balances` (account cash) + `portfolio_nav_history` (unified NAV equity curve). |
| `scripts/migrate_json_to_pg.py` | **Companion (not under `migrations/`).** One-time JSON-file → PG backfill into the 003 tables. Flags: `--dry-run`, `--verify` (compare row counts), `--reverse` (export PG → JSON), `--models-dir`/`--research-dir`/`--data-dir`. |

## Conventions / gotchas

- **DB URL unification (`env.py`).** Resolution order is `$DATABASE_URL` → `SibylDatabaseConfig.from_env().to_url()` (only when at least one of `DB_HOST`/`DB_PORT`/`DB_NAME`/`DB_USER` is set) → the `alembic.ini` default. This stops alembic silently migrating port 5432 while the app talks to a different `.env` port. Env discovery is best-effort — an import failure falls through to the ini default, never hard-fails the command.
- **Raw SQL, no autogenerate.** `target_metadata = None`. Do not rely on `alembic revision --autogenerate`; write `op.execute("""...""")` by hand.
- **Idempotency.** New-object DDL uses `IF NOT EXISTS` / `DROP ... IF EXISTS` so migrations are safe over a `schema.sql`-seeded database.
- **CHECK-widening pattern.** Adding an enum value (e.g. `036` adding `'PR'`) drops + recreates the CHECK as a strict superset in one transaction; `downgrade()` **refuses to run while rows hold the new value** (`RAISE EXCEPTION`) to avoid silent data loss. Mirror this for any future kind/status widening.
- **Duplicate-035 footnote.** `036`'s docstring records a parallel-PR collision: `035_portfolio_nav_history` and the original `035` both chained off `034`. The chat-actions one was renumbered to `036` to linearize; on gmk the nav-history `035` had claimed the slot first. Keep the chain linear.
- **Money is cents.** All monetary columns are integer cents (`*_cents`), never floats — consistent with the rest of Sibyl.
- **Backend selection.** `SIBYL_REGISTRY_BACKEND=pg` makes PG the system-of-record for the 003 registries (gmk prod default per ADR-011); otherwise the app reads flat JSON. The schema itself is migrated regardless.

## See also

- CLAUDE.md → **Database Notes** (Docker `sibyl-db-1` / TimescaleDB pg16, system tables, `sibyl_events` NOTIFY trigger, ADR-011 PG cutover) and the **Module Map** row for `src/sibyl/db.py`.
- `docs/KEY_CLASSES.md` — `SibylDatabase` / `SibylDatabaseConfig`, repositories backed by these tables (`FestinaRunRepository`, `ChatActions`, `ResearchQueue`, `LessonsStore`, `PlaybookStore`, positions ledger).
- `docs/runbooks/adr011-registry-pg-cutover.md` — registry → PG cutover runbook.
