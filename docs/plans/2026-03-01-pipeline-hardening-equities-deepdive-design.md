# Pipeline Hardening + Equities Deep-Dive

## Context

The macro pipeline fix (Phase 5.5) just landed: trainer now passes `macro=`, `as_of=`, `price_target_data=`, `financial_scores=` to the extractor; plugin splits FRED DataFrames from Bayesian flat dict; model reads `macro_bayesian` key; extractor has 8 new FRED features (123→131); Bayesian expert expanded 6→12 features.

**Problem**: No equities model has ever been trained. Economics v3 was trained before the macro fix, so its features were partially NaN. Both need (re)training with the corrected pipeline.

## Goals

1. Train equities v1 — first ever model for the domain
2. Retrain economics v3 with the fixed macro pipeline
3. Deep-dive into equities results (feature importance, macro feature survival, sector analysis)
4. Validate all paper trading configs work end-to-end
5. Launch equities paper trading

## Design

### Phase 1: Commit & Pre-flight (5 min)

- Commit the 23-file macro pipeline fix
- Data audit: count tickers with sufficient price history (≥100 trading days)
- Dry-run extractor on one ticker with real FRED data — confirm non-NaN macro features

### Phase 2: Parallel Training (~50 min, background)

Two background jobs run concurrently:
- **Job A**: `uv run python -m sibyl.domains.equities.trainer` — trains equities v1
- **Job B**: `Rscript src/sibyl/domains/economics/training/train_economics_v3.R` — retrains econ v3

### Phase 3: Active Work While Training (~50 min)

- Validate paper configs parse and instantiate (equities, economics, crypto)
- Verify dual-key macro in live prediction: `plugin.get_prediction_context()` returns both `macro` (DataFrames) and `macro_bayesian` (flat dict)
- Check economics extractor benefits from 8 new FRED features
- Audit data/equities/ completeness per data type

### Phase 4: Results Analysis

- **Equities v1**: AUC, accuracy, Brier, feature importance, macro feature survival through Boruta, calibration quality
- **Economics v3**: Rhat, ESS, divergences, compare vs v2
- Register both in model registry
- If equities AUC < 0.60: investigate root cause, suggest iteration

### Phase 5: Launch Paper Trading

- Configure and launch equities paper trading
- Verify economics paper trading with refreshed v3
- Smoke test multi-domain config

## Success Criteria

- Equities v1 trained with AUC > 0.55 (first model — baseline)
- At least 5/8 new macro features survive Boruta selection
- Economics v3 Rhat < 1.01, 0 divergences
- All 3 paper configs (equities, economics, crypto) instantiate without error
- Equities paper trading running

## Files

| File | Action |
|------|--------|
| 23 files from macro fix | Commit |
| `models/equities_v1/` | Create (training output) |
| `models/economics_bayesian_v3/` | Refresh (retrain) |
| `models/registry.json` | Update (register new models) |
| `configs/paper_equities.toml` | Validate |
| `configs/paper_economics.toml` | Validate |

## Timeline

Single session (~2-4 hours). Training runs overlap in background.
