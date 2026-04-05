# Equities Domain Audit Findings (E1-E11)
## Date: 2026-04-05 | Method: Claude+Gemini dual-model panel_analyze

**Total: 73 findings (20 CRITICAL, 21 HIGH, 19 MEDIUM, 13 LOW)**

## TOP 5 MOST DANGEROUS

1. **C1: Cross-sectional regressor maps ALL predictions to [0.75, 0.90]** (model.py:343-344)
   - `raw_prob = 0.75 + raw_score * 0.15` — the model CANNOT avoid any stock. Always buys.
2. **C5+C6+C7+C8: Systematic look-ahead bias** — 5 places use iloc[-1] or full data without as_of filtering. All backtests are invalid.
3. **C3: Macro data saved to wrong path** — ingestion writes to data/equities/macro/, plugin reads from data/crypto/. VIX/rates invisible.
4. **C4: LLM features always NaN** — plugin passes dict but extractor uses getattr(). 15 LLM features dead.
5. **C2: FCF yield = FCF per share (100x error)** — Finnhub fcfPerShareTTM stored as fcf_yield.

## RECOMMENDATION: HALT EQUITIES PAPER TRADING
