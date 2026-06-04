# Risk + Config + Data Fetchers + Misc Audit Findings
## Date: 2026-04-09 | Method: Manual review (Gemini API exhausted during prior run)

**Total: 40 findings (1 CRITICAL, 2 HIGH, 8 MEDIUM, 8 LOW, 12 INFORMATIONAL)**

## CRITICAL (1)
1. VaR formula inverted tail probability — `N_total/N_exceed` should be `N_exceed/N_total` (tail_risk.py:328)

## HIGH (2)
2. DriftGate fails open on ANY exception (drift_gate.py:47-55)
3. Insider+filing fetchers download full SEC company_tickers.json per cache miss (insider_fetcher.py:54, filing_fetcher.py:57)

## MEDIUM (8)
- Sharpe ratio uses population variance not sample (drawdown_monitor.py:325)
- Fixed RNG seed 42 makes stress scenarios deterministic (stress_scenarios.py:81)
- Infinite retry loop on 429 in crypto fetcher (fetcher.py:96)
- IV fetcher no bounds check on response (iv_fetcher.py:108)
- Put/call misclassification from symbol string (options_flow_fetcher.py:138)
- Retrainer preexec_fn deadlock risk (retrainer.py:329)
- Silent empty string credentials on missing env var (loader.py:175)
- CryptoQuant timestamp format ambiguity (cryptoquant_fetcher.py:134)
