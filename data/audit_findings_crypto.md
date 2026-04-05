# Crypto Domain Audit Findings (C1-C10)
## Date: 2026-04-05 | Method: Claude+Gemini dual-model panel_analyze

**Total: 53 findings (21 CRITICAL, 17 HIGH, 11 MEDIUM, 4 LOW)**

## TOP 5 MOST DANGEROUS (training pipeline leakage)

1. **C-9: ALL DL experts trained on full samples including validation** (trainer.py:1274-1648)
2. **C-10: ChronosLite np.roll creates lookahead leak** (trainer.py:1329-1332)
3. **C-11: ChronosLite concatenates BTC+ETH without asset boundaries** (trainer.py:1321-1324)
4. **C-12: Hyperparameter tuning fold 2 validates on test year** (trainer.py:1737-1796)
5. **C-13: Fractional diff NaN-to-zero destroys XGBoost NaN handling** (trainer.py:504-507)

## All CRITICAL findings documented. See agent output for full details.
