# N2: Pipeline Wiring + LLM Signals — Design Document

## Goal

Activate 2 dormant N1 modules by wiring them into the live pipeline, add cross-asset correlation regime detection, and introduce the first 2 LLM-derived signal modules.

## Scope

5 items across 3 categories:

| # | Item | Category | Type | Effort | Impact |
|---|------|----------|------|--------|--------|
| 1 | Wire RegimeExecutionTactics → DirectionalStrategy | strategy | Wiring | Low | Significant |
| 2 | Wire BVC VPIN → factory/config/LiveTrader | microstructure | Wiring | Low | Moderate |
| 3 | Cross-Asset Correlation Regime | regime | New + wiring | Medium | Significant |
| 4 | Anomaly Explanation | llm_signals | New | Low | Moderate |
| 5 | Embedding Similarity | llm_signals | New | Low | Moderate |

## Rationale

**Items 1-2**: Pure wiring — RegimeExecutionTactics and BVC VPIN were built in N1 with full test suites but produce zero ROI until connected. Highest ROI per hour of any work.

**Item 3**: Cross-asset correlation regime detection is the highest-impact risk item on the roadmap. When BTC-ETH correlation spikes (crisis/euphoria), individual asset HMM regimes are insufficient — portfolio-level regime awareness prevents correlated drawdowns.

**Items 4-5**: The two lowest-effort LLM signal items. Anomaly explanation adds monitoring alpha (human-readable alerts). Embedding similarity improves cross-exchange contract matching (currently string-based canonical keys).

## Architecture

### Task 1: Wire RegimeExecutionTactics

**Modify**: `src/sibyl/config/schema.py`, `src/sibyl/trading/directional.py`, `src/sibyl/cli/factory.py`
**Test**: `tests/unit/trading/test_directional.py` (extend)

**Design**: Add `use_regime_tactics: bool = False` + 8 multiplier fields to `DirectionalStrategyConfig`. In `_calculate_kelly()`, call `RegimeExecutionTactics.adjust()` to scale min_edge and kelly_cap before entry decision. Factory reads TOML `[strategy.directional]` section fields.

**Key integration point**: `directional.py` lines 1584-1595 already has regime_kelly_caps logic. RegimeExecutionTactics provides a cleaner alternative that scales both min_edge AND kelly_cap via multipliers rather than absolute caps. The two systems are complementary — regime_kelly_caps provides absolute caps, regime_tactics provides multiplicative scaling. When both are active, tactics adjusts first, then caps constrain.

**Config example**:
```toml
[strategy.directional]
use_regime_tactics = true
bull_min_edge_mult = 1.25
bear_min_edge_mult = 0.75
bull_kelly_scale = 0.8
bear_kelly_scale = 0.6
```

### Task 2: Wire BVC VPIN

**Modify**: `src/sibyl/config/schema.py`, `src/sibyl/cli/factory.py`, `src/sibyl/execution/live_trader.py`
**Test**: Extend existing VPIN and LiveTrader tests

**Design**: Add `vpin_classification: str = "tick"` to RiskConfig. Factory passes `classification=` to `VPINEstimator()` constructor. In LiveTrader, after each fill callback, feed price_change to VPIN estimator's `update()` (BVC needs price_change, tick rule doesn't).

**Key change**: The BVC upgrade uses `price_change` parameter on `VPINEstimator.update()` — currently the LiveTrader doesn't pass this. Wire `PriceHistoryTracker` data to compute price_change per contract and feed it to VPIN.

### Task 3: Cross-Asset Correlation Regime

**Create**: `src/sibyl/learning/correlation_regime.py`
**Modify**: `src/sibyl/domains/crypto/model.py`, `src/sibyl/cli/factory.py`, `src/sibyl/config/schema.py`
**Test**: `tests/unit/learning/test_correlation_regime.py`

**Design**: `CorrelationRegimeDetector` using HMM on mean absolute cross-asset correlation. Three regimes: low-correlation (0), normal (1), high-correlation (2). High-correlation regimes trigger tighter Kelly caps (correlated assets = concentrated risk).

**Algorithm**: Rolling window of pairwise correlations → extract mean |ρ| → fit 3-state GaussianHMM. Predict current regime from latest correlation snapshot. Fallback to regime=1 if insufficient data.

```python
class CorrelationRegimeDetector:
    def __init__(self, n_components: int = 3, window: int = 20) -> None: ...
    def fit(self, correlation_series: np.ndarray) -> None: ...
    def update(self, mean_abs_correlation: float) -> None: ...
    def predict(self) -> int: ...
    def save(self, path) -> None: ...
    @classmethod
    def load(cls, path) -> CorrelationRegimeDetector: ...
```

**Integration**: Crypto model's `predict_full()` already computes cross-asset correlation. Add `correlation_regime` to full_output. DirectionalStrategy gains `correlation_regime_kelly_scale: dict[int, float] | None` — multiplicative scaling on top of HMM regime caps.

**hmmlearn dependency**: Already optional (same guard pattern as `HMMRegimeDetector`).

### Task 4: Anomaly Explanation

**Create**: `src/sibyl/monitoring/anomaly_explainer.py`
**Test**: `tests/unit/monitoring/test_anomaly_explainer.py`

**Design**: `AnomalyExplainer` generates structured text explanations for detected anomalies. Uses a template system with optional Claude API enhancement. Graceful degradation: if no API key, returns template-based explanation.

```python
@dataclass(frozen=True)
class AnomalyContext:
    anomaly_type: str          # "psi_drift", "cusum_break", "data_stale", etc.
    feature_name: str | None
    current_value: float
    reference_value: float
    threshold: float
    metadata: dict[str, Any]

class AnomalyExplainer:
    def __init__(self, *, use_llm: bool = False, api_key: str | None = None) -> None: ...
    def explain(self, context: AnomalyContext) -> str: ...
    def explain_batch(self, contexts: list[AnomalyContext]) -> list[str]: ...
```

**Template-based explanations** (no API needed):
- PSI drift: "Feature '{name}' distribution shifted (PSI={value:.3f}, threshold={thresh}). Current mean {cur:.2f} vs reference {ref:.2f}. Check for regime change or data pipeline issue."
- CUSUM break: "Structural break detected in '{name}' (CUSUM stat={value:.2f}). Price process mean shifted by ~{delta:.1f}%. Consider pausing entries until regime stabilizes."
- Data staleness: "Data file '{name}' is {hours:.1f}h stale (threshold={thresh}h). Last update: {ts}. Check fetcher pipeline."

**LLM enhancement** (optional, `use_llm=True`): Format context as structured prompt → Claude API → richer explanation. Fallback to template if API fails. Rate-limited to 1 call/min.

### Task 5: Embedding Similarity

**Create**: `src/sibyl/domains/crypto/embedding_similarity.py`
**Test**: `tests/unit/domains/crypto/test_embedding_similarity.py`

**Design**: `EmbeddingSimilarity` computes semantic similarity between contract descriptions for cross-exchange matching. Uses sentence-transformers (optional dependency) with TF-IDF fallback.

```python
class EmbeddingSimilarity:
    def __init__(self, *, use_transformer: bool = False) -> None: ...
    def similarity(self, text_a: str, text_b: str) -> float: ...
    def find_best_match(self, query: str, candidates: list[str]) -> tuple[int, float]: ...
    def similarity_matrix(self, texts: list[str]) -> np.ndarray: ...
```

**Algorithm**:
- **Default (TF-IDF)**: Scikit-learn `TfidfVectorizer` + cosine similarity. Zero external deps.
- **Enhanced (transformer)**: `sentence-transformers` MiniLM-L6 model (~80MB). `use_transformer=True` opt-in.

**Integration**: Wire into `ContractMatcher` as optional similarity scorer. Currently matching uses canonical key strings (exact match). Embedding similarity provides fuzzy matching for contracts with different naming conventions across exchanges.

## Excluded Items

- **FillProbability wiring**: Standalone for now — needs more paper trading fill data to train on
- **Heavy LLM items** (news-sentiment, fomc-minutes): Require transformers infra; do after items 4-5 establish LLM patterns
- **Correlation stress testing**: Depends on correlation regime (item 3) — L6 phase

## Dependencies

| Item | External Deps | Status |
|------|--------------|--------|
| Tasks 1-2 | None | Ready |
| Task 3 | hmmlearn (optional) | Already in project |
| Task 4 | anthropic (optional) | Already in deps, API key in env |
| Task 5 | sentence-transformers (optional), scikit-learn (TF-IDF) | sklearn already in deps |

## Success Criteria

1. RegimeExecutionTactics active in paper trading (bull/bear Kelly scaling visible in logs)
2. BVC VPIN receiving price_change data in LiveTrader fill callback
3. Correlation regime populating `full_output["correlation_regime"]`
4. Anomaly explainer producing readable explanations for all monitor types
5. Embedding similarity matching contracts with >0.8 cosine similarity where canonical keys differ
