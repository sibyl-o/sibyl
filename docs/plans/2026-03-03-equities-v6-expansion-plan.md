# Equities v6 — Expansion & Research Plan
**Date**: 2026-03-03
**Status**: Plan Mode
**Target**: Improved Rank IC via Structural Alpha & Premium Data

## 1. Broader Data Ingestion (S&P 500+)
The v6 baseline was trained on a small tech-heavy subset. To find stable structural alpha, we need a larger cross-section.

### Task List:
- **Full Universe Sync**: Ingest the following for the top 500 symbols by market cap:
    - `peers` (Structural dependencies)
    - `grades` (Analyst sentiment)
    - `growth` (Fundamental acceleration)
    - `institutional` (Owner clusters)
    - `financial_scores` (Altman Z, etc.)
- **Rate Limit Management**: Use the existing `_fmp_delay` (0.2s) to stay within Premium tier limits (10-60 calls/sec).

## 2. Signal Research: Structural Alpha
We will explore three specific hypotheses using the new infrastructure:

### A. Peer Momentum Spillover
- **Hypothesis**: Information propagates from industry leaders to peers with a 1-5 day lag.
- **Signal**: `peer_momentum_residual` = (Average Peer Return) - (Beta * Market Return).
- **Architecture**: Use the `TargetGenerator` to compute residuals for the top 10 peers of every stock.

### B. Institutional "Smart Money" Clusters
- **Hypothesis**: Stocks held by high-alpha hedge funds (identifiable via FMP 13F) outperform when those funds are net-buying the sector.
- **Signal**: `inst_conviction_delta` = (Net change in shares by top 10 holders).

### C. Sentiment-Fundamental Interaction
- **Hypothesis**: Momentum is most predictive when backed by positive Analyst Upgrades and "Grade" improvements.
- **Signal**: `upgrade_momentum_interaction` = (30d Price Return) * (Analyst Upgrade Count).

## 3. Multi-Horizon Labeling Strategy
XGBoost will be trained as a **Multi-Task Learner** (or separate models) to find the "Sweet Spot" for structural alpha:
- **Label 1**: 5-day Tactical Residuals.
- **Label 2**: 21-day Structural Alpha (Current Target).
- **Label 3**: 60-day Fundamental Convergence.

## 4. Execution Roadmap
1.  **Mass Ingestion**: Run `sibyl ingest equities all` for the 500-stock universe (expected time: 2-4 hours).
2.  **Signal Audit**: Run a correlation script to find which of the 177 features have the highest **Information Coefficient (IC)**.
3.  **v6.1 Training**: Train with high-conviction features only (Boruta-Confirmed).
