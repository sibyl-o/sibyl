"""Claude-powered FOMC statement and minutes analysis.

Extracts structured monetary policy signals from Fed communications:
- hawkish/dovish stance score
- data-dependent language degree
- dissent signals
- risk tilts (upside vs downside)
- stance shift vs previous statement

Falls back to keyword scoring (reusing the shared FOMCMinutesAnalyzer
pattern) when Claude is unavailable.

Uses ``claude-haiku-4-5-20251001`` for cost efficiency.

The ``anthropic`` package is an optional dependency.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass

from sibyl.llm.self_consistency import SelfConsistencyConfig, run_self_consistency
from sibyl.llm_budget import LLMBudgetTracker, estimate_cost

logger = logging.getLogger(__name__)

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False


# Keyword sets for fallback scoring (from shared fomc_analysis.py pattern)
_HAWKISH_TERMS = frozenset(
    {
        "inflation",
        "tightening",
        "hawkish",
        "restrictive",
        "overheating",
        "rate hike",
        "rate increase",
        "price pressures",
        "wage pressures",
        "upside risks",
        "above target",
        "strong labor",
        "robust demand",
        "elevated inflation",
        "further tightening",
    }
)

_DOVISH_TERMS = frozenset(
    {
        "easing",
        "dovish",
        "accommodative",
        "slowdown",
        "downside risks",
        "rate cut",
        "rate reduction",
        "below target",
        "weak demand",
        "labor softening",
        "disinflation",
        "progress on inflation",
        "cooling",
        "appropriate to reduce",
        "sufficiently restrictive",
    }
)


@dataclass(frozen=True)
class FedStatementSignals:
    """Structured signals extracted from Fed communications."""

    hawkish_score: float = 0.0  # -1 (dovish) to +1 (hawkish)
    confidence: float = 0.0  # LLM confidence in assessment [0, 1]
    dissent_count: int = 0  # Number of dissenting votes
    data_dependent: float = 0.0  # Degree of data-dependence language [0, 1]
    stance_shift: float = 0.0  # Change vs previous statement [-1, +1]
    risk_tilt: float = 0.0  # Asymmetric risk language [-1 downside, +1 upside]
    key_phrases: list[str] | None = None
    used_llm: bool = False

    def features(self) -> dict[str, float]:
        """Convert to feature dict for the extractor."""
        return {
            "fed_hawkish_score": self.hawkish_score,
            "fed_confidence": self.confidence,
            "fed_dissent_count": float(self.dissent_count),
            "fed_data_dependent": self.data_dependent,
            "fed_stance_shift": self.stance_shift,
            "fed_risk_tilt": self.risk_tilt,
        }


@dataclass
class FedAnalyzerConfig:
    """Configuration for FedStatementAnalyzer."""

    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = 400
    temperature: float = 0.0
    enabled: bool = True


# ---------------------------------------------------------------------------
# Optimizable prompt text (interpolated whole into the user message — no .format,
# so the JSON braces in the output spec need no escaping). Targeted by the
# prompt optimizer; the analyst recomposes the runtime prompt from these.
# ---------------------------------------------------------------------------

FED_INSTRUCTION = (
    "You are a Federal Reserve policy analyst. Analyze this FOMC "
    "communication and extract structured monetary policy signals."
)

FED_OUTPUT_SPEC = (
    "Respond with ONLY valid JSON (no markdown, no code fences):\n"
    '{"hawkish_score": <float -1 (dovish) to 1 (hawkish)>, '
    '"confidence": <float 0 to 1>, '
    '"dissent_count": <int 0-3, number of dissenting votes if mentioned>, '
    '"data_dependent": <float 0 to 1, degree of "data dependent" language>, '
    '"stance_shift": <float -1 to 1, change vs previous if available, else 0>, '
    '"risk_tilt": <float -1 (downside) to 1 (upside), asymmetric risk language>, '
    '"key_phrases": [<up to 3 key policy-relevant phrases>]}'
)


@dataclass(frozen=True)
class FedPrompts:
    """Overridable prompt text for the Fed analyzer (instruction + output spec)."""

    instruction: str
    output_spec: str


DEFAULT_FED_PROMPTS = FedPrompts(instruction=FED_INSTRUCTION, output_spec=FED_OUTPUT_SPEC)


class FedStatementAnalyzer:
    """Analyze Fed statements and minutes for monetary policy signals.

    Uses Claude for nuanced analysis, falls back to keyword scoring.

    Parameters
    ----------
    config:
        API key, model, and limits.
    """

    def __init__(
        self,
        config: FedAnalyzerConfig | None = None,
        budget: LLMBudgetTracker | None = None,
        prompts: FedPrompts | None = None,
        consistency: SelfConsistencyConfig | None = None,
    ) -> None:
        self._config = config or FedAnalyzerConfig()
        self._budget = budget
        self._prompts = prompts or DEFAULT_FED_PROMPTS
        # Advisory self-consistency guard — dark unless SIBYL_LLM_CONSISTENCY_K>1.
        self._consistency = consistency or SelfConsistencyConfig.from_env()
        self._use_llm = self._config.enabled and _HAS_ANTHROPIC and bool(self._config.api_key)
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=self._config.api_key)
        # Content-based cache: hash(text + previous_score) → FedStatementSignals.
        # FOMC statements change ~8x/year; no reason to re-analyze the same text.
        self._cache: dict[str, FedStatementSignals] = {}

    @staticmethod
    def _cache_key(text: str, previous_score: float | None) -> str:
        """Deterministic cache key from statement text and prior score."""
        h = hashlib.sha256(text.encode()).hexdigest()[:16]
        return f"{h}:{previous_score}"

    def analyze(
        self,
        text: str,
        *,
        previous_score: float | None = None,
    ) -> FedStatementSignals:
        """Analyze a Fed statement or minutes text.

        Parameters
        ----------
        text:
            Full text of the FOMC statement or minutes.
        previous_score:
            Hawkish score from the previous statement (for stance_shift).

        Returns
        -------
        FedStatementSignals
            Structured analysis with numeric features.
        """
        if not text or not text.strip():
            return FedStatementSignals()

        # Content-based cache — same statement text always yields same analysis
        key = self._cache_key(text, previous_score)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        if self._use_llm and self._client is not None:
            if self._budget and not self._budget.can_spend(self.estimated_cost_usd):
                result = self._analyze_keywords(text, previous_score)
            else:
                try:
                    result = self._analyze_llm(text, previous_score)
                except Exception:
                    logger.warning(
                        "Claude Fed analysis failed, falling back to keywords",
                        exc_info=True,
                    )
                    result = self._analyze_keywords(text, previous_score)
        else:
            result = self._analyze_keywords(text, previous_score)

        # Advisory self-consistency: re-analyze at elevated temperature and log how
        # stable hawkish_score is. Never changes `result`; dark unless enabled.
        if self._consistency.enabled and result.used_llm and self._client is not None:
            run_self_consistency(
                result.hawkish_score,
                lambda temperature: (
                    self._analyze_llm(text, previous_score, temperature=temperature).hawkish_score
                ),
                config=self._consistency,
                label="fed_statement",
                low_confidence_std=0.2,
            )

        self._cache[key] = result
        return result

    @property
    def estimated_cost_usd(self) -> float:
        """Estimated cost per analyze() call."""
        return 0.008  # ~1000 tokens in (statement text), ~300 out

    # -- LLM analysis -----------------------------------------------------

    def _analyze_llm(
        self,
        text: str,
        previous_score: float | None = None,
        *,
        temperature: float | None = None,
    ) -> FedStatementSignals:
        """Structured analysis via Claude.

        ``temperature`` overrides the configured temperature for a single call
        (used by the self-consistency guard to re-sample at elevated temperature).
        """
        # Truncate to ~3000 chars to stay within cost budget
        truncated = text[:3000]
        prev_block = ""
        if previous_score is not None:
            prev_block = (
                f"\n\nThe previous statement had a hawkish score of {previous_score:.2f}. "
                f"Compute stance_shift relative to that."
            )

        prompt = (
            f"{self._prompts.instruction}\n\n"
            f"Text:\n{truncated}\n{prev_block}\n\n"
            f"{self._prompts.output_spec}"
        )

        response = self._client.messages.create(  # type: ignore[union-attr]
            model=self._config.model,
            max_tokens=self._config.max_tokens,
            temperature=(temperature if temperature is not None else self._config.temperature),
            messages=[{"role": "user", "content": prompt}],
        )

        if self._budget and hasattr(response, "usage"):
            cost = estimate_cost(
                self._config.model,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )
            self._budget.record_spend(
                cost,
                module="fed_statement",
                model=self._config.model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )

        block = response.content[0]
        raw = getattr(block, "text", "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        data = json.loads(raw)

        return FedStatementSignals(
            hawkish_score=max(-1.0, min(1.0, float(data.get("hawkish_score", 0.0)))),
            confidence=max(0.0, min(1.0, float(data.get("confidence", 0.0)))),
            dissent_count=max(0, min(10, int(data.get("dissent_count", 0)))),
            data_dependent=max(0.0, min(1.0, float(data.get("data_dependent", 0.0)))),
            stance_shift=max(-1.0, min(1.0, float(data.get("stance_shift", 0.0)))),
            risk_tilt=max(-1.0, min(1.0, float(data.get("risk_tilt", 0.0)))),
            key_phrases=list(data.get("key_phrases", []))[:3],
            used_llm=True,
        )

    # -- Keyword fallback -------------------------------------------------

    def _analyze_keywords(
        self,
        text: str,
        previous_score: float | None = None,
    ) -> FedStatementSignals:
        """Simple keyword-based scoring as fallback."""
        text_lower = text.lower()

        # Count hawkish/dovish terms
        hawkish = sum(1 for t in _HAWKISH_TERMS if t in text_lower)
        dovish = sum(1 for t in _DOVISH_TERMS if t in text_lower)
        total = hawkish + dovish

        if total == 0:
            score = 0.0
            confidence = 0.1
        else:
            score = (hawkish - dovish) / total
            confidence = min(total / 20.0, 0.5)  # Keyword scoring caps at 0.5

        # Data dependence detection
        dd_phrases = ["data dependent", "incoming data", "evolving outlook", "data will guide"]
        data_dep = sum(1 for p in dd_phrases if p in text_lower)
        data_dependent = min(data_dep / 3.0, 1.0)

        # Dissent detection
        dissent = 0
        if "dissent" in text_lower or "voted against" in text_lower:
            dissent = 1

        # Risk tilt
        upside = "upside risk" in text_lower or "stronger than expected" in text_lower
        downside = "downside risk" in text_lower or "weaker than expected" in text_lower
        risk_tilt = 0.0
        if upside and not downside:
            risk_tilt = 0.5
        elif downside and not upside:
            risk_tilt = -0.5

        # Stance shift
        stance_shift = 0.0
        if previous_score is not None:
            stance_shift = max(-1.0, min(1.0, score - previous_score))

        return FedStatementSignals(
            hawkish_score=max(-1.0, min(1.0, score)),
            confidence=max(0.0, min(1.0, confidence)),
            dissent_count=dissent,
            data_dependent=data_dependent,
            stance_shift=stance_shift,
            risk_tilt=risk_tilt,
            used_llm=False,
        )
