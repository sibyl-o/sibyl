# Trading Module Audit Findings
## Date: 2026-04-09 | Method: Claude+Gemini dual-model panel_review

**Total: 34 findings (5 CRITICAL, 8 HIGH, 12 MEDIUM, 9 LOW)**

## CRITICAL (5)
1. Cross-exchange arb partial fills treated as complete — unhedged exposure (cross_exchange_arb.py:437)
2. Portfolio orchestrator leverage compounding — effective_bankroll can exceed total (portfolio_orchestrator.py:294)
3. Portfolio orchestrator regime detection fail-open to "normal" during crises (portfolio_orchestrator.py:410)
4. BlackLitterman returns weight=1.0 for unknown domains (portfolio_allocator.py:252)
5. PPO tuner mutates live strategy config in-place with no rollback (ppo_tuner.py:356)

## HIGH (8)
- Entropy pooling always empty views (portfolio_orchestrator.py:427)
- Zero-PnL domains create singular covariance (portfolio_allocator.py:142)
- Stale covariance on exception (portfolio_allocator.py:169)
- Active arb pairs never cleaned up — unbounded growth (cross_exchange_arb.py:349)
- Mean reversion double-entry (mean_reversion.py:192)
- Market maker spread double-count (market_maker.py:310)
- Hybrid fill classification unreliable (hybrid.py:274)
- PPO replay win/loss tracks YES only — NO bets counted as losses (ppo_tuner.py:484)

## Systemic: 11 fail-open locations, no partial fill handling, unbounded state growth
