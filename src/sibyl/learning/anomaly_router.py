"""Pure-function router: anomaly event → research_queue ticket spec.

Decision logic only — no PG, no I/O, no global state. Lets the
subscriber wrap I/O concerns (dedup window, rate limit, audit trail)
without coupling threshold logic to infrastructure.

Five event types currently routed (see :func:`route_anomaly`):

| event_type        | trigger                                              | ticket kind |
|-------------------|------------------------------------------------------|-------------|
| ``settlement``    | ``realized_pnl_cents < -SETTLEMENT_LOSS_THRESHOLD``  | EXPLAIN     |
| ``drift_detected``| ``psi > DRIFT_PSI_THRESHOLD`` OR ``drift_confirmed`` | HYPOTHESIS  |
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

# Drift: PSI > 0.3 is the conventional "significant drift" line
# (PSI < 0.1 = no drift; 0.1-0.25 = slight; > 0.25 = significant).
DRIFT_PSI_THRESHOLD = 0.3

# W7.2: "slight" drift band (0.1 < PSI <= 0.3). Below the ticket threshold
# but above pure noise. The subscriber writes a lessons row (severity="low")
# so dashboards can track sub-ticket drift trends, without paging operator
# with a HYPOTHESIS ticket per slight wobble.
DRIFT_PSI_LOW_THRESHOLD = 0.1

# Alpha decay: rolling 30d IC has fallen by more than this from baseline.
ALPHA_DECAY_IC_DELTA_THRESHOLD = 0.05

# Regime change: HMM/detector confidence in the new state.
REGIME_CHANGE_CONFIDENCE_THRESHOLD = 0.7

# Continuous-PnL (mark-to-market) drawdown: a single-day MTM loss worse than
# this on ONE futures instrument → HYPOTHESIS. DELIBERATELY separate from
# SETTLEMENT_LOSS_THRESHOLD_CENTS (WS-FLY / ADR-015): continuous strategies have
# no binary outcome, a daily futures mark is a different scale, and the right
# response is tuning/discovery (HYPOTHESIS), not a model-miss to EXPLAIN.
# $50/day on a ~$100k paper book; tune from telemetry once the channel runs.
MTM_DRAWDOWN_THRESHOLD_CENTS = 5000

# Subscriber rate limit (used by the subscriber, lifted here so tests
# can read the same constant).
DEFAULT_DAILY_CAP = 50


# ── output type ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class RouteDecision:
    """The router's verdict for one anomaly event.

    ``dedup_key`` is the subscriber's per-day uniqueness key — same key
    fired twice within the same UTC day enqueues only one ticket.

    ``severity`` controls subscriber behavior: "high" enqueues a research-queue
    ticket (the default; matches pre-W7.2 behavior); "low" writes a lessons
    row only — for dashboards / trend tracking — without paging operator.
    """

    kind: str  # AUDIT | HYPOTHESIS | EXPLAIN
    payload: dict[str, Any]
    dedup_key: str
    severity: str = "high"  # "high" → ticket; "low" → lessons row only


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
    # MEDIUM-3 (2026-05-30): a side-less settlement can't be meaningfully
    # explained (the model's directional call is unknown), and routing one
    # was the engine of the 22-tickets/hour EXPLAIN cascade. Opt out here so
    # the event still reaches counting subscribers (PerModelTracker,
    # ValidatorOutcomeRecorder) without spawning a noise ticket. Absent field
    # ⇒ True (legacy/side-known events route as before).
    if payload.get("side_known", True) is False:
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


def drift_route(payload: dict[str, Any], *, now: datetime | None = None) -> RouteDecision | None:
    """Drift router — two REAL-signal paths, neither fabricates a magnitude.

    **(1) Genuine numeric ``psi``** (a real population-stability producer, e.g.
    ``monitoring.psi_monitor.FeaturePSIMonitor``): W7.2 two-band severity —
      * ``psi <= DRIFT_PSI_LOW_THRESHOLD`` (0.1)        → None (noise floor)
      * ``DRIFT_PSI_LOW_THRESHOLD < psi <= 0.3``        → severity="low"  (lessons-only)
      * ``psi > DRIFT_PSI_THRESHOLD``                   → severity="high" (HYPOTHESIS ticket)

    **(2) ``drift_confirmed is True`` with no numeric ``psi``** (ADR-021 P0-F):
    the ADWIN calibration-drift detector and the online feature-retirement
    selector hold no reference/current value distributions, so they CANNOT
    compute a PSI. What they DO produce is a statistically-confirmed change —
    ADWIN's Hoeffding-bounded rising edge, or a multi-criteria feature
    retirement. That confirmation IS the real signal. We route it to a
    HYPOTHESIS ticket (severity="high") and carry the detector's real measured
    magnitude (``adwin_mean_error`` / ``mean_importance``) for observability.
    ``psi`` stays ``None`` — never the fabricated ``0.31`` this path replaced
    (PR #1112). The router's "high" is a ROUTING decision (ticket-worthy), not
    a claimed drift magnitude; the detector never asserts a magnitude it
    didn't measure.

    A non-drift event — no numeric ``psi`` and ``drift_confirmed`` absent or
    not ``True`` — returns ``None`` (no ticket).
    """
    domain = str(payload.get("domain") or "")
    feature = str(payload.get("feature") or "")
    if not domain or not feature:
        return None

    # Path 1: a genuine PSI was measured upstream. ``bool`` is an ``int``
    # subclass, so guard against a stray ``psi=True`` masquerading as 1.0.
    psi = payload.get("psi")
    if isinstance(psi, int | float) and not isinstance(psi, bool):
        if psi <= DRIFT_PSI_LOW_THRESHOLD:
            return None
        severity = "high" if psi > DRIFT_PSI_THRESHOLD else "low"
        return RouteDecision(
            kind="HYPOTHESIS",
            payload={
                "origin": "feature_drift",
                "domain": domain,
                "feature": feature,
                "psi": float(psi),
                "model": payload.get("model"),
                "severity": severity,
            },
            dedup_key=f"drift:{domain}:{feature}:{_utc_date(now)}",
            severity=severity,
        )

    # Path 2: no PSI, but an upstream detector confirmed real drift. Only a
    # genuine confirmation sets this True (ADWIN rising edge / completed
    # retirement); absent/False ⇒ no ticket. psi stays None — never fabricated.
    if payload.get("drift_confirmed") is True:
        return RouteDecision(
            kind="HYPOTHESIS",
            payload={
                "origin": "feature_drift",
                "domain": domain,
                "feature": feature,
                "psi": None,  # honest: no PSI measurable at the ADWIN/retirement source
                "drift_confirmed": True,
                "adwin_mean_error": payload.get("adwin_mean_error"),
                "mean_importance": payload.get("mean_importance"),
                "model": payload.get("model"),
                "severity": "high",
            },
            dedup_key=f"drift:{domain}:{feature}:{_utc_date(now)}",
            severity="high",
        )

    return None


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


def mtm_drawdown_route(
    payload: dict[str, Any], *, now: datetime | None = None
) -> RouteDecision | None:
    """Continuous-PnL daily mark-to-market loss → HYPOTHESIS (WS-FLY, ADR-015).

    A single-day MTM loss worse than ``MTM_DRAWDOWN_THRESHOLD_CENTS`` on one
    instrument. Keyed on ``instrument_id`` (a multi-leg portfolio carries one
    cumulative_pnl per instrument, so dedup must not conflate ES with NQ).
    Routes to HYPOTHESIS (discovery/tuning), not EXPLAIN: a continuous strategy
    has no per-event directional call to explain. Sign-aware — only a *loss*
    (negative ``daily_pnl_cents``) trips; a gain is never an anomaly.
    """
    daily = payload.get("daily_pnl_cents")
    if not isinstance(daily, int | float):
        return None
    if daily >= -MTM_DRAWDOWN_THRESHOLD_CENTS:
        return None
    instrument_id = str(payload.get("instrument_id") or payload.get("contract_id") or "")
    if not instrument_id:
        return None
    return RouteDecision(
        kind="HYPOTHESIS",
        payload={
            "origin": "mtm_drawdown",
            "instrument_id": instrument_id,
            "contract_id": payload.get("contract_id"),
            "daily_loss_cents": int(-daily),
            "cumulative_pnl_cents": payload.get("cumulative_pnl_cents"),
            "quantity": payload.get("quantity"),
            "venue": payload.get("venue"),
        },
        dedup_key=f"mtm_drawdown:{instrument_id}:{_utc_date(now)}",
    )


# ── dispatcher ───────────────────────────────────────────────────────


_HANDLERS = {
    "settlement": settlement_route,
    "drift_detected": drift_route,
    "flash_crash": flash_crash_route,
    "alpha_decay": alpha_decay_route,
    "regime_change": regime_change_route,
    # WS-FLY continuous-PnL channel (separate threshold + dedup namespace).
    "mtm_drawdown": mtm_drawdown_route,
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
