# integrations

Optional, opt-in integrations with external analytics and workflow tooling: MLflow (experiment tracking), DuckDB (analytical queries over parquet), and Prefect (pipeline orchestration). Each is gated behind an optional dependency group and degrades gracefully when not installed — `has_mlflow()` / `has_duckdb()` / `has_prefect()` in `__init__.py` are the install probes.

## Components

| Module | Purpose |
|--------|---------|
| `duckdb_store.py` | `DuckDBQueryEngine` — fast analytical SQL over crypto parquet with predicate pushdown: `query_prices`, point-in-time `query_prices_at`, batch label generation via SQL `LEAD()`, time-synchronized `cross_asset_join`, supplementary-data queries. Falls back to pandas (`CryptoDataStore`) when DuckDB is absent. |
| `mlflow_tracking.py` | `SibylMLflowTracker` — context-manager wrapper around MLflow for training runs: log params/metrics/feature-importance/artifacts/dataset-info and `register_model` for version comparison and promotion. |
| `prefect_flows.py` | Three crypto pipeline flows: `crypto_data_flow` (parallel retry'd fetch), `crypto_train_flow` (fetch → train → evaluate → save), `crypto_daily_flow` (scheduled fetch + conditional retrain). Invokable directly or via `sibyl flow ...`. |

## Notes

- Install: `uv pip install 'sibyl[mlflow]'` / `'sibyl[duckdb]'` / `'sibyl[prefect]'`, or `'sibyl[integrations]'` for all three.
- All three modules import their heavy deps lazily so the package imports cleanly without the extras installed.
- Current flows and query helpers are crypto-domain focused.
