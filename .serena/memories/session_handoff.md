# Session Handoff

## Last Completed (Equities Value Investing System, 2026-04-03)
- Built complete equities value investing pipeline from scratch (model was 50.9% → now +8.1% over VTI)
- 40 research items implemented across 2 research plans
- Features: 301 declared (25 Boruta-selected), including SOTA signals (intangible-adjusted BM, QMJ, ROIC-WACC, accrual quality)
- Data: 11 sources ingested (prices, fundamentals, earnings, estimates, growth, news, short interest, price targets, peers, filings, macro)
- CLI: `sibyl rank`, `sibyl backtest equities`, `sibyl report-equities`, `sibyl freshness`
- Portfolio: ValuePortfolioBuilder with conviction weighting, regime exposure, tax-loss harvesting, anti-bias guardrails
- Universe: 445 S&P 500 + 15 ADR large-cap, thematic boost (`--theme semis/defense/energy/pharma`)
- MCP config: finnhub, alphavantage, massive registered in `~/.claude/mcp.json`
- Model: Rank IC 0.061, IC IR 0.96, monotonicity 1.0, backtest +41.7% vs VTI +33.7%, Sharpe 0.94

## What's Next
- Wire regime into backtest (sector ETF data needed for HMM)
- Ingest insider transactions fully (only 3 files from rate limiting)
- Walk-forward expanding window retrain (--expanding flag ready)
- Causal feature selection (--causal flag ready)
- Multi-horizon ensemble (--multi-horizon flag ready)
- Weekly scheduled research scout + portfolio report
- Paper trading via Alpaca

## Branch State
- On `main`
- 1765 equities unit tests passing
- Research registry: 301 items (60 equities, all implemented)
- Model registry: equities_v1 (production), equities_baseline_21d (deprecated)
