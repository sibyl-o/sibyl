# Equities Strategy Pivot — Investigation Results

**Date**: 2026-03-07
**Status**: Phase 1 (Prediction Market Edge Validation) + Phase 2 (Options Data Feasibility) — COMPLETE

---

## Executive Summary

After investigating all 5 strategy pillars across Kalshi, ForecastEx, and options markets, the conclusions are clear:

1. **Prediction market trading (Pillar 4) is the highest-ROI pivot** — existing models map directly to liquid Kalshi contracts. Economics and weather models have the best edge potential.
2. **VRP harvesting (Pillar 1) is viable** — free options data exists for SPY backtesting. $99/mo ORATS needed for production.
3. **Prediction market MM (Pillar 5) is viable for weather/economics** — but not sports/crypto where SIG and quant firms dominate.
4. **Factor screening (Pillar 2) infrastructure already exists** — `QualityScreen`, `InsiderClusterDetector`, `SectorRotation` modules are built.
5. **Event-driven options (Pillar 3) needs $99/mo data spend** before backtesting.

**Recommended capital allocation** ($25K account):
- 40% ($10K) — Prediction markets (economics + weather on Kalshi/ForecastEx)
- 30% ($7.5K) — VRP harvesting (SPY put selling via Alpaca)
- 20% ($5K) — Factor portfolio (quality+momentum stocks via Alpaca)
- 10% ($2.5K) — Market making (weather contracts)

---

## Phase 1: Prediction Market Edge Validation

### 1.1 Kalshi Economics Contracts — HIGHLY TRADEABLE

#### Liquid Contracts

| Ticker | Type | Yes Price | Spread | Volume | OI | Capacity |
|--------|------|-----------|--------|--------|-----|----------|
| KXFEDDECISION-26MAR-H0 | Fed hold Mar | 97-98¢ | **1¢** | **8.2M** | **5.4M** | $100K+ |
| KXFEDDECISION-26APR-H0 | Fed hold Apr | 85-86¢ | **1¢** | 122K | 93K | $1K-$5K |
| KXFEDCOMBO-26MAR-0-T0 | Hold + dissent | 97-98¢ | **1¢** | 98K | 93K | $10K+ |
| KXFEDDECISION-26JUN-H0 | Fed hold Jun | 51-57¢ | 6¢ | 34K | 20K | $500-$2K |
| KXLCPIMAXYOY-27-P3 | CPI ≥3% 2026 | 72-73¢ | **1¢** | 30K | 17K | $500-$2K |
| KXLCPIMAXYOY-27-P3.5 | CPI ≥3.5% 2026 | 38-39¢ | **1¢** | 15K | 7.6K | $500-$1K |
| KXLCPIMAXYOY-27-P4 | CPI ≥4% 2026 | 24-25¢ | **1¢** | 11K | 7.5K | $500-$1K |
| FEDHIKE-26JUN30 | Fed hike by Jun | 2-5¢ | 3¢ | 73K | 51K | $500-$2K |

#### Dead/Illiquid Contracts

- `KXECONSTATCPIYOY-*` (monthly CPI exact): **Zero volume, zero OI**. Not tradeable.
- `KXPCECORE-*` (Core PCE): 0-4 contracts traded. Dead.
- `KXPAYROLLS-*` (Nov 2026): 0-378 contracts per strike. Dead.
- `KXGDPYEAR-*`: Moderate volume but wide spreads.

#### Key Finding
The economics model's **distribution pricing** (CDF bracket pricing) maps perfectly to the KXLCPIMAXYOY series — each strike (3%, 3.5%, 4%, 4.5%, 5%) corresponds to a CDF tail probability. This is the model's strongest fit.

#### Contract Parser Gap
**CRITICAL**: Kalshi now uses `KXFEDDECISION-*` and `KXFEDCOMBO-*` tickers for Fed decisions, but the parser only handles `KXRATECUTCOUNT-*`. Need to add:
- `KXFEDDECISION-{YYMM}-{HIKE}` pattern
- `KXFEDCOMBO-{YYMM}-{COMBO}` pattern
- `KXLCPIMAXYOY-{YY}-P{THRESHOLD}` pattern

### 1.2 Kalshi Weather Contracts — Dead on Kalshi

- Daily city temperature contracts (KXHIGH, KXLOW): **Zero volume, zero OI**
- Monthly snowfall: Moderate (1K-7K vol) but wide spreads
- Global temperature index: Moderate (4K vol) but thin books

**Conclusion**: Kalshi is NOT the venue for weather trading.

### 1.3 ForecastEx (IBKR) — THE Weather Venue

| Factor | ForecastEx | Kalshi |
|--------|-----------|--------|
| Weather contract variety | 10+ cities, daily high, global temp, snow | Global temp, some city — mostly dead |
| Liquidity | Algorithmic MM, energy hedger flow | Extremely thin |
| Commission | **$0** | Variable |
| APY carry | **3.14% on positions** | None |
| Natural hedgers | Utilities, retail electricity providers | None |
| API | Full IBKR API (TWS/REST) | Kalshi REST |

**Key edge documented**: IBKR analysts confirmed ForecastEx weather contracts can be **significantly mispriced** vs NWS/NOAA outputs. Example: a contract at 27% when Berkeley Earth was 18% and NOAA internal was 3.4%.

**Sibyl's weather model** (GFS 31-member ensemble, 42 features, per-city bias correction) uses the **exact same approach** as documented profitable weather traders. The IBKR client already exists.

### 1.4 Kalshi NFL/Sports — Seasonal Only

- **No active NFL game contracts** (off-season). Will reappear September.
- **NHL games ARE active** with massive liquidity (24K+ volume, tight spreads). But no NHL parser on Kalshi.
- NFL model (61.8% acc, 0.661 AUC) is close to market efficiency — marginal edge after fees.
- **Verdict**: Revisit NFL in September. Not a year-round strategy.

### 1.5 Model Edge Priority Ranking

| Domain | Edge Rating | Why | Venue |
|--------|-----------|-----|-------|
| Economics | **MEDIUM-HIGH** | Distribution pricing maps to CPI brackets, Bayesian v3 well-calibrated, FRED features | Kalshi |
| Weather | **MEDIUM** | GFS ensemble = genuine information advantage vs retail, 3.14% APY carry | ForecastEx |
| Crypto | **HIGH (inflated)** | 87.45% acc/0.963 AUC but inflated by easy ITM/OTM contracts. Need near-the-money analysis | Kalshi/Polymarket |
| NFL | **LOW** | 61.8% near market efficiency, seasonal, fees eat margin | Kalshi (seasonal) |
| Equities | **NONE** | 0.50 AUC after 10 versions | N/A |

### 1.6 Fee Structure

Kalshi fee formula (introduced mid-2025):
- **Taker**: `0.07 × P × (1-P)` per contract. Max 1.75¢ at P=0.50
- **Maker**: `0.0175 × P × (1-P)` per contract. Max 0.44¢ at P=0.50
- **Breakeven edge**: Model needs ≥3-4¢ edge to profit (2¢ entry + 2¢ exit including spread + fees)

---

## Phase 2: Options Data Feasibility

### 2.1 Available Free Data

| Source | Data | Coverage | IV/Greeks | Cost |
|--------|------|----------|-----------|------|
| Polygon free tier | OHLCV aggregates + contract reference | All US options, full history | **No** | $0 |
| OptionsDX | EOD prices + pre-calculated Greeks | SPY, SPX, VIX, BTC | **Yes** | **$0** |
| Alpaca (paper account) | OHLCV + real-time snapshots | Since Feb 2024 only | Real-time only | $0 |
| Local FRED VIX | Daily VIX close | 2020-01-02 to 2026-03-05 | N/A | Already have |
| Local SPY prices | Daily OHLCV | 2020-07-27 to 2026-03-03 | N/A | Already have |

### 2.2 Paid Data Vendors

| Vendor | Price/mo | History | IV/Greeks | Best For |
|--------|----------|---------|-----------|----------|
| ORATS Delayed | $99 | Since 2007 | Full EOD | Serious backtesting |
| Polygon Developer | $79 | 10yr | No historical IV | OHLCV analysis |
| ORATS Live | $199 | Since 2007 | Live + historical | Production |
| Databento (OPRA) | $199 | Since 2013 | NBBO only | Tick-level |

### 2.3 VRP Backtest Feasibility

**Can backtest SPY put selling for FREE:**
1. OptionsDX free EOD data (SPY/SPX, 2010-present, includes Greeks)
2. Local VIX parquet (2020-present) for VRP signal
3. Local SPY prices for realized vol calculation
4. Polygon free aggregates for specific contract prices (5 calls/min limit)

**Limitation**: No per-strike IV history on free tier. VIX is reasonable ATM 30-day proxy.

### 2.4 Recommendation

**Phase 1 ($0)**: Download OptionsDX SPY EOD data → build VRP harvesting backtester
**Phase 2 ($99/mo)**: ORATS Delayed API for multi-symbol event-driven straddle backtesting
**Phase 3 (production)**: Alpaca paper trading for live options strategy validation

---

## Phase 1 Additional: Market Making Viability

### Weather MM — Best Opportunity

- Sibyl's 42-feature GFS model provides genuine information advantage
- Less competed than sports/crypto (SIG dominates those)
- Documented profitable traders using exact same approach
- ForecastEx algo MM seeds from generic distributions — systematic mispricing

### Capital Requirements

| Account Size | Strategy | Max Contracts | Markets |
|-------------|---------|---------------|---------|
| $10K | Weather MM only | 50/contract | 2-3 |
| $25K | Weather + economics | 100/contract | 3-5 |
| $50K | Full deployment + arb | 100+/contract | 5-8 |

### Cross-Venue Arbitrage — Declining

- $40M documented arb profits on Polymarket (2024-2025), but opportunity shrinking
- Median arb spread: 0.3%, duration 2.7 seconds — requires sub-second execution
- Still viable during high-vol events (3-5% spreads appear)
- Sibyl has full arb infrastructure built but not wired live

---

## Existing Infrastructure Inventory

### Already Built (Equities Domain — Strategy Pivot Modules)

| Module | Pillar | Status |
|--------|--------|--------|
| `vrp_calculator.py` | 1 (VRP) | Built, computes IV-RV spread |
| `quality_screen.py` | 2 (Factor) | Built, Piotroski F-score composite |
| `vol_arb_scanner.py` | 1 (VRP) | Built, reads OCaml SVI z-scores |
| `sector_rotation.py` | 2 (Factor) | Built, Kalshi→sector ETF mapping |
| `insider_cluster.py` | 2 (Factor) | Built, Allredge & Blank (2019) |
| `options_signals.py` | 1/3 (Options) | Built, Python→OCaml IPC |
| `filing_analyzer.py` | 2/3 (Factor/Event) | Built, 8-K severity scoring |

### Already Built (Prediction Market Infrastructure)

| Component | Status |
|-----------|--------|
| Kalshi REST client (RSA-PSS auth) | Live, $100 balance |
| Kalshi WebSocket client | Built |
| IBKR client (socket auth) | Built, needs Gateway running |
| Economics contract parser | Built (needs KXFEDDECISION extension) |
| Weather contract parser | Built |
| NFL contract parser | Built |
| Crypto contract parser | Built |
| Economics Bayesian model v3 | Production |
| Weather GFS model | Production |
| Python MarketMaker class | Built |
| OCaml Avellaneda-Stoikov MM | Built (needs prediction market wiring) |
| Cross-exchange arb infrastructure | Built (needs live wiring) |
| DirectionalStrategy (Kelly sizing) | Built |
| LiveTrader + StreamingTrader | Built |
| 6-layer risk hierarchy | Built |

### Local Data Assets

| Data | Coverage | Source |
|------|----------|--------|
| VIX (VIXCLS) | 2020-2026 daily | FRED |
| CPI (CPIAUCSL) | 1947-2026 monthly | FRED |
| Fed Funds (DFF) | 2020-2026 daily | FRED |
| 10Y/2Y yields | 2020-2026 daily | FRED |
| 5Y breakeven inflation | 2003-2026 daily | FRED |
| GDP, PCE, Payrolls, Unemployment | Decades | FRED |
| S&P 500 prices (461 tickers) | 2020-2026 daily | Alpaca IEX |
| Insider transactions (295 tickers) | Recent 1yr | SEC EDGAR |
| Earnings data (S&P 500) | 12 quarters | FMP |
| Fundamentals, growth, estimates | S&P 500 | FMP |

---

## Decision Matrix

| Investigation Result | Confirmed? | Recommended Action |
|---------------------|-----------|-------------------|
| Economics model has edge vs Kalshi prices | **Likely** — distribution pricing maps to CPI brackets, Fed decisions liquid | Deploy economics model to Kalshi Fed+CPI contracts |
| Weather model has edge on ForecastEx | **Likely** — GFS approach documented profitable, 3.14% APY carry | Wire IBKR client to ForecastEx weather |
| VRP backtest feasible for free | **YES** — OptionsDX SPY EOD + local VIX | Download data, build backtester |
| Factor screening infrastructure exists | **YES** — QualityScreen, InsiderCluster built | Repurpose for stock selection |
| Prediction market MM viable | **YES for weather/economics** — less competed, model edge | Wire Python MarketMaker to Kalshi |
| NFL worth pursuing | **NO (off-season)** | Revisit September |
| Equities direction prediction worth continuing | **NO** | Freeze XGBoost direction model |

---

## Next Steps (Implementation Priority)

### Immediate (This Session or Next)

1. **Extend economics contract parser** — Add KXFEDDECISION, KXFEDCOMBO, KXLCPIMAXYOY patterns
2. **Live edge comparison script** — For each active Kalshi economics contract: model_prob vs market_price, compute net edge after fees
3. **Download OptionsDX SPY EOD data** — Free, enables VRP backtesting

### Short-Term (1-2 Sessions)

4. **Economics backtest** — Run Bayesian v3 against historical Kalshi CPI/Fed settlements, compute simulated P&L
5. **ForecastEx weather integration** — Wire IBKR client to list ForecastEx weather contracts, compare vs GFS model
6. **VRP backtester** — Systematic SPY put selling (30 DTE, 10-delta), using free data

### Medium-Term (3-5 Sessions)

7. **Paper trade economics on Kalshi** — Deploy model to live paper trading
8. **Paper trade weather on ForecastEx** — Deploy GFS model
9. **Wire Python MarketMaker to Kalshi** — For weather/economics contracts
10. **Crypto near-the-money analysis** — Filter v11 validation to moneyness [0.90, 1.10], recompute metrics

### Later

11. **ORATS subscription** ($99/mo) for event-driven straddle backtesting
12. **Factor portfolio construction** — HRP allocator on quality-screened stocks
13. **Cross-venue arb wiring** — Kalshi + ForecastEx + Polymarket (when US access opens)
