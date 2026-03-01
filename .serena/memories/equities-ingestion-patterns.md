# Equities Data Ingestion: Pattern Analysis from Sibyl Domains

## Storage Backend Decision Matrix

| Domain | Backend | Rationale | Row Volume | Query Pattern |
|--------|---------|-----------|-----------|---------------|
| **NFL** | PostgreSQL | Relational game/player schema, join-heavy features | ~50K games + rosters | Weekly joins on player_id |
| **MLB** | PostgreSQL | Relational game/player schema, join-heavy features | ~2.4K games/season + rosters | Daily joins on team/player |
| **NHL** | PostgreSQL | Relational game/player schema, join-heavy features | ~1.3K games/season + rosters | Daily joins on team/player |
| **Crypto** | Parquet | Time-series OHLCV, fast training reads, no joins | ~2000 rows/asset/interval | Interval queries, time-range filters |
| **Weather** | Files | Forecasts, sparse temporal, read-only cache | ~5-50 rows/city/day | Cache lookups, date-based |
| **Equities** | **PostgreSQL** | Relational stock/fundamental/technical schema, daily ingestion, analyst notes | ~5K-10K stocks × 10 years | Daily joins on symbol/date |

**Recommendation for Equities**: PostgreSQL with abstraction layer similar to MLB/NHL. Rationale:
- Fundamental data (SEC EDGAR, Polygon REST) has relational schema (company → financials → filings)
- Technical data (OHLCV bars) benefits from date-range queries (typical strategy training)
- LLM analyst notes need to be joinable with price/fundamental data
- Feature extraction requires cross-table joins (sector lookups, peer comparisons)

---

## Ingestion Architecture Patterns

### Pattern 1: Class-Based Orchestration (MLB/NHL Model)
**Structure**:
```python
class EquitiesIngestion:
    def __init__(self, db: EquitiesDatabase, fetcher: EquitiesFetcher = None):
        self._db = db
        self._fetcher = fetcher or EquitiesFetcher()
    
    def ingest_universe(self, universe: List[str]) -> dict[str, int]:
        """Load equities list + fundamentals"""
        counts = {}
        counts['equities_universe'] = self._ingest_universe(universe)
        counts['equities_fundamentals'] = self._ingest_fundamentals(universe)
        counts['equities_technical'] = self._ingest_bars(universe)
        counts['equities_filings'] = self._ingest_filings(universe)
        counts['equities_analyst_notes'] = self._ingest_analyst_notes(universe)
        return counts
```

**Advantages**:
- Orchestration is explicit and testable
- Returns dict for progress reporting
- Fetcher abstraction allows mocking/testing
- Delete-reload pattern works per-universe or per-date

**Drawback**: Requires database abstraction (EquitiesDatabase class)

### Pattern 2: Async Fetcher + Sync Cache (Weather Model)
**Use case**: Analyst LLM notes that are expensive to generate

```python
class EquityAnalystNoteCache:
    async def refresh(self, symbols: List[str]) -> int:
        """Fetch fresh analyst notes from Claude for all symbols"""
        count = 0
        for symbol in symbols:
            try:
                note = await self._analyst.analyze(symbol)
                self._cache[symbol] = note
                count += 1
            except Exception:
                logger.warning(f"Failed to analyze {symbol}")
        return count
    
    def get_note(self, symbol: str) -> str | None:
        """Sync read of cached note"""
        return self._cache.get(symbol)
```

**Advantage**: Analyst notes can be pre-generated async, read sync during strategy training

---

## Delete-Reload Idempotency Pattern

All sports domains use: **Delete-season-then-insert**

```python
def _delete_period(self, table: str, period_key: str) -> None:
    """Clear before reload for idempotency"""
    self._db.execute(f"DELETE FROM {table} WHERE period = %s", (period_key,))

def _ingest_period(self, period: str) -> int:
    self._delete_period("equities_bars", period)
    bars = self._fetcher.fetch_bars(period)
    self._db.execute_many_dicts(INSERT_BARS_QUERY, bars)
    return len(bars)
```

**For Equities**:
- **Period** = calendar year (YYYY) or rolling 10-year window
- **Delete by**: `WHERE year = %s` or `WHERE date >= %s`
- **Frequency**: Daily incremental updates (append new date) OR weekly full reload

---

## Per-Table Ingestion Sequence

**MLB/NHL Pattern** (sports domain):
1. Games (schedule + scores)
2. Standings (end-of-period snapshot)
3. Rosters (player lists)
4. Batting/Pitching stats (per-player aggregates)

**Proposed Equities Pattern**:
1. **Universe** (symbol list + basic metadata)
2. **Fundamentals** (annual financials from SEC EDGAR)
3. **Technical bars** (daily OHLCV)
4. **Analyst notes** (LLM-generated structured analysis, low-frequency)
5. **Insider trading** (optional, from SEC Form 4 filings)

**Rationale**: Dependency order ensures ForeignKey constraints are satisfied

---

## Fetcher Abstraction Design

**Sports Model** (NFL, MLB, NHL):
```python
class EquitiesFetcher:
    def fetch_universe(self, symbols: List[str]) -> List[dict]:
        """Returns list of {symbol, name, sector, exchange, ...}"""
    
    def fetch_bars(self, symbol: str, start: date, end: date) -> List[dict]:
        """OHLCV bars for date range"""
    
    def fetch_fundamentals(self, symbol: str, fiscal_year: int) -> dict:
        """Annual 10-K financials from SEC"""
    
    def fetch_filings(self, symbol: str, form_type: str = '10-K') -> List[dict]:
        """SEC EDGAR filing metadata"""
```

**Multiple fetcher implementations**:
- `PolygonEquitiesFetcher` (bars via Polygon REST)
- `SECEdgarEquitiesFetcher` (fundamentals via SEC MCP)
- `FMPEquitiesFetcher` (fundamentals via FMP REST)

---

## CLI Command Registration Pattern

**Current design** (`src/sibyl/cli/__init__.py` lines 561-576):
```python
def ingest(domain: str, source: str = "all"):
    if domain == "crypto":
        _ingest_crypto()
    elif domain == "mlb":
        _ingest_mlb()
    elif domain == "nhl":
        _ingest_nhl()
```

**For Equities**:
```python
elif domain == "equities":
    _ingest_equities(source)  # source = "fundamental" | "technical" | "all"
```

**Return value convention**:
- Dict[str, int] mapping table name → rows inserted (MLB/NHL)
- Or total count with logging (current pattern)

---

## Return Value Convention

**MLB/NHL Pattern**:
```python
{
    'mlb_games': 2430,
    'mlb_standings': 30,
    'mlb_rosters': 1200,
    'mlb_batting_stats': 450,
    'mlb_pitching_stats': 180
}
```

**Proposed Equities**:
```python
{
    'equities_universe': 5000,
    'equities_fundamentals': 5000,
    'equities_bars': 18250000,  # 5000 symbols × 10 years × 365 days
    'equities_filings': 15000,
    'equities_analyst_notes': 5000
}
```

---

## Feature Extraction Integration Point

**NFL/MLB/NHL Pattern**:
- Ingestion populates PostgreSQL tables
- Extractor queries those tables during feature computation
- Example (MLB): `SELECT * FROM mlb_games WHERE season = %s` → DataFrame for feature computation

**For Equities**:
- Ingestion populates 5 tables (universe, fundamentals, bars, filings, analyst_notes)
- Extractor joins across tables:
  ```sql
  SELECT 
    b.symbol, b.date, b.close,
    f.pe_ratio, f.debt_to_equity,
    a.analyst_sentiment
  FROM equities_bars b
  JOIN equities_fundamentals f ON b.symbol = f.symbol AND b.fiscal_year = f.fiscal_year
  LEFT JOIN equities_analyst_notes a ON b.symbol = a.symbol
  WHERE b.date >= %s
  ```

---

## Incremental vs. Full Reload

**MLB/NHL Model**: Full season reload
- `delete_season(season)` then re-insert all games/rosters
- Used because season is bounded (Oct-Sept for MLB, Oct-June for NHL)

**Crypto Model**: Incremental append
- Parquet merge: new bars appended, duplicates deduplicated

**Proposed Equities Strategy**: **Hybrid**
- **Fundamentals**: Annual full reload (once per year in April after 10-K filing season)
- **Bars**: Daily incremental (append new date, deduplicate on timestamp+symbol)
- **Analyst notes**: On-demand async (fetch when strategy requests, cache for 7 days)
- **Filings**: Incremental (append new SEC filings as they appear)

---

## Database Schema Consistency

**Sports Domain Pattern** (MLB/NHL):
- Primary key: `(season, entity_id)` or `(season, team, player_id)`
- Conflict resolution: `ON CONFLICT (...) DO NOTHING` or `DO UPDATE SET`

**Proposed Equities Schema**:
```sql
CREATE TABLE equities_universe (
    symbol VARCHAR(10) PRIMARY KEY,
    name VARCHAR(255),
    sector VARCHAR(50),
    exchange VARCHAR(10),
    market_cap BIGINT
);

CREATE TABLE equities_bars (
    symbol VARCHAR(10),
    date DATE,
    open DECIMAL(10,2),
    high DECIMAL(10,2),
    low DECIMAL(10,2),
    close DECIMAL(10,2),
    volume BIGINT,
    PRIMARY KEY (symbol, date),
    FOREIGN KEY (symbol) REFERENCES equities_universe(symbol)
);

CREATE TABLE equities_fundamentals (
    symbol VARCHAR(10),
    fiscal_year INT,
    pe_ratio DECIMAL(8,2),
    debt_to_equity DECIMAL(8,2),
    roe DECIMAL(8,2),
    PRIMARY KEY (symbol, fiscal_year),
    FOREIGN KEY (symbol) REFERENCES equities_universe(symbol)
);

CREATE TABLE equities_analyst_notes (
    symbol VARCHAR(10),
    note_date TIMESTAMP,
    sentiment VARCHAR(20),
    key_signals JSONB,
    PRIMARY KEY (symbol, note_date),
    FOREIGN KEY (symbol) REFERENCES equities_universe(symbol)
);
```

---

## Error Handling Pattern

**Sports Domains**:
```python
for team in TEAM_MAP:
    try:
        roster = self._fetcher.fetch_roster(team, season)
        all_rosters.extend(roster)
    except Exception as exc:
        logger.warning(f"Failed to fetch roster for {team}: {exc}")
        # Continue with next team — don't abort

if not all_rosters:
    logger.info("No roster data returned")
    return 0
```

**Key Pattern**: Individual fetcher failures don't abort — log and continue

---

## Logging Convention

**All domains**:
- `logger.debug()` for delete operations (low volume)
- `logger.info()` for insertion counts (progress reporting)
- `logger.warning()` for fetch failures (recoverable)

Example (NHL):
```python
logger.debug("Deleted season %d from %s", season, table)
logger.info("Inserted %d games for season %d", len(games), season)
logger.warning("Failed to fetch roster for %s: %s", team, exc)
```

---

## Summary: Recommended Architecture for Equities

| Aspect | Choice | Rationale |
|--------|--------|-----------|
| **Storage** | PostgreSQL | Relational joins needed for features |
| **Orchestration** | Class-based (EquitiesIngestion) | Explicit, testable, returns progress dict |
| **Fetcher** | Abstract base + implementations | Swap Polygon/FMP/SEC sources |
| **Idempotency** | Delete-reload per year | Annual fundamentals, daily bars |
| **Sequence** | Universe → Fundamentals → Bars → Filings → Analyst Notes | Dependency order |
| **CLI** | `sibyl ingest equities [fundamental|technical|all]` | Consistent with existing pattern |
| **Return** | Dict[str, int] of table→counts | Progress reporting |
| **Error handling** | Log and continue on fetch failure | Don't abort for single data source issue |
| **Feature extraction** | Query PostgreSQL tables + joins | Reuse existing extractor pattern |

---

## Next Steps for Implementation

1. Create `EquitiesDatabase` abstraction (similar to MLBDatabase/NHLDatabase)
2. Create `EquitiesFetcher` base class + Polygon/FMP/SEC implementations
3. Create `EquitiesIngestion` orchestrator class with per-table methods
4. Create PostgreSQL schema migration (5 tables with ForeignKeys)
5. Wire into CLI dispatcher (`_ingest_equities()` handler)
6. Create integration tests with mocked fetchers
7. Create feature extractor that queries PostgreSQL tables
