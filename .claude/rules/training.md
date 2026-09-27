---
paths:
  - "src/sibyl/domains/*/trainer.py"
  - "src/sibyl/domains/*/model.py"
  - "src/sibyl/learning/**"
  - "src/sibyl/models/**"
---

# Model Training

## CLI Commands
```bash
uv run sibyl train nfl --seasons 2022,2023,2024 --val-season 2025
uv run sibyl train crypto --target-mode outcome
uv run sibyl train mlb --seasons 2023,2024 --val-season 2025
uv run sibyl train nhl --seasons 2023,2024 --val-season 2025
uv run sibyl train weather
uv run sibyl train equities
uv run sibyl train economics
```

## Training Patterns
- All trainers save artifacts to `models/` and register them through
  `sibyl.models.registry` — the backend is selected by `SIBYL_REGISTRY_BACKEND`
  (`json` default, **`pg` on gmk prod** per ADR-011), so never assume a file
- XGBoost models use 5-seed ensemble (crypto, NFL) for stability
- Crypto trainer has 3 target modes: `outcome`, `edge_residual`, `edge_class`
- Crypto has `--consensus` and `--nan-filter` flags
- BetaCalibrator (3-param, Kull 2017) applied in all 5 domain trainers
- Deep learning experts (ChronosLite, TFT, PatchTST, Mamba, iTransformer, KAN) have separate trainers
- Bayesian models (Economics, Weather) use R/Stan — `BayesianExpert` base class

## Validation
- Cross-validation: `CPCVSplitter` (Combinatorial Purged Cross-Validation)
- Target permutation test for feature importance
- PBO (Probability of Backtest Overfitting) for crypto
- Calibration: VennAbers, BetaCalibrator, TemperatureScaler

## Model Registry
- JSON-or-PG catalog, selected by `SIBYL_REGISTRY_BACKEND` (default `json`).
  **gmk prod runs `pg` (ADR-011 cutover 2026-06-02): PG is the source of truth**
  and `models/registry.json` is gitignored + regenerated on demand via
  `uv run sibyl model export-json`. Do **not** read that file to check whether a
  train run registered — it is absent locally and on gmk, so reading it audits
  nothing silently. Query the CLI instead.
- CLI: `uv run sibyl model list`, `uv run sibyl model show <model_id>`
- Lifecycle: experimental -> production -> deprecated
