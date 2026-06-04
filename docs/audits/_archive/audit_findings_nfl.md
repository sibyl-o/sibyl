# NFL Domain Audit Findings
## Date: 2026-04-08 | Method: Claude+Gemini dual-model panel_review

**Total: 25 findings (3 CRITICAL, 8 HIGH, 8 MEDIUM, 6 LOW)**

## CRITICAL (3)
1. Backtest look-ahead bias — trainer uses val_season for tuning/pruning/calibration (trainer.py + backtest.py)
2. DVOA double-subtraction — systematically deflates all DVOA values (opponent_features.py:162-188)
3. Away team DVOA computed but discarded — model only sees home DVOA (opponent_features.py:90)

## HIGH (8)
- QB out flag fires for questionable players (situational_features.py:458)
- Incorrect Kelly formula in backtest (backtest.py:673-676)
- Calibration data leakage (trainer.py:497-502)
- Red zone TD rate = TDs/games not TDs/RZ-plays (play_features.py:246-249)
- Sack coding mismatch with nflfastR (play_features.py:422)
- Half-life formula error (opponent_features.py:1158)
- Fumble recovery logic incomplete (play_features.py:822-829)
- Coaching staff schema mismatch (futures/model.py:338-349)
