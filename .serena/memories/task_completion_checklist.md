# Task Completion Checklist

When a coding task is completed, run these steps in order:

1. **Run tests**:
   ```bash
   uv run pytest tests/ -q
   ```
   Unit tests only (integration excluded by default via addopts). Current count: 1554 unit + 58 integration (all passing).
   For all tests: `uv run pytest tests/ -o "addopts=" -q`

2. **Check imports**:
   ```bash
   python -c "from sibyl.<module> import <Class>; print('OK')"
   ```
   Verify new code can be imported without errors.

3. **No stale imports**:
   ```bash
   rg "from py\." src/ tests/
   ```
   Should return 0 results (old nfl-analytics import paths).

4. **Lint** (optional but recommended):
   ```bash
   uv run ruff check src/ tests/
   ```

5. **Type check** (in CI — must pass):
   ```bash
   uv run mypy src/sibyl/ --ignore-missing-imports
   ```

6. **Commit**:
   ```bash
   git add <specific files>
   git commit -m "Description of change"
   ```
   Never use Co-Authored-By. Never use git add -A.

---

## Session 26: Training Pipeline, MLflow, DuckDB, Prefect (Completed)

### Phase 1: Training Pipeline Fixes (Completed)
- **1a-d**: Early stopping (`early_stopping_rounds=15` XGBoost param), feature importance pruning (`min_feature_importance` threshold on `feature_importances_`), temporal CV grid search (`_tune_hyperparams()` over max_depth/gamma/min_child_weight with expanding window), F&G opt-in (`include_fear_greed=False` default)
- **1e**: Production model reverted to v3 (51 features, 79.9% acc, 0.885 AUC) — v4 deprecated
- **1f**: Tests for trainer (early stopping, pruning, tune) + feature extraction
- **NFL**: Trainer gains `tracker` param + feature_importance.json saving
- Both trainers save `feature_importance.json` alongside model artifacts

### Phase 2: MLflow Experiment Tracking (Completed)
- `SibylMLflowTracker` in `src/sibyl/integrations/mlflow_tracking.py` — context manager, log_params (flattens nested dicts), log_metrics (numeric only), log_feature_importance (importance/ prefix), log_artifact, register_model
- `MLflowConfig` + `IntegrationsConfig` in `src/sibyl/config/schema.py`
- CLI: `sibyl train crypto --mlflow --experiment <name>` creates tracker, passes to trainer
- Note: mlflow conflicts with pyarrow>=23 — install separately, NOT as optional dep

### Phase 3: DuckDB Analytics Layer (Completed)
- `DuckDBQueryEngine` in `src/sibyl/integrations/duckdb_store.py` — in-memory DuckDB over parquet files
- Methods: `query_prices()` (predicate pushdown), `query_prices_at()` (point-in-time with ROW_NUMBER), `generate_labels_batch()` (SQL LEAD() window), `cross_asset_join()`, `query_supplementary()`, `row_count()`
- Optional dep: `sibyl[duckdb]`

### Phase 4: Prefect Workflow Orchestration (Completed)
- 3 flows in `src/sibyl/integrations/prefect_flows.py`:
  - `crypto_data_flow()` — parallel fetch (OHLCV ∥ derivatives ∥ IV ∥ macro ∥ fear_greed), retries=3
  - `crypto_train_flow()` — fetch → train (with early stopping + pruning) → evaluate → save
  - `crypto_daily_flow()` — fetch → check model staleness → retrain if stale
- `_get_decorators()` imports Prefect @task/@flow at runtime — module importable without Prefect
- CLI: `sibyl flow crypto-data --assets BTC,ETH`, `sibyl flow crypto-train --tune --mlflow`
- Optional dep: `sibyl[prefect]`

### Phase 5: Cleanup (Completed)
- Optional dep groups: `[prefect]`, `[duckdb]` in pyproject.toml
- CLAUDE.md, MEMORY.md, Serena memories synced
- Test count: 1554 unit + 58 integration (all passing)
- ruff: 0 errors
