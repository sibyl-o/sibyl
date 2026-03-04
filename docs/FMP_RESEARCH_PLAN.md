# FMP Premium Tier Research Findings & Integration Plan

**Status**: Plan Mode - Research Complete  
**Date**: 2026-03-01  
**Context**: Research for Sibyl equities domain integration planning

---

## Executive Summary

FMP Premium tier ($49/month, 750 calls/min) **covers all 19 requested endpoint categories** for equity prediction models and economic indicators. Ultimate tier ($99/month, 3000 calls/min) adds earnings transcripts, 13F holdings, and 1-minute intraday charts but is not required for the base Sibyl integration.

**Recommendation**: Premium tier is sufficient for initial equities domain and economic indicator expansion.

---

## FMP Pricing Tiers (Stable API)

| Feature | Free | Starter | **Premium** | Ultimate |
|---------|------|---------|-----------|----------|
| Cost | $0 | $19/mo | **$49/mo** | $99/mo |
| Rate Limit | 250 req/day | 300 calls/min | **750 calls/min** | 3,000 calls/min |
| Bandwidth | — | 10GB | **50GB** | 150GB |
| Data Coverage | US EOD only | Real-time US | **Real-time US** | Global real-time |
| Historical Depth | 5 years | 10 years | **30+ years** | 30+ years |
| Intraday Charts | No | 1-day | Daily | 1-minute |
| Earnings Transcripts | No | No | No | **Yes** |
| 13F Institutional Holdings | No | No | No | **Yes** |
| Bulk Delivery | No | No | No | **Yes** |

---

## Endpoint Availability by Category

### ✅ All 19 Requested Categories Available on Premium

1. **Stock Screener / Stock Screening** — `/screener`, `/stocks` endpoints with filters ✅
2. **Sector & Industry Performance** — `/sectors-performance`, `/industries` ✅
3. **Dividends (Historical & Calendar)** — `/historical-price-full`, `/dividends-calendar` ✅
4. **Stock Splits** — `/stock-splits-calendar` ✅
5. **IPO Calendar** — `/ipo-calendar` ✅
6. **Market Cap Data** — `/market-capitalization` ✅
7. **ETF Holdings** — `/etf-holdings`, `/etf-sector-weightings` ✅
8. **Commodities Data** — `/commodity` (oil, gold, natural gas, etc.) ✅
9. **Treasury Rates & Yield Curves** — `/treasury`, `/economic/treasury-rate` ✅
10. **Technical Indicators** — `/technical_indicator` (RSI, MACD, Bollinger, EMA, DEMA, TEMA, Williams %R, ADX, CCI) ✅
11. **Price Targets & Analyst Ratings** — `/analyst-estimates`, `/analyst-stock-recommendations` ✅
12. **Insider Trading** — `/insider-trading`, `/insider-trading-rssfeeds` ✅
13. **Revenue & Earnings Growth Rates** — `/financial-statement-growth`, `/earnings-surprises` ✅
14. **Cash Flow Statements** — `/cash-flow-statement/annual` and `/quarterly` ✅
15. **Financial Scores** — `/altman-z-score`, `/piotroski-score` ✅
16. **Upgrades/Downgrades** — `/upgrades-downgrades` ✅
17. **ESG Data** — `/esg-environmental-social-governance-data` ✅
18. **Market Hours / Market Status** — `/is-the-market-open` ✅
19. **Bonus Endpoints** — `/key-metrics`, `/profile`, `/quote` ✅

---

## Ultimate-Only Features (Not on Premium)

| Feature | Purpose | Impact for Sibyl |
|---------|---------|------------------|
| Earnings Call Transcripts | Text analysis for fundamentals | Low - text analysis not critical for v1 |
| 13F Institutional Holdings | Tracking large investor positions | Medium - useful for insider monitoring |
| 1-Minute Intraday Charts | High-frequency technical signals | Low - daily/4h/1h sufficient for equities |
| Bulk Delivery | Batch downloading historical data | Low - API calls sufficient for Sibyl |

**Verdict**: Premium tier covers all MVP requirements.

---

## Historical Data Depth

| Metric | Starter (10y) | **Premium (30+ y)** | Ultimate (30+ y) |
|--------|-------------|-----------------|-----------------|
| OHLCV | Last 10 years | **Full history** | **Full history** |
| Fundamentals | Last 10 years | **Full history** | **Full history** |
| Dividends/Splits | Last 10 years | **Full history** | **Full history** |

**Impact**: Premium's 30+ year depth enables backtesting across multiple market cycles.

---

## Rate Limit Analysis for Sibyl

### Premium: 750 calls/min

**Daily universe scan** (450 S&P 500 tickers × 2 calls/ticker = 900 calls/day)
- **Need**: 900/1440 min = 0.625 calls/min avg → Comfortable ✅

**Historical backtest** (2 years × 450 tickers × quarterly financials = 3,600 calls)
- **Need**: ~3,600 calls over 2 hours = 30 calls/min → Comfortable ✅

**Real-time monitoring** (50 active positions × 1 call/sec = 3,000 calls/min peak)
- **Need**: 3,000 calls/min → Exceeds Premium's 750 ❌
- **Mitigation**: Cache results, batch updates hourly instead of per-second ✅

**Recommendation**: Premium works if Sibyl monitors equities on hourly intervals.

---

## 20 Core Features for Equities Integration

These FMP endpoints form the foundation for equities_v1 model:

1. Market Cap (size factor)
2. P/E Ratio (valuation)
3. Dividend Yield (income signal)
4. ROE (profitability)
5. Debt Ratio (leverage)
6. Altman Z-Score (bankruptcy risk)
7. Piotroski F-Score (financial strength)
8. Insider Transactions (smart money)
9. Analyst Price Target (consensus)
10. Analyst Rating Change (momentum)
11. 52-Week High/Low (relative strength)
12. RSI Technical Indicator (overbought/oversold)
13. MACD (trend momentum)
14. Bollinger Bands (volatility)
15. EPS Growth (earnings trend)
16. Revenue Growth (top-line momentum)
17. Free Cash Flow (cash generation)
18. Sector Performance (relative strength)
19. Treasury 10Y Yield (risk-free rate, macro context)
20. Treasury 30Y Yield (inflation expectations)

---

## Sibyl Integration Plan

### Phase 1: Foundation (Ready Now)

**Objective**: Add 20 FMP core features to EquitiesFeatureExtractor

**Deliverables**:
- [ ] Create `src/sibyl/domains/equities/fetchers/fmp_fetcher.py` (FmpEquityFetcher class)
- [ ] Add FMP_API_KEY to `.env` and `configs/paper_equities.toml`
- [ ] Integrate 20 features into EquitiesFeatureExtractor
- [ ] Train equities_v1 model with FMP data
- [ ] Paper test with Alpaca ($100 allocation, 30 days)
- [ ] Document integration in CLAUDE.md + README

**Estimated effort**: 2-3 sessions (fetcher + integration + training)

**Risk**: Rate limiting on daily universe scans
- **Mitigation**: Batch updates hourly, cache 4h

### Phase 2: Expansion (If Needed)

**Condition**: Real-time monitoring bottleneck identified

**Upgrade path**:
- Upgrade FMP to Ultimate tier ($99/mo, 3000 calls/min)
- Add 13F institutional holdings tracking
- Integrate earnings transcripts for LLM sentiment

### Phase 3: Economic Integration

**Objective**: Connect FMP treasury data to economics domain

**Action**: Add FMP `/treasury` to economics data fetchers (complement existing FRED data)

---

## Comparison with Alternatives

| Provider | Cost | Rate Limit | Data Depth | Coverage | Best For |
|----------|------|-----------|-----------|----------|----------|
| **FMP** | $49 | 750/min | 30+ years | US + global | Comprehensive fundamentals |
| Polygon | $249/mo | 5 req/min | 10 years | US + crypto | Market microstructure |
| Alpaca | $0-$1K/mo | 200/min | 10 years | US equities | Brokerage integration |
| Tiingo | $35/mo | 5K/day | 20+ years | US + intl | EOD data |
| Yahoo Finance | Free | ~2K/day | 20+ years | Global | Free + accessible |

**Winner**: FMP Premium = best value (fundamentals + 30y depth + 750/min + $49/mo)

---

## Budget Impact

| Service | Cost | Notes |
|---------|------|-------|
| Current Sibyl | ~$150/mo | FRED (free) + Kalshi ($100 test) |
| + FMP Premium | **+$49/mo** | Total $199/mo |
| Optional: Ultimate | **+$99/mo** | Total $249/mo (only if real-time needed) |

**Recommendation**: Start with Premium ($49/mo). Upgrade only if Phase 2 analysis shows real-time monitoring critical.

---

## Decision Point

**Question**: Proceed with FMP Premium integration?

### Option A: YES → Implement Phase 1
- Approve FMP Premium subscription ($49/mo)
- Create FMP fetcher module
- Integrate 20 features into equities_v1
- Train on historical data (30+ years depth)
- Paper test 30 days
- Expected timeline: 3-4 sessions

### Option B: EXPLORE → Compare alternatives
- Research Polygon Data (market microstructure angle)
- Compare Tiingo (30+ year depth, lower cost)
- Evaluate Yahoo Finance free API (cost-effective baseline)

### Option C: INVESTIGATE → Validate FMP specifics
- Test FMP API responsiveness on real endpoints
- Compare against existing Polygon/FMP data in Sibyl
- Check data quality/freshness for 50 S&P 500 sample

---

## Research Sources

**Primary**: FMP documentation (100+ endpoints across fundamentals, technical, macro, insider, ETF)

**Searches conducted**:
1. FMP Stable API documentation + pricing tiers
2. Technical indicators + financial scores (RSI, MACD, Bollinger, Altman, Piotroski)
3. Growth metrics + earnings/cash flow endpoints
4. Treasury rates + sector performance + tier limits

**Key findings**:
- ✅ All 19 endpoint categories confirmed available on Premium
- ✅ 30+ year historical depth on Premium (vs. Starter's 10 years)
- ✅ 750 calls/min sufficient for daily screening + backtesting
- ❌ Real-time per-second monitoring would exceed 750/min (mitigable via hourly batching)
- ❌ Earnings transcripts + 13F + 1-min intraday only on Ultimate

---

## Next Steps

**After plan approval, execute Phase 1**:
1. Confirm FMP Premium subscription active
2. Retrieve API key
3. Create FMP fetcher module
4. Integrate into EquitiesFeatureExtractor
5. Train equities_v1 (should improve from current v0 baseline)
6. Run 30-day paper test on Alpaca

**Estimated timeline**: 3-4 sessions to production readiness

