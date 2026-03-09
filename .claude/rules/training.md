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
uv run sibyl train crypto --target outcome
uv run sibyl train mlb --seasons 2023,2024 --val-season 2025
uv run sibyl train nhl --seasons 2023,2024 --val-season 2025
uv run sibyl train weather
uv run sibyl train equities
```

## Training Patterns
- All trainers save artifacts to `models/` with JSON registry at `models/registry.json`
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
- JSON-backed catalog at `models/registry.json`
- CLI: `uv run sibyl model list`, `uv run sibyl model info <name>`
- Lifecycle: experimental -> production -> deprecated
