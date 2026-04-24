"""Human-readable explanations for detected anomalies.

Generates template-based explanations for the 6 main anomaly types detected
by existing monitors (PSI drift, CUSUM breaks, data staleness, VPIN toxicity,
calibration drift, feature health).  Optionally enriches explanations via the
Claude API when ``use_llm=True`` and the ``anthropic`` package is available.

This module is **informational only** -- it enriches alert messages for human
operators but never affects trading decisions.

Usage::

    from sibyl.monitoring.anomaly_explainer import AnomalyContext, AnomalyExplainer

    ctx = AnomalyContext(
        anomaly_type="psi_drift",
        feature_name="ret_1d",
        current_value=0.312,
        threshold=0.25,
    )
    explainer = AnomalyExplainer()
    print(explainer.explain(ctx))
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sibyl.llm_budget import LLMBudgetTracker, estimate_cost

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Optional anthropic import
# ---------------------------------------------------------------------------

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:  # pragma: no cover
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False

# ---------------------------------------------------------------------------
# Context dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnomalyContext:
    """Immutable context describing a single detected anomaly."""

    anomaly_type: str
    feature_name: str | None = None
    current_value: float = 0.0
    reference_value: float = 0.0
    threshold: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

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
        "VPIN toxicity elevated "
        "({current_value:.3f}, threshold={threshold:.3f}). "
        "Informed trading detected \u2014 consider reducing position sizes."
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
    "Anomaly '{anomaly_type}' detected{feature_part} "
    "(value={current_value:.4f}, threshold={threshold:.4f})."
)


# ---------------------------------------------------------------------------
# Explainer
# ---------------------------------------------------------------------------


class AnomalyExplainer:
    """Generate human-readable explanations for detected anomalies.

    Uses template-based formatting by default.  When ``use_llm=True``,
    ``anthropic`` is installed, and a valid ``api_key`` is provided, the
    template explanation is enriched via the Claude API.  Any API error
    falls back gracefully to the template.

    Args:
        use_llm: Enable LLM enrichment (requires anthropic + api_key).
        api_key: Anthropic API key.  Ignored when ``use_llm`` is False.
        model: Claude model to use for enrichment.
        max_tokens: Maximum response tokens for LLM calls.
    """

    def __init__(
        self,
        *,
        use_llm: bool = False,
        api_key: str | None = None,
        model: str = "claude-haiku-4-5-20251001",
        max_tokens: int = 200,
        budget: LLMBudgetTracker | None = None,
    ) -> None:
        self._use_llm = use_llm and _HAS_ANTHROPIC and api_key is not None
        self._model = model
        self._max_tokens = max_tokens
        self._budget = budget
        self._client: Any = None

        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=api_key)

    # -- Public API ----------------------------------------------------------

    def explain(self, context: AnomalyContext) -> str:
        """Return a human-readable explanation for *context*.

        When LLM enrichment is enabled, the template explanation is sent
        to Claude for enhancement.  Falls back to the template on any error.
        """
        template_text = self._template_explain(context)

        if not self._use_llm:
            return template_text

        if self._budget and not self._budget.can_spend(0.002):
            return template_text

        return self._llm_explain(context, template_text)

    def explain_batch(self, contexts: list[AnomalyContext]) -> list[str]:
        """Explain a list of anomaly contexts.

        Returns a list of the same length as *contexts*.
        """
        return [self.explain(ctx) for ctx in contexts]

    # -- Internal ------------------------------------------------------------

    def _template_explain(self, context: AnomalyContext) -> str:
        """Format a template string with context fields."""
        template = _TEMPLATES.get(context.anomaly_type)

        if template is not None:
            return template.format(
                feature_name=context.feature_name,
                current_value=context.current_value,
                reference_value=context.reference_value,
                threshold=context.threshold,
                anomaly_type=context.anomaly_type,
                **context.metadata,
            )

        # Default template for unknown anomaly types
        feature_part = f" in '{context.feature_name}'" if context.feature_name else ""
        return _DEFAULT_TEMPLATE.format(
            anomaly_type=context.anomaly_type,
            feature_part=feature_part,
            current_value=context.current_value,
            threshold=context.threshold,
        )

    def _llm_explain(self, context: AnomalyContext, template: str) -> str:
        """Enrich *template* explanation via the Claude API.

        Falls back to *template* on any error.
        """
        prompt = (
            "You are a trading system monitoring assistant. "
            "This is a Sibyl prediction market trading system. "
            "Contracts trade at 1-99 cents representing implied probability. "
            "Anomalies may indicate regime changes, data feed issues, "
            "or genuine market events.\n\n"
            "Given the following anomaly detected by our automated monitors, "
            "provide a concise, actionable explanation for the human operator.\n\n"
            f"Anomaly type: {context.anomaly_type}\n"
            f"Feature: {context.feature_name}\n"
            f"Current value: {context.current_value}\n"
            f"Reference value: {context.reference_value}\n"
            f"Threshold: {context.threshold}\n"
            f"Template explanation: {template}\n\n"
            "Provide a brief, improved explanation (1-3 sentences). "
            "Keep it actionable and specific."
        )

        try:
            response = self._client.messages.create(
                model=self._model,
                max_tokens=self._max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
            if self._budget and hasattr(response, "usage"):
                cost = estimate_cost(
                    self._model,
                    response.usage.input_tokens,
                    response.usage.output_tokens,
                )
                self._budget.record_spend(
                    cost,
                    module="anomaly_explainer",
                    model=self._model,
                    tokens_in=response.usage.input_tokens,
                    tokens_out=response.usage.output_tokens,
                )
            text = response.content[0].text
            return text.strip() if text else template
        except Exception:
            logger.warning(
                "LLM explanation failed for anomaly_type=%s, falling back to template",
                context.anomaly_type,
                exc_info=True,
            )
            return template
