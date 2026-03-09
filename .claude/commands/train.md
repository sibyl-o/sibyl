Train a Sibyl domain model.

Usage: /train <domain> [flags]

Run the training command for the specified domain:
```bash
uv run sibyl train $ARGUMENTS
```

Available domains: nfl, crypto, mlb, nhl, weather, equities

Common flags:
- `--seasons 2022,2023,2024` (sports domains)
- `--val-season 2025` (validation season)
- `--target outcome|edge_residual|edge_class` (crypto only)
- `--consensus` (crypto: consensus feature selection)
- `--nan-filter` (crypto: drop NaN-heavy rows)

After training completes:
1. Report accuracy, AUC, and feature count
2. Check `models/registry.json` for the new entry
3. Run validation tests: `uv run pytest tests/unit/domains/$DOMAIN/ -q`
