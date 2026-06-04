# Monitoring + Economics + Exchanges + Shared Domains Audit
## Date: 2026-04-09 | Method: Direct code review (Gemini API exhausted)

**Total: 38 findings (1 HIGH, 14 MEDIUM, 18 LOW, 5 INFO)**

## HIGH (1)
- MON-3: paper_monitor reads equity_cents/peak_equity_cents from checkpoint but PnL tracker never writes those keys — drawdown/daily-loss monitoring is DEAD CODE (paper_monitor.py:449-459)

## MEDIUM (14)
- MON-2: PnL avg_entry integer division loses 0.5c/lot (pnl_tracker.py:359)
- MON-5: LogQueryEngine sql.replace("logs") corrupts queries with "logs" in JSON paths (log_query.py:234)
- MON-6: Token comparison timing attack on dashboard (ops_dashboard.py:1049)
- MON-10: Reliability diagram formula yields ~50% always (calibration_tracker.py:218)
- ECON-2: FedWatch 60% blend overwrites CDF calibration (model.py:270-285)
- ECON-3: Bayesian 50/50 blend regardless of expert quality (model.py:298)
- ECON-4: Parser T/B direction mapping needs verification (parser.py:375)
- ECON-6: 2026 FOMC calendar has 9 entries instead of 8 (calendar.py:57-58)
- EXCH-2: Polymarket auth single→double quote replacement corrupts JSON (polymarket/auth.py:109)
- SHARED-1: Glicko-2 batch update skips HFA for updated team (glicko2.py:192)
- SHARED-3: TailGAN NaN→0 biases synthetic data (tail_gan.py:141)
- SHARED-4: TailGAN label threshold not calibrated (tail_gan.py:220)
- SHARED-7: Duplicate FOMC date (same as ECON-6)
- MON-4: SQL via f-string in paper_monitor (paper_monitor.py:414)
