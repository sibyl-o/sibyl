# 02 — Data layer

Per-domain fetcher → store → freshness coverage. Every row cites a file:line for the fetcher entry-point.

## Equities

**Orchestrator.** `src/sibyl/domains/equities/ingestion.py:EquityIngestion.ingest` — 7 lanes × 46 stages (post-PR Phase B/3 from 2026-05-09 ADR-004 fan-out).

| Source | Fetcher | Auth env var | Rate limit | Status |
|---|---|---|---|---|
| Polygon prices | `data/price_fetcher.py:EquityPriceFetcher` | `POLYGON_API_KEY` | 5/min free | **W** |
| FMP fundamentals | `data/fundamental_fetcher.py:FundamentalFetcher` | `FMP_API_KEY` | 300/min Starter | **W** |
| FMP value | `data/fmp_value_fetcher.py` | same | gated for `financial_scores` | **W** |
| FMP extended (cashflow / peers / grades / growth) | `data/{cashflow,peer,grades,growth}_fetcher.py` + `fmp_extended_fetcher.py` | same | per-endpoint tier-lock | **W** |
| FMP forward calendars | `data/fmp_forward_calendars.py` | same | tier-lock | **W** |
| FMP technical | `data/technical_fetcher.py` | same | — | **W** |
| Finnhub earnings calendar | `data/finnhub_earnings_calendar_fetcher.py` | `FINNHUB_API_KEY` | 60/min | **W** |
| Finnhub news | `data/finnhub_news_fetcher.py` | same | — | **W** |
| SEC EDGAR filings | `data/filing_fetcher.py:FilingFetcher` | none (public) | 10 req/sec | **W** |
| SEC events (8-K + 13D) | `data/sec_events_fetcher.py` | none | — | **W** |
| Alpaca insider | `data/insider_fetcher.py` | `ALPACA_API_KEY/SECRET` | 200/min | **W** |
| Estimates | `data/estimates_fetcher.py` | FMP | tier-lock | **W** |
| Institutional ownership | `data/institutional_fetcher.py` | FMP | — | **W** |
| Short interest | `data/short_interest_fetcher.py` | FMP | — | **W** |
| News (FMP) | `data/news_fetcher.py:EquityNewsFetcher` | FMP | — | **W** |
| Options flow | `data/options_flow_fetcher.py` | FMP | — | **W** |
| Options IV | `data/options_iv_fetcher.py` | FMP | — | **W** |
| Price targets | `data/price_target_fetcher.py` | FMP | — | **W** |
| Transcripts | `data/transcript_fetcher.py:TranscriptFetcher` | FMP | — | **W** |
| Earnings | `data/earnings_fetcher.py:EarningsFetcher` | FMP | — | **W** |
| Congressional | `data/congressional_fetcher.py` + UW twin `uw_congressional_fetcher.py` | FMP / UW | — | **W** |
| UW dark pool | `data/uw_flow_fetcher.py` + `uw_options_fetcher.py` | `UNUSUAL_WHALES_API_KEY` | UW rate | **W** |
| UW insider (general) | `data/uw_insider_fetcher.py` | UW | — | **W** |
| UW insider ticker flow | `data/uw_insider_ticker_flow_fetcher.py` | UW | — | **W** |
| UW ETF holdings | `data/uw_etf_holdings_fetcher.py` | UW | — | **W** |
| UW Greeks | `data/uw_greeks_fetcher.py` | UW | — | **W** |
| UW shorts | `data/uw_shorts_fetcher.py` | UW | — | **W** |
| UW market | `data/uw_market_fetcher.py` | UW | — | **W** |
| UW volatility | `data/uw_volatility_fetcher.py` | UW | — | **W** |
| Dark pool (FMP) | `data/dark_pool_fetcher.py` | FMP | — | **W** |
| BLS employment | `data/bls_employment_fetcher.py` | `BLS_API_KEY` | 25/day pub, 500/day reg | **W** |
| AIS shipping | `data/ais_shipping_fetcher.py` | — | — | **W** |
| Factor (FF5/Mom) | `data/factor_fetcher.py` | none (Ken French) | — | **W** |
| USPTO patents | `data/uspto_patents_fetcher.py` | none (public) | — | **W** |
| FRED macro | via `domains/shared/macro_data.py:MacroDataProvider` | `FRED_API_KEY` | 120/min | **W** |

**Store + sidecar.** `data/store.py:EquityDataStore` writes parquet under `data/equities/{kind}/{ticker}.parquet` (or `data/equities/{kind}/*.parquet` for non-ticker-keyed). `.last_check` sidecar written by `ingestion.py` after each successful source-ingest cycle (PR #82 + #84 — extended to 11 sparse sources). Dashboard freshness panel keys on `last_check_at` from the sidecar, not parquet mtime.

**Ingest cadence.** `sibyl-ingest-equities.timer` daily 06:00 UTC. `sibyl-altdata-equities.timer` for higher-latency sources. `sibyl-earnings-transcripts.timer` daily for transcript ingest.

## Crypto

| Source | Fetcher | Auth | Rate limit | Status |
|---|---|---|---|---|
| Binance.US OHLCV | `data/fetcher.py:CryptoDataFetcher.fetch_klines` | none | 6000/min | **W** |
| CoinMetrics | `data/coinmetrics_fetcher.py` | `COINMETRICS_API_KEY` (community tier) | 100/min | **W** |
| CryptoQuant | `data/cryptoquant_fetcher.py` | `CRYPTOQUANT_API_KEY` | per-tier | **W** |
| Derivatives | `data/derivatives_fetcher.py` (funding/OI) | none (Binance public) | — | **W** |
| Options IV | `data/iv_fetcher.py` | Deribit | — | **W** |
| Options chain | `data/options_fetcher.py` | Deribit | — | **W** |
| Macro context | `data/macro_fetcher.py` | FRED | — | **W** |
| On-chain | `data/onchain_fetcher.py` (blockchain.info) | none | — | **W** |
| Fear/Greed | `data/fear_greed_fetcher.py` (alternative.me) | none | — | **W** |
| News sentiment | `data/news_sentiment.py` + `sentiment_fetcher.py` | various | — | **W** |
| MEV/DEX | `data/mev_dex_fetcher.py` | — | — | **W** |
| DeFi | `data/defi_fetcher.py` | DeFiLlama | — | **W** |

**Store.** `data/store.py:CryptoDataStore` — parquet under `data/crypto/{asset}/{interval}.parquet`. fcntl-based file lock for concurrent writers. Schema in `data/schema.py` (PriceBar / FundingRate / OnChainPoint / OptionsChain / VolPoint / etc).

**Cadence.** `sibyl-ingest-crypto-daily.timer` (daily) + `sibyl-ingest-crypto-intraday.timer` (every 4h: 02:30/06:30/10:30/14:30/18:30/22:30 UTC) + `sibyl-ingest-crypto-mev.timer` + `sibyl-crypto-on-freshness.timer`.

**PR #72 fix on commit `e161c6b`**: single `asyncio.run` invocation for `ohlcv` + `ohlcv_5m` across all 4 assets — closed a per-asset loop leak found in 2026-05-10 audit.

## Weather

| Source | Fetcher | Auth | Status |
|---|---|---|---|
| Open-Meteo (GFS) | `data/openmeteo_fetcher.py:OpenMeteoFetcher` | none | **W** |
| NWS observations (settlement) | `data/nws_fetcher.py:NWSFetcher` | none | **W** |
| GEM ensemble | `data/gem_fetcher.py` | Open-Meteo's GEM mirror | **W** |
| ECMWF | `data/ecmwf_fetcher.py` | Open-Meteo's ECMWF mirror | **W** |
| HRRR | `data/hrrr_fetcher.py` | NOAA | **W** |
| METAR | `data/metar_fetcher.py` | NOAA | **W** |
| Ensemble (any) | `data/ensemble_fetcher.py` | meta-fetcher | **W** |
| Forecast service | `data/forecast_service.py` | wraps all of the above | **W** |
| Bias correction | `data/bias_correction.py` | per-city JSON model | **W** |

**Store.** Filesystem cache keyed `(city, date)`. Staleness check via `data/staleness.py`.

**Cadence.** Weather ingest is fetch-on-demand from each market scanner (`weather/market_scanner.py` for Kalshi KXHIGH/KXLOW; `weather/forecastex_scanner.py` for IBKR ForecastEx). No dedicated timer — runs in the paper-weather trader loop.

## Economics

| Source | Fetcher | Auth | Status |
|---|---|---|---|
| FRED 22 series | via `domains/shared/macro_data.py:MacroDataProvider` | `FRED_API_KEY` | **W** |
| FOMC text + RoBERTa | `domains/economics/fomc_roberta.py` + `domains/economics/llm/*` | local file ingest | **W** |
| Fed statement | `data/fed_statement_fetcher.py` | none (federalreserve.gov) | **W** |
| FedWatch CME | `data/fedwatch_fetcher.py` | CME public | **W** |
| Consensus | `data/consensus_fetcher.py` | FMP | **W** |
| Nowcast (Atlanta/NY Fed) | `data/nowcast_fetcher.py` | none | **W** |

**Cadence.** Economics is event-driven (FOMC dates, CPI releases). Paper-economics trader loop refreshes when KXCPI / KXGDP / KXRATECUTCOUNT / KXFEDDECISION / KXFEDCOMBO contracts are scanned. KXRATECUTCOUNT settler shipped 2026-05-10 (PR #17 in Mac-sprint 8-stream).

## NFL

| Source | Script | Status |
|---|---|---|
| nflreadr play-by-play | `ingestion/ingest_pbp.R` | **W** |
| nflreadr schedules | `ingestion/ingest_current_season.R` | **W** |
| nflreadr NextGen | `ingestion/ingest_tracking.R` | **W** |
| nflreadr injuries | `ingestion/ingest_injuries.R` | **W** |
| nflreadr QBR | `ingestion/ingest_qbr.R` | **W** |
| nflreadr bulk (rosters / snap counts / etc) | `ingestion/ingest_bulk.R` | **W** |
| Coaching scrape | `ingestion/scrape_coaching.py` + `ingest_coaching.R` | **W** |
| Odds | `ingestion/odds_ingest.py` + `backfill_odds.py` | **W** |
| Scores | `ingestion/scores_ingest.py` | **W** |
| News | `ingestion/ingest_news.py` | **W** |

**Store.** PostgreSQL via R-DBI (idempotent delete-season-then-insert per `CLAUDE.md`). `rosters` is a VIEW aliasing `gsis_id` → `player_id` over `rosters_weekly`.

**Cadence.** `sibyl-ingest-nfl.timer` (user-scope). Game-completion-triggered ingest possible via the `*-on-completion.timer` family.

## MLB

| Source | Fetcher | Status |
|---|---|---|
| pybaseball / Statcast | `data/statcast.py` + `data/ingestion.py` | **W** |
| `mlb_games` PG table | via `data/fetcher.py` | **W** |
| Park factors | `data/park_factors.json` (static) | **W** |
| Schema | `domains/mlb/schema.sql` | **W** |

**Cadence.** `sibyl-ingest-mlb.timer` (user-scope) + `sibyl-mlb-on-completion.timer`. Schema/db wiring at `domains/mlb/db.py`.

## NHL

| Source | Fetcher | Status |
|---|---|---|
| nhl_games | `data/*.py` | **W** |
| nhl_standings | `data/*.py` | **W** |
| Schema (5 tables) | `domains/nhl/schema.sql` | **W** |

**Cadence.** `sibyl-ingest-nhl.timer` + `sibyl-ingest-nhl-edge.timer` + `sibyl-nhl-on-completion.timer`.

## Freshness gating

`configs/dashboard_panes.yml` declares freshness thresholds:
- `max_age_s: 604800` (7d) for OPERATOR_OVERRIDE events
- `max_age_s: 604800` (7d) for lessons (≥1 lesson per week)
- Per-pane `min_count` / `expect_nonzero` catch silent-empty-data

`sibyl-data-freshness-alert.timer` (system) reads all `.last_check` sidecars and Telegrams when threshold breached. PR #80 fixed per-ticker canary on AAPL.parquet; PR #84 extended sidecar to responsible-unit annotation (R-MARKET-1).

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| D1 | INFO | All 7 domains have working fetchers and stores. End-to-end paper books on gmk confirmed by recent ops-dashboard snapshots in `docs/audits/2026-05-14/snapshots/`. | aggregate |
| D2 | WARN | Weather has no dedicated ingest timer — runs only inside the paper-weather trader loop. If that service stops, no freshness alert fires (weather isn't in the `.last_check` sweep). Phase B: add weather to freshness panel. | `weather/market_scanner.py`, `configs/dashboard_panes.yml` |
| D3 | INFO | NFL/MLB/NHL `*-on-completion.timer` pattern is the right shape for sport ingest — fires after game-completion via scheduled poll. Avoids burning rate-limit on no-data hours. | `deploy/systemd-user/sibyl-*-on-completion.timer` |
| D4 | INFO | Equities ingest covers 35+ sources across 5 APIs. PR #82 (`.last_check` sidecar) + PR #84 (responsible-unit annotation) closed the "silently stale source" class. | PR #82, PR #84 |
| D5 | WARN | `_FMP_GATED_ENDPOINTS = frozenset({"financial_scores"})` in `equities/ingestion.py:62` — comment says "cleared for FMP Premium tier". Re-add entries here if downgrading. Operator action when tier changes; doc the trigger. | `equities/ingestion.py:62` |
