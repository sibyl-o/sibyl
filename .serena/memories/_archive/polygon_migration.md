# Polygon.io Fundamentals Fetcher Migration - Implementation Plan

**Status**: Ready for review and approval  
**Complexity**: Medium (API change, field mapping validation, integration testing)  
**Estimated Effort**: 4-6 hours (implementation + testing)  
**Risk Level**: Medium (API rate limits, data quality differences)

## Execution Strategy

### Phase 1: Create New Polygon Fetcher (2-3 hours)
**File**: `src/sibyl/domains/equities/data/polygon_fetcher.py`

**Key Implementation Details**:
- Mirror FundamentalFetcher interface (async methods, same return types)
- 6 primary methods must return compatible data structures:
  - `fetch_ratios()` → dict with: `priceEarningsRatio`, `priceBookValueRatio`, `priceToSalesRatio`, `returnOnEquity`, `returnOnAssets`, `debtEquityRatio`, `currentRatio`, `grossProfitMargin`, `operatingProfitMargin`, `netProfitMargin`, `dividendYield`, `payoutRatio`
  - `fetch_key_metrics()` → dict with: `enterpriseValueOverEBITDA`
  - `fetch_profile()` → dict with: `priceEarningsRatio`, `priceBookValueRatio` (fallback for missing ratios)
  - `fetch_income_statement()` → list of dicts
  - `fetch_balance_sheet()` → list of dicts
  - `fetch_earnings_estimates()` → list of dicts
- Use Polygon API key from `POLYGON_API_KEY` env var
- Error handling: gracefully return empty lists/dicts on API failures (match FMP behavior)
- Async httpx.AsyncClient with 30s timeout (match FMP)
- Rate limiting handling (Polygon has different rate limits than FMP)

**Schema Validation**:
- Verify all 13 required fields present in response
- Handle missing fields gracefully (NaN in extractor)
- Quarterly vs annual period selection (match FMP's `period` parameter)

### Phase 2: Update Ingestion Pipeline (1 hour)
**File**: `src/sibyl/domains/equities/ingestion.py`

**Changes Required**:
1. Add factory function to select fetcher:
   ```python
   def _get_fundamental_fetcher(api_source: str = "fmp"):
       if api_source == "polygon":
           return PolygonFetcher()
       return FundamentalFetcher()
   ```
2. Update `_ingest_fundamentals()` to accept `api_source` parameter
3. Update `_merge_fundamentals()` field mappings if Polygon uses different keys
4. Add data quality validation for Polygon responses

**Testing Strategy**:
- Add parameter to `_ingest_fundamentals()` defaulting to "fmp" for backward compatibility
- Test with both fetchers in parallel during transition period
- Compare output DataFrames for schema matching

### Phase 3: Update Config & CLI (30 minutes)
**Files**: `src/sibyl/config/equities_config.py`, `src/sibyl/cli/equities.py`

**Changes**:
- Add `fundamental_api_source: str = "fmp"` to EquitiesConfig dataclass
- Update CLI `ingest equities` command with `--fundamental-source [fmp|polygon]` flag
- Update all paper configs to specify source (default "fmp" for safety)

### Phase 4: Integration Testing (1-2 hours)
**New test files**:
- `tests/unit/domains/equities/data/test_polygon_fetcher.py` (mock API responses)
- `tests/integration/domains/equities/test_polygon_ingestion.py` (end-to-end with real data)

**Test Coverage**:
1. Polygon fetcher returns correct schema (all 13 fields present)
2. Ingestion pipeline handles Polygon responses without schema errors
3. Feature extractor receives all 14 columns from store
4. Backtest/trainer accept Polygon-sourced fundamentals
5. Comparison test: Same ticker with FMP vs Polygon shows minimal discrepancies

**Validation Metrics**:
- Field count: all 14 _FUNDAMENTAL_COLS present
- Data type consistency: floats for ratios, timestamp UTC
- Quarterly period alignment (8-period historical depth)
- No unexpected NaN patterns

### Phase 5: Migration & Rollback Plan (30 minutes)
**Execution**:
1. Deploy Polygon fetcher code (Phase 1-3)
2. Run parallel ingestion (both FMP and Polygon) for 1-2 weeks
3. Compare outputs for systematic differences
4. Switch configs to Polygon (`fundamental_api_source: "polygon"`)
5. Monitor feature extractor, trainer, backtest for issues
6. Keep FMP code as fallback; CLI accepts both sources

**Rollback Trigger**:
- If feature distributions diverge >5% between FMP/Polygon for same ticker
- If Polygon API downtime exceeds 2 consecutive trading days
- If cost savings <10% vs FMP subscription
- Switch back: update configs to `fundamental_api_source: "fmp"`

## Dependencies & Preconditions

**API Access**:
- Polygon.io account with fundamentals endpoint enabled
- `POLYGON_API_KEY` environment variable set in `.env`
- Rate limits documented (Polygon: typically 5 req/min for free tier)

**Testing Environment**:
- devdb01 PostgreSQL (for backtest runner)
- Paper trading configs ready for validation
- 6-month historical fundamentals available in Polygon API

## Risk Mitigation

| Risk | Severity | Mitigation |
|------|----------|-----------|
| Schema mismatch (field count/types) | **High** | Phase 4 field validation tests; abort if count ≠ 14 |
| API rate limiting | **High** | Implement request batching; cache responses (TTL 24h) |
| Data quality differences | **Medium** | Parallel ingestion comparison; alert on NaN surge |
| Missing historical data | **Medium** | Fallback to FMP for old periods; hybrid fetcher |
| Cost/quota overage | **Medium** | Monitor API call counts; switch threshold if >110% of budget |

## Success Criteria

1. ✅ PolygonFetcher passes all 40+ unit tests (mock API responses)
2. ✅ Ingestion pipeline produces identical schema (14 columns, UTC timestamps)
3. ✅ Feature extractor receives all 14 columns, no unexpected NaN
4. ✅ Trainer/backtest accept Polygon fundamentals without errors
5. ✅ Parallel FMP/Polygon comparison shows <5% field divergence for 100 sample tickers
6. ✅ CLI flags work correctly (`--fundamental-source polygon`)
7. ✅ Paper trading configs updated and validated
8. ✅ Rollback plan documented and tested

## Files Modified

- **New**: `src/sibyl/domains/equities/data/polygon_fetcher.py` (~200 LOC)
- **New**: `tests/unit/domains/equities/data/test_polygon_fetcher.py` (~150 tests)
- **New**: `tests/integration/domains/equities/test_polygon_ingestion.py` (~30 tests)
- **Modified**: `src/sibyl/domains/equities/ingestion.py` (~20 LOC changes)
- **Modified**: `src/sibyl/config/equities_config.py` (~5 LOC)
- **Modified**: `src/sibyl/cli/equities.py` (~10 LOC)
- **Modified**: `configs/paper_*.toml` (add `fundamental_api_source` field)

## Timeline

- **Estimation**: 4-6 hours total
- **Phase 1** (Polygon fetcher): 2-3 hours
- **Phase 2** (Ingestion updates): 1 hour
- **Phase 3** (Config/CLI): 30 minutes
- **Phase 4** (Testing): 1-2 hours
- **Phase 5** (Migration planning): 30 minutes

## Next Steps (after approval)

1. Implement PolygonFetcher in Phase 1
2. Run unit tests to validate schema compatibility
3. Update ingestion pipeline (Phase 2)
4. Update configs and CLI (Phase 3)
5. Run integration tests (Phase 4)
6. Execute parallel ingestion validation (Phase 5 step 1-3)
7. Commit and document in MEMORY.md
