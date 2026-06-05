# Auditing

Runnable health-audit framework: a registry of independent checks that probe live config, data, systemd, runtime, and flywheel surfaces for the silent-failure modes that code review can't catch (config drift, shell-script aborts, swallowed `except Exception`, stale timers, stale leaderboards). Runs as a oneshot CLI, emits a JSON report, and persists findings to the cross-side `lessons` store. Entry point: `sibyl audit pipeline` / `sibyl audit dashboard`.

## Architecture

Each check is a pure function `() -> Finding | list[Finding]` registered via the `@register_check(surface, check_id, ...)` decorator into a module-level registry. Importing `sibyl.auditing.checks` side-effects-registers every check (the submodule imports trigger the decorators). `AuditRunner.run()` iterates the registry, captures per-check exceptions as `warn` findings (a buggy check can't mask the rest), and returns the full list.

```
sibyl.auditing.checks  ── @register_check ──▶  framework._REGISTRY (list[Check])
                                                       │
                                          AuditRunner.run()  (catches per-check exc → warn)
                                                       │
                                              list[Finding]
                                                       │
                                  ┌────────────────────┴────────────────────┐
                                  ▼                                          ▼
                     write_json_report                              write_lessons
                  reports/audit/<run_id>.json                  LessonsStore rows (best-effort)
                  (canonical, full detail)                  source="auto:pipeline_audit", kind="manual"
                                                            summary + 1 row per non-ok finding
```

`Finding` is a frozen dataclass: `surface`, `check_id`, `severity`, `ok`, `summary`, `expected`/`actual`, `detail`, `remediation`. `Severity` is a `Literal["block_deploy", "warn", "info"]` (a plain str, deliberately not an `enum.Enum`, so it round-trips through JSON + the `lessons.detail` JSONB without registry coupling). `AuditRunner.block_deploy_count()` drives the CLI's `--fail-on-block-deploy` exit code.

## Component Table

| File / Module | Purpose |
|---|---|
| `framework.py` | Core primitives: `Finding`, `Check`, `Severity`, `register_check`, `registered_checks`, `AuditRunner` (run/totals/`block_deploy_count`/`to_report`). |
| `persistence.py` | `write_json_report` → `reports/audit/<run_id>.json`; `write_lessons` → cross-side `LessonsStore` rows (one summary + one per non-ok finding; OK rows skipped as noise). Best-effort — PG flap returns `WriteResult(None, None, [])`, JSON stays source of truth. |
| `checks/config.py` | `config/openclaw.json` — `model.primary` regex + dashboard auth-state drift (the 2026-04-29 anthropic-billing incident class). |
| `checks/scripts.py` | `cron/alerts` — static `bash -n` + `set -euo pipefail`/grep-tail guard inspection of `scripts/sibyl_alert_*.sh` (the 2026-04-30 watchdog `pipefail`+`grep`-returns-1 abort). |
| `checks/systemd.py` | `systemd/timer_drift` — parses `systemctl --user list-timers`; flags enabled timers whose last-run is far past their `OnCalendar` interval. |
| `checks/data.py` | `db/pg_disk`, `db/duckdb_staleness`, `research/queue_deadlock`, `audit_trail/rotation` — PG disk growth, DuckDB archive staleness, stuck `claimed` research tickets, audit-trail rotation. |
| `checks/runtime.py` | "Is the live system working" probes: `chat_actions/queue`, `lessons/store` round-trip, `ipc/heartbeat`, `mcp/server`, `pg/listen_notify`, `cron/consumer`, `monitoring/heartbeat`, `monitoring/anomaly_ratelimit`, `runtime/sports_dedup_guard`. |
| `checks/dashboard.py` | `dashboard/*` — per-pane endpoint reachability (200 + auth headers, >2s slow, non-JSON body), `field_path` non-null resolution (silent-empty-data class), upstream-surface dependency cross-ref, schema drift, freshness, consistency, metrics. Powers `sibyl audit dashboard`. |
| `checks/festina.py` | `festina/source_artifacts`, `festina/source_weight_ramp` — freshness of Festina file-backed score artifacts (OCaml-fed `${IPC_BASE_DIR}/<source>.json` — vol_term/vrp/stress_headroom — 24h ceiling; `data/festina/<source>.json` mixed: nightly dark_pool/options_flow/insider/analyst/fundamentals 24h, weekly accumulation/equities_v7 7d ceiling). |
| `checks/flywheel.py` | `flywheel/tournament_liveness`, `rec_queue_freshness`, `binary_tournament_outcomes`, `autopilot_canary` — per-domain leaderboard liveness so a stale leaderboard can't silently freeze shadow promotion. |
| `checks/anomaly.py` | `flywheel/anomaly_publisher_coverage` — asserts the 4 anomaly publishers (drift / alpha_decay / regime / flash_crash) stay wired through `PgEventBus`. |
| `checks/domains.py` | `domains/ingestion_to_model_wiring` — per-domain: a production/shadow/candidate model exists, `trained_at` <30d, latest `data/<domain>/` parquet <7d (live PG only). |
| `checks/models.py` | `models/registry_consistency` (production/shadow artifact dir + metadata.json on disk) + `models/registry_json_pg_consistency` (JSON ↔ PG status agreement). |
| `checks/chat_ops.py` | `chat_ops/listen_notify_trigger` — migration 010's `chat_actions_changed` NOTIFY trigger exists (source-level) + present in `pg_trigger` (live DB). |
| `checks/routines.py` | `routines/slot_20`, `routines/llm_budget`, `routines/roi_freshness` — claude-routine inventory gap, daily-cap (15/day) crontab count, per-routine `routine_outcome` lesson freshness. |
| `checks/r_deps.py` | `deps/r_packages` — probes each `library(...)`/`require(...)`-required R package via one `Rscript` call (the 2026-05-17 silent R-package-loss incident). |

## Off-host / degraded mode

Most live checks (PG, IPC, R toolchain) gracefully degrade off-host (CI, dev laptop): a missing dependency or unreachable PG returns an `info`-`ok=True` "skipped" finding rather than a false block. `SIBYL_AUDIT_ENFORCE_PROD=1` (set in `/etc/sibyl/env` on gmk) flips those degraded paths back to strict `block_deploy` for the production audit run.

## Knobs & env vars (exact)

Config defaults live in `configs/audit.yml` (path override `SIBYL_AUDIT_CONFIG`); missing keys fall back to in-code defaults.

| Env var / config key | Effect |
|---|---|
| `SIBYL_AUDIT_ENFORCE_PROD=1` | Production profile — degraded off-host paths become strict `block_deploy`. |
| `SIBYL_AUDIT_CONFIG` | Path to `configs/audit.yml`. |
| `SIBYL_AUDIT_OPENCLAW_PATH` | Override for `openclaw.json` location (default `/home/sibyl/.openclaw/openclaw.json`). |
| `SIBYL_AUDIT_HEARTBEAT_PATH` / `IPC_BASE_DIR` | IPC heartbeat / Festina artifact base dir (default `/tmp/sibyl-dx`). |
| `SIBYL_AUDIT_DASHBOARD_BASE_URL`, `SIBYL_DASHBOARD_TOKEN`, `SIBYL_DASHBOARD_OPENCLAW_KEY` | Dashboard-pane audit target + auth headers. |
| `SIBYL_AUDIT_AUTH_STATE_PATH`, `SIBYL_AUDIT_TRAIL_PATH`, `SIBYL_AUDIT_DUCKDB_DIR`, `SIBYL_AUDIT_SCHEMA_SNAPSHOT`, `SIBYL_AUDIT_PANES_MANIFEST`, `SIBYL_AUDIT_CHATOPS_LOG_DIR` | Per-check path overrides (only `AUTH_STATE`/`TRAIL` carry the `_PATH` suffix). |
| `configs/audit.yml` keys | `config.openclaw_model_primary_regex` (`^claude-cli/`), `scripts.alert_glob`, `ipc.sibyl_last_seen_max_age_s` (240), `dashboard.response_max_ms` (2000) / `response_warn_ms` (500), `dashboard.schema_snapshot_path` (delete to re-baseline). |

## CLI

```bash
sibyl audit pipeline                       # run all checks, write JSON + lessons, table output
sibyl audit pipeline --surface config/     # filter by surface prefix
sibyl audit pipeline --json --no-write-lessons   # JSON to stdout, skip lessons (local dev)
sibyl audit dashboard                      # dashboard-pane audit (surface_filter="dashboard/")
```

`--fail-on-block-deploy` (default on) exits non-zero when any `block_deploy` finding fires. The CLI is cron-safe: internal exceptions print to stderr + exit 1, never a traceback to Telegram. Scheduled via `deploy/systemd-user/sibyl-pipeline-audit.{service,timer}` + `sibyl-dashboard-audit-hourly.*`; routine wrapper `deploy/claude-routines/15-pipeline-audit.sh`.

## Gotchas

- **Persistence is best-effort.** `write_lessons` swallows PG failures and logs a warning; the JSON report on disk is the source of truth. Lessons rows reuse `kind="manual"` + `source="auto:pipeline_audit"` (with a `kind_namespace` discriminator in `detail`) to avoid an Alembic migration.
- **A buggy check never crashes the run** — `AuditRunner` converts a check exception into a `warn` finding tagged `detail={"check_error": True}` with remediation "fix the check itself; this is an auditor bug, not a system bug".
- **`surface` must be `category/specific`** — `Check.__post_init__` raises `ValueError` if there's no `/`.
- **OK findings are not persisted to lessons** (only the on-disk JSON has full provenance); only non-ok rows become lesson rows.

## See also

- CLAUDE.md Module Map — `src/sibyl/auditing/` row ("Health-audit framework … runs as oneshot CLI, emits JSON findings").
- `docs/KEY_CLASSES.md` — full class catalog.
