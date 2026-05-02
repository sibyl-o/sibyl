"""Equities-domain streaming residual subscriber (Phase 4c).

Wires the Phase 4a learner + Phase 4b gate into the SettlementBus
for the equities domain. One ``EquitiesStreamingSubscriber``
instance lives in whichever process owns the SettlementBus (today:
the live trader OR the dashboard if it's hosting the bus). The
subscriber:

1. Receives ``on_settlement(event)`` calls from SettlementBus.
2. Computes the residual target from event payload (``predicted_prob``
   vs realized outcome / pnl).
3. Hands (features, residual_target) to the learner.
4. On predict requests (a separate API on this class), returns
   ``alpha * learner.predict(features)`` IF gate.should_blend(), else
   0.0 — and records the (streaming, batch) pair into the gate so the
   abs-delta kill switch keeps measuring even when the gate is open.

What this module DOES:
- Translate SettlementEvent → (features, target) for the learner
- Maintain a single (learner, gate) pair for equities
- Expose ``residual_for(features, batch_pred)`` that the live trader
  can call to get the gated streaming contribution

What this module DOESN'T do:
- Subscribe itself to the bus (caller does
  ``bus.subscribe(EquitiesStreamingSubscriber.singleton())``).
  Subscription is a deploy-time decision so we don't accidentally
  fire two learners against the same event stream.
- Define alpha — caller passes it via constructor (default 0.05 is
  conservative but real).

Per Phase 4 design review: alpha 0.05 means a streaming residual
worth 0.10 (in v7's ranking-score scale) shifts the blended prediction
by 0.005 — small but measurable. Alpha can grow once the operator
has 4 weeks of guardrail-clean operation.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sibyl.learning.online_learners import (
    DEFAULT_MINI_BATCH_N,
    RiverPassiveAggressiveLearner,
    StreamingResidualLearner,
)
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.learning.streaming_blend import StreamingBlendGate

logger = logging.getLogger(__name__)


# Conservative Phase 4 default. Operator can bump in config when 4
# weeks of guardrail-clean operation justifies more aggression.
DEFAULT_ALPHA = 0.05


@dataclass
class _EquitiesEventTranslation:
    """Pure helper: SettlementEvent → (features, residual_target).

    Kept as a separate dataclass so unit tests can verify the math
    without instantiating a learner / gate / bus.
    """

    features: dict[str, float]
    target: float


def translate_event(
    event: SettlementEvent,
    *,
    extra_features: dict[str, float] | None = None,
) -> _EquitiesEventTranslation | None:
    """Pure transformer SettlementEvent → learner inputs.

    Residual target = realized_outcome - predicted_prob:
      - outcome True, predicted 0.6 → target = +0.4 (under-predicted up)
      - outcome False, predicted 0.6 → target = -0.6 (over-predicted up)

    Caveat for LambdaRank-based equities (v7): the production model is
    a cross-sectional ranker — its ``predicted_prob`` field is a
    rank-derived score in [0, 1], not a calibrated probability. The
    residual computed here is a "best-effort" target. The Phase 5
    wiring step (live trader integration) may override with a more
    accurate residual derived from the per-name forward return vs the
    rank-implied expected return — but the abstraction layer is the
    same.

    For non-LambdaRank domains (crypto with BetaCalibrator, sports
    with XGBoost-binary), ``predicted_prob`` IS a calibrated
    probability and the residual is meaningful as-is.

    Returns None when the event is unusable (wrong domain, missing
    fields). Caller never propagates None to the learner.
    """
    if event.domain != "equities":
        return None
    try:
        predicted = float(event.predicted_prob)
    except (TypeError, ValueError):
        return None
    outcome_int = 1.0 if bool(event.outcome) else 0.0
    target = outcome_int - predicted

    # Minimal feature set: predicted_prob (so the residual learner
    # learns "when v7 predicts X, the typical surprise is Y") plus
    # any caller-provided extras (e.g. recency, realized_pnl bucket).
    features: dict[str, float] = {"predicted_prob": predicted}
    if extra_features:
        for k, v in extra_features.items():
            try:
                features[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    return _EquitiesEventTranslation(features=features, target=target)


class EquitiesStreamingSubscriber:
    """Settlement-bus subscriber that drives the equities residual loop.

    Wraps a (learner, gate) pair. The lifecycle:
      - bus.subscribe(subscriber)  ← in deploy code
      - bus.publish(event)         ← from the live trader
      - subscriber.on_settlement(event) is called automatically
      - learner buffers + flushes mini-batches at N=5
      - On predict: live trader calls subscriber.residual_for(features,
        batch_pred), gets a gated streaming contribution

    Implements the SettlementSubscriber protocol (just on_settlement).
    """

    def __init__(
        self,
        *,
        alpha: float = DEFAULT_ALPHA,
        learner: StreamingResidualLearner | None = None,
        gate: StreamingBlendGate | None = None,
    ) -> None:
        self.alpha = float(alpha)
        self._learner = learner or RiverPassiveAggressiveLearner(
            domain="equities", mini_batch_n=DEFAULT_MINI_BATCH_N
        )
        self._gate = gate or StreamingBlendGate(domain="equities")

    # ── SettlementSubscriber implementation ────────────────────────────

    def on_settlement(self, event: SettlementEvent) -> None:
        """Bus delivery callback. Best-effort; never raises."""
        try:
            translation = translate_event(event)
            if translation is None:
                return
            self._learner.observe(translation.features, translation.target)
        except Exception:  # noqa: BLE001 — never propagate to bus
            logger.warning(
                "equities_streaming: on_settlement failed for %s",
                getattr(event, "contract_id", "?"),
                exc_info=True,
            )

    # ── live trader API ────────────────────────────────────────────────

    def residual_for(
        self,
        features: dict[str, float],
        batch_pred: float,
    ) -> float:
        """Return the gated streaming contribution to add to batch_pred.

        Always records the (streaming, batch) pair so the gate's kill
        switch keeps observing even when blending is suppressed (warmup
        not done, gate paused). This matters: the kill switch needs to
        see disagreement BEFORE it's allowed to pause, so we have to
        keep computing it whether or not we use it.

        Returns 0.0 if the gate says don't blend.
        """
        try:
            streaming_pred = self._learner.predict(features)
            blended_streaming = self.alpha * streaming_pred
        except Exception:  # noqa: BLE001 — never break the live trader
            logger.debug(
                "equities_streaming: predict failed; suppressing blend",
                exc_info=True,
            )
            return 0.0

        # Record disagreement for the kill switch (gates check abs delta).
        # Use the post-alpha value as 'streaming' so the threshold is in
        # the SAME UNITS as batch_pred — operators can reason about it.
        try:
            self._gate.record(blended_streaming, batch_pred)
        except Exception:  # noqa: BLE001
            logger.debug("equities_streaming: gate.record failed", exc_info=True)

        if not self._gate.should_blend():
            self._gate.note_skipped()
            return 0.0
        self._gate.note_blended()
        return blended_streaming

    # ── observability ──────────────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        """Snapshot for the dashboard / debugging.

        Returns counters from learner + gate. Stable schema — the
        dashboard (Phase 5) will key on these field names.
        """
        return {
            "domain": "equities",
            "alpha": self.alpha,
            "samples_seen": self._learner.stats.samples_seen,
            "flushes": self._learner.stats.flushes,
            "last_target": self._learner.stats.last_target,
            "last_pred": self._learner.stats.last_pred,
            "gate_paused": self._gate.state.paused,
            "gate_paused_reason": self._gate.state.paused_reason,
            "gate_samples_seen": self._gate.state.samples_seen,
            "gate_total_blends": self._gate.state.total_blends,
            "gate_total_skipped": self._gate.state.total_skipped,
            "gate_last_delta": self._gate.state.last_delta,
        }


__all__ = [
    "DEFAULT_ALPHA",
    "EquitiesStreamingSubscriber",
    "translate_event",
]
