# N2: Pipeline Wiring + LLM Signals — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Activate 2 dormant N1 modules (RegimeExecutionTactics, BVC VPIN) by wiring into the live pipeline, add cross-asset correlation regime detection, and introduce the first 2 LLM signal modules (anomaly explanation, embedding similarity).

**Architecture:** Tasks 1-2 are pure wiring (modify existing files). Task 3 creates a new HMM-based module + wiring. Tasks 4-5 create new standalone modules with optional deps (anthropic, sentence-transformers). All tasks are independent.

**Tech Stack:** Python 3.13, numpy, scikit-learn, hmmlearn (optional), anthropic (optional), sentence-transformers (optional)

---

## Files to Create/Modify

| File | Action | Task | Description |
|------|--------|------|-------------|
| `src/sibyl/config/schema.py` | MODIFY | 1,2 | Add regime_tactics + vpin_classification fields |
| `src/sibyl/trading/directional.py` | MODIFY | 1 | Wire RegimeExecutionTactics into _calculate_kelly() |
| `src/sibyl/cli/factory.py` | MODIFY | 1,2 | Pass regime tactics config + vpin classification |
| `src/sibyl/execution/live_trader.py` | MODIFY | 2 | Pass price_change to VPIN update() |
| `src/sibyl/learning/correlation_regime.py` | CREATE | 3 | CorrelationRegimeDetector (~120 LOC) |
| `src/sibyl/monitoring/anomaly_explainer.py` | CREATE | 4 | AnomalyExplainer (~100 LOC) |
| `src/sibyl/domains/crypto/embedding_similarity.py` | CREATE | 5 | EmbeddingSimilarity (~90 LOC) |
| `tests/unit/trading/test_regime_tactics_wiring.py` | CREATE | 1 | ~20 tests |
| `tests/unit/risk/test_vpin_bvc_wiring.py` | CREATE | 2 | ~15 tests |
| `tests/unit/learning/test_correlation_regime.py` | CREATE | 3 | ~25 tests |
| `tests/unit/monitoring/test_anomaly_explainer.py` | CREATE | 4 | ~20 tests |
| `tests/unit/domains/crypto/test_embedding_similarity.py` | CREATE | 5 | ~20 tests |
| `research/categories/regime.json` | MODIFY | 3 | cross-asset-correlation-regime → implemented |
| `research/categories/llm_signals.json` | MODIFY | 4,5 | anomaly-explanation, embedding-similarity → implemented |

---

## Task 1: Wire RegimeExecutionTactics → DirectionalStrategy

**Registry**: Wiring for already-implemented `regime-execution-tactics`

**Modify**: `src/sibyl/config/schema.py`, `src/sibyl/trading/directional.py`, `src/sibyl/cli/factory.py`
**Test**: `tests/unit/trading/test_regime_tactics_wiring.py`

### Schema Changes (schema.py)

Add to `DirectionalStrategyConfig` (after `regime_radius_multipliers` field, ~line 170):

```python
# Regime execution tactics (multiplicative scaling of min_edge + kelly_cap)
use_regime_tactics: bool = False
bull_min_edge_mult: float = 1.25
neutral_min_edge_mult: float = 1.0
bear_min_edge_mult: float = 0.75
bull_kelly_scale: float = 0.8
neutral_kelly_scale: float = 1.0
bear_kelly_scale: float = 0.6
unknown_regime_mult: float = 1.0
unknown_kelly_scale: float = 1.0
```

### DirectionalStrategy Changes (directional.py)

1. **Import** at top of file:
```python
from sibyl.trading.regime_tactics import RegimeExecutionTactics, RegimeTacticsConfig
```

2. **In DirectionalConfig dataclass** (~line 148), add matching fields:
```python
use_regime_tactics: bool = False
bull_min_edge_mult: float = 1.25
neutral_min_edge_mult: float = 1.0
bear_min_edge_mult: float = 0.75
bull_kelly_scale: float = 0.8
neutral_kelly_scale: float = 1.0
bear_kelly_scale: float = 0.6
unknown_regime_mult: float = 1.0
unknown_kelly_scale: float = 1.0
```

3. **In `__init__()`**, create RegimeExecutionTactics instance:
```python
# After existing init code
self._regime_tactics: RegimeExecutionTactics | None = None
if self._config.use_regime_tactics:
    self._regime_tactics = RegimeExecutionTactics(
        RegimeTacticsConfig(
            bull_min_edge_mult=self._config.bull_min_edge_mult,
            neutral_min_edge_mult=self._config.neutral_min_edge_mult,
            bear_min_edge_mult=self._config.bear_min_edge_mult,
            bull_kelly_scale=self._config.bull_kelly_scale,
            neutral_kelly_scale=self._config.neutral_kelly_scale,
            bear_kelly_scale=self._config.bear_kelly_scale,
            unknown_regime_mult=self._config.unknown_regime_mult,
            unknown_kelly_scale=self._config.unknown_kelly_scale,
        )
    )
```

4. **In `_calculate_kelly()`** (~line 1584), before the regime_kelly_caps block, apply tactics:
```python
# Regime execution tactics: multiplicative scaling (applied BEFORE absolute caps)
kelly_cap = self._config.kelly_fraction_cap
effective_min_edge = self._config.min_edge_cents

if self._regime_tactics is not None and full_output is not None:
    hmm_regime = full_output.get("hmm_regime")
    effective_min_edge, kelly_cap = self._regime_tactics.adjust(
        self._config.min_edge_cents, kelly_cap, hmm_regime,
    )

# Existing regime_kelly_caps block follows (absolute caps override if lower)
if self._config.regime_kelly_caps is not None and full_output is not None:
    ...
```

5. **Return effective_min_edge** from `_calculate_kelly()` or use it before the method is called. The min_edge comparison happens in `on_market_data()` around line 470 where edge is checked against `self._config.min_edge_cents`. The cleanest approach: store `effective_min_edge` as an instance variable updated per-call.

**Alternative approach** (simpler): Apply regime tactics in `on_market_data()` just before the edge check:

```python
# In on_market_data(), after getting prediction and computing edge:
min_edge = self._config.min_edge_cents
if self._regime_tactics is not None:
    hmm_regime = (prediction.full_output or {}).get("hmm_regime")
    min_edge, _ = self._regime_tactics.adjust(
        self._config.min_edge_cents, self._config.kelly_fraction_cap, hmm_regime,
    )

# Use min_edge instead of self._config.min_edge_cents for entry check
if abs(edge_cents) < min_edge:
    return []  # Insufficient edge
```

And in `_calculate_kelly()`, apply only the kelly_cap scaling:

```python
kelly_cap = self._config.kelly_fraction_cap
if self._regime_tactics is not None and full_output is not None:
    _, kelly_cap = self._regime_tactics.adjust(
        self._config.min_edge_cents, kelly_cap, full_output.get("hmm_regime"),
    )
```

### Factory Changes (factory.py)

In the `create_strategy()` directional path (~line 397-470), pass new fields to `DirectionalConfig`:

```python
use_regime_tactics=strat_cfg.use_regime_tactics,
bull_min_edge_mult=strat_cfg.bull_min_edge_mult,
neutral_min_edge_mult=strat_cfg.neutral_min_edge_mult,
bear_min_edge_mult=strat_cfg.bear_min_edge_mult,
bull_kelly_scale=strat_cfg.bull_kelly_scale,
neutral_kelly_scale=strat_cfg.neutral_kelly_scale,
bear_kelly_scale=strat_cfg.bear_kelly_scale,
unknown_regime_mult=strat_cfg.unknown_regime_mult,
unknown_kelly_scale=strat_cfg.unknown_kelly_scale,
```

### Tests (~20)

- Regime tactics disabled by default (no scaling when use_regime_tactics=False)
- Bull regime: min_edge scaled up (1.25x), kelly_cap scaled down (0.8x)
- Bear regime: min_edge scaled down (0.75x), kelly_cap scaled down (0.6x)
- Neutral regime: no scaling
- Unknown/NaN regime: fallback multipliers
- Entry blocked when regime-adjusted min_edge exceeds edge
- Entry allowed when regime-adjusted min_edge is below edge
- Kelly cap correctly reduced in bear regime
- Regime tactics + regime_kelly_caps interaction (tactics first, caps constrain)
- Config passthrough from schema → factory → DirectionalConfig

---

## Task 2: Wire BVC VPIN → Factory/Config/LiveTrader

**Registry**: Wiring for already-implemented `vpin-v2` (BVC upgrade)

**Modify**: `src/sibyl/config/schema.py`, `src/sibyl/cli/factory.py`, `src/sibyl/execution/live_trader.py`
**Test**: `tests/unit/risk/test_vpin_bvc_wiring.py`

### Schema Changes (schema.py)

Add to `RiskConfig` (after `vpin_min_scale` field, ~line 73):

```python
vpin_classification: str = "tick"  # "tick" or "bvc"
```

### Factory Changes (factory.py)

In the VPIN creation block (~line 720-740), pass classification:

```python
vpin_estimator = VPINEstimator(
    config=vpin_config,
    classification=risk.vpin_classification,
)
logger.info(
    "VPIN gate enabled (bucket=%d, n=%d, threshold=%.2f, classification=%s)",
    risk.vpin_bucket_volume, risk.vpin_n_buckets,
    risk.vpin_toxicity_threshold, risk.vpin_classification,
)
```

### LiveTrader Changes (live_trader.py)

In `_on_fill_callback()` (~line 500-506), compute and pass price_change:

```python
# Feed VPIN estimator with fill data (map yes/no → buy/sell)
if self._vpin_estimator is not None:
    vpin_side = "buy" if order.side.value == "yes" else "sell"
    # Compute price_change for BVC classification
    price_change = 0.0
    if self._price_history is not None:
        buf = self._price_history._buffers.get(order.contract_id)
        if buf and len(buf) >= 2:
            price_change = float(buf[-1].price_cents - buf[-2].price_cents)
    self._vpin_estimator.update(
        price_cents=order.avg_fill_price_cents,
        volume=order.filled_quantity,
        side=vpin_side,
        price_change=price_change,
    )
```

**Note**: Accessing `_buffers` is not ideal. Better approach — add a `last_price_change()` method to PriceHistoryTracker:

```python
# In price_history.py
def last_price_change(self, contract_id: str) -> float:
    """Return price change between last two observations, or 0.0."""
    buf = self._buffers.get(contract_id)
    if buf is None or len(buf) < 2:
        return 0.0
    return float(buf[-1].price_cents - buf[-2].price_cents)
```

Then in live_trader.py:
```python
price_change = 0.0
if self._price_history is not None:
    price_change = self._price_history.last_price_change(order.contract_id)
```

### Tests (~15)

- Factory creates VPINEstimator with classification="bvc" when config says so
- Factory creates VPINEstimator with classification="tick" by default
- Invalid classification in config raises error
- LiveTrader passes price_change=0.0 when no price history
- LiveTrader passes correct price_change from PriceHistoryTracker
- BVC VPIN produces different estimates than tick VPIN (smoke test)
- PriceHistoryTracker.last_price_change() returns 0.0 for unknown contract
- PriceHistoryTracker.last_price_change() returns 0.0 for single observation
- PriceHistoryTracker.last_price_change() returns correct delta for two observations
- End-to-end: fill → price_change computed → VPIN updated

---

## Task 3: Cross-Asset Correlation Regime

**Registry**: `cross-asset-correlation-regime` (regime.json)

**Create**: `src/sibyl/learning/correlation_regime.py`
**Modify**: `src/sibyl/domains/crypto/model.py` (add correlation_regime to full_output), `src/sibyl/config/schema.py` (add config fields)
**Test**: `tests/unit/learning/test_correlation_regime.py`

### Class: CorrelationRegimeDetector

```python
from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# Optional hmmlearn import (same pattern as hmm_regime.py)
try:
    from hmmlearn.hmm import GaussianHMM as _GaussianHMM
    _HAS_HMMLEARN = True
except ImportError:
    _HAS_HMMLEARN = False

REGIME_LOW_CORR = 0
REGIME_NORMAL_CORR = 1
REGIME_HIGH_CORR = 2


@dataclass(frozen=True)
class CorrelationRegimeConfig:
    """Configuration for correlation regime detection."""
    n_components: int = 3
    window: int = 30
    min_observations: int = 10
    n_iter: int = 100
    random_state: int = 42


class CorrelationRegimeDetector:
    """Detect cross-asset correlation regimes via HMM.

    Tracks rolling mean absolute pairwise correlation across assets.
    Fits a 3-state Gaussian HMM to classify: low-correlation (0),
    normal (1), high-correlation (2).

    States are sorted by ascending mean correlation:
    0 = low (diversified), 1 = normal, 2 = high (crisis/euphoria).
    """

    def __init__(self, config: CorrelationRegimeConfig | None = None) -> None:
        self._config = config or CorrelationRegimeConfig()
        self._history: deque[float] = deque(maxlen=self._config.window)
        self._model: Any = None
        self._state_order: list[int] | None = None
        self._fitted = False

    def update(self, mean_abs_correlation: float) -> None:
        """Record a new mean absolute correlation snapshot."""
        self._history.append(float(mean_abs_correlation))

    def fit(self, correlation_series: np.ndarray) -> CorrelationRegimeDetector:
        """Fit HMM on historical mean absolute correlation series.

        Parameters
        ----------
        correlation_series:
            1-D array of mean |ρ| values over time.
        """
        if not _HAS_HMMLEARN:
            logger.warning("hmmlearn not installed; correlation regime disabled")
            return self

        X = np.asarray(correlation_series, dtype=np.float64).reshape(-1, 1)
        if len(X) < self._config.min_observations:
            logger.warning(
                "Insufficient data for correlation regime (%d < %d)",
                len(X), self._config.min_observations,
            )
            return self

        self._model = _GaussianHMM(
            n_components=self._config.n_components,
            covariance_type="full",
            n_iter=self._config.n_iter,
            random_state=self._config.random_state,
        )
        self._model.fit(X)

        # Sort states by ascending mean correlation
        # state 0 = lowest mean |ρ| = low-corr, state 2 = highest = high-corr
        means = self._model.means_.flatten()
        self._state_order = [int(x) for x in np.argsort(means)]
        self._fitted = True
        return self

    def predict(self) -> int:
        """Predict current correlation regime from recent history.

        Returns 0 (low-corr), 1 (normal), 2 (high-corr).
        Falls back to 1 (normal) if not fitted or insufficient data.
        """
        if not self._fitted or self._model is None or self._state_order is None:
            return REGIME_NORMAL_CORR

        if len(self._history) < self._config.min_observations:
            return REGIME_NORMAL_CORR

        try:
            X = np.array(list(self._history), dtype=np.float64).reshape(-1, 1)
            raw_state = int(self._model.predict(X)[-1])
            return self._state_order.index(raw_state)
        except Exception:
            return REGIME_NORMAL_CORR

    @property
    def fitted(self) -> bool:
        return self._fitted

    def save(self, path: str | Path) -> None:
        """Save detector state to JSON."""
        path = Path(path)
        state: dict = {
            "config": {
                "n_components": self._config.n_components,
                "window": self._config.window,
                "min_observations": self._config.min_observations,
                "n_iter": self._config.n_iter,
                "random_state": self._config.random_state,
            },
            "fitted": self._fitted,
            "history": list(self._history),
        }
        if self._fitted and self._model is not None:
            state["means"] = self._model.means_.tolist()
            state["covars"] = self._model.covars_.tolist()
            state["transmat"] = self._model.transmat_.tolist()
            state["startprob"] = self._model.startprob_.tolist()
            state["state_order"] = self._state_order
        path.write_text(json.dumps(state, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> CorrelationRegimeDetector:
        """Load detector from JSON."""
        path = Path(path)
        data = json.loads(path.read_text())
        cfg = CorrelationRegimeConfig(**data["config"])
        det = cls(config=cfg)
        det._history = deque(data.get("history", []), maxlen=cfg.window)
        if data.get("fitted") and _HAS_HMMLEARN:
            det._model = _GaussianHMM(
                n_components=cfg.n_components,
                covariance_type="full",
            )
            det._model.means_ = np.array(data["means"])
            det._model.covars_ = np.array(data["covars"])
            det._model.transmat_ = np.array(data["transmat"])
            det._model.startprob_ = np.array(data["startprob"])
            det._state_order = data["state_order"]
            det._fitted = True
        return det
```

### Helper: compute_mean_abs_correlation

```python
def compute_mean_abs_correlation(
    returns_matrix: np.ndarray,
    window: int = 20,
) -> float:
    """Compute mean absolute pairwise correlation from a returns matrix.

    Parameters
    ----------
    returns_matrix:
        Shape (T, N) where T = timestamps, N = assets.
    window:
        Use last `window` rows.

    Returns
    -------
    Mean |ρ| across all unique pairs, or 0.0 if insufficient data.
    """
    if returns_matrix.shape[0] < 3 or returns_matrix.shape[1] < 2:
        return 0.0
    data = returns_matrix[-window:]
    corr = np.corrcoef(data.T)
    n = corr.shape[0]
    mask = ~np.eye(n, dtype=bool)
    return float(np.abs(corr[mask]).mean())
```

### Integration in Crypto Model

In `src/sibyl/domains/crypto/model.py`, in `predict_full()` method, after existing cross-asset correlation computation:

```python
# Add correlation regime to full_output (if detector available)
if hasattr(self, '_correlation_regime') and self._correlation_regime is not None:
    mean_corr = full_output.get("cross_asset_correlation", 0.0)
    if isinstance(mean_corr, (int, float)):
        self._correlation_regime.update(mean_corr)
    full_output["correlation_regime"] = self._correlation_regime.predict()
```

### Tests (~25)

- Fit on synthetic low/high correlation series, predict correct regime
- Predict returns 1 (normal) when not fitted
- Predict returns 1 (normal) with insufficient observations
- Update appends to deque, respects window
- State sorting: low-correlation → 0, high-correlation → 2
- Save/load roundtrip preserves model + history
- Load without hmmlearn falls back gracefully
- compute_mean_abs_correlation: identity matrix → 0, perfect correlation → 1
- compute_mean_abs_correlation: insufficient data → 0.0
- Config validation
- History deque maxlen

---

## Task 4: Anomaly Explanation

**Registry**: `anomaly-explanation` (llm_signals.json)

**Create**: `src/sibyl/monitoring/anomaly_explainer.py`
**Test**: `tests/unit/monitoring/test_anomaly_explainer.py`

### Class: AnomalyExplainer

```python
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Optional anthropic import
try:
    import anthropic
    _HAS_ANTHROPIC = True
except ImportError:
    _HAS_ANTHROPIC = False


@dataclass(frozen=True)
class AnomalyContext:
    """Context for an anomaly to be explained."""
    anomaly_type: str          # "psi_drift", "cusum_break", "data_stale", "vpin_toxic", etc.
    feature_name: str | None = None
    current_value: float = 0.0
    reference_value: float = 0.0
    threshold: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


# Template-based explanations (no API needed)
_TEMPLATES: dict[str, str] = {
    "psi_drift": (
        "Feature '{feature_name}' distribution shifted "
        "(PSI={current_value:.3f}, threshold={threshold:.3f}). "
        "Check for regime change or data pipeline issue."
    ),
    "cusum_break": (
        "Structural break detected in '{feature_name}' "
        "(CUSUM stat={current_value:.2f}, threshold={threshold:.2f}). "
        "Price process mean may have shifted. "
        "Consider pausing entries until regime stabilizes."
    ),
    "data_stale": (
        "Data file '{feature_name}' is {current_value:.1f}h stale "
        "(threshold={threshold:.1f}h). "
        "Check fetcher pipeline for errors or network issues."
    ),
    "vpin_toxic": (
        "VPIN toxicity elevated ({current_value:.3f}, "
        "threshold={threshold:.3f}). "
        "Informed trading detected — consider reducing position sizes."
    ),
    "calibration_drift": (
        "Calibration drift detected "
        "(score={current_value:.3f}, threshold={threshold:.3f}). "
        "Model probabilities may be unreliable. "
        "Consider triggering recalibration."
    ),
    "feature_health": (
        "Feature health check failed for '{feature_name}' "
        "(NaN ratio={current_value:.2%}, threshold={threshold:.2%}). "
        "Data pipeline may have gaps."
    ),
}

_DEFAULT_TEMPLATE = (
    "Anomaly '{anomaly_type}' detected"
    "{feature_part}"
    " (value={current_value:.4f}, threshold={threshold:.4f})."
)


class AnomalyExplainer:
    """Generate human-readable explanations for detected anomalies.

    Uses template-based explanations by default. Optionally enhanced
    with Claude API for richer context (use_llm=True).
    """

    def __init__(
        self,
        *,
        use_llm: bool = False,
        api_key: str | None = None,
        model: str = "claude-haiku-4-5-20251001",
        max_tokens: int = 200,
    ) -> None:
        self._use_llm = use_llm and _HAS_ANTHROPIC and api_key is not None
        self._client: Any = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=api_key)
        self._model = model
        self._max_tokens = max_tokens

    def explain(self, context: AnomalyContext) -> str:
        """Generate explanation for a single anomaly.

        Returns template-based explanation. If use_llm=True and
        API is available, enhances with LLM-generated context.
        Falls back to template on any API error.
        """
        template_explanation = self._template_explain(context)

        if not self._use_llm or self._client is None:
            return template_explanation

        try:
            return self._llm_explain(context, template_explanation)
        except Exception:
            logger.debug("LLM explanation failed, using template", exc_info=True)
            return template_explanation

    def explain_batch(self, contexts: list[AnomalyContext]) -> list[str]:
        """Generate explanations for multiple anomalies."""
        return [self.explain(ctx) for ctx in contexts]

    def _template_explain(self, context: AnomalyContext) -> str:
        """Generate explanation from templates."""
        template = _TEMPLATES.get(context.anomaly_type)
        if template is not None:
            try:
                return template.format(
                    feature_name=context.feature_name or "unknown",
                    current_value=context.current_value,
                    reference_value=context.reference_value,
                    threshold=context.threshold,
                    **context.metadata,
                )
            except (KeyError, ValueError):
                pass  # Fall through to default

        feature_part = (
            f" on '{context.feature_name}'" if context.feature_name else ""
        )
        return _DEFAULT_TEMPLATE.format(
            anomaly_type=context.anomaly_type,
            feature_part=feature_part,
            current_value=context.current_value,
            threshold=context.threshold,
        )

    def _llm_explain(self, context: AnomalyContext, template: str) -> str:
        """Enhance explanation via Claude API."""
        prompt = (
            f"You are a quantitative trading system monitor. "
            f"Explain this anomaly in 1-2 sentences for a trader:\n\n"
            f"Type: {context.anomaly_type}\n"
            f"Feature: {context.feature_name or 'N/A'}\n"
            f"Current value: {context.current_value}\n"
            f"Reference value: {context.reference_value}\n"
            f"Threshold: {context.threshold}\n"
            f"Template explanation: {template}\n\n"
            f"Provide a concise, actionable explanation."
        )
        response = self._client.messages.create(
            model=self._model,
            max_tokens=self._max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        return response.content[0].text
```

### Tests (~20)

- Template: PSI drift produces correct explanation with feature name and values
- Template: CUSUM break produces correct explanation
- Template: data stale produces correct explanation
- Template: VPIN toxic produces correct explanation
- Template: calibration drift produces correct explanation
- Template: feature health produces correct explanation
- Template: unknown anomaly_type uses default template
- Template: None feature_name handled gracefully
- Template: metadata dict formatting works
- Batch: explain_batch returns list of same length
- LLM disabled by default (use_llm=False)
- LLM disabled when no API key
- LLM disabled when anthropic not installed (mock _HAS_ANTHROPIC=False)
- LLM fallback: API error → returns template explanation
- LLM: mock client returns enriched explanation
- AnomalyContext: frozen dataclass, default values
- Explainer with no templates still produces readable output

---

## Task 5: Embedding Similarity

**Registry**: `embedding-similarity` (llm_signals.json)

**Create**: `src/sibyl/domains/crypto/embedding_similarity.py`
**Test**: `tests/unit/domains/crypto/test_embedding_similarity.py`

### Class: EmbeddingSimilarity

```python
from __future__ import annotations

import logging
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# Optional sentence-transformers import
try:
    from sentence_transformers import SentenceTransformer as _SentenceTransformer
    _HAS_TRANSFORMERS = True
except ImportError:
    _HAS_TRANSFORMERS = False


class EmbeddingSimilarity:
    """Compute semantic similarity between contract descriptions.

    Default: TF-IDF vectorizer + cosine similarity (zero external deps beyond sklearn).
    Optional: sentence-transformers MiniLM model for richer embeddings.
    """

    def __init__(self, *, use_transformer: bool = False) -> None:
        self._use_transformer = use_transformer and _HAS_TRANSFORMERS
        self._model: Any = None
        self._vectorizer: Any = None

        if self._use_transformer:
            self._model = _SentenceTransformer("all-MiniLM-L6-v2")
        else:
            from sklearn.feature_extraction.text import TfidfVectorizer
            self._vectorizer = TfidfVectorizer(
                stop_words="english",
                max_features=5000,
                ngram_range=(1, 2),
            )

    def similarity(self, text_a: str, text_b: str) -> float:
        """Compute cosine similarity between two texts.

        Returns value in [0, 1] (cosine similarity, clamped non-negative).
        Returns 0.0 if either text is empty.
        """
        if not text_a.strip() or not text_b.strip():
            return 0.0

        if self._use_transformer and self._model is not None:
            embeddings = self._model.encode([text_a, text_b])
            return float(max(0.0, self._cosine(embeddings[0], embeddings[1])))

        # TF-IDF fallback
        try:
            tfidf = self._vectorizer.fit_transform([text_a, text_b])
            sim = (tfidf[0] @ tfidf[1].T).toarray()[0, 0]
            return float(max(0.0, sim))
        except ValueError:
            return 0.0

    def find_best_match(
        self, query: str, candidates: list[str],
    ) -> tuple[int, float]:
        """Find the most similar candidate to query.

        Returns (index, similarity_score). Returns (-1, 0.0) if no candidates.
        """
        if not candidates or not query.strip():
            return (-1, 0.0)

        scores = [self.similarity(query, c) for c in candidates]
        best_idx = int(np.argmax(scores))
        return (best_idx, scores[best_idx])

    def similarity_matrix(self, texts: list[str]) -> np.ndarray:
        """Compute pairwise similarity matrix.

        Returns NxN numpy array of cosine similarities.
        """
        n = len(texts)
        if n == 0:
            return np.array([]).reshape(0, 0)

        if self._use_transformer and self._model is not None:
            embeddings = self._model.encode(texts)
            # Normalize
            norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
            norms = np.where(norms == 0, 1, norms)
            normalized = embeddings / norms
            mat = normalized @ normalized.T
            return np.clip(mat, 0.0, 1.0)

        # TF-IDF fallback
        try:
            tfidf = self._vectorizer.fit_transform(texts)
            mat = (tfidf @ tfidf.T).toarray()
            return np.clip(mat, 0.0, 1.0)
        except ValueError:
            return np.zeros((n, n))

    @staticmethod
    def _cosine(a: np.ndarray, b: np.ndarray) -> float:
        """Cosine similarity between two vectors."""
        norm_a = np.linalg.norm(a)
        norm_b = np.linalg.norm(b)
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return float(np.dot(a, b) / (norm_a * norm_b))
```

### Tests (~20)

- TF-IDF: identical texts → similarity ~1.0
- TF-IDF: completely different texts → similarity ~0.0
- TF-IDF: similar texts (paraphrased) → similarity > 0.5
- TF-IDF: empty text → 0.0
- TF-IDF: whitespace-only text → 0.0
- find_best_match: returns correct index for best match
- find_best_match: empty candidates → (-1, 0.0)
- find_best_match: empty query → (-1, 0.0)
- similarity_matrix: diagonal is 1.0 (self-similarity)
- similarity_matrix: symmetric (mat[i][j] == mat[j][i])
- similarity_matrix: empty list → (0,0) array
- similarity_matrix: single text → [[1.0]]
- Transformer mode disabled when sentence-transformers not installed
- Transformer mode: mock model produces valid embeddings
- _cosine: zero vector → 0.0
- _cosine: parallel vectors → 1.0
- _cosine: orthogonal vectors → 0.0
- Contract matching use case: "BTC above $70,000" ↔ "Bitcoin price over $70K" → high similarity
- Contract matching use case: "BTC above $70,000" ↔ "ETH above $4,000" → lower similarity

---

## Task 6: Registry Updates

**Modify**: `research/categories/regime.json`, `research/categories/llm_signals.json`

Update 3 items from "proposed" to "implemented":

1. `cross-asset-correlation-regime` → status: "implemented", session: "N2"
2. `anomaly-explanation` → status: "implemented", session: "N2"
3. `embedding-similarity` → status: "implemented", session: "N2"

Note: Tasks 1-2 are wiring of already-implemented items, so no registry changes needed for them.

---

## Execution Order

Tasks 1-5 are independent. Recommended parallel pairs:
- **Wave 1**: Tasks 1 + 2 (wiring, both modify schema.py but different sections)
- **Wave 2**: Tasks 3 + 4 + 5 (new modules, fully independent)
- **Wave 3**: Task 6 (registry updates)

Or sequential: 1 → 2 → 3 → 4 → 5 → 6 (simplest, avoids schema.py conflicts)

## Patterns to Follow

| Pattern | Reference File |
|---------|---------------|
| Regime detection | `src/sibyl/learning/hmm_regime.py` (HMM + optional dep + save/load) |
| Optional API dep | `src/sibyl/domains/shared/tail_gan.py` (try/except _HAS_TORCH) |
| Config wiring | `src/sibyl/cli/factory.py:392-394` (_int_key_dict, DirectionalConfig passthrough) |
| Feature extractor | `src/sibyl/domains/crypto/features/extractor.py` (sub-extractor delegation) |
| Monitoring module | `src/sibyl/monitoring/data_quality.py` (frozen config dataclass + stateless methods) |

## Verification

After each task:
```bash
uv run pytest tests/unit/<path> -v          # Task tests pass
uv run ruff check <new_file>                # Lint clean
```

After all tasks:
```bash
uv run pytest tests/ -q                     # Full suite — no regressions
```
