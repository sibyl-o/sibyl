# Phase 2: Production Alpha Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal**: Wire 5 existing infrastructure components into production alpha-generating capabilities. Feature count 143 → 151 (+8).

**Architecture**: Each item connects an already-implemented subsystem to the ML/allocation pipeline. Zero new external dependencies. HRP adds a portfolio allocator; 4 items add features to the crypto extractor (1 adverse selection, 4 dollar bar, 2 vol regime IPC, 2 vol arb IPC); OCaml IPC items add writers in OCaml and readers in Python.

**Tech Stack**: Python (scipy.cluster.hierarchy for HRP), OCaml (IPC writers), existing DirichletStacker/CryptoFeatureExtractor/DXBridge

---

## Task 1: HRP Allocator — Failing Tests

**Files:**
- Create: `tests/unit/trading/test_hrp_allocator.py`

**Step 1: Write failing tests**

Create `tests/unit/trading/test_hrp_allocator.py`:

```python
"""Tests for Hierarchical Risk Parity allocator."""

from __future__ import annotations

import json
import math
import tempfile

import numpy as np
import pytest

from sibyl.trading.portfolio_allocator import (
    AllocationResult,
    HRPAllocator,
    PortfolioConfig,
)


class TestHRPAllocator:
    """HRP allocator: hierarchical clustering + recursive bisection."""

    def test_allocate_returns_allocation_result(self):
        """allocate() should return AllocationResult."""
        cfg = PortfolioConfig()
        alloc = HRPAllocator(config=cfg)
        returns = {
            "crypto": [0.01, -0.02, 0.03, 0.01, -0.01],
            "nfl": [0.005, 0.01, -0.005, 0.002, 0.008],
        }
        result = alloc.allocate(returns)
        assert isinstance(result, AllocationResult)
        assert set(result.weights.keys()) == {"crypto", "nfl"}

    def test_weights_sum_to_one(self):
        """HRP weights must sum to 1.0."""
        cfg = PortfolioConfig()
        alloc = HRPAllocator(config=cfg)
        returns = {
            "crypto": np.random.default_rng(42).normal(0.01, 0.05, 60).tolist(),
            "nfl": np.random.default_rng(43).normal(0.005, 0.02, 60).tolist(),
            "mlb": np.random.default_rng(44).normal(0.003, 0.015, 60).tolist(),
        }
        result = alloc.allocate(returns)
        assert sum(result.weights.values()) == pytest.approx(1.0, abs=1e-9)

    def test_respects_max_weight(self):
        """No domain should exceed PortfolioConfig.max_weight."""
        cfg = PortfolioConfig(max_weight=0.50)
        alloc = HRPAllocator(config=cfg)
        # One highly correlated pair + one uncorrelated → HRP concentrates
        rng = np.random.default_rng(42)
        base = rng.normal(0.01, 0.03, 60)
        returns = {
            "crypto": base.tolist(),
            "nfl": (base + rng.normal(0, 0.001, 60)).tolist(),
            "mlb": rng.normal(0.005, 0.02, 60).tolist(),
        }
        result = alloc.allocate(returns)
        for w in result.weights.values():
            assert w <= cfg.max_weight + 1e-9

    def test_respects_min_weight(self):
        """Every domain should get at least PortfolioConfig.min_weight."""
        cfg = PortfolioConfig(min_weight=0.10)
        alloc = HRPAllocator(config=cfg)
        rng = np.random.default_rng(42)
        returns = {
            "crypto": rng.normal(0.01, 0.05, 60).tolist(),
            "nfl": rng.normal(0.005, 0.02, 60).tolist(),
            "economics": rng.normal(0.001, 0.005, 60).tolist(),
        }
        result = alloc.allocate(returns)
        for w in result.weights.values():
            assert w >= cfg.min_weight - 1e-9

    def test_single_domain_gets_full_weight(self):
        """Single domain should get weight=1.0."""
        cfg = PortfolioConfig()
        alloc = HRPAllocator(config=cfg)
        result = alloc.allocate({"crypto": [0.01, -0.02, 0.03]})
        assert result.weights["crypto"] == pytest.approx(1.0)

    def test_low_vol_domain_gets_more_weight(self):
        """Domain with lower variance should get higher HRP weight."""
        cfg = PortfolioConfig(min_weight=0.0, max_weight=1.0)
        alloc = HRPAllocator(config=cfg)
        rng = np.random.default_rng(42)
        returns = {
            "low_vol": rng.normal(0.01, 0.01, 120).tolist(),
            "high_vol": rng.normal(0.01, 0.10, 120).tolist(),
        }
        result = alloc.allocate(returns)
        assert result.weights["low_vol"] > result.weights["high_vol"]

    def test_save_load_roundtrip(self):
        """HRP state should survive save/load cycle."""
        cfg = PortfolioConfig()
        alloc = HRPAllocator(config=cfg)
        returns = {
            "crypto": [0.01, -0.02, 0.03, 0.01, -0.01],
            "nfl": [0.005, 0.01, -0.005, 0.002, 0.008],
        }
        result = alloc.allocate(returns)

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            alloc.save(f.name)
            loaded = HRPAllocator.load(f.name)

        assert loaded._last_result is not None
        assert loaded._last_result.weights == result.weights

    def test_allocate_insufficient_data(self):
        """Should handle < 2 data points gracefully (equal weight)."""
        cfg = PortfolioConfig()
        alloc = HRPAllocator(config=cfg)
        result = alloc.allocate({"crypto": [0.01], "nfl": [0.02]})
        assert result.weights["crypto"] == pytest.approx(0.5)
        assert result.weights["nfl"] == pytest.approx(0.5)
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/test_hrp_allocator.py -v`
Expected: FAIL with `ImportError: cannot import name 'HRPAllocator'`

---

## Task 2: HRP Allocator — Implementation

**Files:**
- Modify: `src/sibyl/trading/portfolio_allocator.py` (add `HRPAllocator` class after `BlackLittermanAllocator`)

**Step 1: Add HRPAllocator class**

Add after the `BlackLittermanAllocator` class (after line ~330), before the end of file:

```python
class HRPAllocator:
    """Hierarchical Risk Parity allocator (Lopez de Prado 2016).

    Uses hierarchical clustering on the correlation matrix, then recursive
    bisection to assign inverse-variance weights along the dendrogram.
    No matrix inversion — numerically stable, works with singular covariance.
    """

    def __init__(self, config: PortfolioConfig | None = None) -> None:
        self._config = config or PortfolioConfig()
        self._last_result: AllocationResult | None = None

    def allocate(self, returns: dict[str, list[float]]) -> AllocationResult:
        """Compute HRP weights from domain return histories.

        Args:
            returns: {domain_name: [r1, r2, ...]} — aligned return series.

        Returns:
            AllocationResult with HRP weights.
        """
        domains = sorted(returns.keys())
        n = len(domains)
        if n == 0:
            self._last_result = AllocationResult(
                weights={}, posterior_returns={}, equilibrium_returns={}, n_views=0,
            )
            return self._last_result

        if n == 1:
            w = {domains[0]: 1.0}
            self._last_result = AllocationResult(
                weights=w, posterior_returns={}, equilibrium_returns={}, n_views=0,
            )
            return self._last_result

        # Build return matrix (T x N)
        min_len = min(len(returns[d]) for d in domains)
        if min_len < 2:
            # Insufficient data — equal weight
            eq = 1.0 / n
            w = {d: eq for d in domains}
            self._last_result = AllocationResult(
                weights=w, posterior_returns={}, equilibrium_returns={}, n_views=0,
            )
            return self._last_result

        import numpy as np
        from scipy.cluster.hierarchy import leaves_list, linkage
        from scipy.spatial.distance import squareform

        R = np.array([returns[d][-min_len:] for d in domains], dtype=np.float64).T
        cov = np.cov(R, rowvar=False)
        # Correlation from covariance (handle zero-variance domains)
        std = np.sqrt(np.diag(cov))
        std[std == 0] = 1e-10
        corr = cov / np.outer(std, std)
        np.fill_diagonal(corr, 1.0)
        corr = np.clip(corr, -1.0, 1.0)

        # Distance matrix and hierarchical clustering
        dist = np.sqrt(0.5 * (1.0 - corr))
        np.fill_diagonal(dist, 0.0)
        condensed = squareform(dist, checks=False)
        link = linkage(condensed, method="single")
        order = leaves_list(link).tolist()

        # Recursive bisection
        weights = self._recursive_bisection(cov, order)
        w = {domains[i]: weights[i] for i in range(n)}

        # Clip to [min_weight, max_weight] and renormalize
        w = self._clip_and_renormalize(w)

        self._last_result = AllocationResult(
            weights=w, posterior_returns={}, equilibrium_returns={}, n_views=0,
        )
        return self._last_result

    @staticmethod
    def _recursive_bisection(
        cov: "np.ndarray", order: list[int],
    ) -> list[float]:
        """Assign inverse-variance weights via recursive bisection."""
        import numpy as np

        n = cov.shape[0]
        weights = np.ones(n)
        clusters: list[list[int]] = [order]

        while clusters:
            next_clusters: list[list[int]] = []
            for cluster in clusters:
                if len(cluster) <= 1:
                    continue
                mid = len(cluster) // 2
                left = cluster[:mid]
                right = cluster[mid:]

                # Cluster variance = w' * Cov * w where w is inverse-variance
                def _cluster_var(indices: list[int]) -> float:
                    sub_cov = cov[np.ix_(indices, indices)]
                    ivp = 1.0 / np.diag(sub_cov)
                    ivp /= ivp.sum()
                    return float(ivp @ sub_cov @ ivp)

                lv = _cluster_var(left)
                rv = _cluster_var(right)
                alpha = 1.0 - lv / (lv + rv) if (lv + rv) > 0 else 0.5

                for i in left:
                    weights[i] *= alpha
                for i in right:
                    weights[i] *= (1.0 - alpha)

                if len(left) > 1:
                    next_clusters.append(left)
                if len(right) > 1:
                    next_clusters.append(right)
            clusters = next_clusters

        return weights.tolist()

    def _clip_and_renormalize(self, w: dict[str, float]) -> dict[str, float]:
        """Clip weights to [min_weight, max_weight] and renormalize to sum=1."""
        cfg = self._config
        clipped = {
            d: max(cfg.min_weight, min(cfg.max_weight, v)) for d, v in w.items()
        }
        total = sum(clipped.values())
        if total > 0:
            clipped = {d: v / total for d, v in clipped.items()}
        return clipped

    def save(self, path: str) -> None:
        """Save allocator state to JSON file."""
        import json

        state = {
            "type": "hrp",
            "config": {
                "risk_aversion": self._config.risk_aversion,
                "tau": self._config.tau,
                "min_weight": self._config.min_weight,
                "max_weight": self._config.max_weight,
            },
        }
        if self._last_result is not None:
            state["last_result"] = {
                "weights": self._last_result.weights,
                "n_views": self._last_result.n_views,
            }
        with open(path, "w") as f:
            json.dump(state, f, indent=2)

    @classmethod
    def load(cls, path: str) -> "HRPAllocator":
        """Load allocator state from JSON file."""
        import json

        with open(path) as f:
            state = json.load(f)
        cfg = PortfolioConfig(**state.get("config", {}))
        alloc = cls(config=cfg)
        lr = state.get("last_result")
        if lr is not None:
            alloc._last_result = AllocationResult(
                weights=lr["weights"],
                posterior_returns={},
                equilibrium_returns={},
                n_views=lr.get("n_views", 0),
            )
        return alloc
```

**Step 2: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/test_hrp_allocator.py -v`
Expected: 8 PASS

**Step 3: Commit**

```bash
git add tests/unit/trading/test_hrp_allocator.py src/sibyl/trading/portfolio_allocator.py
git commit -m "Phase 2: HRP allocator (Lopez de Prado recursive bisection)"
```

---

## Task 3: Adverse Selection Feature — Failing Tests

**Files:**
- Modify: `tests/unit/domains/crypto/test_features.py` (add test class)

**Step 1: Write failing tests**

Add after the last test class (after social sentiment tests) in `test_features.py`:

```python
class TestAdverseSelectionFeature:
    """Adverse selection score as extractor feature."""

    def test_adverse_score_from_value(self, extractor):
        """Non-None adverse_selection_score populates feature."""
        prices = _make_prices(200)
        meta = ContractMetadata(
            contract_id="BTC-UP-25000-2024-01",
            asset="BTC",
            direction="up",
            strike=25000,
            expiry=datetime(2024, 2, 1, tzinfo=UTC),
        )
        features = extractor.extract(
            prices, meta, datetime(2024, 1, 15, tzinfo=UTC),
            adverse_selection_score=0.35,
        )
        assert features["adverse_selection_5m"] == pytest.approx(0.35)

    def test_adverse_score_nan_when_none(self, extractor):
        """No adverse selection data → NaN."""
        prices = _make_prices(200)
        meta = ContractMetadata(
            contract_id="BTC-UP-25000-2024-01",
            asset="BTC",
            direction="up",
            strike=25000,
            expiry=datetime(2024, 2, 1, tzinfo=UTC),
        )
        features = extractor.extract(prices, meta, datetime(2024, 1, 15, tzinfo=UTC))
        assert math.isnan(features["adverse_selection_5m"])
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/crypto/test_features.py::TestAdverseSelectionFeature -v`
Expected: FAIL (parameter not accepted / key not found)

---

## Task 4: Adverse Selection Feature — Implementation

**Files:**
- Modify: `src/sibyl/domains/crypto/features/extractor.py`

**Step 1: Add parameter, feature, and extraction**

In `extract()` signature (after `social_sentiment` param at line 124), add:
```python
        adverse_selection_score: float | None = None,
```

In `_empty_features()` names list (after `"social_sentiment_composite"` at line 474), add:
```python
            # Adverse selection (rolling 5m fill quality from AdverseSelectionAnalyzer)
            "adverse_selection_5m",
```

In `core_feature_names()` supplementary set (after the social sentiment comment block at line 374), add:
```python
            # Adverse selection requires trade fill analysis
            "adverse_selection_5m",
```

In `extract()` body (after social sentiment features block at line 299, before `return features`), add:
```python
        # --- Adverse selection feature (1) ---
        if adverse_selection_score is not None:
            features["adverse_selection_5m"] = adverse_selection_score
```

**Step 2: Run tests to verify they pass**

Run: `uv run pytest tests/unit/domains/crypto/test_features.py::TestAdverseSelectionFeature -v`
Expected: 2 PASS

**Step 3: Commit**

```bash
git add src/sibyl/domains/crypto/features/extractor.py tests/unit/domains/crypto/test_features.py
git commit -m "Phase 2: adverse selection 5m feature in extractor"
```

---

## Task 5: Dollar Bar Live Inference — Failing Tests

**Files:**
- Modify: `tests/unit/domains/crypto/test_features.py` (add test class)

**Step 1: Write failing tests**

Add after the adverse selection test class:

```python
class TestDollarBarFeatures:
    """Dollar bar features wired through extractor for live inference."""

    def test_dollar_bar_features_from_data(self, extractor):
        """Pre-computed dollar bar features populate extractor output."""
        prices = _make_prices(200)
        meta = ContractMetadata(
            contract_id="BTC-UP-25000-2024-01",
            asset="BTC",
            direction="up",
            strike=25000,
            expiry=datetime(2024, 2, 1, tzinfo=UTC),
        )
        dollar_bar_data = {
            "dollar_bar_duration_var": 0.15,
            "dollar_bar_volume_clock": 2.3,
            "dollar_bar_return_autocorr": -0.12,
            "dollar_bar_buy_imbalance": 0.55,
        }
        features = extractor.extract(
            prices, meta, datetime(2024, 1, 15, tzinfo=UTC),
            dollar_bar_data=dollar_bar_data,
        )
        assert features["dollar_bar_duration_var"] == pytest.approx(0.15)
        assert features["dollar_bar_volume_clock"] == pytest.approx(2.3)
        assert features["dollar_bar_return_autocorr"] == pytest.approx(-0.12)
        assert features["dollar_bar_buy_imbalance"] == pytest.approx(0.55)

    def test_dollar_bar_nan_when_none(self, extractor):
        """No dollar bar data → all 4 features NaN."""
        prices = _make_prices(200)
        meta = ContractMetadata(
            contract_id="BTC-UP-25000-2024-01",
            asset="BTC",
            direction="up",
            strike=25000,
            expiry=datetime(2024, 2, 1, tzinfo=UTC),
        )
        features = extractor.extract(prices, meta, datetime(2024, 1, 15, tzinfo=UTC))
        assert math.isnan(features["dollar_bar_duration_var"])
        assert math.isnan(features["dollar_bar_volume_clock"])
        assert math.isnan(features["dollar_bar_return_autocorr"])
        assert math.isnan(features["dollar_bar_buy_imbalance"])

    def test_partial_dollar_bar_data(self, extractor):
        """Missing keys in dollar_bar_data → those features stay NaN."""
        prices = _make_prices(200)
        meta = ContractMetadata(
            contract_id="BTC-UP-25000-2024-01",
            asset="BTC",
            direction="up",
            strike=25000,
            expiry=datetime(2024, 2, 1, tzinfo=UTC),
        )
        features = extractor.extract(
            prices, meta, datetime(2024, 1, 15, tzinfo=UTC),
            dollar_bar_data={"dollar_bar_duration_var": 0.15},
        )
        assert features["dollar_bar_duration_var"] == pytest.approx(0.15)
        assert math.isnan(features["dollar_bar_volume_clock"])
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/crypto/test_features.py::TestDollarBarFeatures -v`
Expected: FAIL (parameter not accepted / key not found)

---

## Task 6: Dollar Bar Live Inference — Implementation

**Files:**
- Modify: `src/sibyl/domains/crypto/features/extractor.py`

**Step 1: Add parameter, features, and extraction**

In `extract()` signature (after `adverse_selection_score` param), add:
```python
        dollar_bar_data: dict[str, float] | None = None,
```

In `_empty_features()` names list (after `"adverse_selection_5m"`), add:
```python
            # Dollar bar features (DollarBarAggregator — information arrival)
            "dollar_bar_duration_var",
            "dollar_bar_volume_clock",
            "dollar_bar_return_autocorr",
            "dollar_bar_buy_imbalance",
```

These 4 features are supplementary (require bar aggregation data), so add to `core_feature_names()` supplementary set (after adverse selection):
```python
            # Dollar bar features require aggregated bar data
            "dollar_bar_duration_var", "dollar_bar_volume_clock",
            "dollar_bar_return_autocorr", "dollar_bar_buy_imbalance",
```

In `extract()` body (after adverse selection block, before `return features`), add:
```python
        # --- Dollar bar features (4) ---
        if dollar_bar_data is not None:
            for key in ("dollar_bar_duration_var", "dollar_bar_volume_clock",
                        "dollar_bar_return_autocorr", "dollar_bar_buy_imbalance"):
                val = dollar_bar_data.get(key)
                if val is not None:
                    features[key] = val
```

**Step 2: Run tests to verify they pass**

Run: `uv run pytest tests/unit/domains/crypto/test_features.py::TestDollarBarFeatures -v`
Expected: 3 PASS

**Step 3: Commit**

```bash
git add src/sibyl/domains/crypto/features/extractor.py tests/unit/domains/crypto/test_features.py
git commit -m "Phase 2: dollar bar features wired into extractor for live inference"
```

---

## Task 7: OCaml Vol Regime IPC — Failing Tests

**Files:**
- Modify: `tests/unit/ipc/test_bridge.py` (add tests)

**Step 1: Write failing tests**

Add at end of `tests/unit/ipc/test_bridge.py`:

```python
def test_read_vol_regime(bridge: DXBridge, ipc_dir: Path) -> None:
    """Read vol_regime.json written by OCaml DX."""
    from sibyl.ipc.message import VolRegimeIPC

    data = {
        "vol_regime": "high",
        "vol_percentile": 0.85,
        "updated_at": "2024-01-15T12:00:00.000000Z",
    }
    (ipc_dir / "vol_regime.json").write_text(json.dumps(data))
    result = bridge.read_vol_regime()
    assert isinstance(result, VolRegimeIPC)
    assert result.vol_regime == "high"
    assert result.vol_percentile == pytest.approx(0.85)


def test_read_vol_regime_missing(bridge: DXBridge) -> None:
    """Missing vol_regime.json → None."""
    assert bridge.read_vol_regime() is None


def test_read_vol_arb(bridge: DXBridge, ipc_dir: Path) -> None:
    """Read vol_arb_status.json written by OCaml DX."""
    from sibyl.ipc.message import VolArbIPC

    data = {
        "mean_zscore": 1.42,
        "net_skew": -0.35,
        "n_expiries": 5,
        "updated_at": "2024-01-15T12:00:00.000000Z",
    }
    (ipc_dir / "vol_arb_status.json").write_text(json.dumps(data))
    result = bridge.read_vol_arb()
    assert isinstance(result, VolArbIPC)
    assert result.mean_zscore == pytest.approx(1.42)
    assert result.net_skew == pytest.approx(-0.35)
    assert result.n_expiries == 5


def test_read_vol_arb_missing(bridge: DXBridge) -> None:
    """Missing vol_arb_status.json → None."""
    assert bridge.read_vol_arb() is None
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/ipc/test_bridge.py::test_read_vol_regime tests/unit/ipc/test_bridge.py::test_read_vol_arb -v`
Expected: FAIL (no `VolRegimeIPC` / `VolArbIPC` / `read_vol_regime` / `read_vol_arb`)

---

## Task 8: OCaml Vol Regime & Vol Arb IPC — Implementation

**Files:**
- Modify: `src/sibyl/ipc/message.py` (add 2 dataclasses + parsers)
- Modify: `src/sibyl/ipc/bridge.py` (add 2 read methods)

**Step 1: Add IPC message types**

In `message.py`, after the `RegimeIPC` dataclass (after line 97), add:

```python
# ── Vol regime (OCaml writes, Python reads) ──────────────


@dataclass(frozen=True, slots=True)
class VolRegimeIPC:
    """High-freq vol regime from OCaml DX (2-min Deribit tick mid-prices)."""

    vol_regime: str  # "low", "medium", "high"
    vol_percentile: float  # 0.0-1.0
    updated_at: str  # ISO 8601 UTC


# ── Vol arb status (OCaml writes, Python reads) ─────────


@dataclass(frozen=True, slots=True)
class VolArbIPC:
    """SVI fitter z-scores showing market IV vs fitted surface dislocation."""

    mean_zscore: float  # avg |z-score| across strikes
    net_skew: float  # signed skew direction
    n_expiries: int  # number of expiries in fit
    updated_at: str  # ISO 8601 UTC
```

Add parsers at the end of the serialization helpers section:

```python
def vol_regime_ipc_from_json(data: dict) -> VolRegimeIPC:
    """Parse vol_regime_ipc JSON dict."""
    return VolRegimeIPC(
        vol_regime=data["vol_regime"],
        vol_percentile=float(data["vol_percentile"]),
        updated_at=data["updated_at"],
    )


def vol_arb_ipc_from_json(data: dict) -> VolArbIPC:
    """Parse vol_arb_ipc JSON dict."""
    return VolArbIPC(
        mean_zscore=float(data["mean_zscore"]),
        net_skew=float(data["net_skew"]),
        n_expiries=int(data["n_expiries"]),
        updated_at=data["updated_at"],
    )
```

**Step 2: Add bridge read methods**

In `bridge.py`, update imports to include new types:

```python
from sibyl.ipc.message import (
    HaltState,
    Heartbeat,
    MLSignal,
    PositionLedger,
    RegimeIPC,
    SignalQueue,
    VolArbIPC,
    VolRegimeIPC,
    halt_state_from_json,
    heartbeat_from_json,
    position_ledger_from_json,
    regime_ipc_from_json,
    to_json,
    vol_arb_ipc_from_json,
    vol_regime_ipc_from_json,
)
```

After `read_regime()` method (after line 206), add:

```python
    # ── Vol Regime (OCaml writes, Python reads) ──────────

    def read_vol_regime(self) -> VolRegimeIPC | None:
        """Read high-freq vol regime state from OCaml DX."""
        data = self._read_json("vol_regime.json")
        if data is None:
            return None
        return vol_regime_ipc_from_json(data)

    # ── Vol Arb (OCaml writes, Python reads) ─────────────

    def read_vol_arb(self) -> VolArbIPC | None:
        """Read SVI fitter vol arb z-scores from OCaml DX."""
        data = self._read_json("vol_arb_status.json")
        if data is None:
            return None
        return vol_arb_ipc_from_json(data)
```

Also update the module docstring at the top to list the new protocol files:

```
Protocol files in base_dir (default /tmp/sibyl-dx/):
  positions.json       — OCaml writes, Python reads
  signals.json         — Python writes, OCaml reads
  halt.json            — either writes, both read
  heartbeat.json       — both write their own timestamp
  regime.json          — Python writes, OCaml reads
  vol_regime.json      — OCaml writes, Python reads
  vol_arb_status.json  — OCaml writes, Python reads
```

**Step 3: Run tests to verify they pass**

Run: `uv run pytest tests/unit/ipc/test_bridge.py::test_read_vol_regime tests/unit/ipc/test_bridge.py::test_read_vol_arb tests/unit/ipc/test_bridge.py::test_read_vol_regime_missing tests/unit/ipc/test_bridge.py::test_read_vol_arb_missing -v`
Expected: 4 PASS

**Step 4: Commit**

```bash
git add src/sibyl/ipc/message.py src/sibyl/ipc/bridge.py tests/unit/ipc/test_bridge.py
git commit -m "Phase 2: IPC message types + bridge readers for vol regime and vol arb"
```

---

## Task 9: IPC Features in Extractor — Failing Tests

**Files:**
- Modify: `tests/unit/domains/crypto/test_features.py` (add test class)

**Step 1: Write failing tests**

```python
class TestIPCFeatures:
    """OCaml DX IPC features (vol regime + vol arb) in extractor."""

    def test_vol_regime_features(self, extractor):
        """Vol regime IPC data populates 2 features."""
        prices = _make_prices(200)
        meta = ContractMetadata(
            contract_id="BTC-UP-25000-2024-01",
            asset="BTC",
            direction="up",
            strike=25000,
            expiry=datetime(2024, 2, 1, tzinfo=UTC),
        )
        ipc_vol_regime = {"vol_regime": "high", "vol_percentile": 0.85}
        features = extractor.extract(
            prices, meta, datetime(2024, 1, 15, tzinfo=UTC),
            ipc_vol_regime=ipc_vol_regime,
        )
        # Regime encoded as ordinal: low=0, medium=1, high=2
        assert features["ocaml_vol_regime"] == 2.0
        assert features["ocaml_vol_percentile"] == pytest.approx(0.85)

    def test_vol_arb_features(self, extractor):
        """Vol arb IPC data populates 2 features."""
        prices = _make_prices(200)
        meta = ContractMetadata(
            contract_id="BTC-UP-25000-2024-01",
            asset="BTC",
            direction="up",
            strike=25000,
            expiry=datetime(2024, 2, 1, tzinfo=UTC),
        )
        ipc_vol_arb = {"mean_zscore": 1.42, "net_skew": -0.35}
        features = extractor.extract(
            prices, meta, datetime(2024, 1, 15, tzinfo=UTC),
            ipc_vol_arb=ipc_vol_arb,
        )
        assert features["vol_arb_mean_zscore"] == pytest.approx(1.42)
        assert features["vol_arb_net_skew"] == pytest.approx(-0.35)

    def test_ipc_features_nan_when_none(self, extractor):
        """No IPC data → all 4 IPC features NaN."""
        prices = _make_prices(200)
        meta = ContractMetadata(
            contract_id="BTC-UP-25000-2024-01",
            asset="BTC",
            direction="up",
            strike=25000,
            expiry=datetime(2024, 2, 1, tzinfo=UTC),
        )
        features = extractor.extract(prices, meta, datetime(2024, 1, 15, tzinfo=UTC))
        assert math.isnan(features["ocaml_vol_regime"])
        assert math.isnan(features["ocaml_vol_percentile"])
        assert math.isnan(features["vol_arb_mean_zscore"])
        assert math.isnan(features["vol_arb_net_skew"])
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/crypto/test_features.py::TestIPCFeatures -v`
Expected: FAIL (parameter not accepted / key not found)

---

## Task 10: IPC Features in Extractor — Implementation

**Files:**
- Modify: `src/sibyl/domains/crypto/features/extractor.py`

**Step 1: Add parameters, features, and extraction**

In `extract()` signature (after `dollar_bar_data`), add:
```python
        ipc_vol_regime: dict[str, Any] | None = None,
        ipc_vol_arb: dict[str, Any] | None = None,
```

Also add `from typing import Any` to the imports if not already present.

In `_empty_features()` names list (after dollar bar features), add:
```python
            # OCaml DX IPC — vol regime (2-min Deribit tick classification)
            "ocaml_vol_regime",
            "ocaml_vol_percentile",
            # OCaml DX IPC — vol arb (SVI fitter surface dislocation)
            "vol_arb_mean_zscore",
            "vol_arb_net_skew",
```

In `core_feature_names()` supplementary set (after dollar bar), add:
```python
            # OCaml DX IPC features require running DX engine
            "ocaml_vol_regime", "ocaml_vol_percentile",
            "vol_arb_mean_zscore", "vol_arb_net_skew",
```

In `extract()` body (after dollar bar block, before `return features`), add:
```python
        # --- OCaml DX IPC features (4) ---
        if ipc_vol_regime is not None:
            _REGIME_ORD = {"low": 0.0, "medium": 1.0, "high": 2.0}
            features["ocaml_vol_regime"] = _REGIME_ORD.get(
                ipc_vol_regime.get("vol_regime", ""), float("nan"),
            )
            pct = ipc_vol_regime.get("vol_percentile")
            if pct is not None:
                features["ocaml_vol_percentile"] = float(pct)

        if ipc_vol_arb is not None:
            zs = ipc_vol_arb.get("mean_zscore")
            if zs is not None:
                features["vol_arb_mean_zscore"] = float(zs)
            ns = ipc_vol_arb.get("net_skew")
            if ns is not None:
                features["vol_arb_net_skew"] = float(ns)
```

**Step 2: Run tests to verify they pass**

Run: `uv run pytest tests/unit/domains/crypto/test_features.py::TestIPCFeatures -v`
Expected: 3 PASS

**Step 3: Commit**

```bash
git add src/sibyl/domains/crypto/features/extractor.py tests/unit/domains/crypto/test_features.py
git commit -m "Phase 2: OCaml DX IPC features (vol regime + vol arb) in extractor"
```

---

## Task 11: Model.py + Trainer Wiring

**Files:**
- Modify: `src/sibyl/domains/crypto/model.py` (pass new kwargs to extractor)
- No trainer changes needed (dollar bars already handled by `_merge_dollar_bar_features()`, IPC/adverse selection are live-only)

**Step 1: Wire new extractor params in `_predict_ml()`**

In `model.py`, in the `_predict_ml()` method's `self._extractor.extract()` call (around lines 934-950), add the new kwargs:

```python
        features = self._extractor.extract(
            prices, metadata, as_of,
            funding_rates=context.get("funding_rates"),
            open_interest=context.get("open_interest"),
            implied_vol=context.get("implied_vol"),
            macro=context.get("macro"),
            cross_asset_prices=context.get("cross_asset_prices"),
            fear_greed=context.get("fear_greed"),
            hmm_regime=hmm_regime,
            options_chain=context.get("options_chain"),
            cross_asset_iv=context.get("cross_asset_iv"),
            coinmetrics_data=context.get("coinmetrics_data"),
            exchange_flow_data=context.get("exchange_flow_data"),
            defi_data=context.get("defi_data"),
            onchain_data=context.get("onchain_data"),
            social_sentiment=context.get("social_sentiment"),
            # Phase 2: new live-inference features
            adverse_selection_score=context.get("adverse_selection_score"),
            dollar_bar_data=context.get("dollar_bar_data"),
            ipc_vol_regime=context.get("ipc_vol_regime"),
            ipc_vol_arb=context.get("ipc_vol_arb"),
        )
```

**Step 2: Run model tests**

Run: `uv run pytest tests/unit/domains/crypto/test_model.py -q`
Expected: All pass (no regression — new params default to None)

**Step 3: Commit**

```bash
git add src/sibyl/domains/crypto/model.py
git commit -m "Phase 2: wire adverse selection, dollar bars, IPC features to model"
```

---

## Task 12: Bookkeeping — Feature Count & Backward Compat

**Files:**
- Modify: `tests/unit/domains/crypto/test_features.py` (update feature count + supplementary set)
- Modify: `src/sibyl/domains/crypto/features/extractor.py` (verify docstring)

**Step 1: Update feature count assertion**

In `test_features.py`, update `test_feature_count`:
```python
    def test_feature_count(self, extractor):
        assert len(extractor.feature_names()) == 152
```

Note: 143 (Phase 1) + 1 (adverse selection) + 4 (dollar bar) + 4 (IPC) = 152.

(Updated from 151 target because we also add 1 adverse selection feature to the 8 from the design.)

**Step 2: Update `test_all_features_accounted_for` supplementary set**

Add to the `expected_supplementary` set:
```python
            # Phase 2: Adverse Selection
            "adverse_selection_5m",
            # Phase 2: Dollar Bar
            "dollar_bar_duration_var", "dollar_bar_volume_clock",
            "dollar_bar_return_autocorr", "dollar_bar_buy_imbalance",
            # Phase 2: OCaml DX IPC
            "ocaml_vol_regime", "ocaml_vol_percentile",
            "vol_arb_mean_zscore", "vol_arb_net_skew",
```

**Step 3: Run tests to verify**

Run: `uv run pytest tests/unit/domains/crypto/test_features.py -q`
Expected: All pass

**Step 4: Commit**

```bash
git add tests/unit/domains/crypto/test_features.py
git commit -m "Phase 2: update feature count 143 → 152, backward compat supplementary set"
```

---

## Task 13: Registry Updates

**Files:**
- Modify: `research/categories/portfolio.json` (HRP → implemented)
- Modify: `research/categories/microstructure.json` (adverse selection meta-feature → implemented)
- Modify: `research/categories/feature_engineering.json` (dollar bars → implemented)
- Modify: `research/categories/regime.json` (OCaml vol regime → implemented)
- Modify: `research/categories/calibration.json` (OCaml vol arb → implemented, or whichever category it's in)
- Modify: `research/index.json` (update implemented count)

**Step 1: Mark items as implemented**

For each research registry JSON file, find the relevant item by ID and change `"status": "proposed"` to `"status": "implemented"`. IDs to update:
- `hierarchical-risk-parity` → implemented
- `adverse-selection-meta-feature` → implemented
- `dollar-bar-live-inference` → implemented
- `ocaml-vol-regime-export` → implemented
- `ocaml-vol-arb-export` → implemented

Update `research/index.json` stats: `"implemented"` += 5, `"proposed"` -= 5.

**Step 2: Verify registry integrity**

Run: `uv run python -c "import json; idx = json.load(open('research/index.json')); print(f'Total: {idx[\"stats\"][\"total\"]}, Impl: {idx[\"stats\"][\"implemented\"]}, Prop: {idx[\"stats\"][\"proposed\"]}')"`
Expected: `Total: 170, Impl: 123, Prop: 46`

**Step 3: Commit**

```bash
git add research/categories/*.json research/index.json
git commit -m "Phase 2: mark 5 registry items as implemented (118 → 123)"
```

---

## Task 14: Full Test Suite Verification

**Step 1: Run crypto feature tests**

Run: `uv run pytest tests/unit/domains/crypto/test_features.py -q`
Expected: All pass

**Step 2: Run model tests**

Run: `uv run pytest tests/unit/domains/crypto/test_model.py -q`
Expected: All pass

**Step 3: Run IPC tests**

Run: `uv run pytest tests/unit/ipc/ -q`
Expected: All pass

**Step 4: Run trading tests (HRP)**

Run: `uv run pytest tests/unit/trading/ -q`
Expected: All pass

**Step 5: Run broader crypto + trading suite**

Run: `uv run pytest tests/unit/domains/crypto/ tests/unit/trading/ tests/unit/ipc/ -q`
Expected: All pass, 0 failures

---

## OCaml Writers (out of scope for Python plan)

The OCaml-side writers (`vol_regime_writer.ml` and `vol_arb_writer.ml`) are handled separately in the OCaml DX codebase under `ocaml/lib/ipc/`. They follow the existing `bridge.ml` atomic write pattern (`write_json_atomic`) and are tested in OCaml's own test suite. The Python side only reads these files — no OCaml implementation in this plan.

---

## Verification Checklist

After all tasks complete:

```bash
# Feature count
uv run python -c "from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor; e = CryptoFeatureExtractor(); print(f'Features: {len(e.feature_names())}')"
# Expected: Features: 152

# Registry count
uv run python -c "import json; idx = json.load(open('research/index.json')); print(idx['stats'])"
# Expected: {'total': 170, 'implemented': 123, 'proposed': 46, 'superseded': 1}

# Full test suite
uv run pytest tests/unit/domains/crypto/ tests/unit/trading/ tests/unit/ipc/ -q
```

## Files Modified/Created Summary

| File | Action | Task |
|------|--------|------|
| `src/sibyl/trading/portfolio_allocator.py` | Modify: add HRPAllocator | 2 |
| `src/sibyl/domains/crypto/features/extractor.py` | Modify: +3 params, +9 features, 3 extraction blocks | 4,6,10 |
| `src/sibyl/domains/crypto/model.py` | Modify: +4 kwargs in _predict_ml | 11 |
| `src/sibyl/ipc/message.py` | Modify: +2 dataclasses, +2 parsers | 8 |
| `src/sibyl/ipc/bridge.py` | Modify: +2 read methods, updated imports | 8 |
| `tests/unit/trading/test_hrp_allocator.py` | Create: 8 tests | 1 |
| `tests/unit/domains/crypto/test_features.py` | Modify: +3 test classes (8 tests), feature count 143→152 | 3,5,9,12 |
| `tests/unit/ipc/test_bridge.py` | Modify: +4 tests | 7 |
| `research/categories/*.json` (5 files) | Modify: status → implemented | 13 |
| `research/index.json` | Modify: stats update | 13 |
