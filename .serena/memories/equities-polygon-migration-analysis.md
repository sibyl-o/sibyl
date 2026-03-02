# Polygon.io Financials API Fetcher Migration Analysis

## Executive Summary
Complete field mapping, downstream consumers, and schema contracts for migrating from FMP to Polygon.io financials API.

## 1. EXACT FIELD MAPPINGS (FMP → Normalized Schema)

### Source: FMP API Methods & Responses
The FMP fundamental_fetcher.py provides 6 async methods returning raw JSON:
- `fetch_ratios()` → list[dict] with keys like priceEarningsRatio, priceBookValueRatio, etc.
- `fetch_key_metrics()` → list[dict] with enterpriseValueOverEBITDA, etc.
- `fetch_profile()` → list[dict] with company profile snapshot (fallback for pe/pb)
- `fetch_income_statement()` → not used in _merge_fundamentals
- `fetch_balance_sheet()` → not used in _merge_fundamentals
- `fetch_earnings_estimates()` → not used in _merge_fundamentals

### Target: _FUNDAMENTAL_COLS Schema (14 immutable columns)
```python
["date", "pe", "pb", "ps", "ev_ebitda", "roe", "roa",
 "debt_to_equity", "current_ratio", "gross_margin", "operating_margin",
 "net_margin", "dividend_yield", "payout_ratio"]
```

### Complete FMP→Schema Field Mapping (from ingestion.py lines 668-684)
| Schema Column | FMP Source | FMP Field Name | Type | Notes |
|---------------|-----------|----------------|------|-------|
| date | ratios[i] | calendarDate | str → UTC timestamp | Quarterly periods, 8-period limit |
| pe | ratios[i] OR profile[0] | priceEarningsRatio | float | Profile fallback if missing in latest period |
| pb | ratios[i] OR profile[0] | priceBookValueRatio | float | Profile fallback if missing in latest period |
| ps | ratios[i] | priceToSalesRatio | float | Price-to-sales ratio |
| ev_ebitda | key_metrics[i] | enterpriseValueOverEBITDA | float | EV/EBITDA multiple |
| roe | ratios[i] | returnOnEquity | float | Return on equity (%) |
| roa | ratios[i] | returnOnAssets | float | Return on assets (%) |
| debt_to_equity | ratios[i] | debtEquityRatio | float | Debt-to-equity ratio |
| current_ratio | ratios[i] | currentRatio | float | Current ratio (liquidity) |
| gross_margin | ratios[i] | grossProfitMargin | float | Gross profit margin (%) |
| operating_margin | ratios[i] | operatingProfitMargin | float | Operating profit margin (%) |
| net_margin | ratios[i] | netProfitMargin | float | Net profit margin (%) |
| dividend_yield | ratios[i] | dividendYield | float | Dividend yield (%) |
| payout_ratio | ratios[i] | payoutRatio | float | Payout ratio (%) |

### Key Data Ingestion Logic
- **Source**: ingestion.py `_ingest_fundamentals()` (lines 270-300) and `_merge_fundamentals()` (lines 658-703)
- **Period**: Quarterly data (`period="quarter"` in fetch calls, line 272)
- **Limit**: 8 most recent periods (line 272: `limit=8`)
- **Date Key**: All rows keyed by `calendarDate` from ratios endpoint
- **Profile Fallback**: If pe/pb are None in most recent period, fills from company profile snapshot (lines 693-701)
- **Merge Strategy**: Align ratios by calendarDate, left-join key_metrics by calendarDate, fill pe/pb from profile if needed

## 2. DOWNSTREAM CONSUMERS

### Primary Consumer: EquitiesFeatureExtractor (extractor.py)
**Location**: `/home/dro/rice/sibyl/src/sibyl/domains/equities/extractor.py`
**Class**: `EquitiesFeatureExtractor`
**Method**: `extract()` — 108 total features across 8 groups

#### Fundamental Features Group (25 features)
Directly consumes all 14 _FUNDAMENTAL_COLS:
- **Valuation metrics** (7): pe, pb, ps, peg_ratio, pcf_ratio, psr_ratio, fcf_yield
- **Profitability** (5): roe, roa, net_margin, gross_margin, operating_margin
- **Leverage** (3): debt_to_equity, interest_coverage, debt_service_coverage
- **Liquidity** (2): current_ratio, quick_ratio
- **Returns** (2): roic, wacc_efficiency
- **Dividend** (2): dividend_yield, payout_ratio

**Contract**: Expects all 14 columns present in fundamentals DataFrame. Missing columns → NaN features (safe fallback via `_safe_merge()` pattern).

### Secondary Consumers (indirect via trained models)
1. **EquitiesModelTrainer** — Trains XGBoost on extracted features including fundamental group
2. **EquitiesPredictionModel** — Loads trained model, inference requires same 108 features (including fundamental group)
3. **EquitiesBacktester** — Walk-forward backtesting pipeline, requires fundamental features
4. **EquitiesDomainPlugin** — Contract lifecycle, routes to trainer/model/strategy
5. **LiveTrader** — Runtime strategy execution, requires prediction_model output which depends on extractor features

### Tertiary Consumers (data pipeline)
1. **EquityDataStore.load_fundamentals()** — Reads parquet with _FUNDAMENTAL_COLS schema
2. **EquityDataStore.has_data()** — Checks existence of fundamental data for ticker
3. **EquitiesAnalysisCache** — Caches analysis alongside fundamental data
4. **Market Scanner** — Uses fundamentals to filter universe

## 3. SCHEMA CONTRACTS THAT MUST BE PRESERVED

### Immutable Schema (Breaking Change Risk: CRITICAL)
**File**: `/home/dro/rice/sibyl/src/sibyl/domains/equities/data/store.py` lines 26-30
```python
_FUNDAMENTAL_COLS = [
    "date", "pe", "pb", "ps", "ev_ebitda", "roe", "roa",
    "debt_to_equity", "current_ratio", "gross_margin", "operating_margin",
    "net_margin", "dividend_yield", "payout_ratio",
]
```
**Contract**: Exactly 14 columns, in this order. Any addition/removal/reordering breaks feature extractor.

### Timestamp Contract
- **Column**: `date`
- **Type**: UTC-aware pandas Timestamp (UTC timezone)
- **Normalization**: All dates converted to UTC via `pd.to_datetime(..., utc=True)` in store.py lines 88, 116
- **Contract**: Must be UTC-aware for time filtering in load_fundamentals() (lines 118-127)

### Data Type Contract
- **Numeric columns**: float64 (pandas default for FMP JSON numeric values)
- **No integers**: Even ratios stored as floats (e.g., debt_to_equity as float, not integer count)
- **NaN handling**: XGBoost handles NaN natively; feature extractor propagates NaN for missing fields

### Temporal Contract (Quarterly Data)
- **Granularity**: Quarterly (NOT annual, NOT monthly)
- **Period Limit**: 8 most recent quarters (~2 years of history)
- **Deduplication**: By `date` column (merge-save dedup_col="date" in store.py line 93)
- **Sorting**: Chronological ascending by date (line 94)

### Storage Contract (Parquet Format)
- **Format**: Apache Parquet (columnar, compressed)
- **Path**: `data/equities/fundamentals/{TICKER}.parquet`
- **Merge-Save Semantics**: New data concatenated with existing, deduped by date, re-sorted, re-written (lines 90-99 in store.py)
- **No transaction support**: Overwrites entire file per ticker on save

### API Fallback Contract
- **Profile Snapshot**: If most recent period missing pe/pb, fetch from profile endpoint (ingestion.py lines 693-701)
- **Contract**: pe/pb must be available either from ratios endpoint OR profile endpoint
- **Fallback Logic**: 
  ```python
  if pd.isna(most_recent_row["pe"]) and profile and "priceEarningsRatio" in profile:
      most_recent_row["pe"] = profile["priceEarningsRatio"]
  ```

## 4. POLYGON.IO MIGRATION STRATEGY

### Step 1: Identify Polygon.io Equivalent Endpoints
Polygon provides similar data via:
- **`GET /v1/reference/financials`** — Quarterly financial statements (similar to FMP ratios + key_metrics)
- **`GET /v3/reference/financials`** — Latest financial snapshots
- **Requires**: `apikey` parameter (different from FMP)

### Step 2: Create PolygonFundamentalFetcher
Mirror FundamentalFetcher interface:
```python
class PolygonFundamentalFetcher:
    async def fetch_ratios(self, ticker, limit=8) -> list[dict]:
        """Fetch quarterly ratios from Polygon /v1/reference/financials"""
    
    async def fetch_profile(self, ticker) -> dict:
        """Fetch company profile from Polygon /v3/reference"""
```

**Critical**: Normalize Polygon response field names to match FMP:
- Polygon field → FMP field mapping table needed
- Likely: `priceEarningsRatio`, `priceBookValueRatio`, etc. may have different names in Polygon JSON

### Step 3: Preserve _merge_fundamentals Logic
Keep the merge logic unchanged in ingestion.py:
1. Fetch ratios → 8 quarters
2. Fetch key_metrics → align by date
3. Fetch profile → fallback for pe/pb
4. Return list[dict] with all 14 schema columns

**No breaking changes**: _merge_fundamentals stays untouched if Polygon response is normalized to FMP field names.

### Step 4: Update Factory
```python
# src/sibyl/domains/equities/ingestion.py
def __init__(self, ...):
    if source == "polygon":
        self.fundamental_fetcher = PolygonFundamentalFetcher(api_key=...)
    else:
        self.fundamental_fetcher = FundamentalFetcher(api_key=...)
```

### Step 5: Test Coverage
1. **Unit tests**: PolygonFundamentalFetcher mock responses matching FMP schema
2. **Integration tests**: _merge_fundamentals with Polygon response
3. **Feature extractor tests**: Verify 25 fundamental features extracted correctly
4. **Backward compatibility**: Existing FMP tests must pass

## 5. RISK ASSESSMENT

### High Risk
- **Schema mismatch**: Polygon field names differ from FMP → normalization required
- **Data gaps**: Polygon may not provide all 14 fields → NaN propagation, feature loss
- **API rate limits**: Polygon pricing model different from FMP

### Medium Risk
- **Historical data availability**: Polygon 8-quarter lookback may be shorter/longer
- **Date alignment**: Polygon calendarDate format different from FMP
- **Profile fallback**: May not have equivalent profile endpoint

### Low Risk
- **Merge logic**: Unchanged (schema-agnostic)
- **Feature extractor**: Handles NaN natively
- **Storage format**: Parquet unchanged

## 6. INDEPENDENT SYSTEMS

### Economics Consensus Fetcher (DO NOT MODIFY)
**Location**: `/home/dro/rice/sibyl/src/sibyl/domains/economics/data/consensus_fetcher.py`

**Purpose**: Consensus estimates for economic indicators (CPI, GDP, PAYROLLS, etc.)
**Source**: FMP Economic Calendar API (`/api/v3/economic_calendar`)
**Status**: **Independent of equity fundamentals** — uses different FMP endpoint, different indicators

**Why separate**: Economics domain is macro-focused; equity fundamentals are company-specific.

**No changes needed**: ConsensusFetcher is not affected by fundamental_fetcher replacement.

---

## Deliverables Summary

| Item | Details |
|------|---------|
| Field Mappings | 14-column schema with FMP source fields documented |
| Downstream Consumers | 5 primary/secondary, 4 tertiary (extractor, trainer, model, backtest, scanner) |
| Schema Contracts | Immutable 14 columns, UTC timestamps, quarterly data, 8-period limit, merge-save dedup, parquet format |
| Migration Path | Create PolygonFundamentalFetcher, normalize response to FMP field names, preserve _merge_fundamentals, update factory |
| Risk Level | Medium (field name mismatch, data gaps) — mitigated by schema-agnostic merge logic and NaN handling |
