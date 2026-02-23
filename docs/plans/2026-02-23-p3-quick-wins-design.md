# Phase 5: P3 Quick Wins — Design Document

**Date**: 2026-02-23
**Status**: Approved
**Items**: 8 P3 low-effort research registry items
**Session**: E5

## Goal

Implement 8 low-effort, high-value research items across training, risk, and monitoring. These items improve model training quality (De Prado AFML techniques), live risk management (gamma scaling, toxicity gating), and post-hoc analysis (adverse selection, alpha decay).

## Architecture

Three implementation batches organized by shared integration points:

```
Batch A: Training Pipeline          Batch B: Risk & Sizing         Batch C: Monitoring
───────────────────────             ──────────────────────         ─────────────────────
sample_weights.py                   expiry_scaler.py               adverse_selection.py
  ├─ compute_uniqueness()            ├─ ExpiryGammaScaler          ├─ AdverseSelectionAnalyzer
  └─ sequential_bootstrap()          │   (post-Kelly multiplier)    └─ CLI: sibyl monitor adv-sel
                                     │
    ↓ integrates into:              vpin_gate.py                   alpha_decay.py
  crypto/trainer.py                  ├─ VPINEstimator               ├─ AlphaDecayAnalyzer
  mlb/trainer.py                     └─ VPINCheckResult             └─ CLI: sibyl monitor alpha
  nhl/trainer.py                        (RiskManager Layer 2.5)
                                                                   liquidity_gate.py (modify)
                                    microarb.py                     └─ polymarket_volume_discount
                                     └─ IntraMarketMicroArbStrategy
                                        (standalone strategy)
```

## Batch A: Training Pipeline

### A1. Sample Uniqueness Weights

**File**: `src/sibyl/learning/sample_weights.py`
**Concept**: De Prado AFML Ch.4 — overlapping prediction labels cause correlated samples. Weight each sample by inverse average concurrency.

**Algorithm**:
1. For each sample i, define its label span [start_i, end_i] (signal time → contract expiry)
2. Count concurrent samples: c_t = number of active labels at each time t
3. Uniqueness_i = 1 / mean(c_t for t in [start_i, end_i])
4. Normalize so sum = n (preserves effective sample size)

**API**:
```python
def compute_uniqueness(
    label_start: np.ndarray,  # int64 timestamps (signal time)
    label_end: np.ndarray,    # int64 timestamps (contract expiry)
) -> np.ndarray:
    """Returns uniqueness weights, shape (n,), normalized to sum=n."""
```

**Integration**: Trainers multiply `decay_weights * uniqueness_weights` before XGBoost `sample_weight`. Opt-in flag `use_sample_uniqueness: bool = False`.

**Note for sports domains**: Games are typically non-overlapping within a day, so uniqueness ≈ 1.0 — harmless no-op. Crypto benefits most (multiple BTC/ETH contracts with overlapping expiry windows).

### A2. Sequential Bootstrap

**File**: `src/sibyl/learning/sample_weights.py` (same file)
**Concept**: AFML Ch.4 — standard bootstrap draws correlated samples together. Sequential bootstrap draws samples proportional to their uniqueness, producing IID-like resamples.

**Algorithm**:
1. Initialize empty draw set
2. For each draw position:
   - Compute average uniqueness of adding each candidate sample to the current set
   - Sample proportional to these uniqueness scores
3. Return indices array

**API**:
```python
def sequential_bootstrap(
    label_start: np.ndarray,
    label_end: np.ndarray,
    n_samples: int | None = None,  # None = same size as input
    random_state: int = 42,
) -> np.ndarray:
    """Returns bootstrap indices array, shape (n_samples,)."""
```

**Integration**: When enabled, each ensemble member in the 5-model diverse ensemble gets a different sequential bootstrap draw. Opt-in flag `use_sequential_bootstrap: bool = False`.

## Batch B: Risk & Sizing

### B1. Expiry Gamma Scaler

**File**: `src/sibyl/risk/expiry_scaler.py`
**Concept**: Binary contracts have extreme gamma near expiry — small price moves cause large P&L swings. Scale positions down as TTE → 0.

**Config**:
```python
@dataclass
class ExpiryScalerConfig:
    min_tte_hours: float = 1.0      # Below: hard block (scale=0)
    ramp_start_hours: float = 24.0  # Above: no scaling (scale=1)
    min_scale: float = 0.25         # Floor scale at min_tte boundary
```

**Scaling function**: Linear ramp from 1.0 at `ramp_start_hours` to `min_scale` at `min_tte_hours`. Returns 0.0 below `min_tte_hours`.

**Integration**: DirectionalStrategy applies scale after Kelly sizing, before Signal emit. TTE from `full_output.get("tte_days")`. Config fields on `DirectionalConfig`:
- `use_expiry_gamma_scaler: bool = False`
- `expiry_min_tte_hours: float = 1.0`
- `expiry_ramp_start_hours: float = 24.0`
- `expiry_min_scale: float = 0.25`

### B2. VPIN Toxicity Gate

**File**: `src/sibyl/risk/vpin_gate.py`
**Concept**: Volume-synchronized PIN (Easley, López de Prado, O'Hara 2012). Estimates probability of informed trading from order flow imbalance in volume-synchronized buckets.

**Algorithm**:
1. Aggregate trades into fixed-volume buckets (e.g., 50 contracts per bucket)
2. In each bucket, classify volume as buy/sell (tick rule or BBO comparison)
3. VPIN = mean(|V_buy - V_sell| / V_total) over rolling window of n buckets

**Config**:
```python
@dataclass
class VPINConfig:
    bucket_volume: int = 50
    n_buckets: int = 50
    toxicity_threshold: float = 0.7   # Block above
    scale_threshold: float = 0.5      # Scale between 0.5-0.7
    min_scale: float = 0.3            # Floor when scaling
```

**Integration**: Optional component in RiskManager. Checked between Layer 2 (PositionLimits) and Layer 3 (LiquidityGate). The estimator receives trade tick updates from the price feed/websocket. Paper mode: no tick data available, so VPIN is skipped (returns approved with scale=1.0).

### B3. Intra-Market Micro-Arbitrage Strategy

**File**: `src/sibyl/trading/microarb.py`
**Concept**: When YES ask + NO ask < 100¢ − fees on the same exchange, buying both guarantees profit at settlement.

**Detection**:
```
arb_edge = 100 - yes_ask - no_ask - 2 * fee_per_contract
if arb_edge > min_arb_edge_cents:
    emit Signal(YES buy) + Signal(NO buy)
```

**Config**:
```python
@dataclass
class MicroArbConfig(StrategyConfig):
    min_arb_edge_cents: int = 2       # Minimum edge after fees
    max_contracts_per_arb: int = 20   # Position cap per side
    fee_per_contract_cents: int = 1   # Per-side fee assumption
```

**Integration**: Standalone strategy extending `TradingStrategy`. Registered in strategy selector. CLI: `sibyl run --strategy microarb`.

## Batch C: Monitoring & Execution Intelligence

### C1. Adverse Selection Cost Measurement

**File**: `src/sibyl/monitoring/adverse_selection.py`
**Concept**: After each fill, measure how much the mid-price moved against our position at 5/15/60 minute horizons. High adverse selection → we're losing to informed traders.

**API**:
```python
class AdverseSelectionAnalyzer:
    def __init__(self, log_dir: str = "logs/trading"):
        self._engine = LogQueryEngine(log_dir)

    def analyze(
        self, lookback_minutes: list[int] | None = None,
    ) -> pd.DataFrame:
        """Returns per-fill adverse selection measurements.

        Columns: contract_id, fill_time, fill_side, fill_price,
                 mid_{N}m, adverse_selection_{N}m for each N in lookback.
        """

    def summary(self) -> dict[str, float]:
        """Aggregate stats: mean/median adverse selection by timeframe."""
```

**Integration**: `sibyl monitor adverse-selection` CLI subcommand. Pure analysis tool — no live trading integration. Could later feed into PaperMonitorEngine rules.

### C2. Alpha Decay Monitor

**File**: `src/sibyl/monitoring/alpha_decay.py`
**Concept**: Track how quickly our prediction edge (model_prob − market_price) decays from signal generation to settlement. Fast decay → signals are already priced in.

**API**:
```python
@dataclass
class AlphaDecayReport:
    mean_initial_edge_cents: float
    mean_edge_at_fill_cents: float
    mean_edge_at_settlement_cents: float
    estimated_half_life_minutes: float | None  # Exponential fit
    n_signals: int

class AlphaDecayAnalyzer:
    def __init__(self, log_dir: str = "logs/trading"):
        self._engine = LogQueryEngine(log_dir)

    def analyze(self) -> AlphaDecayReport:
        """Match signals → fills → settlements, compute edge decay."""
```

**Integration**: `sibyl monitor alpha-decay` CLI subcommand. Pure analysis. The half-life estimate helps decide optimal signal freshness parameters.

### C3. Polymarket Wash Trading Volume Discount

**File**: Modify `src/sibyl/risk/liquidity_gate.py`
**Concept**: Polymarket has documented wash trading activity. Discount reported volume when computing liquidity scores.

**Changes**:
1. Add `polymarket_volume_discount: float = 0.5` to `LiquidityConfig`
2. Add `exchange: str | None = None` parameter to `LiquidityGate.check()`
3. When `exchange == "polymarket"`, multiply volume by discount factor

## Testing Strategy

Each component gets its own test file following the existing `tests/unit/` structure:
- `tests/unit/learning/test_sample_weights.py` — uniqueness + bootstrap
- `tests/unit/risk/test_expiry_scaler.py` — gamma scaling
- `tests/unit/risk/test_vpin_gate.py` — VPIN estimation
- `tests/unit/trading/test_microarb.py` — micro-arb detection
- `tests/unit/monitoring/test_adverse_selection.py` — adverse selection analysis
- `tests/unit/monitoring/test_alpha_decay.py` — alpha decay analysis
- Modify `tests/unit/risk/test_liquidity_gate.py` — Polymarket discount

Expected: ~100-130 new tests across all 8 items.

## Files Summary

| File | Action | LOC Est. |
|------|--------|----------|
| `src/sibyl/learning/sample_weights.py` | CREATE | ~120 |
| `src/sibyl/risk/expiry_scaler.py` | CREATE | ~60 |
| `src/sibyl/risk/vpin_gate.py` | CREATE | ~150 |
| `src/sibyl/trading/microarb.py` | CREATE | ~120 |
| `src/sibyl/monitoring/adverse_selection.py` | CREATE | ~100 |
| `src/sibyl/monitoring/alpha_decay.py` | CREATE | ~100 |
| `src/sibyl/risk/liquidity_gate.py` | MODIFY | ~15 |
| `src/sibyl/trading/directional.py` | MODIFY | ~30 |
| `src/sibyl/risk/risk_manager.py` | MODIFY | ~30 |
| `src/sibyl/domains/crypto/trainer.py` | MODIFY | ~30 |
| `src/sibyl/cli/__init__.py` | MODIFY | ~40 |
| 7 test files | CREATE | ~700 |
