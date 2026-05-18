"""Regime-transition publisher — emits ``regime_change`` events on state diffs.

Regime detectors (``HMMRegimeDetector``, ``CorrelationRegimeDetector``,
``VolPercentileRegime``, ``CreditRegimeDetector``, ``MacroRegimeDetector``)
are stateless across calls — each ``predict()`` returns the current regime
without comparing to the previous one. This module provides the missing
piece: a stateful holder that tracks the last observed regime per
(domain, dimension) and dispatches a ``regime_change`` anomaly event
through the module-level ``AnomalyToTicketSubscriber`` when a transition
is observed with sufficient confidence.

The router (``anomaly_router.regime_change_route``) requires:

* ``domain`` non-empty
* ``from_state`` and ``to_state`` non-empty AND not equal
* ``confidence > REGIME_CHANGE_CONFIDENCE_THRESHOLD`` (0.7)

This publisher enforces the same checks before dispatching, so a missed
constraint is a publisher bug, not a router silent-drop.

Usage::

    from sibyl.learning.regime_transition_publisher import (
        get_publisher,
    )

    pub = get_publisher()
    pub.observe(
        domain="crypto",
        dimension="hmm",
        new_state="bull",
        confidence=0.85,
    )
    # If "crypto:hmm" was previously "bear", dispatches a regime_change
    # event with from_state="bear", to_state="bull", confidence=0.85.
    # First observation per (domain, dimension) seeds state without
    # publishing.

State is persisted to ``data/regime_transition_state.json`` so a process
restart doesn't reset every dimension to "no prior" (which would
suppress legitimate transitions across the restart boundary).
"""

from __future__ import annotations

import json
import logging
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Mirror anomaly_router.REGIME_CHANGE_CONFIDENCE_THRESHOLD; we duplicate
# rather than import so the publisher can reject pre-dispatch (saves a
# subscriber call + dedup-window slot for events the router would drop).
DEFAULT_CONFIDENCE_THRESHOLD = 0.7

DEFAULT_STATE_PATH = "data/regime_transition_state.json"


@dataclass(frozen=True)
class _PriorState:
    """Last observed state for one (domain, dimension) key."""

    state: str
    confidence: float
    observed_at: str  # ISO-8601 UTC


class RegimeTransitionPublisher:
    """Stateful regime-transition detector + anomaly publisher.

    ``observe(domain, dimension, new_state, confidence)`` is the only
    public entry point. Returns the ticket_id on dispatch; None on
    seeded-first-observation, suppressed-low-confidence,
    same-as-prior, or missing-subscriber.
    """

    def __init__(
        self,
        *,
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        state_path: str | None = None,
    ) -> None:
        if not 0.0 <= confidence_threshold <= 1.0:
            raise ValueError(f"confidence_threshold must be in [0,1], got {confidence_threshold}")
        self._confidence_threshold = confidence_threshold
        self._state_path = state_path or DEFAULT_STATE_PATH
        # key = "domain:dimension"
        self._prior: dict[str, _PriorState] = {}
        self._load_state()

    # ── Public API ────────────────────────────────────────────────────

    def observe(
        self,
        *,
        domain: str,
        dimension: str,
        new_state: str,
        confidence: float,
    ) -> int | None:
        """Record an observation; dispatch on transition.

        Returns the ticket_id on dispatch, None otherwise. Reasons for
        None: first observation seeded, low confidence, same as prior,
        or missing AnomalyToTicketSubscriber singleton.
        """
        if not domain:
            return None  # router would drop
        if not dimension:
            return None
        if not new_state:
            return None
        if not 0.0 <= confidence <= 1.0:
            return None  # malformed — caller bug

        key = f"{domain}:{dimension}"
        now_iso = datetime.now(UTC).isoformat()
        prior = self._prior.get(key)

        if prior is None:
            # First observation — seed without publishing. The very first
            # call after a fresh deploy can't tell if a transition just
            # happened or this is the steady state.
            self._prior[key] = _PriorState(
                state=new_state, confidence=confidence, observed_at=now_iso
            )
            self._save_state()
            return None

        if prior.state == new_state:
            # Steady state — refresh confidence/observed_at, no publish
            self._prior[key] = _PriorState(
                state=new_state, confidence=confidence, observed_at=now_iso
            )
            self._save_state()
            return None

        if confidence < self._confidence_threshold:
            # Transition observed but low confidence — don't update prior
            # (so a high-confidence revert can still fire later). Don't
            # publish. This matches the router's threshold semantics.
            return None

        ticket_id = self._publish(
            domain=domain,
            dimension=dimension,
            from_state=prior.state,
            to_state=new_state,
            confidence=confidence,
        )

        # Update prior on dispatch attempt regardless of subscriber
        # availability — a missing subscriber shouldn't cause us to
        # repeatedly publish the same transition on every call.
        self._prior[key] = _PriorState(state=new_state, confidence=confidence, observed_at=now_iso)
        self._save_state()
        return ticket_id

    def prior(self, *, domain: str, dimension: str) -> _PriorState | None:
        """Return the last observed state for (domain, dimension), or None."""
        return self._prior.get(f"{domain}:{dimension}")

    # ── Internal ──────────────────────────────────────────────────────

    def _publish(
        self,
        *,
        domain: str,
        dimension: str,
        from_state: str,
        to_state: str,
        confidence: float,
    ) -> int | None:
        try:
            from sibyl.learning.anomaly_to_ticket import get_subscriber
        except Exception:
            return None
        subscriber = get_subscriber()
        if subscriber is None:
            return None
        payload = {
            "domain": domain,
            "from_state": from_state,
            "to_state": to_state,
            "confidence": float(confidence),
            "dimension": dimension,
            "origin": "regime_transition",
        }
        try:
            ticket_id = subscriber.handle("regime_change", payload)
        except Exception:
            logger.debug("regime_change publish failed", exc_info=True)
            ticket_id = None

        # W3 (2026-05-18): mirror to PgEventBus so cross-process replayers
        # and the sibyl_events audit trail see regime transitions, not
        # just the in-process subscriber. Best-effort.
        try:
            from sibyl.learning.pg_event_bus import get_pg_event_bus

            bus = get_pg_event_bus()
            if bus is not None:
                bus.publish_anomaly(
                    anomaly_type="regime_change",
                    payload=payload,
                    domain=domain,
                )
        except Exception:
            logger.debug("pg event bus regime publish failed", exc_info=True)

        return ticket_id

    # ── Persistence ───────────────────────────────────────────────────

    def _load_state(self) -> None:
        """Best-effort load of prior state. Bad JSON → fresh start."""
        p = Path(self._state_path)
        if not p.is_file():
            return
        try:
            data = json.loads(p.read_text())
        except Exception:
            logger.warning("regime_transition state load failed (corrupt JSON?); fresh start")
            return
        try:
            for key, raw in (data.get("prior") or {}).items():
                self._prior[key] = _PriorState(
                    state=str(raw["state"]),
                    confidence=float(raw["confidence"]),
                    observed_at=str(raw["observed_at"]),
                )
        except Exception:
            logger.warning("regime_transition state parse failed; fresh start")
            self._prior = {}

    def _save_state(self) -> None:
        """Atomic-rename write — never raise into the caller's path."""
        p = Path(self._state_path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "prior": {
                    k: {
                        "state": v.state,
                        "confidence": v.confidence,
                        "observed_at": v.observed_at,
                    }
                    for k, v in self._prior.items()
                }
            }
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=str(p.parent),
                prefix=".tmp.",
                suffix=".json",
                delete=False,
            ) as tmp:
                json.dump(payload, tmp)
                tmp_path = tmp.name
            Path(tmp_path).replace(p)
        except Exception:
            logger.debug("regime_transition state save failed", exc_info=True)


# ── Module singleton ──────────────────────────────────────────────────

_PUBLISHER: RegimeTransitionPublisher | None = None


def get_publisher() -> RegimeTransitionPublisher:
    """Return the module singleton, creating it lazily."""
    global _PUBLISHER  # noqa: PLW0603
    if _PUBLISHER is None:
        _PUBLISHER = RegimeTransitionPublisher()
    return _PUBLISHER


def set_publisher(p: RegimeTransitionPublisher | None) -> None:
    """Test/integration override for the singleton."""
    global _PUBLISHER  # noqa: PLW0603
    _PUBLISHER = p


def reset_publisher() -> None:
    """Drop the singleton (test-only)."""
    global _PUBLISHER  # noqa: PLW0603
    _PUBLISHER = None
