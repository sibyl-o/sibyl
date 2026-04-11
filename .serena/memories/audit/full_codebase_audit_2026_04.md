# Full Codebase Audit — 2026-04-05 to 2026-04-10

## Scope
- 152K LOC audited across 595 Python source files
- Method: Claude+Gemini dual-model expert panel (panel_review + panel_analyze)
- 9 parallel audit agents covering all modules

## Results
- 410 bugs found (87 CRITICAL, 97 HIGH, 118 MEDIUM, 82 LOW)
- ALL 410 fixed across 42 commits
- Findings documented in data/audit_findings_*.md (8 files)

## Key Architectural Changes
1. **should_trade flag** — fail-closed pattern: `pred.get("should_trade") is False`
2. **DirichletStacker disabled** — raw XGBoost + BetaCalibrator (stacker had 2/16 inputs)
3. **PredictionQualityGate** — pre-signal quality chokepoint (src/sibyl/risk/prediction_quality_gate.py)
4. **Kill switch** — sqrt vol scaling, velocity trigger, day-reset ordering fix
5. **DataAccessor** — centralized point-in-time enforcement for equities (src/sibyl/domains/equities/data/accessor.py)
6. **Settlement bus retry** — 3 attempts before discard
7. **IPC staleness** — generated_at_epoch in EdgeQueue, OCaml staleness gate
8. **Shadow mode** — --shadow flag on edge_scanner_service.py
9. **Concentration limits** — max 20% per contract, max 3 same-expiry

## Training Pipeline Fixes
- ALL DL experts now use train_df not full samples (temporal leakage)
- ChronosLite np.roll→shift (lookahead fix), BTC-only (boundary fix)
- Hyperparameter tuning folds shifted to [val-2, val-1] (all domains)
- Fractional diff NaN-to-zero removed (XGBoost handles NaN natively)
- TabPFN fitted on prune split not calibrate split
- Regressor threshold uses median not 0.0
- Decay halflife 60→180 days, regularized XGBoost params

## Model Status (updated 2026-04-10)
- crypto_v16b: PRODUCTION (AUC 0.934, Brier 0.110, 53 features, regularized)
- equities_v2: EXPERIMENTAL (AUC 0.516, accuracy 50.8% — first honest model, weak signal)
- crypto_v11: DEPRECATED
- equities_v1: DEPRECATED (trained on corrupt data with look-ahead bias)
- NFL v3, Economics Bayesian v3, MLB v3, NHL v2, Weather v2: unchanged