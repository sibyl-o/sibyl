# UW API Full Inventory — Research Results (2026-04-11)

## Current Usage: 5 of ~130 endpoints (3.8%), ~22 of ~200+ features (11%)

## Top 10 Additions by ROI

### 1. `/api/insider/transactions` (P1, 6-8 features)
Insider buys/sells with 25+ filters (director/officer/10% owner, sector, min_value, transaction_codes).
Features: insider_net_buys_30d, officer_buy_count, insider_conviction_score, insider_cluster_flag, insider_value_weighted_direction.
Academic alpha: Lakonishok & Lee 2001, Jeng et al 2003.

### 2. `/api/stock/{ticker}/greek-exposure` (P1, 6-8 features)
GEX = gamma exposure. Positive GEX = vol suppression, negative = vol amplification.
Features: net_gex, gex_zscore, vanna_exposure, charm_per_pct, delta_dir_flow.

### 3. `/api/stock/{ticker}/volatility/realized` + `/volatility/stats` (P1, 4-6 features)
IV vs RV spread — foundation of VRP harvest. Pre-computed with 1yr history.
Features: iv_rv_spread, iv_rv_ratio, vol_risk_premium, vol_mispricing_zscore.

### 4. `/api/stock/{ticker}/interpolated-iv` + `/iv-rank` (P1, 5-7 features)
IV rank and term structure at standard tenors (7d, 14d, 30d, etc.).
Features: iv30d, iv30d_change, iv_rank_pct, iv_term_slope.

### 5. `/api/shorts/{ticker}/interest-float/v2` + `/volume-and-ratio` (P1, 7 features)
Short interest, days to cover, daily short volume ratio.
Features: si_float_pct, days_to_cover, si_change, short_vol_ratio, short_vol_zscore.

### 6. `/api/stock/{ticker}/net-prem-ticks` (P1, 5 features)
Per-minute call/put net premium + delta. Richer than flow-recent.
Features: net_premium_ratio, delta_flow_direction, premium_velocity.

### 7. `/api/institution/{ticker}/ownership` (P1, 5 features)
Institutional ownership with tags (value_investor, activist).
Features: inst_ownership_pct, inst_net_buying, activist_flag, value_investor_pct.

### 8. `/api/screener/analysts` (P2, 4 features)
Analyst ratings: upgrade/downgrade/initiation with target prices.
Features: analyst_consensus, upgrade_count_30d, mean_target_vs_price.

### 9. `/api/stock/{ticker}/spot-exposures/strike` (P1, 4 features)
Gamma walls = support/resistance from dealer hedging.
Features: gamma_wall_distance, negative_gamma_pct, put_gamma_concentration.

### 10. `/api/seasonality/{ticker}/monthly` (P2, 2 features)
Stock-specific monthly average returns and win rates.
Features: seasonal_expected_return, seasonal_win_rate.

## Full P1 Endpoint List (33 endpoints, ~100+ features)
- greek-exposure, spot-exposures, spot-exposures/strike
- interpolated-iv, iv-rank, volatility/realized, volatility/term-structure, volatility/stats
- historical-risk-reversal-skew
- net-prem-ticks, nope, max-pain, options-volume
- oi-change, oi-per-strike, oi-per-expiry
- shorts/interest-float/v2, shorts/volume-and-ratio, shorts/ftds, shorts/data
- insider/transactions, stock/{ticker}/insider-buy-sells, stock/{ticker}/ownership
- institution/{ticker}/ownership
- greek-flow, flow-per-expiry, flow-per-strike
- earnings/{ticker}, stock/{ticker}/fundamental-breakdown
- financials, income-statements, balance-sheets, cash-flows (redundant with FMP)

## WebSocket (requires Advanced plan $250/mo)
- option_trades, flow-alerts, gex, price, news — all require upgrade from $125 to $250

## Cost Efficiency
- Current: $5.68/feature/month (22 features)
- With top 10 additions: ~$1.56/feature/month (~80 features)
- Fully utilized: ~$0.63/feature/month (200+ features)
