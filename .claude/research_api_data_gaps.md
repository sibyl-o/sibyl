# API Data Gap Analysis — UW + FMP (2026-04-11)

## Executive Summary

| Provider | Paying | Using | Available | Utilization |
|----------|--------|-------|-----------|-------------|
| **UW** ($125/mo) | 5 endpoints | ~22 features | ~130 endpoints, ~200+ features | **11%** |
| **FMP** ($22/mo) | 16 endpoints | ~60 features | ~277 endpoints, ~150+ accessible | **~25%** |
| **Combined** | 21 endpoints | ~82 features | ~407 endpoints | **~15%** |

v5a just hit **Rank IC = 0.110** with zero UW options features and basic FMP fundamentals. Adding these data sources could push significantly higher.

---

## PHASE 1: Add Now (Starter tier, no upgrade needed)

### UW — High-Alpha Per-Ticker Endpoints

| # | Endpoint | Features | Alpha Signal | Effort |
|---|----------|----------|-------------|--------|
| 1 | `/insider/transactions` | 6-8 | Insider buy/sell conviction (Lakonishok & Lee) | New fetcher |
| 2 | `/stock/{t}/greek-exposure` | 6-8 | GEX: vol suppression vs amplification | New fetcher |
| 3 | `/stock/{t}/volatility/stats` | 4-6 | IV vs RV spread (VRP foundation) | New fetcher |
| 4 | `/stock/{t}/interpolated-iv` | 5-7 | IV rank, term structure slope | New fetcher |
| 5 | `/shorts/{t}/interest-float/v2` | 4 | Short interest, days to cover | New fetcher |
| 6 | `/shorts/{t}/volume-and-ratio` | 3 | Daily short volume ratio | Add to above |
| 7 | `/stock/{t}/net-prem-ticks` | 5 | Per-minute delta flow (richer than flow-recent) | Enhance flow fetcher |
| 8 | `/institution/{t}/ownership` | 5 | Institutional tags: value_investor, activist | New fetcher |
| 9 | `/stock/{t}/max-pain` | 2 | Max pain distance, convergence | Simple fetcher |
| 10 | `/stock/{t}/oi-change` | 3 | Net OI change, conviction signal | Simple fetcher |
| 11 | `/stock/{t}/options-volume` | 4 | Put/call ratio, premium ratio | Simple fetcher |
| 12 | `/screener/analysts` | 4 | Analyst ratings for true revision breadth | Enhance estimates |
| 13 | `/stock/{t}/spot-exposures/strike` | 4 | Gamma walls (support/resistance) | New fetcher |
| 14 | `/seasonality/{t}/monthly` | 2 | Stock-specific seasonal returns | Simple fetcher |
| **Subtotal** | | **~65 features** | | |

### FMP — Untapped Starter-Tier Endpoints

| # | Endpoint | Features | Alpha Signal | Effort |
|---|----------|----------|-------------|--------|
| 1 | `/discounted-cash-flow` | 2-3 | DCF intrinsic value vs market price | Simple fetcher |
| 2 | `/enterprise-values` | 3-4 | Historical EV time series | Simple fetcher |
| 3 | `/dividends` | 4-5 | Dividend yield, payout stability, growth | New fetcher |
| 4 | `/historical-market-cap` | 2 | Market cap history for size factor | Simple fetcher |
| 5 | `/income-statement-as-reported` | 3-4 | Raw GAAP for accrual quality | New fetcher |
| 6 | `/cash-flow-statement-as-reported` | 2-3 | Raw GAAP cash flow quality | Add to above |
| 7 | `/ratings-snapshot` | 3 | Multi-score rating (replaces gated /score) | Simple fetcher |
| 8 | `/ratios-ttm` | 4-5 | Trailing 12-month ratios (more timely) | Simple fetcher |
| 9 | `/key-metrics-ttm` | 3-4 | TTM metrics snapshot | Add to above |
| 10 | `/quote-change` | 4 | Pre-computed multi-timeframe returns | Simple fetcher |
| 11 | `/stock-peers` | 1-2 | Direct peer API (cleaner than screener) | Replace current |
| 12 | `/sectors-pe-ratio` | 2 | Sector PE for relative valuation | Simple fetcher |
| 13 | `/owner-earnings` | 2-3 | Buffett-style owner earnings (try it) | Simple fetcher |
| 14 | `/insider-trading-search` | 3-4 | FMP insider trades (try it) | Simple fetcher |
| **Subtotal** | | **~42 features** | | |

### Phase 1 Total: ~107 new features from existing subscriptions

---

## PHASE 2: UW Market-Wide + Cross-Sectional

| # | Endpoint | Features | Notes |
|---|----------|----------|-------|
| 1 | `/market/{sector}/sector-tide` | 2/sector | Per-sector options sentiment |
| 2 | `/market/oi-change` | 2 | Market-wide OI breadth |
| 3 | `/market/total-options-volume` | 2 | Market put/call ratio |
| 4 | `/market/top-net-impact` | 2 | Where smart money is flowing |
| 5 | `/market/fda-calendar` | 1-2 | FDA catalyst for healthcare names |
| 6 | `/market/insider-buy-sells` | 2 | Market-wide insider sentiment |
| 7 | `/insider/{sector}/sector-flow` | 2 | Sector insider sentiment |
| 8 | `/institution/{name}/activity/v2` | 3 | Per-institution trading activity |
| 9 | `/screener/option-contracts` | 3 | Hottest chains (60+ filters) |
| 10 | `/shorts/screener (short_screener)` | 3 | Short squeeze candidates |
| 11 | `/earnings/{ticker}` | 3 | Historical earnings reactions |
| 12 | `/news/headlines` | 2 | Supplement Finnhub news |
| 13 | `/etfs/{ticker}/in-outflow` | 2 | Passive flow pressure |

---

## PHASE 3: Consider Tier Upgrades

### FMP Premium ($49-59/mo) — Worth It?
**Unlocks:** analyst grades, dividends calendar, quarterly estimates, 30yr history, intraday
**Key gains:** `/grades` (analyst sentiment), `/dividends-calendar`, `/analyst-estimates` quarterly
**Verdict:** **Maybe worth $30/mo upgrade** for grades + dividends calendar. The 30yr history is nice but 5yr is sufficient for the current model.

### FMP Ultimate ($99-149/mo) — Worth It?
**Unlocks:** earnings transcripts, institutional holders, 13F, bulk endpoints
**Key gains:** `/earning-call-transcript` (NLP gold), `/institutional-holder` (smart money), bulk (10x faster ingestion)
**Verdict:** **Not yet.** UW provides institutional ownership (free on current tier). Transcripts are high-value but need NLP pipeline. Bulk endpoints save time, not alpha.

### UW Advanced ($250/mo) — Worth It?
**Unlocks:** WebSocket (real-time flow alerts, GEX, option trades)
**Key gains:** Live streaming for StreamingTrader
**Verdict:** **Not yet.** REST polling is fine for daily/batch features. WebSocket matters when doing intraday options trading, which is not the current focus (value investing, 252d horizon).

---

## Implementation Priority

| Sprint | Items | New Features | Effort |
|--------|-------|-------------|--------|
| **Sprint 1** | UW: insider txns, greek exposure, vol stats, IV rank, shorts | ~30 features | 4-6 hrs |
| **Sprint 2** | FMP: DCF, enterprise values, dividends, as-reported, TTM ratios | ~25 features | 3-4 hrs |
| **Sprint 3** | UW: net-prem-ticks, institutional, max-pain, OI, options vol | ~25 features | 3-4 hrs |
| **Sprint 4** | FMP: ratings, quote-change, peers, sector PE, owner earnings | ~17 features | 2-3 hrs |
| **Sprint 5** | UW market-wide: sector tide, OI change, FDA, earnings | ~20 features | 3-4 hrs |
| **Retrain** | v5b with all new features + quality gate + composites | - | 30 min |
| **Total** | | **~117 new features** | **~16-21 hrs** |

---

## Rate Limit Impact

Adding ~28 new UW endpoints (per-ticker) for 445 tickers:
- 445 × 28 = 12,460 calls per ingestion run
- At 108 req/min: ~115 minutes
- Current UW ingestion: ~16 min → new total: ~131 min
- **Fine for daily cron.** Don't run more than 1x/day.

Adding ~14 new FMP endpoints for 445 tickers:
- 445 × 14 = 6,230 calls per ingestion run  
- At 300 req/min: ~21 minutes
- Current FMP ingestion: ~22 min → new total: ~43 min
- **Fine.** Total ingestion ~174 min = ~3 hours daily. Acceptable.
