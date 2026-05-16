# Changelog

All notable changes to Sibyl since the v0.2.0 baseline. Sibyl is a private,
closed-source prediction-market and equity trading system; SemVer here tracks
**operational stability** (production hardening, autonomous-operation guarantees)
rather than public API contracts.

Format inspired by [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Categories: **Added** / **Changed** / **Deprecated** / **Removed** / **Fixed**
/ **Security** / **Hardening** / **Infrastructure** / **Models**.

The v0.2.0 and v0.3.0 entries are backfilled from the GitHub release notes
(`gh release view v0.2.0` / `gh release view v0.3.0`) so this file is the
single source of truth going forward.

---

## [Unreleased]

The v0.3.0 → HEAD work, finalized at v0.4.0. See `docs/RELEASE.md` for the
release process and `/Users/dro/.claude/plans/vast-sniffing-hickey.md` for
the 0.3 → 0.4 → 1.0 plan.

---

## [0.3.0] — 2026-02-23

**Theme:** 2-domain prototype → 6-domain production-grade trading system.
111 commits, 479 files changed, ~88K lines added.

### By the numbers

| | v0.2.0 | v0.3.0 | Δ |
|---|---|---|---|
| Domains | 2 (NFL, Crypto) | 6 (+Economics, MLB, NHL, Weather) | +4 |
| Source files | ~80 | 227 | +147 |
| Source LOC | ~25.9K | ~61K | +35K |
| Unit tests | 1,259 | 4,081 | +2,822 |
| Risk layers | 3 | 6 | +3 |
| Strategies | 5 | 8 + ensemble | +3 |
| Trained models | 2 | 8 (2 prod) | +6 |

### Added — Domains
- **Economics** — Rule-based model using 17 FRED features. Threshold-based logic; no ML required.
- **MLB** — 6 PostgreSQL tables, MLB Stats API + Statcast ingestion, 6 sub-feature extractors (~80 features), XGBoost win/spread/total models with Platt calibration.
- **NHL** — 5 PostgreSQL tables, NHL Stats API ingestion, 7 sub-feature extractors, XGBoost win/puck_line/total, Elo ratings.
- **Weather** — Bias-corrected GFS forecasts for KXHIGH/KXLOW/KXSNOW contracts. Open-Meteo + NWS, per-city/season bias correction.

### Models — Crypto evolution v2 → v6
Crypto model iterations to production at v6 (36 features, 80.8% acc, 0.893 AUC). Microstructure features (IBS, skewness, SMA cross), 5-seed diverse ensemble (XGBoost + LightGBM + CatBoost), 3-param beta calibration, DirichletStacker (ML + BS + options-implied), MetaLabeler profitability gate. Feature pipeline grew 28 → 80 features (36 surviving prune).

### Added — Online learning system
End-to-end settlement-driven loop:
- `SettlementBus` — pub/sub for settlement events with 6 subscribers
- `BayesianCalibrationTracker` — per-decile Beta posteriors
- `CalibrationDriftDetector` — ADWIN-based drift monitor
- `DriftGate` — risk layer scales positions 0.5× on calibration drift
- `PerModelTracker` — per-domain accuracy, Brier, P&L with Beta posteriors
- `BayesianRefitTrigger` — recommends model retrain when accuracy degrades
- `DirichletStacker` — online responsibility-weighted ML + BS expert combination
- `AdaptiveConformalPredictor` — online α adjustment for prediction intervals

### Added — Risk
3 → 6 layer hierarchy: KillSwitch + PositionLimits + LiquidityGate + FeatureHealth + CVaRGate + DriftGate.

### Infrastructure
8 systemd units, post-receive hook, bootstrap script, PG tuning. Git-push-to-deploy via `git push prod main` with smoke test + atomic symlink swap.

---

## [0.2.0] — 2026-02-15

**Theme:** First multi-domain release. NFL + Crypto paper-trading prototype.

### Added — Domains
- **NFL** — XGBoost game-level model (62.9% win accuracy, 0.691 AUC), Elo+Monte Carlo futures model. 19 PostgreSQL tables, 8 sub-feature extractors (418 features).
- **Crypto** — Black-Scholes digital option baseline + XGBoost ML model. 28-feature extractor, Binance OHLCV pipeline (parquet-backed).

### Added — Trading infrastructure
- **Exchanges**: Kalshi (RSA-PSS auth) + Polymarket (HMAC-SHA256 auth) — live clients + paper client.
- **Strategies**: Directional, Market Maker, Hybrid, Arbitrage, Stat Arb — domain-agnostic via DomainRegistry routing.
- **Risk**: Kill switch, drawdown monitor, position limits, feature health checks (3 layers).
- **Execution**: Paper trading with PaperPriceFeed, reconciliation, price feed.

### Quality
- 1,259 unit tests + 45 integration tests (all passing)
- mypy: 0 errors, ruff: 0 errors
- ~25.9K LOC source, ~20.4K LOC tests
