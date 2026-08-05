Train a Sibyl domain model.

Usage: /train <domain> [flags]

Run the training command for the specified domain:
```bash
uv run sibyl train $ARGUMENTS
```

Available domains: nfl, crypto, mlb, nhl, weather, equities, economics

Common flags:
- `--seasons 2022,2023,2024` (sports domains)
- `--val-season 2025` (validation season)
- `--target outcome|edge_residual|edge_class` (crypto only)
- `--consensus` (crypto: consensus feature selection)
- `--nan-filter` (crypto: drop NaN-heavy rows)

After training completes:
1. Report accuracy, AUC, and feature count
2. Confirm the new entry with `uv run sibyl model list` — **not** by reading
   `models/registry.json`, which is gitignored and regenerated under the ADR-011
   PG registry backend (absent locally and on gmk, so reading it audits nothing)
3. Run validation tests: `uv run pytest tests/unit/domains/$DOMAIN/ -q`
