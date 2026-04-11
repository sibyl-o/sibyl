# Equities Value Investing System

## Current State (as of 2026-04-03)

### Model: equities_v1 (production)
- **Type**: XGBoost cross-sectional ranker, 126-day horizon
- **Features**: 25 Boruta-selected from 301 declared
- **Key SOTA features**: intangible-adjusted B/M (Eisfeldt 2022), QMJ composite (Asness 2019), ROIC-WACC persistence (Greenwald), accrual quality (Sloan/Richardson)
- **Metrics**: Rank IC 0.061, IC IR 0.96, NDCG 0.885, monotonicity 1.0
- **Backtest**: +41.7% vs VTI +33.7% (+8.1% excess), Sharpe 0.94, max DD 6.7%

### CLI Commands
```bash
sibyl train equities --preset value --boruta --feature-allowlist-file configs/equities_value_features.txt
sibyl backtest equities --conviction --benchmark VTI
sibyl rank --top 25 [--include-adrs] [--theme semis|defense|energy|pharma]
sibyl report-equities
sibyl freshness
```

### Data Sources (11 populated)
prices (457), fundamentals (456), earnings (455), estimates (414), growth (443), news (430), short_interest (299), price_targets (333), peers (125), filings (428), macro (11 FRED series)

### Key Modules
- `value_portfolio.py` — ValuePortfolioBuilder (conviction weighting, regime exposure, tax-loss harvesting, anti-bias guardrails)
- `moat_scorer.py` — Competitive advantage quantification
- `supply_chain_analyzer.py` — Revenue concentration analysis
- `backtest.py` — EquityBacktester with VTI benchmark, ValueScorer
- `finnhub_news_fetcher.py` — Keyword sentiment news fetcher
- `configs/equities_value_features.txt` — 54 value-focused feature allowlist

### Universe
- 445 S&P 500 tickers + 15 ADR large-cap (ASML, TSM, SAP, NVO, etc.)
- `--include-adrs` flag, `--theme` thematic boost

### Research
- 60 equities research items in registry (all implemented)
- 301 total research items across 20 categories
- SOTA research plan at `research/value-investing-sota-2026.md`
