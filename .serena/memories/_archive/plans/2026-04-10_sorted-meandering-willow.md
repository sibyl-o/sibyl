# Unusual Whales API Integration into Sibyl Equities Domain

## Context

John Oldham's `jixo434/trading-analysis-engine` is a personal Docker-based tool that uses the Unusual Whales (UW) API to track S&P 500 institutional flow across 5 signal sources: Chaikin A/D, options flow, dark pool direction, congressional trades, and insider buys. It combines them via vote-counting rules into conviction signals.

Rather than porting that code, this plan redesigns the concepts from scratch using Sibyl's existing ML pipeline, calibration infrastructure, and async fetcher patterns. The key insight: UW provides **data Sibyl doesn't have** (dark pool prints, real-time options sweeps, Senate trades), but the signal logic in the external project is naive heuristics that Sibyl's ML pipeline would learn better.

**What we're adding:** ~22 statistical features derived from UW data, persistent parquet storage, and adaptive alert triggers. NOT vote-counting rules or hardcoded thresholds.

**What we're NOT doing:** Copying analyze.py's Chaikin A/D (standard indicator, XGBoost subsumes it), the conviction scoring formula (rule-based, ML is better), or the $50K premium threshold (arbitrary, z-scores are adaptive).

---

## Gap Analysis Summary

| Data Type | Sibyl Today | After Integration |
|-----------|------------|-------------------|
| Dark pool | Zero coverage | 7 features (Lee-Ready classified, z-scored) |
| Options flow | Alpaca chains (basic P/C ratio, IV pctile) | +7 UW features (sweep %, institutional ratio, premium z-score) |
| Congressional | House-only via S3 (2-5 day lag) | +4 UW features (House+Senate, filing delay) |
| Market-wide flow | None | +4 features (tide, sector rank, inst/retail ratio) |
| **Total new features** | | **22** (301 -> 323) |

---

## Architecture: Shared Client + 3 Domain Fetchers

One thin HTTP client (`uw_client.py`) handles auth + rate limiting. Three fetchers consume it, each mapping to a UW endpoint family. This matches the existing pattern where `InsiderFetcher`, `CongressionalFetcher`, and `OptionsFlowFetcher` are each single-responsibility.

```
UnusualWhalesClient (auth, rate limit, retry)
  ├── DarkPoolFetcher        → /darkpool/{ticker}
  ├── UWFlowFetcher          → /stock/{ticker}/flow, /flow/alerts, /market/market-tide
  └── UWCongressionalFetcher → /congress/recent-trades
```

---

## New Files (9 source + 4 test)

```
src/sibyl/domains/equities/data/uw_client.py                  # Shared HTTP client
src/sibyl/domains/equities/data/dark_pool_fetcher.py           # Dark pool prints + signal computation
src/sibyl/domains/equities/data/uw_flow_fetcher.py             # Options flow + market tide
src/sibyl/domains/equities/data/uw_congressional_fetcher.py    # House + Senate trades
src/sibyl/domains/equities/dark_pool_signals.py                # Statistical signal generator

tests/unit/domains/equities/test_uw_client.py                  # ~25 tests
tests/unit/domains/equities/test_dark_pool_fetcher.py          # ~50 tests
tests/unit/domains/equities/test_uw_flow_fetcher.py            # ~55 tests
tests/unit/domains/equities/test_uw_congressional_fetcher.py   # ~50 tests
```

## Files to Modify (6)

```
src/sibyl/domains/equities/data/store.py      # Add 4 parquet categories
src/sibyl/domains/equities/data/__init__.py    # Export new fetchers
src/sibyl/domains/equities/extractor.py        # Add 22 features + 3 extraction methods
src/sibyl/domains/equities/ingestion.py        # Add 4 ingestion methods + VALID_SOURCES
src/sibyl/domains/equities/plugin.py           # Load UW data in get_prediction_context()
tests/unit/domains/equities/test_extractor.py  # Update count assertions (301 -> 323)
```

---

## Feature Specifications (22 total)

All features NaN-safe. XGBoost handles NaN natively. Features use z-scores and percentiles (not raw counts or hardcoded thresholds like the external project).

### Dark Pool (7) — `_dark_pool_features()`

| Feature | Computation | Why |
|---------|-------------|-----|
| `dp_volume_pct` | DP volume / total volume (20d avg) | % of trading hidden in dark pools |
| `dp_buy_volume_ratio` | Lee-Ready buy prints / total DP prints | Net institutional buying direction |
| `dp_buy_volume_zscore` | Z-score of above over 63d rolling | Statistical significance |
| `dp_avg_trade_size_pctile` | Pctile of avg trade size vs 252d | Large = institutional |
| `dp_premium_discount` | Avg (dp_price - midpoint) / midpoint, 5d | Urgency signal |
| `dp_volume_zscore` | Z-score of daily DP volume over 63d | Spike detection |
| `dp_block_ratio` | Prints > 10K shares / total prints | Block concentration |

Lee-Ready classification: `side = "buy" if price > (nbbo_bid + nbbo_ask) / 2 else "sell"` (tick test fallback at midpoint).

### UW Options Flow (7) — `_uw_flow_features()`

| Feature | Computation | Why |
|---------|-------------|-----|
| `uw_flow_premium_zscore` | Z-score of 7d total premium vs 63d rolling | Premium spike = conviction |
| `uw_flow_call_put_premium_ratio` | Call premium / Put premium (7d) | Directional tilt |
| `uw_flow_sweep_pct` | Sweep orders / total orders (7d) | Urgency (hitting multiple exchanges) |
| `uw_flow_bullish_pct` | Bullish-classified / total (7d) | UW's classification, smoothed |
| `uw_flow_large_trade_pctile` | Pctile of large trade count vs 252d | Institutional activity level |
| `uw_flow_put_call_oi_zscore` | Z-score of P/C OI ratio vs 63d | Extreme skew |
| `uw_flow_institutional_ratio` | Institutional-tagged / total trades | Smart vs retail flow |

### Enhanced Congressional (4) — `_uw_congressional_features()`

| Feature | Computation | Why |
|---------|-------------|-----|
| `uw_congress_net_buys_90d` | Net buys from UW (House + Senate) | Superset of existing feature |
| `uw_congress_buyer_count` | Distinct members buying (both chambers) | Breadth of conviction |
| `uw_congress_senate_buyer_count` | Senate-only buyers | New: Senate has different info edge |
| `uw_congress_filing_delay_avg` | Avg days txn_date → disclosure_date | Short delay = more confident |

These coexist with existing `congress_*` features (not replacing). Model learns which source is more predictive.

### Market-Wide Flow (4) — injected like regime features

| Feature | Computation | Why |
|---------|-------------|-----|
| `uw_market_tide` | UW market tide rescaled -1 to +1 | Aggregate buy/sell pressure |
| `uw_market_tide_zscore` | Z-score of tide vs 63d | Extreme = regime shift |
| `uw_sector_flow_rank` | Ticker's sector rank in flow (0-1 pctile) | Relative sector strength |
| `uw_institutional_retail_ratio` | Market-wide inst/retail flow ratio | Divergence signal |

---

## Storage (store.py additions)

Follow the existing `save_*/load_*` pattern with parquet dedup by date:

```
data/equities/dark_pool/{TICKER}.parquet          # Per-ticker DP prints
data/equities/uw_flow/{TICKER}.parquet            # Per-ticker options flow
data/equities/uw_congressional/{TICKER}.parquet   # Per-ticker congressional
data/equities/uw_market_tide/market_tide.parquet  # Market-wide (single file)
```

Reuse existing `_save_df()` / `_load_df()` helpers.

---

## Alert Specifications

Alerts fire during ingestion (not in extractor). Use adaptive z-score thresholds.

| Trigger | Condition | Level | Cooldown |
|---------|-----------|-------|----------|
| Dark pool surge | `dp_volume_zscore > 3.0 AND dp_buy_volume_ratio > 0.65` | WARNING | 4 hours/ticker |
| DP block activity | `dp_block_ratio > 0.3` | INFO | 8 hours |
| Options sweep | `uw_flow_premium_zscore > 2.5 AND uw_flow_sweep_pct > 0.4` | WARNING | 2 hours |

Congressional trades are features only (multi-day filing lag makes alerts stale).

---

## Ingestion Integration (ingestion.py)

- Add to `VALID_SOURCES`: `"dark_pool"`, `"uw_flow"`, `"uw_congressional"`, `"uw_market_tide"`
- Add lazy `_get_uw_client()` initializer
- Add 4 ingestion methods following `_ingest_options_flow()` pattern
- Add to `"all"` orchestration as Tier 4 (after existing Tier 3)
- Update `_total_steps` from 19 to 23
- Rate limit: `_UW_DELAY = 0.6` between per-ticker calls (~100 req/min)

---

## Plugin Integration (plugin.py)

In `get_prediction_context()`, after existing congressional block, load UW data from store and call `compute_*_signals()` to populate `ctx["dark_pool_signals"]`, `ctx["uw_flow_signals"]`, `ctx["uw_congressional_signals"]`, `ctx["uw_market_tide_signals"]`.

---

## Phased Rollout

### Phase 1: Dark Pool (highest value, zero overlap)
- `uw_client.py`, `dark_pool_fetcher.py`, `dark_pool_signals.py`
- Modify: `store.py` (+1 category), `extractor.py` (+7 features), `ingestion.py` (+1 source)
- Tests: `test_uw_client.py` (~25), `test_dark_pool_fetcher.py` (~50)
- **Self-contained. No dependencies on other phases.**

### Phase 2: Enhanced Options Flow
- `uw_flow_fetcher.py`
- Modify: `store.py` (+2 categories), `extractor.py` (+11 features), `ingestion.py` (+2 sources), `plugin.py`
- Tests: `test_uw_flow_fetcher.py` (~55)
- **Depends on:** Phase 1 (UW client)

### Phase 3: Enhanced Congressional
- `uw_congressional_fetcher.py`
- Modify: `store.py` (+1 category), `extractor.py` (+4 features), `ingestion.py` (+1 source)
- Tests: `test_uw_congressional_fetcher.py` (~50)
- **Depends on:** Phase 1 (UW client)

### Phase 4: Alert Integration + Config
- Wire alerts into ingestion methods
- Add `[domains.equities.unusual_whales]` TOML config section
- Update test count assertions in `test_extractor.py` (301 -> 323)

### Phase 5: Data Accumulation + Retrain
- Run daily ingestion for 30+ days to accumulate UW data
- Retrain equities v2 with all 323 features
- Boruta+SHAP selects which UW features improve Rank IC
- Compare v2 vs v1 on held-out validation

---

## Testing Strategy

### Unit Tests (~180 new, zero existing breakage)

| File | Tests | Focus |
|------|-------|-------|
| `test_uw_client.py` | ~25 | Auth, rate limiting, 429 retry, graceful degradation |
| `test_dark_pool_fetcher.py` | ~50 | Lee-Ready classification, z-score computation, edge cases |
| `test_uw_flow_fetcher.py` | ~55 | Sweep %, premium z-score, market tide, empty data |
| `test_uw_congressional_fetcher.py` | ~50 | Senate filtering, filing delay, overlap with existing data |

Mock pattern (following existing tests):
```python
@pytest.fixture
def mock_uw_client():
    client = AsyncMock()
    client.get = AsyncMock(return_value={"data": [...]})
    return client
```

### Integration Tests (~8, marked `@pytest.mark.integration`)
- Live UW API connectivity (requires `UNUSUAL_WHALES_API_KEY`)
- Full pipeline: fetch -> store -> load -> extract features
- Graceful degradation when API key missing

### Existing test impact
- Only `test_extractor.py` needs updating: count assertions from 301 to 323
- All other 15,247 tests unaffected (new features default to NaN)

---

## Configuration

```
# .env (not committed)
UNUSUAL_WHALES_API_KEY=uw_xxxxx
```

Reuses existing `RateLimiter` from `src/sibyl/domains/crypto/data/rate_limiter.py`.

---

## Verification

1. **Unit tests:** `uv run pytest tests/unit/domains/equities/test_uw_*.py tests/unit/domains/equities/test_dark_pool_fetcher.py -v`
2. **Existing tests still pass:** `uv run pytest tests/unit/domains/equities/test_extractor.py -v` (after updating counts)
3. **Full equities suite:** `uv run pytest tests/unit/domains/equities/ -o "addopts=" -q`
4. **Integration (with API key):** `uv run pytest tests/unit/domains/equities/test_uw_client.py -m integration -v`
5. **Ingestion test:** `uv run python -c "from sibyl.domains.equities.data.uw_client import UnusualWhalesClient; print('import OK')"`
6. **Feature count check:** `uv run python -c "from sibyl.domains.equities.extractor import EquitiesFeatureExtractor; print(len(EquitiesFeatureExtractor().feature_names()))"` should print 323
