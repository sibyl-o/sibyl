# Phase 4: LLM Signals Expansion + Entropy Pooling — Design Document

**Date**: 2026-02-28
**Status**: Approved
**Scope**: 5 items (3 LLM signal enhancements + 1 portfolio allocator + bookkeeping)

## Context

Phase 3 (Execution Alpha) is fully implemented: logit jump-diffusion, Hawkes process, execution timing, maker/taker optimizer, execution ML selector, retrain trigger — 66 tests passing. Registry: 140 implemented, 31 proposed.

The LLM signal infrastructure is mature but underutilized:
- `ClaudeNewsAnalyzer` calls Haiku, produces sentiment/confidence/event_count
- `NarrativeRegimeDetector` classifies into 4 regimes via keywords
- `LLMSignalCache` handles TTL (5m), thread safety, $5/day budget
- 7 LLM features wired into extractor, model consumes them via XGBoost

**Gap**: The analyzer produces flat sentiment — it doesn't extract structured events, doesn't analyze social media, and can't parse contract descriptions. The portfolio layer has BlackLitterman (point estimates) and HRP (returns only) but no distributional view combiner.

## Items

### 1. Event Extraction (extend existing prompt)

**Registry**: `event-extraction` (P5, medium)

**Design**: Extend `ClaudeNewsAnalyzer`'s Haiku prompt to also return structured events. Zero extra API cost — same call, richer output.

**Current prompt** returns:
```json
{"sentiment_score": -0.3, "confidence": 0.8, "key_events": ["SEC lawsuit filed"]}
```

**Extended prompt** returns:
```json
{
  "sentiment_score": -0.3,
  "confidence": 0.8,
  "key_events": ["SEC lawsuit filed"],
  "structured_events": [
    {
      "type": "regulatory_action",
      "magnitude": 0.7,
      "affected_assets": ["ETH", "UNI"],
      "description": "SEC files lawsuit against major DeFi protocol"
    }
  ]
}
```

**Event types** (enum): `hack`, `regulatory_action`, `listing`, `partnership`, `macro_shift`, `technical_breakout`, `liquidation`, `other`

**New dataclass**: `StructuredEvent(type: str, magnitude: float, affected_assets: list[str], description: str)`

**New extractor features** (+3):
- `llm_event_severity` — max magnitude of recent events (0.0–1.0)
- `llm_event_type_encoded` — ordinal encoding of dominant event type (0–7)
- `llm_event_recency_hours` — hours since last significant event (capped at 168 = 7 days)

**Files modified**:
- `src/sibyl/domains/crypto/llm_signals/news_analyzer.py` — extend prompt + parse structured_events
- `src/sibyl/domains/crypto/llm_signals/signal_cache.py` — extend `LLMSignalSnapshot` with 3 new fields
- `src/sibyl/domains/crypto/features/extractor.py` — add 3 features to `_llm_signal_features()`

### 2. Social Sentiment LLM (extend existing prompt)

**Registry**: `social-sentiment-llm` (P5, medium)

**Design**: Add `social_context` section to the same Haiku prompt. The existing social/sentiment data fetcher already grabs aggregate social metrics — we feed a summary string to Claude alongside headlines.

**Extended prompt** input adds:
```
Social context (last 24h):
- Reddit: 340 posts, avg sentiment 0.2, top topics: [ETF approval, whale move]
- Twitter/CT: 1200 mentions, trending: #BTCbreakout
```

**Extended prompt** output adds:
```json
{
  "social_sentiment": 0.4,
  "social_confidence": 0.6,
  "social_dominant_narrative": "bullish ETF anticipation"
}
```

**New extractor features** (+2):
- `llm_social_sentiment` — Claude's social media sentiment score [-1, 1]
- `llm_social_momentum` — delta vs previous reading (computed from cache history)

**Files modified**:
- `src/sibyl/domains/crypto/llm_signals/news_analyzer.py` — accept social_context param, extend prompt
- `src/sibyl/domains/crypto/llm_signals/signal_cache.py` — extend snapshot with 2 new fields + delta tracking
- `src/sibyl/domains/crypto/features/extractor.py` — add 2 features

### 3. Contract Understanding (separate Claude call)

**Registry**: `contract-understanding` (P5, medium)

**Design**: Separate Claude call (potentially Sonnet for complex parsing) with long TTL cache. Only called when a new contract is encountered, not on every refresh cycle.

**Input**: Contract description string + contract ID from exchange API
**Output**:
```python
@dataclass(frozen=True)
class ContractMetadata:
    underlying: str              # "BTC", "ETH", "temperature_NYC"
    contract_type: str           # "binary", "range", "bracket", "spread"
    settlement_condition: str    # "price > 100000 at 2026-03-01 16:00 UTC"
    key_dates: list[str]         # ISO 8601 dates
    related_assets: list[str]    # assets that may correlate
    domain_hint: str             # "crypto", "weather", "nfl", etc.
```

**Cache**: `ContractMetadataCache` — dict-based, 24h TTL (contracts are static). Persist to JSON on disk for restart recovery.

**Integration points**:
- `ContractParser.can_handle()` — use `domain_hint` for routing ambiguous contracts
- `EmbeddingSimilarity` — use `related_assets` for cross-contract correlation
- Strategy signal metadata — `settlement_condition` informs time-decay modeling

**Files created**:
- `src/sibyl/domains/crypto/llm_signals/contract_parser.py` — new module
- `tests/unit/domains/crypto/test_contract_parser.py` — new tests

**Files modified**:
- `src/sibyl/domains/crypto/parser.py` — integrate ContractMetadata for routing

### 4. Entropy Pooling (new portfolio allocator)

**Registry**: `entropy-pooling` (P4, medium)

**Design**: Meucci (2008) entropy pooling — minimize KL divergence from prior subject to linear view constraints. More flexible than BL because views can be inequalities, distributional, or rank-ordered.

**Reference**: Meucci, A. (2008) "Fully Flexible Views: Theory and Practice" — Risk Magazine.

**Algorithm**:
```
Input:
  prior: empirical return distribution (T scenarios × N domains)
  views: list[View] where View = (H, h) s.t. H @ E_posterior[x] = h

Dual problem (unconstrained):
  maximize: Σ_t log(p_t) - λ @ (H @ Σ_t p_t x_t - h)
  Solution: p_t ∝ prior_t × exp(λ @ H @ x_t)

Solve for λ via scipy.optimize.minimize (Lagrange dual)
Output: posterior weights p_t → compute posterior mean, cov → domain allocation
```

**View types supported**:
- **Point estimate**: "BTC expected return = 2% per week" → equality constraint
- **Inequality**: "Crypto returns > NFL returns" → inequality constraint
- **Confidence-weighted**: views weighted by model confidence (scales constraint tightness)

**Interface** (same AllocationResult as BL/HRP):
```python
class EntropyPoolingAllocator:
    def __init__(self, min_weight: float = 0.0, max_weight: float = 1.0):
        ...

    def allocate(
        self,
        returns: dict[str, list[float]],     # historical returns per domain
        views: list[View],                     # constraints from models/LLM/market
    ) -> AllocationResult:
        ...

    def save(self, path: str) -> None: ...

    @classmethod
    def load(cls, path: str) -> EntropyPoolingAllocator: ...
```

**View dataclass**:
```python
@dataclass(frozen=True)
class View:
    domain: str          # "crypto", "nfl", etc.
    expected_return: float
    confidence: float    # 0-1, scales constraint tightness
    view_type: str       # "equality", "inequality_gt", "inequality_lt"
```

**Files created**:
- Module added to `src/sibyl/trading/portfolio_allocator.py` (alongside BL/HRP)
- `tests/unit/trading/test_entropy_pooling.py` — new tests

### 5. Bookkeeping

- Mark 4 items as implemented in registry
- Add `entropy-pooling` → implemented
- Update `research/index.json` stats: 140→145 implemented, 31→26 proposed
- Update `CLAUDE.md` — feature counts (159→164), module map additions
- Update MEMORY.md

## Feature Count Impact

| Phase | Features | Delta |
|-------|----------|-------|
| Pre-Phase 4 | 159 | — |
| + Event extraction | 162 | +3 |
| + Social sentiment LLM | 164 | +2 |
| + Contract understanding | 164 | +0 (routing, not features) |
| **Total** | **164** | **+5** |

## Cost Impact

- Event extraction + social sentiment: $0/day additional (bundled into existing Haiku call)
- Contract understanding: ~$0.01 per new contract (Sonnet, cached 24h). Maybe $0.10/day max.
- **Total**: ~$5.10/day (from current $5.00/day budget)

## Dependencies

- `anthropic>=0.40` (already in optional deps as `sibyl[claude]`)
- `scipy` (already installed — for entropy pooling optimization)
- No new external dependencies

## Risk & Mitigation

| Risk | Mitigation |
|------|------------|
| Haiku prompt too long with event+social context | Truncate social_context to 200 tokens; headlines to 20 |
| Claude API downtime | Existing fallback: keyword scoring + neutral defaults |
| Entropy pooling numerical instability | Regularize: add small epsilon to prior weights; cap λ |
| Feature count growth → model retraining needed | v14 retrain after Phase 4; v11 continues as production fallback |
