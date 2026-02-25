# L2: Observability & Measurement Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task.

**Goal**: Implement 5 research items across 2 categories — data quality monitoring, per-exchange latency tracking, strategy-level P&L attribution, and execution-level transaction cost analysis (merging slippage-attribution + post-trade-tca).

**Architecture**: 4 independent new modules (no cross-dependencies), 0 integration points (all standalone with future wiring). Each follows the existing monitoring/execution patterns: dataclass config + frozen result types + rolling/append storage + JSON persistence.

**Tech Stack**: numpy (percentiles), pandas (parquet checks in data quality), dataclasses, json, pathlib. No new deps.

---

## Files to Create/Modify

| File | Action | Task | Description |
|------|--------|------|-------------|
| `src/sibyl/monitoring/data_quality.py` | CREATE | 1 | DataQualityMonitor: staleness, completeness, anomalies (~130 LOC) |
| `src/sibyl/execution/latency_tracker.py` | CREATE | 2 | LatencyTracker: per-exchange rolling latency stats (~120 LOC) |
| `src/sibyl/monitoring/pnl_attribution.py` | CREATE | 3 | PnLAttributor: strategy-level P&L decomposition (~150 LOC) |
| `src/sibyl/monitoring/transaction_cost.py` | CREATE | 4 | TransactionCostAnalyzer: 3-way slippage decomposition (~140 LOC) |
| `tests/unit/monitoring/test_data_quality.py` | CREATE | 1 | ~25 tests |
| `tests/unit/execution/test_latency_tracker.py` | CREATE | 2 | ~25 tests |
| `tests/unit/monitoring/test_pnl_attribution.py` | CREATE | 3 | ~30 tests |
| `tests/unit/monitoring/test_transaction_cost.py` | CREATE | 4 | ~30 tests |
| `research/categories/monitoring.json` | MODIFY | 5 | 2 items → implemented |
| `research/categories/execution.json` | MODIFY | 5 | 3 items → implemented |

---

## Task 1: Data Quality Monitor

**Registry**: `data-quality-monitoring` (monitoring.json)

**Create**: `src/sibyl/monitoring/data_quality.py`
**Test**: `tests/unit/monitoring/test_data_quality.py`

### Class: DataQualityMonitor

```python
@dataclass
class DataQualityConfig:
    max_staleness_hours: float = 2.0
    min_completeness: float = 0.95
    anomaly_zscore: float = 4.0
    min_rows: int = 100
    nan_ratio_threshold: float = 0.05

@dataclass(frozen=True)
class QualityReport:
    source: str
    checked_at: float  # epoch seconds
    staleness_hours: float
    completeness: float  # 0.0-1.0
    nan_ratio: float
    anomaly_count: int
    row_count: int
    is_healthy: bool
    issues: tuple[str, ...]  # frozen → tuple not list

class DataQualityMonitor:
    def __init__(self, config: DataQualityConfig | None = None) -> None: ...
    def check_parquet(self, path: Path, *, expected_freq: str = "1h") -> QualityReport: ...
    def check_all(self, data_dir: Path, *, freq_map: dict[str, str] | None = None) -> list[QualityReport]: ...
    def summary(self, reports: list[QualityReport]) -> dict[str, Any]: ...
```

### Algorithms

**Staleness**: Read parquet with pyarrow, find max timestamp column value. `staleness_hours = (now - max_ts) / 3600`. If no datetime column, fall back to `file.stat().st_mtime`.

**Completeness**: Expected bars = `pd.date_range(start=min_ts, end=max_ts, freq=expected_freq)`. `completeness = len(df) / len(expected_range)`. Clamp to [0.0, 1.0].

**Anomalies**: For each numeric column (close, volume, open, high, low): compute Z-score = `(x - mean) / std`. Count values exceeding `anomaly_zscore` threshold. Sum across columns.

**NaN ratio**: `df.isna().sum().sum() / df.size`.

**is_healthy**: `staleness_hours <= max_staleness_hours and completeness >= min_completeness and nan_ratio <= nan_ratio_threshold`.

**issues**: Human-readable list of all threshold violations.

`check_all()` globs `data_dir/**/*.parquet`, applies `freq_map` overrides (key = stem, e.g. `{"BTC_1h": "1h", "ETH_derivatives": "4h"}`), returns sorted by `is_healthy` ascending (unhealthy first).

`summary()` returns `{"total": N, "healthy": M, "unhealthy": N-M, "worst_staleness_hours": float, "worst_completeness": float}`.

### Tests (~25)

- Staleness: fresh file → healthy, stale file → unhealthy, no timestamp column → fallback to mtime
- Completeness: full data → 1.0, half-gap data → ~0.5, single row → clamped
- Anomalies: normal data → 0, spike inserted → detected, all-constant → 0
- NaN ratio: clean data → 0.0, 10% NaN → 0.1, all NaN → 1.0
- is_healthy: all pass → True, any fail → False, boundary values
- check_all: multiple files, freq_map override, empty directory → []
- summary: aggregation correct, zero files handled
- Edge cases: empty parquet, non-parquet file skipped, missing columns

---

## Task 2: Latency Tracker

**Registry**: `latency-aware-execution` (execution.json)

**Create**: `src/sibyl/execution/latency_tracker.py`
**Test**: `tests/unit/execution/test_latency_tracker.py`

### Class: LatencyTracker

```python
@dataclass
class LatencyConfig:
    window: int = 200
    cost_multiplier_bps: float = 0.5
    high_latency_threshold_ms: float = 500.0

@dataclass(frozen=True)
class LatencyStats:
    exchange: str
    count: int
    mean_ms: float
    median_ms: float
    p95_ms: float
    p99_ms: float
    estimated_cost_bps: float

class LatencyTracker:
    def __init__(self, config: LatencyConfig | None = None) -> None: ...
    def record(self, exchange: str, latency_ms: float) -> None: ...
    def get_stats(self, exchange: str) -> LatencyStats | None: ...
    def get_all_stats(self) -> dict[str, LatencyStats]: ...
    def estimated_cost_bps(self, exchange: str) -> float: ...
    def is_high_latency(self, exchange: str) -> bool: ...
    def save(self, path: str | Path) -> None: ...
    @classmethod
    def load(cls, path: str | Path) -> LatencyTracker: ...
```

### Algorithm

Per-exchange `deque(maxlen=window)` of float latency_ms values. Stats computed on demand:

```
sorted_vals = sorted(buffer)
median = sorted_vals[n // 2]
p95 = sorted_vals[int(n * 0.95)]
p99 = sorted_vals[int(n * 0.99)]
mean = sum(buffer) / n
estimated_cost_bps = cost_multiplier_bps * p95 / 100.0
```

The `/ 100.0` baseline means: 100ms latency → `cost_multiplier_bps` of added cost. Higher latency → proportionally more cost. This is a linear model (deliberately simple for L2 — data will inform whether nonlinear is needed in L5).

`is_high_latency()` returns `p95 > high_latency_threshold_ms`.

`get_stats()` returns `None` if fewer than 2 observations (need at least 2 for meaningful percentiles).

### Persistence

Follow KyleLambda pattern exactly:

```python
def save(self, path):
    data = {
        "config": asdict(self._config),
        "buffers": {ex: list(buf) for ex, buf in self._buffers.items()},
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2))

@classmethod
def load(cls, path):
    raw = json.loads(Path(path).read_text())
    config = LatencyConfig(**raw.get("config", {}))
    tracker = cls(config)
    for ex, vals in raw.get("buffers", {}).items():
        tracker._buffers[ex] = deque(vals, maxlen=config.window)
    return tracker
```

### Integration

Standalone module. No wiring in L2. Future: TradeExecutor records latency around `client.create_order()`, `estimated_cost_bps()` feeds into cost models.

### Tests (~25)

- Record: single observation, multiple exchanges, window overflow drops oldest
- Stats: correct mean/median/p95/p99, minimum 2 obs required, None when empty
- Cost: linear scaling, zero latency → zero cost, high latency flagged
- is_high_latency: below threshold → False, above → True, empty → False
- Persistence: save/load roundtrip, empty tracker save/load, corrupted JSON guard
- Edge cases: single observation → None stats, all same value, negative latency clamped to 0

---

## Task 3: P&L Attributor

**Registry**: `live-pnl-attribution` (monitoring.json)

**Create**: `src/sibyl/monitoring/pnl_attribution.py`
**Test**: `tests/unit/monitoring/test_pnl_attribution.py`

### Classes

```python
@dataclass(frozen=True)
class TradeAttribution:
    contract_id: str
    side: str
    gross_edge_cents: int
    execution_cost_cents: int
    timing_cost_cents: int
    net_edge_cents: int
    realized_pnl_cents: int | None  # None until settlement
    edge_captured_pct: float | None  # None until settlement

@dataclass(frozen=True)
class AttributionSummary:
    period: str
    trade_count: int
    gross_edge_total: int
    execution_cost_total: int
    timing_cost_total: int
    net_edge_total: int
    realized_pnl_total: int
    edge_capture_rate: float | None
    cost_as_pct_of_edge: float | None

class PnLAttributor:
    def __init__(self) -> None: ...
    def attribute_trade(
        self,
        contract_id: str,
        side: str,
        predicted_prob: float,
        market_price_cents: int,
        fill_price_cents: int,
        signal_time: float,
        fill_time: float,
        mid_at_fill_cents: int,
    ) -> TradeAttribution: ...
    def add_settlement(self, contract_id: str, realized_pnl_cents: int) -> None: ...
    def summarize(self, *, period: str = "all") -> list[AttributionSummary]: ...
    def save(self, path: str | Path) -> None: ...
    @classmethod
    def load(cls, path: str | Path) -> PnLAttributor: ...
```

### Algorithm

**Decomposition** (all in integer cents):

```python
gross_edge_cents = abs(round(predicted_prob * 100) - market_price_cents)
timing_cost_cents = abs(mid_at_fill_cents - market_price_cents)
execution_cost_cents = abs(fill_price_cents - mid_at_fill_cents)
net_edge_cents = gross_edge_cents - execution_cost_cents - timing_cost_cents
```

- `gross_edge_cents`: The model saw this much edge at signal time. Always positive.
- `timing_cost_cents`: Market moved between signal and fill. Always positive (cost).
- `execution_cost_cents`: Spread + impact at fill time. Always positive (cost).
- `net_edge_cents`: What's left after costs. Can be negative (costs exceeded edge).

**Settlement**: `add_settlement()` updates stored attribution with `realized_pnl_cents` and computes `edge_captured_pct = realized_pnl_cents / gross_edge_cents` (guard division by zero → None).

**Summarize**: Groups by period. `"all"` → single summary. `"daily"` → group by `datetime.fromtimestamp(signal_time).strftime("%Y-%m-%d")`.

- `edge_capture_rate = realized_pnl_total / gross_edge_total` (only for settled trades)
- `cost_as_pct_of_edge = (execution_cost_total + timing_cost_total) / gross_edge_total` (None if gross_edge_total == 0)

Internal storage: `_trades: list[TradeAttribution]` for all attributed trades. `_settlements: dict[str, int]` mapping contract_id → realized_pnl_cents.

### Tests (~30)

- Attribute: basic decomposition sums correctly, gross_edge always positive, costs always positive
- Components: zero timing cost when mid didn't move, zero execution cost when filled at mid
- Net edge: positive when costs small, negative when costs exceed edge, zero when equal
- Settlement: add_settlement updates edge_captured_pct, multiple trades same contract
- Summarize: single period, daily grouping, empty → empty list, all-unsettled → None capture rate
- cost_as_pct_of_edge: typical values, zero gross edge → None, 100% cost → 1.0
- Persistence: save/load roundtrip, handles settlements, empty attributor
- Edge cases: predicted_prob=0.0, predicted_prob=1.0, market_price=0 guard, same signal_time and fill_time

---

## Task 4: Transaction Cost Analyzer

**Registry**: `slippage-attribution` + `post-trade-tca` (execution.json)

**Create**: `src/sibyl/monitoring/transaction_cost.py`
**Test**: `tests/unit/monitoring/test_transaction_cost.py`

### Classes

```python
@dataclass(frozen=True)
class SlippageDecomposition:
    contract_id: str
    side: str
    exchange: str
    spread_bps: float
    timing_bps: float
    impact_bps: float
    total_bps: float
    delay_seconds: float

@dataclass(frozen=True)
class TCAReport:
    period: str
    trade_count: int
    mean_spread_bps: float
    mean_timing_bps: float
    mean_impact_bps: float
    mean_total_bps: float
    median_total_bps: float
    p95_total_bps: float
    cost_per_contract_cents: float

class TransactionCostAnalyzer:
    def __init__(self) -> None: ...
    def record_trade(
        self,
        contract_id: str,
        side: str,
        signal_mid_cents: int,
        signal_spread_cents: int,
        fill_price_cents: int,
        fill_mid_cents: int,
        signal_time: float,
        fill_time: float,
        *,
        quantity: int = 1,
        exchange: str = "kalshi",
    ) -> SlippageDecomposition: ...
    def get_report(self, *, period: str = "all") -> TCAReport | None: ...
    def get_report_by_exchange(self) -> dict[str, TCAReport]: ...
    def get_outliers(self, *, threshold_bps: float = 50.0) -> list[SlippageDecomposition]: ...
    def save(self, path: str | Path) -> None: ...
    @classmethod
    def load(cls, path: str | Path) -> TransactionCostAnalyzer: ...
```

### Algorithm

**3-way slippage decomposition** (extends Perold/Bacidore from ImplementationShortfallTracker):

```python
mid = signal_mid_cents
if mid == 0:
    return None  # division guard

spread_bps = (signal_spread_cents / 2) / mid * 10_000
timing_bps = abs(fill_mid_cents - signal_mid_cents) / mid * 10_000

if side == "buy":
    impact_bps = (fill_price_cents - fill_mid_cents) / mid * 10_000
else:
    impact_bps = (fill_mid_cents - fill_price_cents) / mid * 10_000

total_bps = spread_bps + timing_bps + impact_bps
delay_seconds = fill_time - signal_time
```

This is a **finer decomposition** than ImplementationShortfallTracker's 2-way:
- ShortfallTracker: `delay_bps` (= half-spread) + `impact_bps` (= remainder)
- TCA: `spread_bps` + `timing_bps` (market drift) + `impact_bps` (execution-only)

The existing tracker lumps timing into impact. TCA separates them — timing is market movement you can't control, impact is execution quality you can improve.

**Reports**: Computed from `_history: list[SlippageDecomposition]`. Percentiles via sorted array. `cost_per_contract_cents = mean_total_bps * avg_mid / 10_000`.

**Outliers**: Trades where `total_bps > threshold_bps`. Returned sorted by total_bps descending.

**By-exchange**: Filter history by exchange, compute separate TCAReport for each.

### Tests (~30)

- Record: basic 3-way decomposition, buy vs sell sign conventions, zero spread
- Components: spread correct for various spreads, timing correct for various drifts, impact correct
- Consistency: total_bps = spread + timing + impact always
- Report: mean/median/p95 correct, empty → None, single trade → median = value
- By-exchange: separate reports for kalshi/polymarket, missing exchange → empty
- Outliers: threshold filtering, sorted descending, empty when all below threshold
- Comparison with ShortfallTracker: TCA spread_bps ≈ ShortfallTracker delay_bps, TCA timing+impact ≈ ShortfallTracker impact
- Persistence: save/load roundtrip, empty analyzer
- Edge cases: zero mid guard, negative delay_seconds, fill at mid → zero impact

---

## Task 5: Registry Updates

**Modify**: `research/categories/monitoring.json`
- `data-quality-monitoring` → `"status": "implemented"`, `"implemented_at": "2026-02-25"`, `"implemented_in_session": "L2"`
- `live-pnl-attribution` → `"status": "implemented"`, `"implemented_at": "2026-02-25"`, `"implemented_in_session": "L2"`

**Modify**: `research/categories/execution.json`
- `slippage-attribution` → `"status": "implemented"`, `"implemented_at": "2026-02-25"`, `"implemented_in_session": "L2"`
- `post-trade-tca` → `"status": "implemented"`, `"implemented_at": "2026-02-25"`, `"implemented_in_session": "L2"`
- `latency-aware-execution` → `"status": "implemented"`, `"implemented_at": "2026-02-25"`, `"implemented_in_session": "L2"`

---

## Execution Order

Tasks are independent. Recommended order: 1 → 2 → 3 → 4 → 5 (simplest first, building familiarity with patterns).

## Patterns to Follow

| Pattern | Reference File |
|---------|---------------|
| Monitoring module | `src/sibyl/monitoring/implementation_shortfall.py` (frozen dataclasses + tracker + JSON persistence) |
| Execution module | `src/sibyl/execution/kyle_lambda.py` (dataclass config + deque ring buffer + save/load) |
| Parquet reading | `src/sibyl/domains/crypto/data/ohlcv_fetcher.py` (pyarrow parquet) |

## Verification

After each task:
```bash
uv run pytest tests/unit/<path> -v          # Task tests pass
uv run ruff check <new_file>                # Lint clean
uv run pytest tests/ -q                     # Full suite — no regressions
```

After all tasks:
```bash
uv run pytest tests/ -q                     # 5462+ tests pass (5352 + ~110 new)
```

## Registry Updates

| Category File | Item | Session |
|---------------|------|---------|
| `monitoring.json` | `data-quality-monitoring` | L2 |
| `monitoring.json` | `live-pnl-attribution` | L2 |
| `execution.json` | `slippage-attribution` | L2 |
| `execution.json` | `post-trade-tca` | L2 |
| `execution.json` | `latency-aware-execution` | L2 |
