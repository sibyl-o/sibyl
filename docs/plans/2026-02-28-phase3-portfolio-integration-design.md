# Phase 3: Portfolio Integration Design

## Goal

Wire existing allocation components (HRP, EntropyPooling, CorrelationRegime) into
the trading pipeline and extend the OpsDashboard with equity + allocation views.

## Context

All core components already exist:
- `HRPAllocator` — `src/sibyl/trading/hrp_allocator.py` (Lopez de Prado 2016)
- `EntropyPoolingAllocator` — `src/sibyl/trading/portfolio_allocator.py` (Meucci 2008)
- `CorrelationRegimeDetector` — `src/sibyl/learning/correlation_regime.py` (3-state HMM)
- `MultiDomainBacktester` — `src/sibyl/backtesting/multi_domain.py`
- `OpsDashboard` — `src/sibyl/monitoring/ops_dashboard.py` (8 endpoints, vanilla JS)

Phase 3 is glue: orchestrate these into a unified allocation pipeline and surface
results in the dashboard.

## Architecture

```
Trade Logs → PortfolioOrchestrator → HRP weights → allocation.json
                    ↓                      ↑
         CorrelationRegimeDetector   EntropyPooling views (optional)
                                           ↓
                                    LiveTrader reads allocation.json
                                    → per-domain bankroll caps
```

## Component A: PortfolioOrchestrator

**File**: `src/sibyl/trading/portfolio_orchestrator.py` (~300 lines)

### Responsibilities
1. Collect P&L return streams from trade logs per domain
2. Compute daily return series (prediction markets: trade P&L / bankroll; equities: position MTM)
3. Run `HRPAllocator.allocate(returns)` → per-domain weights
4. Optionally apply `EntropyPoolingAllocator` with model-confidence views
5. Check `CorrelationRegimeDetector` — high-correlation regime (state 2) scales exposure down
6. Write `data/allocation.json`

### Output Format (`data/allocation.json`)
```json
{
  "updated_at": "2026-02-28T12:00:00Z",
  "total_bankroll_cents": 2000000,
  "correlation_regime": 1,
  "exposure_factor": 1.0,
  "domains": {
    "nfl": {"weight": 0.15, "bankroll_cents": 300000},
    "crypto": {"weight": 0.20, "bankroll_cents": 400000},
    "economics": {"weight": 0.10, "bankroll_cents": 200000},
    "mlb": {"weight": 0.12, "bankroll_cents": 240000},
    "nhl": {"weight": 0.13, "bankroll_cents": 260000},
    "weather": {"weight": 0.10, "bankroll_cents": 200000},
    "equities": {"weight": 0.20, "bankroll_cents": 400000}
  }
}
```

### CLI
```bash
sibyl allocate --total-bankroll 2000000  # $20K
sibyl allocate --total-bankroll 2000000 --entropy-views  # With model views
```

## Component B: AllocationReader + LiveTrader Integration

**Modification**: `src/sibyl/execution/live_trader.py`

- Add `allocation_path: str = ""` to `LiveTraderConfig`
- At startup and periodically, read `allocation.json`
- Per-domain: if allocated bankroll < current exposure, skip new trades (soft cap)
- No change to constructor signature — purely opt-in via config

## Component C: OpsDashboard Extensions

**Modifications**: `ops_dashboard.py` + `dashboard.html`

### New Endpoints
- `GET /api/equities` — equity paper state, holdings, Claude analyses
- `GET /api/allocation` — current HRP weights, correlation regime, rebalance info

### New Dashboard Sections
- **Equity Portfolio**: holdings table (ticker, shares, cost basis, current price, P&L), sector breakdown
- **Portfolio Allocation**: domain weight bar chart, correlation regime badge, next rebalance countdown

### New Reader Methods
- `DashboardDataReader.read_equities()` — reads equity paper state + analyses parquet
- `DashboardDataReader.read_allocation()` — reads `data/allocation.json`

## Component D: Config Schema

**Modification**: `src/sibyl/config/schema.py`

```toml
[allocation]
enabled = true
total_bankroll_cents = 2_000_000
rebalance_interval_days = 30
use_entropy_pooling = false
correlation_regime_scaling = true
high_corr_exposure_factor = 0.7
```

## File Summary

| File | Action | Est. Lines |
|------|--------|-----------|
| `src/sibyl/trading/portfolio_orchestrator.py` | NEW | ~300 |
| `src/sibyl/config/schema.py` | MODIFY | +30 |
| `src/sibyl/execution/live_trader.py` | MODIFY | +40 |
| `src/sibyl/monitoring/ops_dashboard.py` | MODIFY | +120 |
| `src/sibyl/monitoring/static/dashboard.html` | MODIFY | +150 |
| `tests/unit/trading/test_portfolio_orchestrator.py` | NEW | ~400 |
| `tests/unit/monitoring/test_ops_dashboard.py` | MODIFY | +80 |

**Totals**: ~2 new files, 4 modified files, ~1,120 new lines, ~80-100 new tests
