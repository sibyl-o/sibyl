"""Prediction Quality Gateway — validates prediction quality before execution.

Sits between the model and signal generation. If prediction quality is
low (stale data, too many NaN features, dead-zone probability, excessive
expert failures), no signal is created. This prevents degraded predictions
from propagating through the 6-layer risk hierarchy.

This is a *pre-signal* check. The risk hierarchy is *post-signal*.

Usage:
    gate = PredictionQualityGate(PredictionQualityConfig())
    result = gate.check(prediction_result, context)
    if not result.passed:
        logger.warning("Quality gate blocked: %s", result.reason)
        # Don't generate signal

Created per expert panel consensus (Claude + Gemini, 2026-04-05).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class PredictionQualityConfig:
    """Configuration for prediction quality checks."""

    # Maximum age (seconds) for critical data sources (prices, IV)
    max_stale_critical_s: float = 3600.0
    # Maximum age (seconds) for supplementary data (macro, sentiment)
    max_stale_supplementary_s: float = 7200.0
    # Critical source names — prediction blocked if any are stale
    critical_sources: tuple[str, ...] = ("ohlcv", "implied_vol")
    # Maximum NaN ratio for features.
    # Production default: 30% — prevents predicting off garbage feature vectors.
    # Nucbox/dev can override via config if DL experts unavailable (set to 0.75).
    # Historical note: pre-audit default was 0.75 which made the gate a no-op
    # (most pipelines have <75% NaN in normal operation).
    max_nan_ratio: float = 0.30
    # Probability dead zone — predictions too close to 0.5 have no edge
    dead_zone_lower: float = 0.45
    dead_zone_upper: float = 0.55
    # Enable dead zone filtering
    enforce_dead_zone: bool = False
    # Confidence floor (2026-07-13, always-on). A confidence at/below this is the
    # model reporting NO information (starved features / no-edge stub); trading on
    # it is negative-EV by construction. This is the backstop to the model-side
    # honest-confidence guard (starvation_guard.py) — orthogonal to the prob
    # dead-zone above, which stays OFF because legitimate sports moneylines are
    # often genuinely ~0.5 WITH real confidence. Only starved/uninformed signals
    # floor to ~0, so this never blocks a real near-even call.
    min_confidence: float = 1e-6
    # Maximum acceptable expert failure ratio before blocking.
    # Production default: 50% — block if majority of experts failed.
    # 1.0 = disabled. Override in config for domains without DL experts.
    max_expert_failure_ratio: float = 0.50
    # Block if model returned should_trade=False
    enforce_should_trade: bool = True
    # Maximum acceptable conformal/Venn-ABERS interval width before
    # blocking the prediction. Wide intervals = high uncertainty about
    # the probability itself — even if the point estimate looks edgy,
    # the underlying distribution may straddle 0.5. Wasserstein-Kelly
    # already shrinks position size as a function of interval radius,
    # but a hard gate is appropriate when the interval becomes so wide
    # that the predicted edge could plausibly be noise.
    #
    # Production default: 1.0 (disabled — preserves prior behavior).
    # Recommended live value: 0.20–0.30 for crypto, 0.15 for equities.
    # Compares against (prob_upper - prob_lower) from the prediction.
    max_interval_width: float = 1.0


@dataclass
class QualityCheckResult:
    """Result of prediction quality check."""

    passed: bool
    reason: str = ""
    quality_score: float = 1.0
    checks_run: int = 0
    checks_failed: int = 0
    details: dict[str, str] = field(default_factory=dict)


class PredictionQualityGate:
    """Validates prediction quality before allowing signal generation.

    Designed as a single chokepoint replacing scattered defensive checks.
    Each check is independently configurable and can be disabled.
    """

    def __init__(self, config: PredictionQualityConfig | None = None) -> None:
        self.config = config or PredictionQualityConfig()
        self._total_checks = 0
        self._total_blocks = 0
        self._blocks_by_reason: dict[str, int] = {}

    def check(
        self,
        prediction: dict,
        context: dict | None = None,
    ) -> QualityCheckResult:
        """Run all quality checks on a prediction result.

        Args:
            prediction: Result dict from model.predict_full()
            context: Prediction context (data_freshness, stale_sources, etc.)

        Returns:
            QualityCheckResult with pass/fail and diagnostics.
        """
        context = context or {}
        self._total_checks += 1
        checks_run = 0
        checks_failed = 0
        details: dict[str, str] = {}
        reasons: list[str] = []

        # Check 1: should_trade flag from model
        if self.config.enforce_should_trade:
            checks_run += 1
            if not prediction.get("should_trade", True):
                checks_failed += 1
                reason = prediction.get("model_type", "ml_unavailable")
                reasons.append(f"model_should_trade=False ({reason})")
                details["should_trade"] = "BLOCKED"

        # Check 1b: Confidence floor (2026-07-13). conf<=floor == the model has
        # no information — a starved/uninformed prediction that is negative-EV to
        # trade. Backstop to the model-side honest-confidence guard. Only fires on
        # a prediction that carries an explicit confidence key. Cross-domain
        # invariant: any prediction carrying a confidence key and intended to
        # trade MUST have confidence > floor; zero/negative/NaN/non-numeric means
        # "do not trade". FAIL-CLOSED (panel 2026-07-13): a non-numeric or NaN
        # confidence is MORE uninformed than 0.0, so it is BLOCKED, never allowed
        # to raise past the gate's fail-open wrapper into the trade path.
        if "confidence" in prediction:
            import math

            checks_run += 1
            confidence = prediction.get("confidence")
            try:
                conf_val = float(confidence) if confidence is not None else float("nan")
            except (TypeError, ValueError):
                conf_val = float("nan")
            if math.isnan(conf_val) or conf_val <= self.config.min_confidence:
                checks_failed += 1
                reasons.append(
                    f"confidence={confidence!r} not > floor {self.config.min_confidence} "
                    "(uninformed / starved / malformed prediction)"
                )
                details["confidence_floor"] = "BLOCKED"
            else:
                details["confidence_floor"] = "OK"

        # Check 2: Data freshness
        freshness = context.get("data_freshness", {})
        if freshness:
            checks_run += 1
            stale_critical = []
            for src in self.config.critical_sources:
                age = freshness.get(src)
                if age is not None and age > self.config.max_stale_critical_s:
                    stale_critical.append(f"{src}={age:.0f}s")
            if stale_critical:
                checks_failed += 1
                reasons.append(f"stale_critical_data: {', '.join(stale_critical)}")
                details["data_freshness"] = "BLOCKED"
            else:
                details["data_freshness"] = "OK"

        # Check 3: Feature NaN ratio (audit finding C13: was configured but never checked)
        #
        # Stream D1 (2026-05-27): when the prediction carries
        # `_model_feature_names`, restrict the denominator to that set —
        # those are the features the model was actually trained on.
        # The extractor declares a superset (e.g. crypto: 214 declared,
        # 65 used by v17) of features that future model versions may
        # consume; counting NaN against the superset penalises feature
        # extraction work in flight and gates production traders on
        # features they don't input. Documented in
        # docs/plans/2026-05-27_crypto_schema_cleanup_stream_d.md.
        features = prediction.get("_features", {})
        if features and self.config.max_nan_ratio < 1.0:
            checks_run += 1
            import math

            model_feature_names = prediction.get("_model_feature_names")
            if model_feature_names:
                # Defensive: if the model declares a feature the extractor
                # didn't produce, that's a real upstream bug — surface it
                # by counting it as NaN against the model's denominator
                # (rather than silently shrinking to extractor.intersection).
                relevant = {name: features.get(name, float("nan")) for name in model_feature_names}
            else:
                relevant = features

            nan_count = sum(
                1
                for v in relevant.values()
                if v is None or (isinstance(v, float) and math.isnan(v))
            )
            total = len(relevant)
            if total > 0:
                nan_ratio = nan_count / total
                if nan_ratio > self.config.max_nan_ratio:
                    checks_failed += 1
                    scope = "model" if model_feature_names else "extractor"
                    reasons.append(
                        f"feature_nan_ratio: {nan_count}/{total} "
                        f"({nan_ratio:.0%} > {self.config.max_nan_ratio:.0%}) "
                        f"[{scope}-scope]"
                    )
                    details["nan_ratio"] = "BLOCKED"
                else:
                    details["nan_ratio"] = "OK"

        # Check 4: Probability dead zone
        if self.config.enforce_dead_zone:
            checks_run += 1
            prob = prediction.get("probability")
            # L5: Guard against None probability — treat missing prob as a block
            if prob is None:
                checks_failed += 1
                reasons.append("probability_missing: None")
                details["dead_zone"] = "BLOCKED"
            elif self.config.dead_zone_lower < prob < self.config.dead_zone_upper:
                checks_failed += 1
                reasons.append(f"probability_dead_zone: {prob:.4f}")
                details["dead_zone"] = "BLOCKED"
            else:
                details["dead_zone"] = "OK"

        # Check 4: Expert failure ratio
        # Prefer ``expert_failures_unexpected`` when the model exposes it —
        # crypto.model partitions failures into "expected missing" (artifact
        # not in model dir; e.g. 13/14 DL stacker experts intentionally not
        # trained for crypto_v16b per ADR-002) vs "unexpected" (loaded but
        # predict_single returned None — actionable). Only the unexpected
        # set is a real signal-quality concern; counting expected-missing
        # experts as failures forever-blocks the trader on a designed-empty
        # configuration.
        expert_failures_total = prediction.get("expert_failures", 0)
        expert_failures = prediction.get("expert_failures_unexpected", expert_failures_total)
        active_experts = prediction.get("active_experts", [])
        total_experts = expert_failures + len(active_experts)
        if total_experts > 0:
            checks_run += 1
            failure_ratio = expert_failures / total_experts
            if failure_ratio > self.config.max_expert_failure_ratio:
                checks_failed += 1
                reasons.append(
                    f"expert_failures: {expert_failures}/{total_experts} ({failure_ratio:.0%})"
                )
                details["expert_health"] = "BLOCKED"
            else:
                details["expert_health"] = "OK"

        # Check 5: Conformal / Venn-ABERS interval width
        # Prefers the conformal interval over Venn-ABERS when both are
        # present — conformal predictors typically produce tighter, more
        # adaptive intervals (regime-aware variants are tighter still).
        # Reads upper/lower from the prediction dict, not the trainer's
        # interval objects, so it's domain-agnostic.
        if self.config.max_interval_width < 1.0:
            lo = prediction.get("conformal_lower")
            hi = prediction.get("conformal_upper")
            if lo is None or hi is None:
                lo = prediction.get("prob_lower")
                hi = prediction.get("prob_upper")
            if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
                checks_run += 1
                width = float(hi) - float(lo)
                if width > self.config.max_interval_width:
                    checks_failed += 1
                    reasons.append(
                        f"interval_width: {width:.3f} > {self.config.max_interval_width:.3f}"
                    )
                    details["interval_width"] = "BLOCKED"
                else:
                    details["interval_width"] = "OK"

        # Compute quality score (0.0 = terrible, 1.0 = perfect)
        # H9: Return 0.0 when no checks ran (unknown quality != perfect quality)
        if checks_run == 0:
            quality_score = 0.0
        else:
            quality_score = 1.0 - (checks_failed / checks_run)

        passed = checks_failed == 0
        reason = "; ".join(reasons) if reasons else ""

        if not passed:
            self._total_blocks += 1
            for r in reasons:
                key = r.split(":")[0].strip()
                self._blocks_by_reason[key] = self._blocks_by_reason.get(key, 0) + 1
            logger.warning(
                "Quality gate BLOCKED: %s (score=%.2f)",
                reason,
                quality_score,
            )

        return QualityCheckResult(
            passed=passed,
            reason=reason,
            quality_score=quality_score,
            checks_run=checks_run,
            checks_failed=checks_failed,
            details=details,
        )

    def stats(self) -> dict:
        """Return gate statistics for monitoring."""
        return {
            "total_checks": self._total_checks,
            "total_blocks": self._total_blocks,
            "block_rate": (
                self._total_blocks / self._total_checks if self._total_checks > 0 else 0.0
            ),
            "blocks_by_reason": dict(self._blocks_by_reason),
        }
