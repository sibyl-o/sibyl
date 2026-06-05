# Auditing

Runnable health-audit framework targeting the failure modes seen in recent bug fixes (shell-script aborts, config drift, NameErrors swallowed by `except Exception`). Each check is an independent function returning a `Finding`; the runner aggregates them into a JSON report and persists them to the cross-side `lessons` store for the dashboard audit to consume.

Entry point: `uv run sibyl audit pipeline`.

## Components

| Module | Purpose |
|--------|---------|
| `framework.py` | Primitives — `Finding`, `Check`, `register_check`, `registered_checks`, `AuditRunner`. Runner iterates the registry and captures a buggy check's exception as an `error` finding so it can't mask the rest. `Severity` = `block_deploy`/`warn`/`info`. |
| `persistence.py` | `write_json_report` (canonical `reports/audit/<run_id>.json`) + `write_lessons` (one summary + one row per finding into the lessons store for dashboard querying). |

### `checks/` — registered audit checks

Importing the `checks` package side-effect-registers all checks via `@register_check`.

| Module | Purpose |
|--------|---------|
| `runtime.py` | Live-system checks: chat_actions, lessons store, IPC heartbeat — runs the same code paths production uses. |
| `dashboard.py` | Per-pane audit of `configs/dashboard_panes.yml` (endpoint reachable/auth, slow/non-JSON responses, etc.). |
| `flywheel.py` | Per-domain tournament liveness across all 7 domains. |
| `domains.py` | Per-domain ingestion-to-model wiring (registry model status, freshness). |
| `festina.py` | Festina source-artifact freshness (OCaml-fed + bucket-A JSON). |
| `config.py` | Config-drift probes (e.g. `openclaw.json` `model.primary` routing). |
| `models.py` | Model-registry consistency (artifacts on disk; JSON↔PG agreement). |
| `data.py` | Data-layer health: PG disk, DuckDB staleness, research-queue stuck tickets, audit-trail rotation. |
| `anomaly.py` | Anomaly-publisher (drift/alpha_decay/regime → PgEventBus) coverage. |
| `chat_ops.py` | `chat_actions` LISTEN/NOTIFY trigger presence (migration 010). |
| `systemd.py` | Timer-drift detection (enabled timer whose last_run lags its OnCalendar). |
| `scripts.py` | Static `bash -n` + pipefail/grep-guard audit of alert scripts. |
| `routines.py` | Claude-routine inventory/crontab audit (slot gaps, drift). |
| `r_deps.py` | R-package dependency audit (sibyl-imported packages present). |

## Notes

- `Severity` is a plain str (not `enum.Enum`) so findings survive JSON / `lessons.detail` JSONB round-trips.
- Lessons rows reuse `kind="manual"`, `source="auto:pipeline_audit"` to avoid an Alembic migration in the MVA.
