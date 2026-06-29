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
    from sibyl.autopilot.live_confirmation import LiveConfirmation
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
        live_confirmation: ADR-021 PR-C Layer-1 verdict (serialized
            :meth:`LiveConfirmation.to_dict`), attached when a live-settled
            confirmation was supplied. ``None`` when the live gate was not run
            (fully backwards compatible — Layer 0 only).
    """

    promote: bool
    reason: str
    per_metric_deltas: dict[str, float] = field(default_factory=dict)
    live_confirmation: dict[str, Any] | None = None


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


def _decide_backtest(
    prod_metrics: dict[str, float | int | None] | None,
    cand_metrics: dict[str, float | int | None] | None,
    config: AutopilotConfig,
    *,
    require_overfitting_inputs: bool = False,
) -> PromotionDecision:
    """Apply the Layer-0 (backtest) promotion gate.

    Two-stage check:

      1. **Canary gate** (existing): candidate must beat production by
         ``min_improvement_pct`` on >= 2 of {ic, sharpe, hit_rate} AND
         not regress on any by more than 2× that threshold.
      2. **Overfitting gate** (May 2 audit P1.13; ADR-021 P0c): DSR is
         gated when the candidate supplies ``sharpe`` + ``n_observations``
         + ``n_trials`` (must be >= 0.5), and PBO is gated when
         ``n_trials > 1`` (must be < 0.5). When
         ``require_overfitting_inputs`` is set, *missing or degenerate*
         DSR inputs **reject** the candidate (fail-closed) instead of
         skipping the sub-gate — closing the autopilot-equities loophole
         where a Sharpe-based promotion was certified without ever
         deflating the Sharpe. With the flag unset the gate stays
         backwards compatible (missing inputs skip the sub-gate).

    Both gates must pass for promotion. The reason string composes the
    outcome from both for audit-log readability.

    Args:
        prod_metrics: production model's metrics (ic/sharpe/hit_rate).
            May be None or missing keys — treated as no comparison.
        cand_metrics: candidate model's metrics (same shape, plus
            optional ``cpcv_fold_sharpes`` / ``pbo`` / ``n_observations``
            / ``n_trials`` for the overfitting gate).
        config: autopilot config — reads ``min_improvement_pct``.
        require_overfitting_inputs: when True, the overfitting gate
            fails closed if the DSR inputs are absent/degenerate. The
            retrain loop sets this for domains whose walk-forward emits
            DSR inputs (equities).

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

    # Canary gate: need at least 2 wins.
    if len(wins) < 2:
        if not deltas:
            reason = "REJECT: no overlapping canary metrics between production and candidate"
        else:
            reason = (
                f"REJECT: candidate only beats production by >={threshold * 100:.1f}% on "
                f"{len(wins)} of 3 canary metrics (need >=2)"
            )
        return PromotionDecision(promote=False, reason=reason, per_metric_deltas=deltas)

    # Overfitting gate (PBO + DSR). Fails closed on absent inputs when
    # require_overfitting_inputs is set; otherwise skips silently.
    from sibyl.autopilot.overfitting_gate import check_overfitting

    overfit_decision = check_overfitting(
        cand_metrics=cast("dict[str, object]", cand),
        require_dsr_inputs=require_overfitting_inputs,
    )
    if not overfit_decision.pass_:
        return PromotionDecision(
            promote=False,
            reason=f"REJECT (overfitting): {overfit_decision.reason}",
            per_metric_deltas=deltas,
        )

    wins_str = ", ".join(wins)
    canary_msg = (
        f"PROMOTE: candidate beats production by >={threshold * 100:.1f}% on "
        f"{wins_str} ({len(wins)}/{len(_CANARY_METRICS)} canary metrics)"
    )
    if overfit_decision.pbo is not None or overfit_decision.dsr is not None:
        canary_msg = f"{canary_msg}; overfit gate: {overfit_decision.reason}"
    return PromotionDecision(promote=True, reason=canary_msg, per_metric_deltas=deltas)


def decide(
    prod_metrics: dict[str, float | int | None] | None,
    cand_metrics: dict[str, float | int | None] | None,
    config: AutopilotConfig,
    *,
    require_overfitting_inputs: bool = False,
    live_confirmation: LiveConfirmation | None = None,
    live_gate_mode: str = "advisory",
) -> PromotionDecision:
    """Apply the promotion gate — the AND-gate (Layer 0 ∧ Layer 1), ADR-021 PR-C.

    * **Layer 0 (backtest)** — :func:`_decide_backtest`: candidate must beat
      production on >= 2 canary metrics without regressing, AND clear the
      DSR/PBO overfitting gate (fail-closed when ``require_overfitting_inputs``).
    * **Layer 1 (live-settled)** — an optional
      :class:`~sibyl.autopilot.live_confirmation.LiveConfirmation` (computed from
      the paired challenger-vs-frozen-incumbent settled-outcome series). When
      supplied it is ATTACHED to the returned decision (``live_confirmation``
      field) and combined with Layer 0:

      - ``live_gate_mode="advisory"`` (DEFAULT) — annotate only; the Layer-0
        outcome is UNCHANGED. This is the safety default: the live gate cannot
        wrongly promote (or block) while its thresholds calibrate on real data.
      - ``live_gate_mode="mandatory"`` — a hard AND: a Layer-0 promotion is
        BLOCKED unless Layer 1 passed. Layer 1 can only ever turn promote True →
        False, never the reverse. Flipping to ``mandatory`` is an OPERATOR
        decision after calibration.

    When ``live_confirmation is None`` the result is byte-identical to the
    pre-PR-C Layer-0 gate (full backwards compatibility).

    Args:
        prod_metrics / cand_metrics / config / require_overfitting_inputs:
            forwarded unchanged to :func:`_decide_backtest`.
        live_confirmation: the Layer-1 verdict, or None to skip Layer 1.
        live_gate_mode: ``"advisory"`` (annotate only) or ``"mandatory"`` (AND).

    Returns:
        PromotionDecision with the combined decision + attached live verdict.
    """
    base = _decide_backtest(
        prod_metrics,
        cand_metrics,
        config,
        require_overfitting_inputs=require_overfitting_inputs,
    )
    if live_confirmation is None:
        return base

    # Import here to keep promotion_gate import-light + avoid any import-order risk.
    from sibyl.autopilot.live_confirmation import live_gate_outcome

    base.live_confirmation = live_confirmation.to_dict()
    promote, annotation = live_gate_outcome(base.promote, live_confirmation, live_gate_mode)
    base.promote = promote
    if annotation:
        base.reason = f"{base.reason}; {annotation}"
    return base
