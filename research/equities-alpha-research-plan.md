# Equities Alpha Research & Evaluation Plan — 20 Items

## Context

The equities value model currently achieves:
- Rank IC 0.056, NDCG 0.879, L/S +5.9% (cross-sectional test)
- Backtest: +38.1% vs VTI +33.7% (+4.5% excess) with conviction weighting
- 273 declared features, 26 Boruta-selected, 126-day horizon
- Data: prices (457), fundamentals (456), earnings (455), estimates (414), growth (443)
- Missing: insider, institutional, peers, price targets, short interest, options flow, filings, transcripts, congressional, news (mostly empty)

Research registry has 296 items (55 equities), all implemented, 0 proposed.
The question: **what is the absolute limit for a retail investor to generate alpha, and how do we get closer to it?**

---

## Academic consensus on retail alpha limits

The academic literature suggests:
- **Fama-French factors** (value, size, profitability, investment): 3-5% annual premium historically, but decaying post-publication (McLean & Pontiff 2016)
- **Momentum**: 6-12% gross, ~3-5% net of transaction costs (Frazzini et al. 2018)
- **Quality factors** (Asness): 3-5% annual, more stable than value
- **Earnings drift** (PEAD): 2-4% annual, persistent since 1974
- **Insider buying**: 5-8% annual for cluster buys (Lakonishok & Lee 2001)
- **Multi-factor combination** (Gu-Kelly-Xiu 2020): ML models achieve ~1% monthly (12% annual) gross Sharpe 1.5-2.0 in academic backtests
- **Real-world retail ceiling** after costs, taxes, behavioral errors: **5-8% annual alpha** is likely the upper bound for a systematic retail investor

---

## The 20-Item Plan

### TIER 1: Data Completeness (Items 1-5) — Fill the empty data stores

| # | Item | Data Source | Store | Impact |
|---|------|-----------|-------|--------|
| 1 | **Insider transactions** | FMP `/insider-trading` | `insider_txns` | High — cluster buying predicts 6-month returns |
| 2 | **Short interest** | FMP `/shares-float` or Finnhub | `short_interest` | Medium — contrarian signal |
| 3 | **Peer companies** | FMP `/stock_peers` | `peers` | Medium — relative valuation signals |
| 4 | **Price targets** | FMP `/price-target-summary` | `price_targets` | Medium — analyst conviction |
| 5 | **News (full universe)** | Finnhub company-news | `news` | Low for value, but enables sentiment features |

**Schedule**: One-time ingest, then weekly refresh via `sibyl ingest equities <source>`. Run sequentially (FMP rate limit).

### TIER 2: New Data Sources Not Yet in Store (Items 6-9) — Expand beyond FMP

| # | Item | Source | What it provides | New? |
|---|------|--------|-----------------|------|
| 6 | **SEC EDGAR full-text filings** | EDGAR XBRL | 10-K/10-Q balance sheet, income statement, cash flow at granular line-item level. Currently only metadata. | Extends `filings` store |
| 7 | **Options chain snapshots** | Alpha Vantage `get-realtime-options` or Polygon `options/contracts` | IV surface, put/call OI ratio, institutional positioning | New `options_snapshots` store |
| 8 | **Earnings call transcripts** | FMP `/earning_call_transcript` | CEO/CFO language analysis for forward guidance, hedging, confidence | Extends `transcripts` store |
| 9 | **Macro dashboard** (FRED + MCP) | FRED API + Alpha Vantage | Yield curve, credit spreads, VIX term structure, real rates, ISM — at weekly frequency | Already partial in `macro` |

### TIER 3: Feature Engineering Research (Items 10-13)

| # | Item | Research basis | Features | Files |
|---|------|---------------|----------|-------|
| 10 | **Earnings quality composite** | Sloan (1996) accruals anomaly, Richardson (2005) | cash_earnings_ratio, accrual_persistence, earnings_smoothness, revenue_recognition_quality | `extractor.py` |
| 11 | **Capital allocation efficiency** | Greenwald value investing framework | roic_vs_wacc, reinvestment_rate, capital_turnover_trend, organic_vs_acquisitive_growth | `extractor.py` |
| 12 | **Competitive moat quantification** | Morningstar moat methodology | gross_margin_stability_10y, market_share_trend, switching_cost_proxy, intangible_asset_ratio | `extractor.py` + new `moat_scorer.py` |
| 13 | **Supply chain / revenue concentration** | SEC 10-K customer disclosure | customer_hhi, top_customer_pct, geographic_revenue_diversity, supplier_dependency | New `supply_chain_analyzer.py` |

### TIER 4: Model & Strategy Research (Items 14-17)

| # | Item | Method | Expected impact |
|---|------|--------|----------------|
| 14 | **Walk-forward expanding window retrain** | Retrain model at each quarterly rebalance using only data available at that date | Eliminates look-ahead bias in backtest; true OOS performance |
| 15 | **Multi-horizon ensemble** | Train 3 models (63d, 126d, 252d), combine predictions | Captures momentum (short) + value (long) simultaneously |
| 16 | **Causal feature selection** (already implemented, not wired) | PC algorithm DAG discovery post-Boruta | Prune features that correlate but don't cause returns |
| 17 | **Factor timing conditional allocation** (already implemented, not wired) | `FactorTimingModel.compute_signals()` → tilt value/quality/momentum based on macro regime | Avoid deploying capital into value during value drawdowns |

### TIER 5: Tooling & Presentation (Items 18-20)

| # | Item | What it does | Optimal interval |
|---|------|-------------|-----------------|
| 18 | **Scheduled research digest** | `sibyl research scout --run` → fetch arxiv/reddit/AQR/twitter for new equities research → format as digest → flag items not in registry | **Weekly** (Sunday night) — new papers appear on arxiv Monday |
| 19 | **Human-readable portfolio report** | New `sibyl report equities` command: Rich-formatted PDF/HTML with current holdings, sector allocation pie, performance vs VTI, top movers, regime state, upcoming earnings dates, insider activity, model confidence per position | **Weekly** (Friday close) — decision support for weekend review |
| 20 | **Automated data freshness monitor** | Dashboard endpoint or CLI command showing staleness per data source (days since last ingest), coverage % per ticker, feature NaN rates, model age | **Daily** — flag when data is >7 days stale |

---

## Implementation Schedule

| Interval | Items | What runs |
|----------|-------|-----------|
| **One-time** | 1-5, 6-9, 10-13, 14-17 | Data ingestion + feature engineering + model improvements |
| **Daily** | 20 | Data freshness check |
| **Weekly (Fri)** | 19 | Portfolio report generation |
| **Weekly (Sun)** | 18 | Research scout + digest |
| **Quarterly** | 14, 15 | Model retrain + backtest |

## Optimal scheduling for `t=`

For a **buy-and-hold value investor** with quarterly rebalancing:
- **Data refresh**: Weekly (price data daily is overkill for 126-day horizon)
- **Model retrain**: Quarterly (aligned with earnings cycles)
- **Portfolio report**: Weekly (Friday close — weekend reading)
- **Research scout**: Weekly (Sunday — start of academic paper cycle)
- **Freshness monitor**: Daily (catch API failures early)

The key insight: more frequent ≠ better for value. Daily rebalancing would generate turnover and tax drag that destroys alpha. The optimal cadence matches the information arrival rate of fundamental data (quarterly earnings) with a weekly monitoring overlay.

---

## MCP Tools Available for Each Item

| Item | MCP Tool | What it provides |
|------|---------|-----------------|
| 1 (Insider) | `finnhub_stock_ownership` | Insider transactions, institutional holdings |
| 2 (Short interest) | `finnhub_stock_fundamentals` | Short interest as part of metrics |
| 4 (Price targets) | `finnhub_stock_estimates` | Price target consensus |
| 5 (News) | `finnhub_news_sentiment` | Company news with sentiment |
| 6 (Filings) | `finnhub_sec_filings` | SEC filing links and metadata |
| 7 (Options) | `alphavantage/get-realtime-options`, `massive/call_api` (Polygon options) | Options chain, IV, OI |
| 8 (Transcripts) | `finnhub_stock_fundamentals` (basic financials) | Financial data |
| 9 (Macro) | `alphavantage/get-time-series`, `massive/call_api` | Macro series, market data |
| 18 (Research) | `WebSearch`, `WebFetch` | ArXiv, Reddit, AQR research pages |
| 19 (Report) | All MCP tools for data gathering | Combined into Rich report |

---

## Company Metrics Catalog (All Publicly Available)

### Price-derived (from Alpaca IEX / Polygon)
- OHLCV (daily), returns (1d-252d), volatility (realized, idiosyncratic, downside)
- Volume profile, Amihud illiquidity, turnover, dollar volume
- Momentum (1m, 3m, 6m, 12m), reversal signals
- Drawdown, beta, tail risk

### Fundamental (from FMP / Finnhub)
- **Valuation**: PE, forward PE, PB, PS, EV/EBITDA, EV/Revenue, FCF yield, dividend yield
- **Profitability**: ROE, ROA, ROIC, gross/operating/net margins, asset turnover
- **Growth**: Revenue/EPS/FCF growth (1y, 3y), margin expansion rate
- **Leverage**: Debt/equity, current ratio, interest coverage, net debt/EBITDA
- **Quality**: Accruals ratio, cash flow quality, Piotroski F-score, Altman Z
- **Capital allocation**: Payout ratio, buyback yield, capex/depreciation

### Analyst / Institutional (from FMP / Finnhub MCP)
- EPS/revenue estimates (consensus, high, low, revision direction)
- Analyst grades (upgrade/downgrade history)
- Price targets (consensus, dispersion)
- Insider transactions (Form 4: buys, sells, cluster activity)
- Institutional holdings (13F: changes, concentration HHI)
- Short interest (% of float, days to cover)

### Alternative (from EDGAR / Options / News)
- SEC filing text (10-K risk factors, MD&A sentiment)
- Options-implied volatility (ATM IV, skew, term structure, put/call ratio)
- News sentiment (headline keyword, volume z-score)
- Earnings call transcript language (forward-looking statement ratio)
- Congressional trading (STOCK Act disclosures)

### Cross-domain (from Sibyl shared signals)
- Macro regime (FRED: VIX, yield curve, credit spread, real rates)
- Factor timing (value/momentum/quality factor momentum)
- Cross-asset spillover (crypto vol → equity vol)
- Correlation regime (sector ETF cross-correlation state)

**Total potentially computable**: ~350+ features from public data sources.
**Currently declared in extractor**: 273 features.
**Currently populated**: ~50-80 with data (varies by ticker).
**Boruta-selected for value model**: 26 features.
