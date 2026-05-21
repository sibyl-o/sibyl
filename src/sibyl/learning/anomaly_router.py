"""Pure-function router: anomaly event → research_queue ticket spec.

Decision logic only — no PG, no I/O, no global state. Lets the
subscriber wrap I/O concerns (dedup window, rate limit, audit trail)
without coupling threshold logic to infrastructure.

Five event types currently routed (see :func:`route_anomaly`):

| event_type        | trigger                                              | ticket kind |
|-------------------|------------------------------------------------------|-------------|
| ``settlement``    | ``realized_pnl_cents < -SETTLEMENT_LOSS_THRESHOLD``  | EXPLAIN     |
| ``drift_detected``| ``psi > DRIFT_PSI_THRESHOLD``                        | HYPOTHESIS  |
| ``flash_crash``   | composite trip (any payload accepted)                | AUDIT       |
| ``alpha_decay``   | ``ic_delta < -ALPHA_DECAY_IC_DELTA_THRESHOLD``       | HYPOTHESIS  |
| ``regime_change`` | ``confidence > REGIME_CHANGE_CONFIDENCE_THRESHOLD``  | EXPLAIN     |

Thresholds are module-level constants for now; if production telemetry
shows we need per-domain tuning we'll lift them into ``configs/chatops.toml``.

Dedup-key convention: ``"<event_type>:<entity>:<utc_date>"`` — same
anomaly on the same entity within a UTC day enqueues at most one ticket.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# ── thresholds ───────────────────────────────────────────────────────

# Settlement: loss strictly greater than this triggers EXPLAIN. Cents.
# $10 loss is the minimum that's worth a Claude turn to investigate;
# anything smaller is just noise. Rolling-σ thresholding is a follow-up
# once we see how many tickets the fixed gate produces.
SETTLEMENT_LOSS_THRESHOLD_CENTS = 1000

# Drift PSI bands (W7.2, audit 2026-05-21):
#
#   < 0.10   no drift     → no ticket
#   0.10-0.20  LOW band   → priority=2, ticket auto-routed for visibility
#   0.20-0.30  MEDIUM     → priority=4
#   > 0.30   HIGH         → priority=7, treated as significant drift
#
# Pre-W7.2: only PSI > 0.30 produced a ticket; LOW + MEDIUM bands were
# silently dropped, so the operator had no visibility into early-warning
# drift. The expanded routing creates tickets across all bands but
# scales the queue priority so HIGH-severity items still pre-empt LOW.
# This is "auto-route LOW without operator gate" via the existing
# priority mechanism — no new approval flow needed; lower priorities
# simply queue behind higher ones and get worked when the high-priority
# backlog is clear.
DRIFT_PSI_THRESHOLD = 0.10        # Floor below which no ticket fires.
DRIFT_PSI_MEDIUM_BAND = 0.20      # LOW → MEDIUM transition.
DRIFT_PSI_HIGH_BAND = 0.30        # MEDIUM → HIGH transition.
DRIFT_PRIORITY_LOW = 2
DRIFT_PRIORITY_MEDIUM = 4
DRIFT_PRIORITY_HIGH = 7

# Alpha decay: rolling 30d IC has fallen by more than this from baseline.
ALPHA_DECAY_IC_DELTA_THRESHOLD = 0.05

# Regime change: HMM/detector confidence in the new state.
REGIME_CHANGE_CONFIDENCE_THRESHOLD = 0.7

# Subscriber rate limit (used by the subscriber, lifted here so tests
# can read the same constant).
DEFAULT_DAILY_CAP = 50


# ── output type ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class RouteDecision:
    """The router's verdict for one anomaly event.

    ``dedup_key`` is the subscriber's per-day uniqueness key — same key
    fired twice within the same UTC day enqueues only one ticket.
    """

    kind: str  # AUDIT | HYPOTHESIS | EXPLAIN
    payload: dict[str, Any]
    dedup_key: str


# ── per-event routers ────────────────────────────────────────────────


def _utc_date(now: datetime | None = None) -> str:
    """UTC YYYY-MM-DD string. Injectable for tests."""
    return (now or datetime.now(UTC)).strftime("%Y-%m-%d")


def settlement_route(
    payload: dict[str, Any], *, now: datetime | None = None
) -> RouteDecision | None:
    """Loss > threshold → EXPLAIN ticket scoped to the contract."""
    realized_pnl_cents = payload.get("realized_pnl_cents")
    if not isinstance(realized_pnl_cents, int | float):
        return None
    if realized_pnl_cents >= -SETTLEMENT_LOSS_THRESHOLD_CENTS:
        return None
    contract_id = str(payload.get("contract_id") or "")
    if not contract_id:
        return None
    return RouteDecision(
        kind="EXPLAIN",
        payload={
            "origin": "settlement_loss",
            "contract_id": contract_id,
            "predicted_prob": payload.get("predicted_prob"),
            "outcome": payload.get("outcome"),
            "loss_cents": int(-realized_pnl_cents),
            "side": payload.get("side"),
            "domain": payload.get("domain"),
            "settled_at": payload.get("settled_at"),
        },
        dedup_key=f"settlement_loss:{contract_id}:{_utc_date(now)}",
    )


def _drift_band(psi: float) -> tuple[str, int]:
    """Bucket a PSI value into (severity_label, queue_priority).

    Bands (W7.2): LOW=[0.10,0.20), MEDIUM=[0.20,0.30), HIGH=[0.30,∞).
    Below 0.10 is no-drift territory; the caller filters that case out
    before getting here. The labels flow into the ticket payload so
    downstream consumers (claude routines, dashboard, lessons synthesis)
    can route differently per severity without re-deriving from psi.
    """
    if psi >= DRIFT_PSI_HIGH_BAND:
        return ("high", DRIFT_PRIORITY_HIGH)
    if psi >= DRIFT_PSI_MEDIUM_BAND:
        return ("medium", DRIFT_PRIORITY_MEDIUM)
    return ("low", DRIFT_PRIORITY_LOW)


def drift_route(payload: dict[str, Any], *, now: datetime | None = None) -> RouteDecision | None:
    """PSI ≥ 0.10 on a feature → HYPOTHESIS ticket scoped to (domain, feature).

    Audit 2026-05-21 W7.2: pre-fix only ``psi > 0.30`` produced tickets,
    so LOW (0.10-0.20) and MEDIUM (0.20-0.30) drift were silently
    dropped. Now all three bands route, with queue priority scaled so
    HIGH still pre-empts LOW — auto-routing without an operator gate is
    achieved via the existing ResearchQueue priority mechanism (low-
    priority tickets queue behind high-priority ones and get worked
    when the high-priority backlog clears, instead of requiring
    explicit approval).
    """
    psi = payload.get("psi")
    if not isinstance(psi, int | float):
        return None
    if psi < DRIFT_PSI_THRESHOLD:
        return None
    domain = str(payload.get("domain") or "")
    feature = str(payload.get("feature") or "")
    if not domain or not feature:
        return None
    severity, priority = _drift_band(float(psi))
    return RouteDecision(
        kind="HYPOTHESIS",
        payload={
            "origin": "feature_drift",
            "domain": domain,
            "feature": feature,
            "psi": float(psi),
            "model": payload.get("model"),
            "severity": severity,
            "priority": priority,
        },
        dedup_key=f"drift:{domain}:{feature}:{_utc_date(now)}",
    )


def flash_crash_route(
    payload: dict[str, Any], *, now: datetime | None = None
) -> RouteDecision | None:
    """Any flash-crash trip → AUDIT ticket. No threshold; the detector
    already gates on its composite (CUSUM + VPIN + spread)."""
    layer_scores = payload.get("layer_scores") or {}
    if not isinstance(layer_scores, dict):
        layer_scores = {}
    domain = str(payload.get("domain") or "global")
    return RouteDecision(
        kind="AUDIT",
        payload={
            "origin": "flash_crash",
            "domain": domain,
            "tripped_at": payload.get("tripped_at"),
            "layer_scores": layer_scores,
        },
        dedup_key=f"flash_crash:{domain}:{_utc_date(now)}",
    )


def alpha_decay_route(
    payload: dict[str, Any], *, now: datetime | None = None
) -> RouteDecision | None:
    """Rolling 30d IC has fallen by more than the threshold → HYPOTHESIS."""
    ic_delta = payload.get("ic_delta")
    if not isinstance(ic_delta, int | float):
        return None
    if ic_delta >= -ALPHA_DECAY_IC_DELTA_THRESHOLD:
        return None
    domain = str(payload.get("domain") or "")
    model = str(payload.get("model") or "")
    if not domain or not model:
        return None
    return RouteDecision(
        kind="HYPOTHESIS",
        payload={
            "origin": "alpha_decay",
            "domain": domain,
            "model": model,
            "ic_delta": float(ic_delta),
            "current_ic": payload.get("current_ic"),
            "baseline_ic": payload.get("baseline_ic"),
        },
        dedup_key=f"alpha_decay:{domain}:{model}:{_utc_date(now)}",
    )


def regime_change_route(
    payload: dict[str, Any], *, now: datetime | None = None
) -> RouteDecision | None:
    """HMM regime transition w/ confidence > threshold → EXPLAIN ticket."""
    confidence = payload.get("confidence")
    if not isinstance(confidence, int | float):
        return None
    if confidence < REGIME_CHANGE_CONFIDENCE_THRESHOLD:
        return None
    domain = str(payload.get("domain") or "")
    from_state = str(payload.get("from_state") or "")
    to_state = str(payload.get("to_state") or "")
    if not domain or not from_state or not to_state or from_state == to_state:
        return None
    return RouteDecision(
        kind="EXPLAIN",
        payload={
            "origin": "regime_change",
            "domain": domain,
            "from_state": from_state,
            "to_state": to_state,
            "confidence": float(confidence),
        },
        dedup_key=f"regime_change:{domain}:{from_state}->{to_state}:{_utc_date(now)}",
    )


# ── dispatcher ───────────────────────────────────────────────────────


_HANDLERS = {
    "settlement": settlement_route,
    "drift_detected": drift_route,
    "flash_crash": flash_crash_route,
    "alpha_decay": alpha_decay_route,
    "regime_change": regime_change_route,
}


def route_anomaly(
    event_type: str,
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
) -> RouteDecision | None:
    """Dispatch on event_type. Unknown types return None (no-op)."""
    handler = _HANDLERS.get(event_type)
    if handler is None:
        return None
    return handler(payload, now=now)


# Public for the subscriber — keeps the dispatch table in one place.
SUPPORTED_EVENT_TYPES = frozenset(_HANDLERS.keys())
