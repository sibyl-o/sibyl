"""Pure promotion-gate decision function for the autopilot retrain loop.

Given two metric dicts (production vs candidate) and an ``AutopilotConfig``,
decide whether the candidate should be promoted to ``shadow_production``.

Decision rule (see ADR-002 addendum + retrain_loop.py docstring):

  * Candidate must beat production by >= ``min_improvement_pct`` on
    **at least 2** of the canary metrics {ic, sharpe, hit_rate}.
  * Candidate must not lose on ANY of those three metrics by more than
    ``2 * min_improvement_pct`` (i.e., default 10% relative regression).
  * Missing metrics on either side are treated as a tie on that metric
    (neither counted as a win nor a loss).

The function returns a ``PromotionDecision`` with ``promote``, ``reason``,
and a per-metric ``per_metric_deltas`` mapping. The reason is composed
to read well in an operator-facing audit log.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from sibyl.autopilot.retrain_loop import AutopilotConfig


# Metrics considered by the gate. Ordered for deterministic reason strings.
_CANARY_METRICS: tuple[str, ...] = ("ic", "sharpe", "hit_rate")


@dataclass
class PromotionDecision:
    """Outcome of a single ``decide()`` call.

    Attributes:
        promote: True iff the candidate should be promoted to shadow.
        reason: Short human-readable explanation suitable for audit log.
        per_metric_deltas: Relative delta per metric (candidate - prod) /
            |prod|. Missing on either side → not present in dict.
    """

    promote: bool
    reason: str
    per_metric_deltas: dict[str, float] = field(default_factory=dict)


def _coerce_float(value: object) -> float | None:
    """Return a finite float for the metric, or None if unavailable."""
    if value is None:
        return None
    try:
        # value is `object`; float() on a generic object can fail at runtime
        # (the except below handles that). The cast silences mypy's stricter
        # arg-type check on the float() call itself.
        f = float(cast("Any", value))
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):  # NaN / inf guard
        return None
    return f


def _relative_delta(prod: float, cand: float) -> float:
    """Relative change cand-vs-prod. Guards division by zero.

    For ``prod == 0``:
      * if ``cand > 0`` → +inf-like large positive (treated as big win)
      * if ``cand < 0`` → large negative
      * else → 0.0
    """
    if prod == 0.0:
        if cand > 0:
            return 1.0  # treat as one full improvement unit
        if cand < 0:
            return -1.0
        return 0.0
    return (cand - prod) / abs(prod)


def decide(
    prod_metrics: dict[str, float | int | None] | None,
    cand_metrics: dict[str, float | int | None] | None,
    config: AutopilotConfig,
) -> PromotionDecision:
    """Apply the promotion gate.

    Args:
        prod_metrics: production model's metrics (ic/sharpe/hit_rate).
            May be None or missing keys — treated as no comparison.
        cand_metrics: candidate model's metrics (same shape).
        config: autopilot config — reads ``min_improvement_pct``.

    Returns:
        PromotionDecision with the decision and a human-readable reason.
    """
    prod = prod_metrics or {}
    cand = cand_metrics or {}
    threshold = float(getattr(config, "min_improvement_pct", 0.05))
    regression_limit = threshold * 2.0  # 2× threshold is the loss ceiling

    deltas: dict[str, float] = {}
    wins: list[str] = []
    losses: list[tuple[str, float]] = []

    for metric in _CANARY_METRICS:
        p_val = _coerce_float(prod.get(metric))
        c_val = _coerce_float(cand.get(metric))
        if p_val is None or c_val is None:
            # Missing on either side: treat as tie — do not record delta.
            continue
        delta = _relative_delta(p_val, c_val)
        deltas[metric] = delta
        if delta >= threshold:
            wins.append(metric)
        elif delta <= -regression_limit:
            losses.append((metric, delta))

    # Hard-block: any metric regressed beyond 2× threshold.
    if losses:
        worst = min(losses, key=lambda t: t[1])
        reason = (
            f"REJECT: candidate regressed on {worst[0]} by "
            f"{worst[1] * 100:+.1f}% (> {regression_limit * 100:.1f}% limit)"
        )
        return PromotionDecision(promote=False, reason=reason, per_metric_deltas=deltas)

    # Need at least 2 wins on the canary metrics.
    if len(wins) >= 2:
        wins_str = ", ".join(wins)
        reason = (
            f"PROMOTE: candidate beats production by >={threshold * 100:.1f}% on "
            f"{wins_str} ({len(wins)}/{len(_CANARY_METRICS)} canary metrics)"
        )
        return PromotionDecision(promote=True, reason=reason, per_metric_deltas=deltas)

    # Neither improvement nor regression: not enough evidence.
    if not deltas:
        reason = "REJECT: no overlapping canary metrics between production and candidate"
        return PromotionDecision(promote=False, reason=reason, per_metric_deltas=deltas)

    reason = (
        f"REJECT: candidate only beats production by >={threshold * 100:.1f}% on "
        f"{len(wins)} of 3 canary metrics (need >=2)"
    )
    return PromotionDecision(promote=False, reason=reason, per_metric_deltas=deltas)
