# MLB + NHL + Weather Domain Audit Findings
## Date: 2026-04-08 | Method: Claude+Gemini dual-model panel_review

**Total: 28 findings (9 CRITICAL, 6 HIGH, 8 MEDIUM, 5 LOW)**

## CRITICAL (9)
- MLB C1: Full games_df data leakage in trainer (trainer.py:206)
- MLB C2: Incorrect SLG formula — double-counts HR (rolling.py:376-377)
- MLB C3: Season-cumulative pitching stats data leakage (pitching.py:79-83)
- NHL C1: Incorrect GAA — goals per game not per 60 min (goaltending.py:254)
- NHL C2: Nonsensical PK% — formula yields 0 for all teams (defense.py:148-155)
- NHL C3: Data leakage — full games_df + season-cumulative stats (trainer.py:135-139)
- NHL C4: Puck line probability INVERSION — bets wrong direction (model.py:350-356)
- Weather C1: Incorrect Weibull wind model parameter derivation (model.py:825-827)
- Weather C2: Fragile label inversion architecture for daily_low (trainer.py:345-346)

## Cross-domain patterns:
1. Full games_df data leakage (MLB + NHL) — same pattern as crypto DL experts
2. Season-cumulative stats without date filtering (MLB + NHL)
3. Hyperparameter tuning empty fold bug (MLB + NHL) — same as crypto C-12
