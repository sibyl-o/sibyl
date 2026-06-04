# Learning Module Audit Findings
## Date: 2026-04-08 | Method: Claude+Gemini dual-model panel_review

**Total: 41 findings (6 CRITICAL, 12 HIGH, 15 MEDIUM, 8 LOW)**

## CRITICAL (6)
1. Incorrect regime probability mapping — bull/bear could be inverted (neural_regime.py:199-203)
2. Data leakage: tokenizer fitted on full dataset before split (tokenized_transformer.py:191-199)
3. Transformer on seq_len=1 — degenerate attention, expensive MLP (multi_task.py:206-209)
4. Missing regime_labels length validation — conformal trains on wrong data (conformal_prediction.py:469)
5. Data leakage: overlapping sequences in neural regime train/val (neural_regime.py:340-348)
6. HMM vs neural regime label ordering inconsistency (hmm_regime.py:96 vs neural_regime.py:199)

## Systemic patterns:
- Thread safety universally missing (DirichletStacker, AdaptiveConformal, etc.)
- Silent NaN-to-zero substitution in 3+ files
- No input validation in any predict() method
- Regime label mapping fragility (HMM ascending, neural descending)
