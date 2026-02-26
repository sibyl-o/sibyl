# N1: Mixed High-ROI Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task.

**Goal:** Implement 4 research items for maximum paper trading ROI: regime-gated execution, VPIN-v2 (BVC), fill probability model, and realized measures with jump detection.

**Architecture:** 4 independent modules — 1 strategy enhancement (regime tactics), 1 risk module upgrade (VPIN BVC), 1 execution model (fill probability), 1 feature sub-extractor (realized measures). All pure numpy/math, no new dependencies.

**Tech Stack:** Python 3.13, numpy, math (erfc for normal CDF), pytest, dataclasses

---

## Files to Create/Modify

| File | Action | Task | Description |
|------|--------|------|-------------|
| `src/sibyl/trading/regime_tactics.py` | CREATE | 1 | RegimeTacticsConfig + RegimeExecutionTactics (~60 LOC) |
| `tests/unit/trading/test_regime_tactics.py` | CREATE | 1 | ~20 tests |
| `src/sibyl/risk/vpin_gate.py` | MODIFY | 2 | Add BulkVolumeClassifier, extend VPINEstimator with classification param (~80 LOC added) |
| `tests/unit/risk/test_vpin_gate.py` | MODIFY | 2 | Add ~20 BVC tests |
| `src/sibyl/execution/fill_probability.py` | CREATE | 3 | FillRecord + FillProbabilityModel (~120 LOC) |
| `tests/unit/execution/test_fill_probability.py` | CREATE | 3 | ~25 tests |
| `src/sibyl/domains/crypto/features/realized_measures.py` | CREATE | 4 | RealizedMeasuresExtractor (~100 LOC) |
| `src/sibyl/domains/crypto/features/extractor.py` | MODIFY | 4 | Wire 5 realized features, feature count 113 → 118 |
| `tests/unit/domains/crypto/test_realized_measures.py` | CREATE | 4 | ~25 tests |
| `research/categories/strategy.json` | MODIFY | 5 | regime-execution-tactics → implemented |
| `research/categories/microstructure.json` | MODIFY | 5 | vpin-v2, realized-measures → implemented |
| `research/categories/execution.json` | MODIFY | 5 | fill-probability → implemented |

---

## Task 1: Regime Execution Tactics

**Files:**
- Create: `src/sibyl/trading/regime_tactics.py`
- Test: `tests/unit/trading/test_regime_tactics.py`

### Class: RegimeExecutionTactics

```python
"""Regime-conditional execution parameter adjustment.

Adjusts min_edge and Kelly cap based on HMM regime state:
- Bull (0): require more edge (trends noisy), reduce sizing
- Neutral (1): use baseline
- Bear (2): tighter entries (mean-reversion), reduce sizing further

Multiplier-based so it scales with any base min_edge.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RegimeTacticsConfig:
    """Multipliers applied to base min_edge and Kelly cap per regime."""

    bull_min_edge_mult: float = 1.25
    neutral_min_edge_mult: float = 1.0
    bear_min_edge_mult: float = 0.75
    bull_kelly_scale: float = 0.8
    neutral_kelly_scale: float = 1.0
    bear_kelly_scale: float = 0.6
    unknown_regime_mult: float = 1.0
    unknown_kelly_scale: float = 1.0

    def __post_init__(self) -> None:
        for field_name in (
            "bull_min_edge_mult", "neutral_min_edge_mult", "bear_min_edge_mult",
            "unknown_regime_mult",
        ):
            if getattr(self, field_name) <= 0:
                raise ValueError(f"{field_name} must be > 0")
        for field_name in (
            "bull_kelly_scale", "neutral_kelly_scale", "bear_kelly_scale",
            "unknown_kelly_scale",
        ):
            v = getattr(self, field_name)
            if not 0 < v <= 1.0:
                raise ValueError(f"{field_name} must be in (0, 1.0], got {v}")


class RegimeExecutionTactics:
    """Adjusts execution parameters based on HMM regime."""

    # Regime index convention (matches HMMRegimeDetector)
    BULL = 0
    NEUTRAL = 1
    BEAR = 2

    def __init__(self, config: RegimeTacticsConfig | None = None) -> None:
        self._config = config or RegimeTacticsConfig()

    @property
    def config(self) -> RegimeTacticsConfig:
        return self._config

    def _edge_mult(self, regime: int | None) -> float:
        if regime is None:
            return self._config.unknown_regime_mult
        c = self._config
        return {0: c.bull_min_edge_mult, 1: c.neutral_min_edge_mult,
                2: c.bear_min_edge_mult}.get(regime, c.unknown_regime_mult)

    def _kelly_mult(self, regime: int | None) -> float:
        if regime is None:
            return self._config.unknown_kelly_scale
        c = self._config
        return {0: c.bull_kelly_scale, 1: c.neutral_kelly_scale,
                2: c.bear_kelly_scale}.get(regime, c.unknown_kelly_scale)

    def adjust_min_edge(self, regime: int | None, base_min_edge: int) -> int:
        """Return adjusted min_edge_cents (always >= 1)."""
        return max(1, round(base_min_edge * self._edge_mult(regime)))

    def adjust_kelly_cap(self, regime: int | None, base_kelly_cap: float) -> float:
        """Return adjusted Kelly cap (always > 0)."""
        return max(0.01, base_kelly_cap * self._kelly_mult(regime))

    def adjust(
        self, regime: int | None, base_min_edge: int, base_kelly_cap: float,
    ) -> tuple[int, float]:
        """Return (adjusted_min_edge, adjusted_kelly_cap)."""
        return self.adjust_min_edge(regime, base_min_edge), self.adjust_kelly_cap(regime, base_kelly_cap)
```

### Tests (~20)

```python
"""Tests for RegimeExecutionTactics."""

from __future__ import annotations

import pytest

from sibyl.trading.regime_tactics import RegimeExecutionTactics, RegimeTacticsConfig


class TestRegimeTacticsConfig:
    def test_defaults(self):
        c = RegimeTacticsConfig()
        assert c.bull_min_edge_mult == 1.25
        assert c.neutral_min_edge_mult == 1.0
        assert c.bear_min_edge_mult == 0.75
        assert c.bull_kelly_scale == 0.8
        assert c.neutral_kelly_scale == 1.0
        assert c.bear_kelly_scale == 0.6

    def test_frozen(self):
        c = RegimeTacticsConfig()
        with pytest.raises(AttributeError):
            c.bull_min_edge_mult = 2.0  # type: ignore[misc]

    def test_negative_edge_mult_rejected(self):
        with pytest.raises(ValueError, match="bull_min_edge_mult"):
            RegimeTacticsConfig(bull_min_edge_mult=-1.0)

    def test_zero_edge_mult_rejected(self):
        with pytest.raises(ValueError, match="bear_min_edge_mult"):
            RegimeTacticsConfig(bear_min_edge_mult=0.0)

    def test_kelly_scale_above_one_rejected(self):
        with pytest.raises(ValueError, match="bull_kelly_scale"):
            RegimeTacticsConfig(bull_kelly_scale=1.5)

    def test_kelly_scale_zero_rejected(self):
        with pytest.raises(ValueError, match="neutral_kelly_scale"):
            RegimeTacticsConfig(neutral_kelly_scale=0.0)


class TestRegimeExecutionTactics:
    @pytest.fixture()
    def tactics(self):
        return RegimeExecutionTactics()

    def test_bull_widens_min_edge(self, tactics):
        assert tactics.adjust_min_edge(0, 8) == 10  # 8 * 1.25 = 10

    def test_neutral_keeps_min_edge(self, tactics):
        assert tactics.adjust_min_edge(1, 8) == 8

    def test_bear_tightens_min_edge(self, tactics):
        assert tactics.adjust_min_edge(2, 8) == 6  # 8 * 0.75 = 6

    def test_none_regime_uses_neutral(self, tactics):
        assert tactics.adjust_min_edge(None, 8) == 8  # unknown = 1.0

    def test_unknown_regime_int_uses_fallback(self, tactics):
        assert tactics.adjust_min_edge(99, 8) == 8

    def test_min_edge_floor_at_one(self, tactics):
        assert tactics.adjust_min_edge(2, 1) >= 1  # 1 * 0.75 = 0.75 → 1

    def test_bull_reduces_kelly(self, tactics):
        assert tactics.adjust_kelly_cap(0, 0.25) == pytest.approx(0.20)

    def test_neutral_keeps_kelly(self, tactics):
        assert tactics.adjust_kelly_cap(1, 0.25) == pytest.approx(0.25)

    def test_bear_reduces_kelly_more(self, tactics):
        assert tactics.adjust_kelly_cap(2, 0.25) == pytest.approx(0.15)

    def test_kelly_floor_at_one_percent(self, tactics):
        assert tactics.adjust_kelly_cap(2, 0.01) >= 0.01

    def test_adjust_returns_tuple(self, tactics):
        edge, kelly = tactics.adjust(0, 8, 0.25)
        assert edge == 10
        assert kelly == pytest.approx(0.20)

    def test_custom_config(self):
        config = RegimeTacticsConfig(bull_min_edge_mult=2.0, bear_kelly_scale=0.5)
        tactics = RegimeExecutionTactics(config)
        assert tactics.adjust_min_edge(0, 8) == 16
        assert tactics.adjust_kelly_cap(2, 0.25) == pytest.approx(0.125)

    def test_config_accessible(self, tactics):
        assert tactics.config.bull_min_edge_mult == 1.25

    def test_large_base_edge(self, tactics):
        assert tactics.adjust_min_edge(0, 100) == 125
```

### Verification

```bash
uv run pytest tests/unit/trading/test_regime_tactics.py -v
uv run ruff check src/sibyl/trading/regime_tactics.py
```

---

## Task 2: VPIN v2 (Bulk Volume Classification)

**Files:**
- Modify: `src/sibyl/risk/vpin_gate.py`
- Modify: `tests/unit/risk/test_vpin_gate.py`

### BulkVolumeClassifier (add to vpin_gate.py)

Add this class **before** VPINEstimator in the file:

```python
class BulkVolumeClassifier:
    """Probabilistic buy/sell volume classification via normal CDF.

    Easley, Lopez de Prado, O'Hara (2012): V_buy = V * Phi(dP / sigma)
    where Phi is the standard normal CDF, sigma is rolling price change vol.
    """

    def __init__(self, vol_window: int = 50) -> None:
        if vol_window < 2:
            raise ValueError(f"vol_window must be >= 2, got {vol_window}")
        self._vol_window = vol_window
        # Welford online variance for price changes
        self._n: int = 0
        self._mean: float = 0.0
        self._m2: float = 0.0
        self._sigma: float = 0.0
        # Ring buffer for windowed variance
        self._changes: deque[float] = deque(maxlen=vol_window)

    @property
    def sigma(self) -> float:
        """Current rolling volatility of price changes."""
        return self._sigma

    def update_vol(self, price_change: float) -> None:
        """Update rolling volatility with a new price change observation."""
        self._changes.append(price_change)
        if len(self._changes) >= 2:
            arr = list(self._changes)
            mean = sum(arr) / len(arr)
            var = sum((x - mean) ** 2 for x in arr) / len(arr)
            self._sigma = math.sqrt(max(var, 1e-20))

    def classify(self, price_change: float, volume: float) -> tuple[float, float]:
        """Classify volume into (buy_volume, sell_volume) using BVC.

        Returns:
            Tuple of (buy_volume, sell_volume). If sigma is zero or
            not enough observations, falls back to 50/50 split.
        """
        if self._sigma < 1e-15 or len(self._changes) < 2:
            half = volume / 2.0
            return (half, half)

        # Phi(dP / sigma) via erfc: Phi(x) = 0.5 * erfc(-x / sqrt(2))
        z = price_change / self._sigma
        phi = 0.5 * math.erfc(-z / math.sqrt(2.0))

        buy_vol = volume * phi
        sell_vol = volume * (1.0 - phi)
        return (buy_vol, sell_vol)
```

### VPINEstimator modifications

**1. Add `classification` parameter to `__init__`:**

Change the constructor from:
```python
def __init__(self, config: VPINConfig | None = None) -> None:
    self._config = config or VPINConfig()
    self._buckets: deque[float] = deque(maxlen=self._config.n_buckets)
    self._buy_volume = 0
    self._sell_volume = 0
```

To:
```python
def __init__(
    self,
    config: VPINConfig | None = None,
    *,
    classification: str = "tick",
) -> None:
    if classification not in ("tick", "bvc"):
        raise ValueError(f"classification must be 'tick' or 'bvc', got {classification!r}")
    self._config = config or VPINConfig()
    self._classification = classification
    self._buckets: deque[float] = deque(maxlen=self._config.n_buckets)
    self._buy_volume: float = 0.0
    self._sell_volume: float = 0.0
    self._bvc: BulkVolumeClassifier | None = (
        BulkVolumeClassifier() if classification == "bvc" else None
    )
```

**2. Add BVC path in `update()`:**

Change `update()` to support both classification methods. The current tick-rule path uses `side: str` parameter. BVC needs `price_change: float`. Add an overloaded signature:

```python
def update(
    self,
    price_cents: int,
    volume: int,
    side: str = "",
    *,
    price_change: float = 0.0,
) -> None:
    """Process a trade tick.

    For tick classification (default): pass side="buy" or "sell".
    For BVC classification: pass price_change (delta from previous price).
    """
    if self._classification == "bvc" and self._bvc is not None:
        self._bvc.update_vol(price_change)
        buy_v, sell_v = self._bvc.classify(price_change, volume)
        self._buy_volume += buy_v
        self._sell_volume += sell_v
    else:
        if side == "buy":
            self._buy_volume += volume
        else:
            self._sell_volume += volume

    total = self._buy_volume + self._sell_volume
    while total >= self._config.bucket_volume:
        bucket_total = self._config.bucket_volume
        frac = bucket_total / total
        buy_in_bucket = self._buy_volume * frac
        sell_in_bucket = self._sell_volume * frac

        imbalance = abs(buy_in_bucket - sell_in_bucket) / bucket_total
        self._buckets.append(imbalance)

        self._buy_volume -= buy_in_bucket * frac  # keep as float now
        self._sell_volume -= sell_in_bucket * frac
        # Recompute to avoid drift
        self._buy_volume = max(0.0, self._buy_volume)
        self._sell_volume = max(0.0, self._sell_volume)
        total = self._buy_volume + self._sell_volume
```

**Note**: The bucket draining math needs care since BVC produces fractional volumes. Change `self._buy_volume` and `self._sell_volume` from `int` to `float` (the existing `round()` calls need to become direct subtraction).

**3. Add `import math` at top of file** (if not already present).

### Tests (~20 new tests)

Add to `tests/unit/risk/test_vpin_gate.py`:

```python
class TestBulkVolumeClassifier:
    def test_positive_price_change_mostly_buy(self):
        bvc = BulkVolumeClassifier()
        # Seed with some price changes for sigma
        for _ in range(10):
            bvc.update_vol(1.0)
        buy, sell = bvc.classify(2.0, 100.0)
        assert buy > sell

    def test_negative_price_change_mostly_sell(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(1.0)
        buy, sell = bvc.classify(-2.0, 100.0)
        assert sell > buy

    def test_zero_price_change_equal_split(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(1.0)
        buy, sell = bvc.classify(0.0, 100.0)
        assert buy == pytest.approx(50.0)
        assert sell == pytest.approx(50.0)

    def test_volume_conservation(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(1.0)
        buy, sell = bvc.classify(1.5, 200.0)
        assert buy + sell == pytest.approx(200.0)

    def test_insufficient_observations_fifty_fifty(self):
        bvc = BulkVolumeClassifier()
        buy, sell = bvc.classify(1.0, 100.0)
        assert buy == pytest.approx(50.0)

    def test_vol_window_validation(self):
        with pytest.raises(ValueError):
            BulkVolumeClassifier(vol_window=1)

    def test_sigma_updates(self):
        bvc = BulkVolumeClassifier()
        assert bvc.sigma == 0.0
        for v in [1.0, -1.0, 2.0, -2.0]:
            bvc.update_vol(v)
        assert bvc.sigma > 0

    def test_large_price_move_extreme_classification(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(0.01)  # tiny vol
        buy, sell = bvc.classify(100.0, 100.0)  # huge move
        assert buy > 95.0  # almost all buy


class TestVPINEstimatorBVC:
    def test_bvc_classification_param(self):
        est = VPINEstimator(classification="bvc")
        assert est._classification == "bvc"

    def test_invalid_classification_rejected(self):
        with pytest.raises(ValueError, match="classification"):
            VPINEstimator(classification="invalid")

    def test_bvc_update_with_price_change(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="bvc",
        )
        for i in range(100):
            est.update(50, 5, price_change=float((-1) ** i))
        assert not math.isnan(est.vpin)

    def test_bvc_vpin_between_zero_and_one(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="bvc",
        )
        for i in range(200):
            est.update(50, 5, price_change=float((-1) ** i) * 0.5)
        v = est.vpin
        if not math.isnan(v):
            assert 0.0 <= v <= 1.0

    def test_tick_classification_still_works(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="tick",
        )
        for i in range(100):
            est.update(50, 5, side="buy" if i % 2 == 0 else "sell")
        assert not math.isnan(est.vpin)

    def test_bvc_default_is_tick(self):
        est = VPINEstimator()
        assert est._classification == "tick"

    def test_bvc_one_sided_flow_high_vpin(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="bvc",
        )
        # All positive price changes → all buy → high VPIN
        for _ in range(200):
            est.update(50, 5, price_change=2.0)
        v = est.vpin
        if not math.isnan(v):
            assert v > 0.5

    def test_bvc_balanced_flow_low_vpin(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="bvc",
        )
        # Alternating → balanced → low VPIN
        for i in range(200):
            est.update(50, 5, price_change=1.0 if i % 2 == 0 else -1.0)
        v = est.vpin
        if not math.isnan(v):
            assert v < 0.5

    def test_check_works_with_bvc(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5, toxicity_threshold=0.9),
            classification="bvc",
        )
        for i in range(200):
            est.update(50, 5, price_change=float((-1) ** i))
        result = est.check()
        assert isinstance(result.approved, bool)

    def test_bvc_volume_as_float(self):
        """BVC produces fractional volumes — ensure no int rounding errors."""
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=3),
            classification="bvc",
        )
        for i in range(60):
            est.update(50, 3, price_change=0.1 * ((-1) ** i))
        # Should not crash due to float volume math
        assert isinstance(est.vpin, float)
```

### Verification

```bash
uv run pytest tests/unit/risk/test_vpin_gate.py -v
uv run ruff check src/sibyl/risk/vpin_gate.py
```

---

## Task 3: Fill Probability Model

**Files:**
- Create: `src/sibyl/execution/fill_probability.py`
- Test: `tests/unit/execution/test_fill_probability.py`

### Class: FillProbabilityModel

```python
"""Fill probability prediction for limit order routing.

Logistic regression on 5 order-book features to predict P(fill).
Pure numpy implementation — no sklearn dependency.

Cont, Stoikov & Talreja (2010) "A Stochastic Model for Order Book Dynamics".
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FillRecord:
    """Single fill/cancel outcome observation."""

    spread_bps: float
    depth_ratio: float
    mid_volatility: float
    order_size_pct: float
    time_horizon_s: float
    filled: bool


class FillProbabilityModel:
    """Logistic regression for order fill probability.

    Features (5):
        spread_bps:     Bid-ask spread in basis points
        depth_ratio:    Near-side depth / far-side depth
        mid_volatility: Rolling mid-price volatility
        order_size_pct: Order size as % of near-side depth
        time_horizon_s: Time window in seconds

    All features are z-score normalized during fit(). Normalization
    params are stored for inference.
    """

    N_FEATURES = 5

    def __init__(
        self,
        learning_rate: float = 0.01,
        l2_reg: float = 0.01,
    ) -> None:
        self._lr = learning_rate
        self._l2 = l2_reg
        self._weights: np.ndarray | None = None  # (N_FEATURES,)
        self._bias: float = 0.0
        self._mean: np.ndarray | None = None  # (N_FEATURES,)
        self._std: np.ndarray | None = None  # (N_FEATURES,)
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    @staticmethod
    def _sigmoid(z: np.ndarray) -> np.ndarray:
        """Numerically stable sigmoid."""
        return np.where(
            z >= 0,
            1.0 / (1.0 + np.exp(-z)),
            np.exp(z) / (1.0 + np.exp(z)),
        )

    @staticmethod
    def _record_to_row(r: FillRecord) -> list[float]:
        return [r.spread_bps, r.depth_ratio, r.mid_volatility,
                r.order_size_pct, r.time_horizon_s]

    def fit(self, records: list[FillRecord], max_iter: int = 1000) -> None:
        """Fit logistic regression from fill/cancel records."""
        if len(records) < 2:
            raise ValueError("Need at least 2 records to fit")

        X = np.array([self._record_to_row(r) for r in records], dtype=np.float64)
        y = np.array([1.0 if r.filled else 0.0 for r in records], dtype=np.float64)

        # Z-score normalization
        self._mean = X.mean(axis=0)
        self._std = X.std(axis=0)
        self._std[self._std < 1e-12] = 1.0  # prevent div-by-zero
        X_norm = (X - self._mean) / self._std

        n = len(y)
        w = np.zeros(self.N_FEATURES, dtype=np.float64)
        b = 0.0

        for _ in range(max_iter):
            z = X_norm @ w + b
            p = self._sigmoid(z)
            err = p - y  # (n,)

            grad_w = (X_norm.T @ err) / n + 2 * self._l2 * w
            grad_b = err.mean()

            w -= self._lr * grad_w
            b -= self._lr * grad_b

        self._weights = w
        self._bias = b
        self._fitted = True

    def predict(
        self,
        spread_bps: float,
        depth_ratio: float,
        mid_vol: float,
        size_pct: float,
        horizon_s: float,
    ) -> float:
        """Predict fill probability for a single order."""
        if not self._fitted:
            raise RuntimeError("Model not fitted. Call fit() first.")

        x = np.array([spread_bps, depth_ratio, mid_vol, size_pct, horizon_s],
                      dtype=np.float64)
        x_norm = (x - self._mean) / self._std
        z = float(x_norm @ self._weights + self._bias)
        return float(self._sigmoid(np.array([z]))[0])

    def save(self, path: str | Path) -> None:
        """Save model to JSON."""
        if not self._fitted:
            raise RuntimeError("Cannot save unfitted model.")
        data = {
            "learning_rate": self._lr,
            "l2_reg": self._l2,
            "weights": self._weights.tolist(),
            "bias": self._bias,
            "mean": self._mean.tolist(),
            "std": self._std.tolist(),
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> FillProbabilityModel:
        """Load model from JSON."""
        raw = json.loads(Path(path).read_text())
        model = cls(
            learning_rate=raw.get("learning_rate", 0.01),
            l2_reg=raw.get("l2_reg", 0.01),
        )
        model._weights = np.array(raw["weights"], dtype=np.float64)
        model._bias = raw["bias"]
        model._mean = np.array(raw["mean"], dtype=np.float64)
        model._std = np.array(raw["std"], dtype=np.float64)
        model._fitted = True
        return model
```

### Tests (~25)

```python
"""Tests for FillProbabilityModel."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from sibyl.execution.fill_probability import FillProbabilityModel, FillRecord


def _make_records(n: int = 200, seed: int = 42) -> list[FillRecord]:
    """Generate synthetic fill records.

    Logic: tighter spread + more depth + more time → higher fill prob.
    """
    rng = np.random.default_rng(seed)
    records = []
    for _ in range(n):
        spread = rng.uniform(1, 50)
        depth = rng.uniform(0.5, 3.0)
        vol = rng.uniform(0.001, 0.05)
        size = rng.uniform(0.01, 0.5)
        horizon = rng.uniform(1, 600)
        # P(fill) increases with depth, horizon; decreases with spread, size
        logit = -0.05 * spread + 0.8 * depth - 2.0 * size + 0.005 * horizon
        p = 1.0 / (1.0 + math.exp(-logit))
        filled = rng.random() < p
        records.append(FillRecord(spread, depth, vol, size, horizon, filled))
    return records


class TestFillRecord:
    def test_frozen(self):
        r = FillRecord(10.0, 1.5, 0.01, 0.1, 60.0, True)
        with pytest.raises(AttributeError):
            r.filled = False  # type: ignore[misc]

    def test_fields(self):
        r = FillRecord(10.0, 1.5, 0.01, 0.1, 60.0, True)
        assert r.spread_bps == 10.0
        assert r.filled is True


class TestFillProbabilityModel:
    @pytest.fixture()
    def trained_model(self):
        model = FillProbabilityModel(learning_rate=0.1, l2_reg=0.001)
        model.fit(_make_records(500), max_iter=500)
        return model

    def test_fit_sets_fitted(self):
        model = FillProbabilityModel()
        assert not model.is_fitted
        model.fit(_make_records(50), max_iter=10)
        assert model.is_fitted

    def test_predict_before_fit_raises(self):
        model = FillProbabilityModel()
        with pytest.raises(RuntimeError, match="not fitted"):
            model.predict(10, 1.5, 0.01, 0.1, 60)

    def test_predict_returns_probability(self, trained_model):
        p = trained_model.predict(10, 1.5, 0.01, 0.1, 60)
        assert 0.0 <= p <= 1.0

    def test_tight_spread_higher_fill(self, trained_model):
        p_tight = trained_model.predict(5, 1.5, 0.01, 0.1, 60)
        p_wide = trained_model.predict(40, 1.5, 0.01, 0.1, 60)
        assert p_tight > p_wide

    def test_more_depth_higher_fill(self, trained_model):
        p_deep = trained_model.predict(10, 2.5, 0.01, 0.1, 60)
        p_shallow = trained_model.predict(10, 0.5, 0.01, 0.1, 60)
        assert p_deep > p_shallow

    def test_larger_size_lower_fill(self, trained_model):
        p_small = trained_model.predict(10, 1.5, 0.01, 0.05, 60)
        p_large = trained_model.predict(10, 1.5, 0.01, 0.4, 60)
        assert p_small > p_large

    def test_fit_requires_minimum_records(self):
        model = FillProbabilityModel()
        with pytest.raises(ValueError, match="at least 2"):
            model.fit([_make_records(1)[0]])

    def test_sigmoid_numerically_stable(self):
        # Large positive and negative values should not overflow
        result_pos = FillProbabilityModel._sigmoid(np.array([500.0]))
        result_neg = FillProbabilityModel._sigmoid(np.array([-500.0]))
        assert result_pos[0] == pytest.approx(1.0)
        assert result_neg[0] == pytest.approx(0.0)

    def test_sigmoid_at_zero(self):
        result = FillProbabilityModel._sigmoid(np.array([0.0]))
        assert result[0] == pytest.approx(0.5)

    def test_save_load_roundtrip(self, trained_model, tmp_path):
        path = tmp_path / "fill_model.json"
        trained_model.save(path)
        loaded = FillProbabilityModel.load(path)
        assert loaded.is_fitted
        # Same prediction
        p1 = trained_model.predict(10, 1.5, 0.01, 0.1, 60)
        p2 = loaded.predict(10, 1.5, 0.01, 0.1, 60)
        assert p1 == pytest.approx(p2)

    def test_save_unfitted_raises(self):
        model = FillProbabilityModel()
        with pytest.raises(RuntimeError, match="unfitted"):
            model.save("/tmp/nope.json")

    def test_save_creates_parent_dirs(self, trained_model, tmp_path):
        path = tmp_path / "a" / "b" / "model.json"
        trained_model.save(path)
        assert path.exists()

    def test_loaded_json_structure(self, trained_model, tmp_path):
        path = tmp_path / "model.json"
        trained_model.save(path)
        data = json.loads(path.read_text())
        assert "weights" in data
        assert "bias" in data
        assert "mean" in data
        assert "std" in data
        assert len(data["weights"]) == 5

    def test_all_same_label_still_fits(self):
        """Edge case: all filled or all unfilled."""
        records = [FillRecord(10, 1.5, 0.01, 0.1, 60, True) for _ in range(20)]
        model = FillProbabilityModel()
        model.fit(records, max_iter=100)
        p = model.predict(10, 1.5, 0.01, 0.1, 60)
        assert p > 0.5  # Should predict high fill when all training examples filled

    def test_constant_features_handled(self):
        """If a feature has zero variance, std is clamped to 1.0."""
        records = [FillRecord(10, 1.5, 0.01, 0.1, 60, i % 2 == 0) for i in range(20)]
        model = FillProbabilityModel()
        model.fit(records, max_iter=10)
        assert model.is_fitted

    def test_negative_spread_still_predicts(self, trained_model):
        """Shouldn't crash on unusual inputs."""
        p = trained_model.predict(-5, 1.5, 0.01, 0.1, 60)
        assert 0.0 <= p <= 1.0

    def test_zero_horizon(self, trained_model):
        p = trained_model.predict(10, 1.5, 0.01, 0.1, 0.0)
        assert 0.0 <= p <= 1.0

    def test_deterministic_predictions(self, trained_model):
        p1 = trained_model.predict(10, 1.5, 0.01, 0.1, 60)
        p2 = trained_model.predict(10, 1.5, 0.01, 0.1, 60)
        assert p1 == p2
```

### Verification

```bash
uv run pytest tests/unit/execution/test_fill_probability.py -v
uv run ruff check src/sibyl/execution/fill_probability.py
```

---

## Task 4: Realized Measures

**Files:**
- Create: `src/sibyl/domains/crypto/features/realized_measures.py`
- Modify: `src/sibyl/domains/crypto/features/extractor.py`
- Test: `tests/unit/domains/crypto/test_realized_measures.py`

### Class: RealizedMeasuresExtractor

```python
"""Realized volatility measures and jump detection.

Barndorff-Nielsen & Shephard (2004) bipower variation.
Barndorff-Nielsen et al. (2008) realized kernels (Parzen weight).

Features:
    realized_vol:      sqrt(sum(r_i^2))
    realized_kernel:   Flat-top Parzen kernel estimator
    bipower_var:       mu_1^{-2} * sum(|r_i|*|r_{i-1}|) (jump-robust)
    jump_ratio:        (RV - BV) / RV (positive when jumps present)
    jump_detected:     1.0 if jump_ratio significant at 99%, else 0.0
"""

from __future__ import annotations

import math

import numpy as np

_BARS_PER_DAY = {"1h": 24, "4h": 6, "1d": 1}

# E[|Z|] where Z ~ N(0,1)
_MU_1 = math.sqrt(2.0 / math.pi)

# Theta for jump test: pi^2/4 + pi - 5
_THETA = math.pi**2 / 4.0 + math.pi - 5.0


def _parzen_weight(x: float) -> float:
    """Parzen kernel weight function for realized kernel."""
    ax = abs(x)
    if ax <= 0.5:
        return 1.0 - 6.0 * ax**2 + 6.0 * ax**3
    if ax <= 1.0:
        return 2.0 * (1.0 - ax) ** 3
    return 0.0


class RealizedMeasuresExtractor:
    """Compute realized volatility, kernel, bipower variation, and jump detection."""

    def __init__(self, *, interval: str = "1d") -> None:
        self._interval = interval
        self._bpd = _BARS_PER_DAY.get(interval, 1)

    def _bars(self, days: int) -> int:
        return max(1, days * self._bpd)

    def feature_names(self) -> list[str]:
        return [
            "realized_vol",
            "realized_kernel",
            "bipower_var",
            "jump_ratio",
            "jump_detected",
        ]

    def extract(self, close: np.ndarray) -> dict[str, float]:
        """Compute 5 realized measures from close prices.

        Args:
            close: 1-D array of close prices, oldest-first.

        Returns:
            Dict with 5 features. NaN when insufficient data.
        """
        nan = float("nan")
        out: dict[str, float] = {k: nan for k in self.feature_names()}

        window = self._bars(1)  # 1 day of data
        if len(close) < window + 1:
            return out

        c = close[-(window + 1):]
        log_c = np.log(np.maximum(c, 1e-20))
        r = np.diff(log_c)  # (window,)
        n = len(r)
        if n < 3:
            return out

        # --- Realized Volatility ---
        rv = float(np.sum(r**2))
        out["realized_vol"] = math.sqrt(rv)

        # --- Realized Kernel (Parzen) ---
        bandwidth = max(1, int(math.ceil(n ** (2.0 / 3.0))))
        gamma_0 = float(np.sum(r**2))
        rk = gamma_0
        for h in range(1, bandwidth + 1):
            gamma_h = float(np.sum(r[h:] * r[:-h]))
            w = _parzen_weight(h / (bandwidth + 1))
            rk += 2.0 * w * gamma_h
        out["realized_kernel"] = math.sqrt(max(rk, 0.0))

        # --- Bipower Variation ---
        abs_r = np.abs(r)
        bv = (_MU_1 ** (-2)) * float(np.sum(abs_r[1:] * abs_r[:-1])) * (n / (n - 1))
        out["bipower_var"] = bv

        # --- Jump Ratio ---
        if rv > 1e-20:
            jump_ratio = max(0.0, (rv - bv) / rv)
        else:
            jump_ratio = 0.0
        out["jump_ratio"] = jump_ratio

        # --- Jump Detection (Z-test at 99%) ---
        # Realized quarticity for variance estimate
        rq = (n / 3.0) * float(np.sum(r**4))
        var_jump = max(0.0, _THETA * rq)
        if var_jump > 1e-30:
            z_stat = (rv - bv) / math.sqrt(var_jump)
            out["jump_detected"] = 1.0 if z_stat > 2.326 else 0.0  # 99% one-sided
        else:
            out["jump_detected"] = 0.0

        return out
```

### CryptoFeatureExtractor Integration

**1. Add import** (near existing liquidity import ~line 83):
```python
from sibyl.domains.crypto.features.realized_measures import (
    RealizedMeasuresExtractor,
)
```

**2. Initialize in `__init__`** (after `self._liquidity_extractor`):
```python
self._realized_extractor = RealizedMeasuresExtractor(interval=interval)
```

**3. Add delegate method** (near `_liquidity_features`):
```python
def _realized_measure_features(self, close: np.ndarray) -> dict[str, float]:
    """Realized vol, kernel, bipower variation, and jump detection."""
    return self._realized_extractor.extract(close)
```

**4. Call in `extract()`** (after liquidity features call):
```python
# --- Realized measures (5) ---
features.update(self._realized_measure_features(close))
```

**5. Add to `_empty_features()`** (after liquidity features section):
```python
# Realized measures
"realized_vol", "realized_kernel", "bipower_var",
"jump_ratio", "jump_detected",
```

### Tests (~25)

```python
"""Tests for RealizedMeasuresExtractor."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.crypto.features.realized_measures import (
    RealizedMeasuresExtractor,
    _parzen_weight,
)


def _make_prices(n: int = 100, seed: int = 42, vol: float = 0.02) -> np.ndarray:
    """Generate synthetic log-normal prices."""
    rng = np.random.default_rng(seed)
    returns = rng.normal(0, vol, n)
    log_prices = np.cumsum(returns) + np.log(100.0)
    return np.exp(log_prices)


class TestParzenWeight:
    def test_center_is_one(self):
        assert _parzen_weight(0.0) == 1.0

    def test_boundary_is_zero(self):
        assert _parzen_weight(1.0) == 0.0

    def test_beyond_boundary_is_zero(self):
        assert _parzen_weight(1.5) == 0.0

    def test_symmetric(self):
        assert _parzen_weight(0.3) == _parzen_weight(-0.3)

    def test_half_point(self):
        w = _parzen_weight(0.5)
        assert 0.0 < w < 1.0


class TestRealizedMeasuresExtractor:
    @pytest.fixture()
    def extractor(self):
        return RealizedMeasuresExtractor(interval="1h")

    def test_feature_names(self, extractor):
        names = extractor.feature_names()
        assert len(names) == 5
        assert "realized_vol" in names
        assert "realized_kernel" in names
        assert "bipower_var" in names
        assert "jump_ratio" in names
        assert "jump_detected" in names

    def test_insufficient_data_returns_nan(self, extractor):
        close = np.array([100.0, 101.0])  # Need 25 for 1h (24 bars + 1)
        result = extractor.extract(close)
        assert all(math.isnan(v) for v in result.values())

    def test_sufficient_data_returns_values(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        for key in extractor.feature_names():
            assert not math.isnan(result[key]), f"{key} is NaN"

    def test_realized_vol_positive(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert result["realized_vol"] > 0

    def test_realized_kernel_positive(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert result["realized_kernel"] >= 0

    def test_bipower_var_positive(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert result["bipower_var"] > 0

    def test_jump_ratio_between_zero_and_one(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert 0.0 <= result["jump_ratio"] <= 1.0

    def test_jump_detected_binary(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert result["jump_detected"] in (0.0, 1.0)

    def test_constant_prices_zero_vol(self, extractor):
        close = np.full(30, 100.0)
        result = extractor.extract(close)
        assert result["realized_vol"] == pytest.approx(0.0)

    def test_jump_in_series_detected(self, extractor):
        """Insert a large jump — should trigger detection."""
        close = _make_prices(30, vol=0.001)  # low vol
        close[15] *= 1.5  # 50% jump
        result = extractor.extract(close)
        assert result["jump_ratio"] > 0.1

    def test_no_jump_smooth_series(self, extractor):
        """Smooth series should have low jump ratio."""
        close = _make_prices(30, vol=0.001)
        result = extractor.extract(close)
        assert result["jump_ratio"] < 0.5

    def test_interval_daily(self):
        ext = RealizedMeasuresExtractor(interval="1d")
        # 1d: needs 2 bars (1 day + 1)
        close = _make_prices(5)
        result = ext.extract(close)
        assert not math.isnan(result["realized_vol"])

    def test_interval_4h(self):
        ext = RealizedMeasuresExtractor(interval="4h")
        # 4h: needs 7 bars (6 per day + 1)
        close = _make_prices(10)
        result = ext.extract(close)
        assert not math.isnan(result["realized_vol"])

    def test_higher_vol_higher_rv(self):
        ext = RealizedMeasuresExtractor(interval="1h")
        low_vol = _make_prices(30, vol=0.005)
        high_vol = _make_prices(30, vol=0.05, seed=99)
        rv_low = ext.extract(low_vol)["realized_vol"]
        rv_high = ext.extract(high_vol)["realized_vol"]
        assert rv_high > rv_low

    def test_rv_close_to_kernel_no_noise(self, extractor):
        """For clean data, realized kernel ≈ realized vol."""
        close = _make_prices(30, vol=0.02)
        result = extractor.extract(close)
        # Should be same order of magnitude
        ratio = result["realized_kernel"] / max(result["realized_vol"], 1e-10)
        assert 0.3 < ratio < 3.0


class TestRealizedMeasuresInExtractor:
    def test_feature_count_118(self):
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
        ext = CryptoFeatureExtractor()
        assert len(ext.feature_names()) == 118

    def test_features_in_output(self):
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
        ext = CryptoFeatureExtractor()
        names = ext.feature_names()
        for f in ["realized_vol", "realized_kernel", "bipower_var",
                   "jump_ratio", "jump_detected"]:
            assert f in names
```

### Verification

```bash
uv run pytest tests/unit/domains/crypto/test_realized_measures.py -v
uv run ruff check src/sibyl/domains/crypto/features/realized_measures.py
uv run python -c "from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor; print(len(CryptoFeatureExtractor().feature_names()))"
# Should print 118
```

---

## Task 5: Registry Updates

**Files:**
- Modify: `research/categories/strategy.json`
- Modify: `research/categories/microstructure.json`
- Modify: `research/categories/execution.json`

### Changes

**strategy.json**: Change `regime-execution-tactics` status from `"proposed"` to `"implemented"`, add `"session": "N1"`.

**microstructure.json**: Change `vpin-v2` and `realized-measures` status from `"proposed"` to `"implemented"`, add `"session": "N1"`.

**execution.json**: Change `fill-probability` status from `"proposed"` to `"implemented"`, add `"session": "N1"`.

### Verification

```bash
python3 -c "
import json, pathlib
cats = pathlib.Path('research/categories')
total = proposed = implemented = superseded = 0
for f in sorted(cats.glob('*.json')):
    if f.name == 'index.json': continue
    data = json.loads(f.read_text())
    for key, item in data.items():
        if isinstance(item, dict) and 'status' in item:
            total += 1
            s = item['status']
            if s == 'implemented': implemented += 1
            elif s == 'proposed': proposed += 1
            elif s == 'superseded': superseded += 1
print(f'Total: {total}, Implemented: {implemented}, Proposed: {proposed}, Superseded: {superseded}')
"
# Should print: Total: 144, Implemented: 97, Proposed: 46, Superseded: 1
```

---

## Execution Order

Tasks are independent. Recommended: 1 → 2 → 3 → 4 → 5 (Task 4 modifies extractor.py so do it after other tasks to keep diffs clean).

## Final Verification

After all tasks:
```bash
uv run pytest tests/ -q                     # Full suite passes
uv run ruff check src/                       # Lint clean
```
