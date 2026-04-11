# Crypto Domain Audit — 2026-04-05

## Expert Panel (Claude + Gemini) Consensus

### Phase 1+2 Fixes (committed 0282ccc1):
1. Hard stop on ML failure — should_trade=False, no BS fallback
2. DirichletStacker disabled — raw XGBoost + BetaCalibrator
3. net_edge/kelly filter in edge scanner
4. Expert failure logging at WARNING
5. PredictionQualityGate (new module)
6. Kill switch vol scaling + velocity trigger
7. Settlement bus retry queue

### Key Decisions:
- Kelly abs() is NOT a bug (confirmed by both models)
- Don't train 15 DL experts — add ONE diversity model max
- Alpha: microstructure only (not vol surface/on-chain for prediction markets)
- 87.45% accuracy needs leakage audit
- crypto_v11 DEPRECATED, crypto_v16b trained (AUC 0.934, PBO 0.863)
- crypto_v17 NEEDS TRAINING on fully fixed pipeline
- equities_v1 DEPRECATED, equities_v2 NEEDS TRAINING
- Full codebase audit: 410 bugs found and fixed (42 commits)
