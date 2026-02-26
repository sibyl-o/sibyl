# N1: Mixed High-ROI Phase — Design Document

## Goal

Implement 4 research items cherry-picked across categories for maximum paper trading ROI impact: regime-gated execution, upgraded VPIN toxicity, fill probability prediction, and realized volatility measures with jump detection.

## Scope

4 registry items:
- `regime-execution-tactics` (strategy) — regime-conditional min_edge and Kelly scaling
- `vpin-v2` (microstructure) — Bulk Volume Classification upgrade to VPIN
- `fill-probability` (execution) — logistic model for limit order fill prediction
- `realized-measures` (microstructure) — realized kernels, bipower variation, jump detection

## Architecture

### Task 1: Regime Execution Tactics

**Paper**: Regime-dependent execution is standard in systematic trading (Ang & Timmermann 2012).

**Core idea**: Replace fixed `min_edge_cents=8` with regime-conditional thresholds. Bull regimes (trending) require more edge (trends are noisy); bear regimes allow tighter entries (mean-reversion sharper); neutral uses baseline.

**Class**: `RegimeExecutionTactics` in `src/sibyl/trading/regime_tactics.py`

```python
@dataclass(frozen=True)
class RegimeTacticsConfig:
    bull_min_edge_mult: float = 1.25    # 8 * 1.25 = 10c in bull
    neutral_min_edge_mult: float = 1.0  # 8c baseline
    bear_min_edge_mult: float = 0.75    # 8 * 0.75 = 6c in bear
    bull_kelly_scale: float = 0.8       # reduce sizing in trending
    neutral_kelly_scale: float = 1.0
    bear_kelly_scale: float = 0.6       # reduce sizing in volatile bear
    unknown_regime_mult: float = 1.0    # fallback when no regime available

class RegimeExecutionTactics:
    def __init__(self, config: RegimeTacticsConfig | None = None) -> None: ...
    def adjust_min_edge(self, regime: int | None, base_min_edge: int) -> int: ...
    def adjust_kelly_cap(self, regime: int | None, base_kelly_cap: float) -> float: ...
    def adjust(self, regime: int | None, base_min_edge: int, base_kelly_cap: float) -> tuple[int, float]: ...
```

**Integration**: Wire into `DirectionalStrategy.generate_signals()` — reads `hmm_regime` from `full_output` context, adjusts min_edge and kelly_cap before entry decision. Opt-in via `use_regime_tactics: bool = False` in DirectionalStrategyConfig.

**Key decisions**:
- Multiplier-based (not absolute values) so it scales with any base min_edge
- HMM regime mapping: 0=bull, 1=neutral, 2=bear (matching existing convention)
- None regime → neutral fallback (safe default)
- ~60 LOC implementation

### Task 2: VPIN v2 (Bulk Volume Classification)

**Paper**: Easley, Lopez de Prado, O'Hara (2012) "Flow Toxicity and Liquidity in a High-Frequency World"

**Core idea**: Current VPIN uses tick rule (close > open → buy) for volume classification. BVC uses the CDF of price changes within volume buckets to probabilistically assign buy/sell, which is more accurate especially in prediction markets where tick sizes are coarse.

**Modification**: Extend existing `src/sibyl/risk/vpin_gate.py`

```python
class BulkVolumeClassifier:
    """Probabilistic buy/sell classification via normal CDF."""
    def __init__(self, vol_window: int = 50) -> None: ...
    def classify(self, price_change: float, volume: float) -> tuple[float, float]:
        """Returns (buy_volume, sell_volume) using V_buy = V * Phi(dP/sigma)."""
        ...
    def update_vol(self, price_change: float) -> None: ...
```

**VPINEstimator changes**:
- New parameter: `classification: Literal["tick", "bvc"] = "tick"` (backwards-compatible default)
- `update()` dispatches to tick-rule or BVC based on classification
- BVC uses `math.erfc` for normal CDF (no scipy, matching project convention)
- Rolling vol via Welford online algorithm (already used in CUSUMDetector)

**Key decisions**:
- Keep tick-rule as default for backwards compat; new configs can opt into BVC
- No new class hierarchy — just a helper + parameter on existing VPINEstimator
- ~80 LOC for BulkVolumeClassifier + VPINEstimator modifications

### Task 3: Fill Probability Model

**Paper**: Cont, Stoikov & Talreja (2010) "A Stochastic Model for Order Book Dynamics"

**Core idea**: Predict P(fill | spread, depth, vol, size, horizon) to decide IOC vs limit order routing. A simple logistic model with 5 features, trained from historical fill/cancel outcomes.

**File**: `src/sibyl/execution/fill_probability.py`

```python
@dataclass(frozen=True)
class FillRecord:
    spread_bps: float
    depth_ratio: float      # near_depth / far_depth
    mid_volatility: float   # rolling mid-price vol
    order_size_pct: float   # order_size / near_side_depth
    time_horizon_s: float   # seconds until cancel/fill
    filled: bool            # outcome

class FillProbabilityModel:
    def __init__(self, learning_rate: float = 0.01, l2_reg: float = 0.01) -> None: ...
    def fit(self, records: list[FillRecord], max_iter: int = 1000) -> None: ...
    def predict(self, spread_bps: float, depth_ratio: float, mid_vol: float,
                size_pct: float, horizon_s: float) -> float: ...
    def save(self, path: str) -> None: ...
    @classmethod
    def load(cls, path: str) -> FillProbabilityModel: ...
```

**Algorithm**: Logistic regression with L2 regularization, implemented in pure numpy (~50 LOC). No sklearn dependency.

```
z = X @ w + b
p = sigmoid(z)
loss = -mean(y*log(p) + (1-y)*log(1-p)) + l2_reg * ||w||^2
gradient descent: w -= lr * (X.T @ (p - y) / n + 2*l2_reg*w)
```

Features are z-score normalized (mean/std stored for inference). Coefficients + normalization params saved as JSON.

**Key decisions**:
- Pure numpy logistic regression — no sklearn dependency, simple and interpretable
- 5 features are sufficient for fill prediction (spread and depth dominate)
- Standalone module — not wired into executor yet (future: auto-route IOC vs limit)
- ~120 LOC

### Task 4: Realized Measures

**Paper**: Barndorff-Nielsen & Shephard (2004) "Power and Bipower Variation", Barndorff-Nielsen et al. (2008) "Realized Kernels"

**Core idea**: Compute realized volatility, bipower variation, and detect jumps from intraday returns. Jump detection signals regime changes that warrant wider entry thresholds.

**File**: `src/sibyl/domains/crypto/features/realized_measures.py`

```python
class RealizedMeasuresExtractor:
    def __init__(self, *, interval: str = "1d") -> None: ...
    def extract(self, close: np.ndarray) -> dict[str, float]: ...
    def feature_names(self) -> list[str]: ...
```

Returns 5 features:
- `realized_vol`: sqrt(sum(r_i^2)) — standard realized volatility
- `realized_kernel`: Barndorff-Nielsen flat-top kernel (Parzen weight function, bandwidth = ceil(n^(2/3)))
- `bipower_var`: mu_1^{-2} * sum(|r_i| * |r_{i-1}|) — robust to jumps
- `jump_ratio`: (RV - BV) / RV — positive when jumps present
- `jump_detected`: binary, 1 if jump_ratio > threshold (Z-test at 99%)

**Integration**: Wire into `CryptoFeatureExtractor.extract()` as `_realized_measure_features()`. Feature count: 113 → 118.

**Key decisions**:
- Uses hourly close prices (matching existing OHLCV data)
- Lookback: 24 bars (1 day of hourly data) for realized measures
- Parzen kernel for realized kernel (optimal for noise robustness)
- mu_1 = sqrt(2/pi) ≈ 0.7979 (expected value of |N(0,1)|)
- Jump Z-test: (RV - BV) / sqrt(max(0, Θ*QV)) where Θ = pi^2/4 + pi - 5, QV = realized quarticity
- Interval-aware via `_bars()` (matching LiquidityFeatureExtractor pattern)
- ~100 LOC

## Patterns to Follow

| Pattern | Reference File |
|---------|---------------|
| Feature sub-extractor | `src/sibyl/domains/crypto/features/liquidity_features.py` |
| Risk module extension | `src/sibyl/risk/vpin_gate.py` (existing VPIN) |
| Execution module | `src/sibyl/execution/kyle_lambda.py` (dataclass config + model + persistence) |
| Strategy config opt-in | `src/sibyl/trading/directional.py` (use_settlement_boost pattern) |
| Welford online stats | `src/sibyl/monitoring/cusum_detector.py` |

## Testing Strategy

- Regime tactics: ~20 tests (multiplier math, all 3 regimes, None fallback, edge cases, config validation)
- VPIN v2: ~20 tests (BVC classification, normal CDF, vol update, VPIN with BVC vs tick, backwards compat)
- Fill probability: ~25 tests (fit convergence, predict bounds, normalization, save/load, edge cases, perfect separation)
- Realized measures: ~25 tests (RV computation, kernel weights, bipower variation, jump detection, insufficient data, interval-aware)

## What This Does NOT Do

- No auto-wiring of fill probability into TradeExecutor (standalone, future work)
- No modification of existing DirectionalStrategy Kelly logic (regime tactics adjusts inputs, not formula)
- No new pip dependencies
- No training pipeline changes (realized measures are feature-only)

## Registry Updates

| Category File | Item | Status Change |
|---------------|------|---------------|
| `strategy.json` | `regime-execution-tactics` | proposed → implemented (N1) |
| `microstructure.json` | `vpin-v2` | proposed → implemented (N1) |
| `execution.json` | `fill-probability` | proposed → implemented (N1) |
| `microstructure.json` | `realized-measures` | proposed → implemented (N1) |
