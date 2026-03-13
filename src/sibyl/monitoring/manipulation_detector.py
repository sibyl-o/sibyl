"""Prediction market manipulation detector.

Combines three independent signals to detect potential market
manipulation in prediction market order flow:

1. **Wash trade detection** — tracks round-trip volume (same
   participant buying then selling) as a fraction of total volume.
2. **Spoofing detection** — monitors cancel-to-submit ratio for
   orders that are placed and immediately withdrawn.
3. **Concentration detection** — computes HHI (Herfindahl-Hirschman
   Index) of participant volume to flag single-entity domination.

When 2+ signals fire simultaneously, a ``"critical"`` alert is raised;
a single signal produces ``"warning"``.  A minimum trade count gate
prevents false positives during low-activity periods.

Follows the same composite-signal pattern as
:class:`~sibyl.monitoring.flash_crash.FlashCrashDetector`.

Usage::

    detector = ManipulationDetector()
    detector.update_trade(price=55, quantity=10, side="yes", participant_id="A")
    detector.update_trade(price=55, quantity=10, side="no", participant_id="A")
    alert = detector.check()
    if alert and alert.severity == "critical":
        logger.warning("Manipulation detected: %s", alert.details)
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ManipulationConfig:
    """Configuration for manipulation detection thresholds.

    Attributes:
        wash_trade_window: Number of recent trades to check for
            self-trading (round-trip) patterns.
        wash_trade_threshold: Fraction of volume from round-trip pairs
            above which the wash-trade signal fires (0-1).
        spoof_cancel_ratio: Cancel-to-submit ratio that triggers the
            spoofing alert (0-1).
        spoof_window: Number of recent order events to track for
            spoofing analysis.
        concentration_threshold: HHI threshold above which the
            informed-flow concentration signal fires (0-1).
        min_trades: Minimum number of trades before any alert can fire.
    """

    wash_trade_window: int = 50
    wash_trade_threshold: float = 0.3
    spoof_cancel_ratio: float = 0.8
    spoof_window: int = 100
    concentration_threshold: float = 0.6
    min_trades: int = 20


@dataclass(frozen=True)
class ManipulationAlert:
    """Alert produced when manipulation signals are detected.

    Attributes:
        alert_type: Type of alert — "wash_trade", "spoofing",
            "concentration", or "composite" (2+ signals).
        severity: "warning" (1 signal) or "critical" (2+ signals).
        score: Composite score in [0, 1] — average of sub-scores.
        details: Sub-signal scores and metadata.
    """

    alert_type: str
    severity: str
    score: float
    details: dict[str, Any]


@dataclass
class _TradeRecord:
    """Internal record for a single trade."""

    price: int
    quantity: int
    side: str
    participant_id: str | None
    ts: float


@dataclass
class _OrderEvent:
    """Internal record for an order lifecycle event."""

    event_type: str  # "submit" | "cancel" | "fill"
    price: int
    quantity: int
    ts: float


class ManipulationDetector:
    """Composite manipulation detector for prediction market order flow.

    Maintains rolling windows of trades and order events to compute
    three independent manipulation signals.  Call :meth:`check` after
    feeding data to get the current alert (if any).

    Args:
        config: Detection thresholds.  Uses defaults if not provided.
    """

    def __init__(self, config: ManipulationConfig | None = None) -> None:
        self._config = config or ManipulationConfig()

        self._trades: deque[_TradeRecord] = deque(
            maxlen=self._config.wash_trade_window,
        )
        self._order_events: deque[_OrderEvent] = deque(
            maxlen=self._config.spoof_window,
        )
        self._total_trade_count: int = 0

    @property
    def config(self) -> ManipulationConfig:
        return self._config

    # -- Public API ----------------------------------------------------------

    def update_trade(
        self,
        price: int,
        quantity: int,
        side: str,
        participant_id: str | None = None,
        ts: float | None = None,
    ) -> None:
        """Record a trade.

        Args:
            price: Trade price in cents.
            quantity: Number of contracts.
            side: "yes" or "no".
            participant_id: Optional participant/account identifier.
            ts: Timestamp (monotonic seconds).  Defaults to now.
        """
        self._trades.append(
            _TradeRecord(
                price=price,
                quantity=quantity,
                side=side,
                participant_id=participant_id,
                ts=ts if ts is not None else time.monotonic(),
            )
        )
        self._total_trade_count += 1

    def update_order_event(
        self,
        event_type: str,
        price: int,
        quantity: int,
        ts: float | None = None,
    ) -> None:
        """Record an order lifecycle event.

        Args:
            event_type: "submit", "cancel", or "fill".
            price: Order price in cents.
            quantity: Order quantity.
            ts: Timestamp (monotonic seconds).  Defaults to now.
        """
        self._order_events.append(
            _OrderEvent(
                event_type=event_type,
                price=price,
                quantity=quantity,
                ts=ts if ts is not None else time.monotonic(),
            )
        )

    def check(self) -> ManipulationAlert | None:
        """Evaluate all sub-detectors and return an alert if warranted.

        Returns None if (a) below ``min_trades`` threshold or
        (b) no signals fire.
        """
        if self._total_trade_count < self._config.min_trades:
            return None

        wash = self._wash_trade_score()
        spoof = self._spoof_score()
        conc = self._concentration_score()

        signals: list[tuple[str, float]] = []
        if wash >= self._config.wash_trade_threshold:
            signals.append(("wash_trade", wash))
        if spoof >= self._config.spoof_cancel_ratio:
            signals.append(("spoofing", spoof))
        if conc >= self._config.concentration_threshold:
            signals.append(("concentration", conc))

        if not signals:
            return None

        details: dict[str, Any] = {
            "wash_trade_score": wash,
            "spoof_score": spoof,
            "concentration_score": conc,
            "signals_active": [name for name, _ in signals],
        }

        n_active = len(signals)
        if n_active >= 2:
            alert_type = "composite"
            severity = "critical"
        else:
            alert_type = signals[0][0]
            severity = "warning"

        # Composite score = mean of active sub-scores
        score = sum(s for _, s in signals) / n_active

        logger.log(
            logging.CRITICAL if severity == "critical" else logging.WARNING,
            "manipulation %s: %d/%d signals active (wash=%.2f spoof=%.2f conc=%.2f)",
            severity.upper(),
            n_active,
            3,
            wash,
            spoof,
            conc,
        )

        return ManipulationAlert(
            alert_type=alert_type,
            severity=severity,
            score=score,
            details=details,
        )

    # -- Sub-detectors -------------------------------------------------------

    def _wash_trade_score(self) -> float:
        """Fraction of volume from round-trip (self-trading) pairs.

        Looks for the same participant appearing on both sides within
        the trade window.  Returns 0 if no participant IDs are available.
        """
        if not self._trades:
            return 0.0

        # Group volume by participant × side
        participant_sides: dict[str, dict[str, int]] = {}
        total_volume = 0
        for t in self._trades:
            total_volume += t.quantity
            if t.participant_id is None:
                continue
            sides = participant_sides.setdefault(t.participant_id, {})
            sides[t.side] = sides.get(t.side, 0) + t.quantity

        if total_volume == 0:
            return 0.0

        # Round-trip volume = min(yes_vol, no_vol) per participant
        wash_volume = 0
        for sides in participant_sides.values():
            yes_vol = sides.get("yes", 0)
            no_vol = sides.get("no", 0)
            wash_volume += min(yes_vol, no_vol)

        return wash_volume / total_volume

    def _spoof_score(self) -> float:
        """Cancel-to-submit ratio from order events.

        Returns 0 if no order events have been recorded.
        """
        if not self._order_events:
            return 0.0

        submits = sum(1 for e in self._order_events if e.event_type == "submit")
        cancels = sum(1 for e in self._order_events if e.event_type == "cancel")

        if submits == 0:
            return 0.0
        return cancels / submits

    def _concentration_score(self) -> float:
        """HHI (Herfindahl-Hirschman Index) of participant volume.

        HHI = sum of squared market share fractions.  Ranges from
        1/N (perfectly distributed) to 1.0 (single participant).
        Returns 0 if no participant IDs are available.
        """
        if not self._trades:
            return 0.0

        volume_by_participant: dict[str, int] = {}
        total_volume = 0
        has_ids = False
        for t in self._trades:
            total_volume += t.quantity
            if t.participant_id is not None:
                has_ids = True
                volume_by_participant[t.participant_id] = (
                    volume_by_participant.get(t.participant_id, 0) + t.quantity
                )

        if not has_ids or total_volume == 0:
            return 0.0

        hhi = sum((v / total_volume) ** 2 for v in volume_by_participant.values())
        return hhi
