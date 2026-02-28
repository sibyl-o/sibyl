# Phase 4: LLM Signals Expansion + Entropy Pooling

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Expand Claude-powered signals from 7 placeholder features to 12 live features (event extraction + social sentiment), add LLM-based contract parsing for smarter routing, and add entropy pooling for distributional portfolio allocation.

**Architecture:** Extend `ClaudeNewsAnalyzer`'s Haiku prompt to return structured events + social context in the same API call (zero extra cost). Add a separate `ClaudeContractParser` module with long-TTL caching for static contract descriptions. Add `EntropyPoolingAllocator` alongside existing BL/HRP in `portfolio_allocator.py`.

**Tech Stack:** Python, anthropic SDK (optional dep), scipy.optimize (for entropy pooling dual), numpy, existing Sibyl infrastructure. No new external dependencies.

---

## Task 1: Extend LLMSignalSnapshot with 5 new fields

**Files:**
- Modify: `src/sibyl/domains/crypto/llm_signals/signal_cache.py:25-47`
- Test: `tests/unit/domains/crypto/test_llm_signals.py`

### Step 1: Write the failing tests

Add to `tests/unit/domains/crypto/test_llm_signals.py`, in the `TestLLMSignalSnapshot` class:

```python
def test_event_fields_default_zero(self) -> None:
    snap = LLMSignalSnapshot()
    assert snap.event_severity == 0.0
    assert snap.event_type_encoded == 0
    assert snap.event_recency_hours == 0.0

def test_social_fields_default_zero(self) -> None:
    snap = LLMSignalSnapshot()
    assert snap.social_sentiment == 0.0
    assert snap.social_momentum == 0.0

def test_snapshot_with_events(self) -> None:
    snap = LLMSignalSnapshot(
        news_sentiment=0.5, news_confidence=0.8, event_count=2,
        event_severity=0.7, event_type_encoded=3,
        event_recency_hours=1.5,
        social_sentiment=0.4, social_momentum=0.1,
    )
    assert snap.event_severity == 0.7
    assert snap.event_type_encoded == 3
    assert snap.social_sentiment == 0.4
    assert not snap.is_default
```

### Step 2: Run tests to verify they fail

Run: `uv run pytest tests/unit/domains/crypto/test_llm_signals.py::TestLLMSignalSnapshot::test_event_fields_default_zero -v`
Expected: FAIL — `TypeError: unexpected keyword argument`

### Step 3: Add fields to LLMSignalSnapshot

In `src/sibyl/domains/crypto/llm_signals/signal_cache.py`, add 5 fields to the `LLMSignalSnapshot` dataclass after line 38:

```python
@dataclass(frozen=True)
class LLMSignalSnapshot:
    """Structured LLM signal output for one asset.

    All-zero defaults represent a neutral / degraded state.
    """

    news_sentiment: float = 0.0       # Claude sentiment: -1 (bearish) to 1 (bullish)
    news_confidence: float = 0.0      # Claude's confidence in the signal: 0 to 1
    event_count: int = 0              # Number of significant events detected
    regime_risk_on: float = 0.0       # Binary-ish: risk-on narrative
    regime_risk_off: float = 0.0      # Binary-ish: risk-off narrative
    regime_regulatory_fear: float = 0.0  # Binary-ish: regulatory fear
    regime_neutral: float = 0.0       # Binary-ish: no strong narrative
    # Phase 4: event extraction
    event_severity: float = 0.0       # Max magnitude of recent events (0-1)
    event_type_encoded: int = 0       # Ordinal: dominant event type (0-7)
    event_recency_hours: float = 0.0  # Hours since last significant event
    # Phase 4: social sentiment LLM
    social_sentiment: float = 0.0     # Claude social media sentiment [-1, 1]
    social_momentum: float = 0.0      # Sentiment delta vs previous reading

    @property
    def is_default(self) -> bool:
        return (
            self.news_sentiment == 0.0
            and self.news_confidence == 0.0
            and self.event_count == 0
        )
```

### Step 4: Run tests to verify they pass

Run: `uv run pytest tests/unit/domains/crypto/test_llm_signals.py -v`
Expected: ALL PASS (33 existing + 3 new = 36)

### Step 5: Commit

```bash
git add src/sibyl/domains/crypto/llm_signals/signal_cache.py tests/unit/domains/crypto/test_llm_signals.py
git commit -m "feat: extend LLMSignalSnapshot with event + social fields"
```

---

## Task 2: Extend ClaudeNewsAnalyzer prompt for event extraction + social context

**Files:**
- Modify: `src/sibyl/domains/crypto/llm_signals/news_analyzer.py:46-168`
- Test: `tests/unit/domains/crypto/test_llm_signals.py`

### Step 1: Write the failing tests

Add a new `StructuredEvent` dataclass test and extend the analyzer tests:

```python
from sibyl.domains.crypto.llm_signals.news_analyzer import (
    ClaudeNewsAnalyzer, NewsAnalysis, NewsAnalyzerConfig, StructuredEvent,
    EVENT_TYPES,
)


class TestStructuredEvent:
    def test_create(self) -> None:
        e = StructuredEvent(
            event_type="regulatory_action", magnitude=0.7,
            affected_assets=["ETH"], description="SEC lawsuit",
        )
        assert e.event_type == "regulatory_action"
        assert e.magnitude == 0.7

    def test_invalid_type_clamped(self) -> None:
        e = StructuredEvent(event_type="unknown", magnitude=1.5,
                            affected_assets=[], description="")
        assert e.magnitude == 1.5  # clamped in analyzer, not in dataclass

    def test_event_types_enum(self) -> None:
        assert "hack" in EVENT_TYPES
        assert "regulatory_action" in EVENT_TYPES
        assert "listing" in EVENT_TYPES
        assert len(EVENT_TYPES) == 8


class TestNewsAnalyzerExtended:
    def test_keyword_fallback_produces_structured_events(self) -> None:
        analyzer = ClaudeNewsAnalyzer(NewsAnalyzerConfig(enabled=False))
        result = analyzer.analyze(
            ["SEC files lawsuit against major exchange",
             "Bitcoin ETF approved by regulators"],
            asset="BTC",
        )
        assert isinstance(result.structured_events, list)

    def test_analyze_with_social_context(self) -> None:
        analyzer = ClaudeNewsAnalyzer(NewsAnalyzerConfig(enabled=False))
        result = analyzer.analyze(
            ["Bitcoin rallies to new high"],
            asset="BTC",
            social_context="Reddit: 500 posts, sentiment bullish",
        )
        assert result.social_sentiment is not None

    def test_keyword_social_context_sentiment(self) -> None:
        analyzer = ClaudeNewsAnalyzer(NewsAnalyzerConfig(enabled=False))
        result = analyzer.analyze(
            [], asset="BTC",
            social_context="Reddit: surge rally etf moon bullish",
        )
        # With bullish social keywords, sentiment should be positive
        assert result.social_sentiment >= 0.0
```

### Step 2: Run tests to verify they fail

Run: `uv run pytest tests/unit/domains/crypto/test_llm_signals.py::TestStructuredEvent -v`
Expected: FAIL — `ImportError: cannot import name 'StructuredEvent'`

### Step 3: Implement the extended analyzer

In `src/sibyl/domains/crypto/llm_signals/news_analyzer.py`:

**Add after line 44 (after `_BEARISH` frozenset):**

```python
EVENT_TYPES = ("hack", "regulatory_action", "listing", "partnership",
               "macro_shift", "technical_breakout", "liquidation", "other")

_EVENT_TYPE_ORD = {t: i for i, t in enumerate(EVENT_TYPES)}


@dataclass(frozen=True)
class StructuredEvent:
    """A typed event extracted from news headlines."""

    event_type: str = "other"
    magnitude: float = 0.0             # 0-1 severity
    affected_assets: list[str] = field(default_factory=list)
    description: str = ""
```

**Extend `NewsAnalysis` dataclass (line 47-59) — add 3 fields:**

```python
@dataclass(frozen=True)
class NewsAnalysis:
    """Structured output from headline analysis."""

    sentiment_score: float = 0.0
    confidence: float = 0.0
    key_events: list[str] = field(default_factory=list)
    n_headlines: int = 0
    used_llm: bool = False
    # Phase 4: structured events
    structured_events: list[StructuredEvent] = field(default_factory=list)
    # Phase 4: social sentiment
    social_sentiment: float | None = None
    social_confidence: float | None = None

    @property
    def is_default(self) -> bool:
        return self.n_headlines == 0
```

**Extend `analyze()` signature (line 96) — add `social_context` param:**

```python
def analyze(
    self, headlines: list[str], asset: str = "BTC",
    social_context: str | None = None,
) -> NewsAnalysis:
```

Pass `social_context` through to `_analyze_llm` and `_analyze_keywords`.

**Extend `_analyze_llm()` prompt (line 134) — request structured events + social:**

```python
def _analyze_llm(
    self, headlines: list[str], asset: str,
    social_context: str | None = None,
) -> NewsAnalysis:
    headlines_text = "\n".join(f"- {h}" for h in headlines)
    social_block = ""
    if social_context:
        social_block = f"\n\nSocial media context (last 24h):\n{social_context[:500]}\n"

    prompt = (
        f"You are a crypto market analyst. Analyze these {asset} news headlines "
        f"and provide structured sentiment analysis.{social_block}\n\n"
        f"Headlines:\n{headlines_text}\n\n"
        f"Respond with ONLY valid JSON (no markdown, no code fences):\n"
        f'{{"sentiment_score": <float -1 to 1>, '
        f'"confidence": <float 0 to 1>, '
        f'"key_events": [<0-3 event descriptions>], '
        f'"structured_events": ['
        f'{{"type": "<one of: {", ".join(EVENT_TYPES)}>", '
        f'"magnitude": <float 0 to 1>, '
        f'"affected_assets": [<tickers>], '
        f'"description": "<brief>"}}], '
        f'"social_sentiment": <float -1 to 1 or null if no social context>, '
        f'"social_confidence": <float 0 to 1 or null>}}'
    )
    # ... existing API call ...
    # Parse structured_events from response:
    raw_events = data.get("structured_events", [])
    structured = []
    for ev in raw_events[:5]:
        structured.append(StructuredEvent(
            event_type=ev.get("type", "other") if ev.get("type") in EVENT_TYPES else "other",
            magnitude=max(0.0, min(1.0, float(ev.get("magnitude", 0.0)))),
            affected_assets=list(ev.get("affected_assets", [])),
            description=str(ev.get("description", ""))[:200],
        ))

    return NewsAnalysis(
        sentiment_score=max(-1.0, min(1.0, float(data.get("sentiment_score", 0.0)))),
        confidence=max(0.0, min(1.0, float(data.get("confidence", 0.0)))),
        key_events=list(data.get("key_events", []))[:3],
        n_headlines=len(headlines),
        used_llm=True,
        structured_events=structured,
        social_sentiment=_parse_optional_float(data.get("social_sentiment")),
        social_confidence=_parse_optional_float(data.get("social_confidence")),
    )
```

Add helper at module level:

```python
def _parse_optional_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None
```

**Extend `_analyze_keywords()` — add basic event classification + social keywords:**

```python
def _analyze_keywords(
    self, headlines: list[str], social_context: str | None = None,
) -> NewsAnalysis:
    bullish = 0
    bearish = 0
    events: list[str] = []
    structured: list[StructuredEvent] = []

    for h in headlines:
        words = set(h.lower().split())
        b = len(words & _BULLISH)
        e = len(words & _BEARISH)
        bullish += b
        bearish += e
        if b + e >= 2:
            events.append(h[:80])
        # Classify event type by keywords
        if words & _BEARISH & {"hack", "exploit", "vulnerability"}:
            structured.append(StructuredEvent("hack", 0.6, [], h[:80]))
        elif words & frozenset({"sec", "lawsuit", "regulatory", "ban", "fine"}):
            structured.append(StructuredEvent("regulatory_action", 0.5, [], h[:80]))
        elif words & frozenset({"etf", "approval", "listing"}):
            structured.append(StructuredEvent("listing", 0.4, [], h[:80]))

    # Social context keyword scoring
    social_sent: float | None = None
    social_conf: float | None = None
    if social_context:
        sw = set(social_context.lower().split())
        sb = len(sw & _BULLISH)
        se = len(sw & _BEARISH)
        st = sb + se
        if st > 0:
            social_sent = (sb - se) / st
            social_conf = min(st / 10.0, 0.5)
        else:
            social_sent = 0.0
            social_conf = 0.1

    total = bullish + bearish
    if total == 0:
        score, confidence = 0.0, 0.1
    else:
        score = (bullish - bearish) / total
        confidence = min(total / 10.0, 0.6)

    return NewsAnalysis(
        sentiment_score=max(-1.0, min(1.0, score)),
        confidence=max(0.0, min(1.0, confidence)),
        key_events=events[:3],
        n_headlines=len(headlines),
        used_llm=False,
        structured_events=structured[:5],
        social_sentiment=social_sent,
        social_confidence=social_conf,
    )
```

### Step 4: Run tests to verify they pass

Run: `uv run pytest tests/unit/domains/crypto/test_llm_signals.py -v`
Expected: ALL PASS (36 existing + 3 new = 39 minimum)

### Step 5: Commit

```bash
git add src/sibyl/domains/crypto/llm_signals/news_analyzer.py tests/unit/domains/crypto/test_llm_signals.py
git commit -m "feat: extend news analyzer with event extraction + social context"
```

---

## Task 3: Wire 5 new features into extractor

**Files:**
- Modify: `src/sibyl/domains/crypto/features/extractor.py:2170-2204` (the `_llm_signal_features` method)
- Modify: `src/sibyl/domains/crypto/features/extractor.py` — `_empty_features()` and `core_feature_names()` supplementary sets
- Test: `tests/unit/domains/crypto/test_llm_signals.py` or `tests/unit/domains/crypto/test_features.py`

### Step 1: Write the failing tests

Add to the LLM signal test file (or features test file if a relevant class exists):

```python
class TestExtractorLLMFeatures:
    def test_new_event_features_present(self) -> None:
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
        names = CryptoFeatureExtractor.core_feature_names()
        assert "llm_event_severity" in names
        assert "llm_event_type_encoded" in names
        assert "llm_event_recency_hours" in names
        assert "llm_social_sentiment" in names
        assert "llm_social_momentum" in names

    def test_llm_features_from_snapshot(self) -> None:
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
        ext = CryptoFeatureExtractor.__new__(CryptoFeatureExtractor)
        snap = LLMSignalSnapshot(
            news_sentiment=0.5, news_confidence=0.8, event_count=2,
            event_severity=0.7, event_type_encoded=3,
            event_recency_hours=1.5,
            social_sentiment=0.4, social_momentum=0.1,
        )
        features = ext._llm_signal_features(snap)
        assert features["llm_event_severity"] == 0.7
        assert features["llm_event_type_encoded"] == 3.0
        assert features["llm_event_recency_hours"] == 1.5
        assert features["llm_social_sentiment"] == 0.4
        assert features["llm_social_momentum"] == 0.1

    def test_llm_features_none_returns_nan(self) -> None:
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
        import math
        ext = CryptoFeatureExtractor.__new__(CryptoFeatureExtractor)
        features = ext._llm_signal_features(None)
        assert math.isnan(features["llm_event_severity"])
        assert math.isnan(features["llm_social_sentiment"])
```

### Step 2: Run tests to verify they fail

Run: `uv run pytest tests/unit/domains/crypto/test_llm_signals.py::TestExtractorLLMFeatures -v`
Expected: FAIL — `KeyError: 'llm_event_severity'`

### Step 3: Extend `_llm_signal_features()` in extractor

In `src/sibyl/domains/crypto/features/extractor.py`, replace the `_llm_signal_features` method (lines 2170-2204):

```python
@staticmethod
def _llm_signal_features(llm_signals: object | None) -> dict[str, float]:
    """LLM signal features (12).

    Features:
        llm_news_sentiment: Claude directional sentiment [-1, 1].
        llm_news_confidence: Claude confidence [0, 1].
        llm_event_count: Number of significant events detected.
        llm_regime_risk_on: Risk-on narrative probability.
        llm_regime_risk_off: Risk-off narrative probability.
        llm_regime_regulatory_fear: Regulatory fear probability.
        llm_regime_neutral: Neutral narrative probability.
        llm_event_severity: Max event magnitude (0-1).
        llm_event_type_encoded: Ordinal dominant event type (0-7).
        llm_event_recency_hours: Hours since last significant event.
        llm_social_sentiment: Claude social sentiment [-1, 1].
        llm_social_momentum: Social sentiment delta vs previous.
    """
    nan = float("nan")
    if llm_signals is None:
        return {
            "llm_news_sentiment": nan,
            "llm_news_confidence": nan,
            "llm_event_count": nan,
            "llm_regime_risk_on": nan,
            "llm_regime_risk_off": nan,
            "llm_regime_regulatory_fear": nan,
            "llm_regime_neutral": nan,
            "llm_event_severity": nan,
            "llm_event_type_encoded": nan,
            "llm_event_recency_hours": nan,
            "llm_social_sentiment": nan,
            "llm_social_momentum": nan,
        }
    return {
        "llm_news_sentiment": getattr(llm_signals, "news_sentiment", nan),
        "llm_news_confidence": getattr(llm_signals, "news_confidence", nan),
        "llm_event_count": float(getattr(llm_signals, "event_count", nan)),
        "llm_regime_risk_on": getattr(llm_signals, "regime_risk_on", nan),
        "llm_regime_risk_off": getattr(llm_signals, "regime_risk_off", nan),
        "llm_regime_regulatory_fear": getattr(
            llm_signals, "regime_regulatory_fear", nan,
        ),
        "llm_regime_neutral": getattr(llm_signals, "regime_neutral", nan),
        "llm_event_severity": getattr(llm_signals, "event_severity", nan),
        "llm_event_type_encoded": float(getattr(llm_signals, "event_type_encoded", nan)),
        "llm_event_recency_hours": getattr(llm_signals, "event_recency_hours", nan),
        "llm_social_sentiment": getattr(llm_signals, "social_sentiment", nan),
        "llm_social_momentum": getattr(llm_signals, "social_momentum", nan),
    }
```

Also update `_empty_features()` — add 5 new names to the supplementary set (find the `"llm_regime_neutral"` line and add after it):

```python
"llm_event_severity", "llm_event_type_encoded", "llm_event_recency_hours",
"llm_social_sentiment", "llm_social_momentum",
```

Do the same in `core_feature_names()` supplementary set.

Update the feature count references: docstrings from `~159` → `~164`, and update the `LLM signals` comment from `(7)` → `(12)`.

### Step 4: Run tests to verify they pass

Run: `uv run pytest tests/unit/domains/crypto/test_llm_signals.py tests/unit/domains/crypto/test_features.py -v --timeout=60`
Expected: ALL PASS

**Important**: Also run the full feature count assertion test to catch any mismatch:

Run: `uv run pytest tests/unit/domains/crypto/test_features.py::TestBackwardCompat -v`

If a feature count assertion fails (e.g., `assert len(features) == 159`), update it to `164`.

### Step 5: Commit

```bash
git add src/sibyl/domains/crypto/features/extractor.py tests/unit/domains/crypto/test_llm_signals.py
git commit -m "feat: wire 5 new LLM features into crypto extractor (159→164)"
```

---

## Task 4: Contract Understanding module

**Files:**
- Create: `src/sibyl/domains/crypto/llm_signals/contract_parser.py`
- Create: `tests/unit/domains/crypto/test_contract_parser.py`
- Modify: `src/sibyl/domains/crypto/llm_signals/__init__.py`

### Step 1: Write the failing tests

Create `tests/unit/domains/crypto/test_contract_parser.py`:

```python
"""Tests for ClaudeContractParser."""

import json
import pytest

from sibyl.domains.crypto.llm_signals.contract_parser import (
    ClaudeContractParser,
    ContractMetadata,
    ContractParserConfig,
)


class TestContractMetadata:
    def test_defaults(self) -> None:
        m = ContractMetadata()
        assert m.underlying == ""
        assert m.contract_type == "binary"
        assert m.domain_hint == ""

    def test_frozen(self) -> None:
        m = ContractMetadata(underlying="BTC")
        with pytest.raises(AttributeError):
            m.underlying = "ETH"  # type: ignore[misc]


class TestClaudeContractParser:
    def test_parse_without_api_returns_heuristic(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse(
            description="Will Bitcoin be above $100,000 on March 1?",
            contract_id="KXBTC-100K-MAR1",
        )
        assert isinstance(result, ContractMetadata)
        assert result.underlying == "BTC"  # heuristic from description
        assert result.contract_type == "binary"

    def test_cache_hit(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        r1 = parser.parse("Will BTC > 100k?", "TEST-001")
        r2 = parser.parse("Will BTC > 100k?", "TEST-001")
        assert r1 is r2  # same object from cache

    def test_cache_different_contracts(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        r1 = parser.parse("Will BTC > 100k?", "TEST-001")
        r2 = parser.parse("Will ETH > 5k?", "TEST-002")
        assert r1 is not r2

    def test_heuristic_detects_eth(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse(
            "Will Ethereum trade above $5,000 by end of Q1?",
            "KXETH-5K",
        )
        assert result.underlying == "ETH"

    def test_heuristic_crypto_domain(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse("Bitcoin price above 100k", "KXBTC")
        assert result.domain_hint == "crypto"

    def test_heuristic_weather_domain(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse(
            "Will the temperature in NYC exceed 80°F on July 4?",
            "KXTEMP-NYC",
        )
        assert result.domain_hint == "weather"

    def test_heuristic_nfl_domain(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse(
            "Will the Kansas City Chiefs win Super Bowl LIX?",
            "KXNFL-SB",
        )
        assert result.domain_hint == "nfl"

    def test_save_load_cache(self, tmp_path) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        parser.parse("BTC above 100k?", "TEST-001")
        path = str(tmp_path / "cache.json")
        parser.save_cache(path)
        parser2 = ClaudeContractParser(ContractParserConfig(enabled=False))
        parser2.load_cache(path)
        result = parser2.parse("BTC above 100k?", "TEST-001")
        assert result.underlying == "BTC"
```

### Step 2: Run tests to verify they fail

Run: `uv run pytest tests/unit/domains/crypto/test_contract_parser.py -v`
Expected: FAIL — `ModuleNotFoundError`

### Step 3: Implement contract_parser.py

Create `src/sibyl/domains/crypto/llm_signals/contract_parser.py`:

```python
"""LLM-powered contract description parser.

Parses contract descriptions to extract structured metadata:
underlying asset, contract type, settlement conditions, key dates,
and domain routing hints.

Uses Claude (Sonnet for complex parsing) with long-TTL caching
since contract descriptions are static.

Falls back to keyword heuristics when Claude is unavailable.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    import anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False


@dataclass(frozen=True)
class ContractMetadata:
    """Structured metadata parsed from a contract description."""

    underlying: str = ""
    contract_type: str = "binary"
    settlement_condition: str = ""
    key_dates: list[str] = field(default_factory=list)
    related_assets: list[str] = field(default_factory=list)
    domain_hint: str = ""


@dataclass
class ContractParserConfig:
    """Configuration for ClaudeContractParser."""

    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = 400
    temperature: float = 0.0
    enabled: bool = True


# Heuristic keyword → domain mapping
_DOMAIN_KEYWORDS: dict[str, list[str]] = {
    "crypto": ["bitcoin", "btc", "ethereum", "eth", "crypto", "defi",
               "token", "blockchain", "solana", "sol"],
    "nfl": ["nfl", "football", "quarterback", "touchdown", "chiefs",
            "eagles", "super bowl", "yards"],
    "mlb": ["mlb", "baseball", "home run", "pitcher", "batting",
            "yankees", "dodgers", "world series"],
    "nhl": ["nhl", "hockey", "goal", "puck", "stanley cup",
            "bruins", "rangers"],
    "weather": ["temperature", "weather", "rain", "snow", "degrees",
                "fahrenheit", "celsius", "precipitation", "wind"],
    "economics": ["gdp", "inflation", "cpi", "fed", "interest rate",
                  "unemployment", "jobs", "fomc", "treasury"],
}

_ASSET_PATTERNS: list[tuple[str, str]] = [
    (r"\bbitcoin\b|\bbtc\b", "BTC"),
    (r"\bethereum\b|\beth\b", "ETH"),
    (r"\bsolana\b|\bsol\b", "SOL"),
    (r"\bdogecoin\b|\bdoge\b", "DOGE"),
    (r"\bripple\b|\bxrp\b", "XRP"),
]


class ClaudeContractParser:
    """Parse contract descriptions into structured metadata.

    Uses Claude for rich parsing with keyword heuristic fallback.
    Results are cached by contract_id (contracts don't change).
    """

    def __init__(self, config: ContractParserConfig | None = None) -> None:
        self._config = config or ContractParserConfig()
        self._use_llm = (
            self._config.enabled
            and _HAS_ANTHROPIC
            and bool(self._config.api_key)
        )
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=self._config.api_key)
        self._cache: dict[str, ContractMetadata] = {}

    def parse(
        self, description: str, contract_id: str,
    ) -> ContractMetadata:
        """Parse a contract description into structured metadata.

        Returns cached result if available. Falls back to keyword
        heuristics if Claude is unavailable.
        """
        if contract_id in self._cache:
            return self._cache[contract_id]

        if self._use_llm and self._client is not None:
            try:
                result = self._parse_llm(description, contract_id)
                self._cache[contract_id] = result
                return result
            except Exception:
                logger.warning(
                    "Claude contract parsing failed for %s, using heuristic",
                    contract_id, exc_info=True,
                )

        result = self._parse_heuristic(description, contract_id)
        self._cache[contract_id] = result
        return result

    def save_cache(self, path: str) -> None:
        """Persist cache to JSON."""
        data = {}
        for cid, meta in self._cache.items():
            data[cid] = {
                "underlying": meta.underlying,
                "contract_type": meta.contract_type,
                "settlement_condition": meta.settlement_condition,
                "key_dates": meta.key_dates,
                "related_assets": meta.related_assets,
                "domain_hint": meta.domain_hint,
            }
        Path(path).write_text(json.dumps(data, indent=2))

    def load_cache(self, path: str) -> None:
        """Load cache from JSON."""
        p = Path(path)
        if not p.exists():
            return
        data = json.loads(p.read_text())
        for cid, d in data.items():
            self._cache[cid] = ContractMetadata(
                underlying=d.get("underlying", ""),
                contract_type=d.get("contract_type", "binary"),
                settlement_condition=d.get("settlement_condition", ""),
                key_dates=d.get("key_dates", []),
                related_assets=d.get("related_assets", []),
                domain_hint=d.get("domain_hint", ""),
            )

    def _parse_llm(
        self, description: str, contract_id: str,
    ) -> ContractMetadata:
        """Parse via Claude API."""
        prompt = (
            "Parse this prediction market contract and extract structured metadata.\n\n"
            f"Contract ID: {contract_id}\n"
            f"Description: {description}\n\n"
            "Respond with ONLY valid JSON:\n"
            '{"underlying": "<primary asset or subject>", '
            '"contract_type": "<binary|range|bracket|spread>", '
            '"settlement_condition": "<human-readable condition>", '
            '"key_dates": ["<ISO 8601 dates>"], '
            '"related_assets": ["<correlated tickers>"], '
            '"domain_hint": "<crypto|nfl|mlb|nhl|weather|economics>"}'
        )
        response = self._client.messages.create(  # type: ignore[union-attr]
            model=self._config.model,
            max_tokens=self._config.max_tokens,
            temperature=self._config.temperature,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        data = json.loads(text)
        return ContractMetadata(
            underlying=str(data.get("underlying", "")),
            contract_type=str(data.get("contract_type", "binary")),
            settlement_condition=str(data.get("settlement_condition", "")),
            key_dates=list(data.get("key_dates", [])),
            related_assets=list(data.get("related_assets", [])),
            domain_hint=str(data.get("domain_hint", "")),
        )

    def _parse_heuristic(
        self, description: str, contract_id: str,
    ) -> ContractMetadata:
        """Keyword-based fallback parsing."""
        desc_lower = description.lower()

        # Detect underlying asset
        underlying = ""
        for pattern, asset in _ASSET_PATTERNS:
            if re.search(pattern, desc_lower):
                underlying = asset
                break

        # Detect domain
        domain_hint = ""
        best_score = 0
        for domain, keywords in _DOMAIN_KEYWORDS.items():
            score = sum(1 for kw in keywords if kw in desc_lower)
            if score > best_score:
                best_score = score
                domain_hint = domain

        return ContractMetadata(
            underlying=underlying,
            contract_type="binary",
            settlement_condition=description[:200],
            domain_hint=domain_hint,
        )
```

Update `src/sibyl/domains/crypto/llm_signals/__init__.py`:

```python
"""LLM-based signal extraction for crypto prediction.

Provides Claude-powered news analysis, narrative regime detection,
and contract understanding as features for the crypto prediction pipeline.

Modules:
    signal_cache  — Thread-safe TTL cache with background refresh.
    news_analyzer — Batch headline analysis via Claude API.
    narrative_regime — Regime classification from detected events.
    contract_parser — LLM-powered contract description parser.
"""
```

### Step 4: Run tests to verify they pass

Run: `uv run pytest tests/unit/domains/crypto/test_contract_parser.py -v`
Expected: ALL PASS (9 tests)

### Step 5: Commit

```bash
git add src/sibyl/domains/crypto/llm_signals/contract_parser.py \
  src/sibyl/domains/crypto/llm_signals/__init__.py \
  tests/unit/domains/crypto/test_contract_parser.py
git commit -m "feat: contract understanding with Claude + heuristic fallback"
```

---

## Task 5: Entropy Pooling allocator

**Files:**
- Modify: `src/sibyl/trading/portfolio_allocator.py` (add after HRPAllocator, ~line 620)
- Create: `tests/unit/trading/test_entropy_pooling.py`

### Step 1: Write the failing tests

Create `tests/unit/trading/test_entropy_pooling.py`:

```python
"""Tests for EntropyPoolingAllocator."""

import math
import pytest
import numpy as np

from sibyl.trading.portfolio_allocator import (
    AllocationResult,
    EntropyPoolingAllocator,
    EntropyView,
)


class TestEntropyView:
    def test_create(self) -> None:
        v = EntropyView(domain="crypto", expected_return=0.05, confidence=0.8)
        assert v.domain == "crypto"
        assert v.view_type == "equality"

    def test_inequality(self) -> None:
        v = EntropyView(
            domain="nfl", expected_return=0.03, confidence=0.6,
            view_type="inequality_gt",
        )
        assert v.view_type == "inequality_gt"


class TestEntropyPoolingAllocator:
    @pytest.fixture
    def returns(self) -> dict[str, list[float]]:
        rng = np.random.RandomState(42)
        return {
            "crypto": rng.normal(0.02, 0.10, 100).tolist(),
            "nfl": rng.normal(0.01, 0.05, 100).tolist(),
            "weather": rng.normal(0.005, 0.03, 100).tolist(),
        }

    def test_allocate_no_views(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        result = alloc.allocate(returns, views=[])
        assert isinstance(result, AllocationResult)
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6
        # No views → equal weights (prior)
        for w in result.weights.values():
            assert abs(w - 1 / 3) < 0.01

    def test_allocate_with_view(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        views = [EntropyView(domain="crypto", expected_return=0.08, confidence=0.9)]
        result = alloc.allocate(returns, views=views)
        # Crypto should get more weight with bullish view
        assert result.weights["crypto"] > result.weights["nfl"]

    def test_weights_sum_to_one(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        views = [
            EntropyView(domain="crypto", expected_return=0.05, confidence=0.7),
            EntropyView(domain="nfl", expected_return=0.03, confidence=0.6),
        ]
        result = alloc.allocate(returns, views=views)
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

    def test_respects_max_weight(self, returns) -> None:
        alloc = EntropyPoolingAllocator(max_weight=0.5)
        views = [EntropyView(domain="crypto", expected_return=0.20, confidence=1.0)]
        result = alloc.allocate(returns, views=views)
        assert result.weights["crypto"] <= 0.5 + 1e-6

    def test_respects_min_weight(self, returns) -> None:
        alloc = EntropyPoolingAllocator(min_weight=0.1)
        views = [EntropyView(domain="crypto", expected_return=0.20, confidence=1.0)]
        result = alloc.allocate(returns, views=views)
        for w in result.weights.values():
            assert w >= 0.1 - 1e-6

    def test_single_domain(self) -> None:
        alloc = EntropyPoolingAllocator()
        returns = {"crypto": [0.01, 0.02, -0.01, 0.03]}
        result = alloc.allocate(returns, views=[])
        assert result.weights["crypto"] == 1.0

    def test_save_load_roundtrip(self, tmp_path) -> None:
        alloc = EntropyPoolingAllocator(min_weight=0.1, max_weight=0.7)
        path = str(tmp_path / "ep.json")
        alloc.save(path)
        loaded = EntropyPoolingAllocator.load(path)
        assert loaded._min_weight == 0.1
        assert loaded._max_weight == 0.7

    def test_n_views_in_result(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        views = [
            EntropyView(domain="crypto", expected_return=0.05, confidence=0.7),
            EntropyView(domain="nfl", expected_return=0.03, confidence=0.6),
        ]
        result = alloc.allocate(returns, views=views)
        assert result.n_views == 2
```

### Step 2: Run tests to verify they fail

Run: `uv run pytest tests/unit/trading/test_entropy_pooling.py -v`
Expected: FAIL — `ImportError: cannot import name 'EntropyPoolingAllocator'`

### Step 3: Implement EntropyPoolingAllocator

Add to `src/sibyl/trading/portfolio_allocator.py` after the HRPAllocator class:

```python
@dataclass(frozen=True)
class EntropyView:
    """A view for entropy pooling.

    Attributes:
        domain: Target domain (e.g. "crypto", "nfl").
        expected_return: Expected return for this domain.
        confidence: View confidence (0-1). Scales constraint tightness.
        view_type: "equality", "inequality_gt", or "inequality_lt".
    """

    domain: str
    expected_return: float
    confidence: float = 0.5
    view_type: str = "equality"


class EntropyPoolingAllocator:
    """Meucci (2008) entropy pooling for distributional view combination.

    Minimizes KL(posterior || prior) subject to linear view constraints.
    More flexible than Black-Litterman: supports inequality views,
    distributional views, and rank-ordered views.

    Reference: Meucci, A. (2008) "Fully Flexible Views: Theory and Practice"

    Parameters
    ----------
    min_weight : float
        Minimum allocation weight per domain.
    max_weight : float
        Maximum allocation weight per domain.
    """

    def __init__(
        self,
        min_weight: float = 0.0,
        max_weight: float = 1.0,
    ) -> None:
        self._min_weight = min_weight
        self._max_weight = max_weight

    def allocate(
        self,
        returns: dict[str, list[float]],
        views: list[EntropyView],
    ) -> AllocationResult:
        """Allocate across domains using entropy pooling.

        Parameters
        ----------
        returns : dict[str, list[float]]
            Historical returns per domain. All lists must have the same length.
        views : list[EntropyView]
            Constraints from models, LLM signals, or market-implied data.

        Returns
        -------
        AllocationResult
            Domain weights summing to 1.0.
        """
        domains = sorted(returns.keys())
        n_domains = len(domains)

        if n_domains == 0:
            return AllocationResult(
                weights={}, posterior_returns={},
                equilibrium_returns={}, n_views=0,
            )

        if n_domains == 1:
            d = domains[0]
            eq_ret = float(np.mean(returns[d])) if returns[d] else 0.0
            return AllocationResult(
                weights={d: 1.0},
                posterior_returns={d: eq_ret},
                equilibrium_returns={d: eq_ret},
                n_views=len(views),
            )

        # Build scenario matrix (T × N)
        min_len = min(len(returns[d]) for d in domains)
        X = np.column_stack([
            np.array(returns[d][:min_len]) for d in domains
        ])
        T, N = X.shape

        # Prior: equal weights (uniform distribution over scenarios)
        prior = np.ones(T) / T

        # Equilibrium returns (prior mean)
        eq_returns = {d: float(np.mean(returns[d][:min_len])) for d in domains}

        if not views:
            # No views → equal allocation (prior)
            w = self._clip_and_renormalize(
                {d: 1.0 / n_domains for d in domains},
            )
            return AllocationResult(
                weights=w,
                posterior_returns=eq_returns,
                equilibrium_returns=eq_returns,
                n_views=0,
            )

        # Build view constraints: H @ E_p[X] = h
        # For each view, create a row in H and entry in h
        domain_idx = {d: i for i, d in enumerate(domains)}
        H_rows = []
        h_vals = []
        confidences = []
        for view in views:
            if view.domain not in domain_idx:
                continue
            row = np.zeros(N)
            row[domain_idx[view.domain]] = 1.0
            H_rows.append(row)
            h_vals.append(view.expected_return)
            confidences.append(view.confidence)

        if not H_rows:
            w = self._clip_and_renormalize(
                {d: 1.0 / n_domains for d in domains},
            )
            return AllocationResult(
                weights=w,
                posterior_returns=eq_returns,
                equilibrium_returns=eq_returns,
                n_views=len(views),
            )

        H = np.array(H_rows)  # (K × N)
        h = np.array(h_vals)  # (K,)
        conf = np.array(confidences)  # (K,)

        # Solve dual problem: find λ that minimizes KL
        # posterior_t ∝ prior_t × exp(λ @ H @ X_t)
        from scipy.optimize import minimize as sp_minimize

        HX = H @ X.T  # (K × T)

        def neg_dual(lam: np.ndarray) -> float:
            """Negative dual objective (to minimize)."""
            # Scale λ by confidence
            scaled_lam = lam * conf
            log_weights = scaled_lam @ HX  # (T,)
            log_weights -= log_weights.max()  # numerical stability
            weights = prior * np.exp(log_weights)
            Z = weights.sum()
            if Z <= 0:
                return 1e10
            weights /= Z
            # Dual = log(Z) - λ @ h
            return float(np.log(Z) + log_weights.max() - scaled_lam @ h)

        K = len(H_rows)
        x0 = np.zeros(K)
        result = sp_minimize(neg_dual, x0, method="L-BFGS-B",
                             options={"maxiter": 200})

        # Compute posterior weights
        scaled_lam = result.x * conf
        log_weights = scaled_lam @ HX
        log_weights -= log_weights.max()
        posterior = prior * np.exp(log_weights)
        Z = posterior.sum()
        if Z > 0:
            posterior /= Z
        else:
            posterior = prior

        # Posterior expected returns
        post_returns = posterior @ X  # (N,)
        post_ret_dict = {d: float(post_returns[i]) for i, d in enumerate(domains)}

        # Posterior covariance → mean-variance weights
        post_cov = np.cov(X.T, aweights=posterior)
        if post_cov.ndim == 0:
            post_cov = np.array([[float(post_cov)]])

        # Inverse-variance weighting from posterior
        try:
            diag_var = np.diag(post_cov)
            diag_var = np.maximum(diag_var, 1e-10)
            inv_var = 1.0 / diag_var
            # Weight by expected return sign × inverse variance
            raw_weights = post_returns * inv_var
            raw_weights = np.maximum(raw_weights, 0)  # no negative weights
            total = raw_weights.sum()
            if total > 0:
                raw_weights /= total
            else:
                raw_weights = np.ones(N) / N
        except Exception:
            raw_weights = np.ones(N) / N

        raw_dict = {d: float(raw_weights[i]) for i, d in enumerate(domains)}
        weights = self._clip_and_renormalize(raw_dict)

        return AllocationResult(
            weights=weights,
            posterior_returns=post_ret_dict,
            equilibrium_returns=eq_returns,
            n_views=len(views),
        )

    def _clip_and_renormalize(
        self, weights: dict[str, float],
    ) -> dict[str, float]:
        """Clip weights to [min, max] and renormalize to 1.0."""
        clipped = {
            d: max(self._min_weight, min(self._max_weight, w))
            for d, w in weights.items()
        }
        total = sum(clipped.values())
        if total <= 0:
            n = len(clipped)
            return {d: 1.0 / n for d in clipped}
        return {d: w / total for d, w in clipped.items()}

    def save(self, path: str) -> None:
        """Save configuration to JSON."""
        data = {
            "min_weight": self._min_weight,
            "max_weight": self._max_weight,
        }
        Path(path).write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str) -> EntropyPoolingAllocator:
        """Load from JSON."""
        data = json.loads(Path(path).read_text())
        return cls(
            min_weight=data.get("min_weight", 0.0),
            max_weight=data.get("max_weight", 1.0),
        )
```

### Step 4: Run tests to verify they pass

Run: `uv run pytest tests/unit/trading/test_entropy_pooling.py -v`
Expected: ALL PASS (10 tests)

### Step 5: Commit

```bash
git add src/sibyl/trading/portfolio_allocator.py tests/unit/trading/test_entropy_pooling.py
git commit -m "feat: entropy pooling allocator (Meucci 2008)"
```

---

## Task 6: Registry updates + bookkeeping

**Files:**
- Modify: `research/categories/llm_signals.json`
- Modify: `research/categories/portfolio.json`
- Modify: `research/index.json`

### Step 1: Update registry

In `research/categories/llm_signals.json`:
- Change `event-extraction` status to `"implemented"`
- Change `social-sentiment-llm` status to `"implemented"`
- Change `contract-understanding` status to `"implemented"`

In `research/categories/portfolio.json`:
- Change `entropy-pooling` status to `"implemented"`

In `research/index.json`:
- Update stats: `"implemented": 144, "proposed": 27`

### Step 2: Verify registry consistency

```bash
python3 -c "
import json, pathlib
cats = pathlib.Path('research/categories')
impl = sum(1 for f in cats.glob('*.json') for v in json.loads(f.read_text()).values() if v.get('status')=='implemented')
prop = sum(1 for f in cats.glob('*.json') for v in json.loads(f.read_text()).values() if v.get('status')=='proposed')
print(f'implemented={impl}, proposed={prop}')
assert impl == 144, f'Expected 144, got {impl}'
assert prop == 27, f'Expected 27, got {prop}'
print('OK')
"
```

### Step 3: Commit

```bash
git add research/categories/llm_signals.json research/categories/portfolio.json research/index.json
git commit -m "registry: mark 4 Phase 4 items as implemented (140→144)"
```

---

## Task 7: Integration test + full suite validation

**Files:**
- No new files — validation only

### Step 1: Run all Phase 4 tests

```bash
uv run pytest tests/unit/domains/crypto/test_llm_signals.py \
  tests/unit/domains/crypto/test_contract_parser.py \
  tests/unit/trading/test_entropy_pooling.py -v
```

Expected: ALL PASS

### Step 2: Run feature extractor tests

```bash
uv run pytest tests/unit/domains/crypto/test_features.py -v --timeout=60
```

Expected: ALL PASS (may need feature count assertion update 159→164)

### Step 3: Run full suite

```bash
uv run pytest tests/ -q --timeout=60
```

Expected: 7431+ passed (minus pre-existing trainer ROCm failures)

### Step 4: Final commit (if any fixups needed)

```bash
git add -A && git commit -m "fix: Phase 4 integration fixups"
```

---

## Summary

| Task | New Files | Tests | Registry |
|------|-----------|-------|----------|
| 1. Extend LLMSignalSnapshot | 0 | +3 | — |
| 2. Extend news analyzer prompt | 0 | +3 | — |
| 3. Wire 5 features into extractor | 0 | +3 | — |
| 4. Contract understanding | 1 module + 1 test | +9 | — |
| 5. Entropy pooling | 0 (added to existing) + 1 test | +10 | — |
| 6. Registry bookkeeping | 0 | 0 | +4 implemented |
| 7. Integration validation | 0 | 0 | — |
| **Total** | **1 new module, 2 new test files** | **~28** | **140→144 impl, 31→27 prop** |

Feature count: 159 → 164 (+5 new LLM features)
API cost impact: ~$0.10/day additional (contract parsing only)
New dependencies: None
