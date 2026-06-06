# Orchestration (Prefect)

Prefect 2.x workflow scaffolding (T3.2) that runs *alongside* — not instead of — the existing systemd timers. Flows wrap existing Sibyl code paths as thin orchestration; the migration plan runs a few low-risk timer jobs in parallel with systemd and compares logs before moving any critical-path job over. Install with `uv sync --extra orchestration`.

## Components

| Module | Purpose |
|--------|---------|
| `flows.py` | Three `@flow`/`@task` definitions backed by inner `_run_*` callables (the test patch targets): `research_scout_flow` (wraps `research.scout.ResearchScout.run_sweep`), `backtest_sweep_flow` (invokes `scripts/backtest_sweep.py from-yaml`), and `supervisor_digest_flow` (wraps `supervisor.analyst.SupervisorAnalyst.generate_digest`). |

## Notes

- Each flow maps to an existing systemd timer (hourly scout / 2am backtest sweep / 6am supervisor digest) and adds Prefect retry + timeout policy.
- Tasks delegate to module-level `_run_*` callables so there is no duplicated business logic — Prefect stays a pure orchestration layer.
- Flows are importable and directly invocable without a running Prefect server; tests monkey-patch the `_run_*` callables.
