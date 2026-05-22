"""Flash crash detector — multi-signal crash detection for KillSwitch enhancement.

Combines three independent microstructure signals to detect flash-crash
conditions in prediction market prices:

1. **CUSUM structural break** (threshold=8.0, stricter than the trading
   CUSUM's 5.0) — detects sudden mean shifts in price.
2. **VPIN toxicity** — elevated informed trading probability from order flow
   imbalance.
3. **Spread blow-out** — bid-ask spread exceeding N x rolling baseline.

When 2+ signals fire simultaneously (CRITICAL level), the detector triggers
the KillSwitch via ``manual_trigger("flash_crash")``.  A single active signal
raises a WARNING.  After a CRITICAL event, the detector enters a cooldown
period during which ``in_cooldown()`` returns True, keeping the kill switch
engaged until conditions stabilise.

Integration: this is a KillSwitch *enhancement*, not a new risk layer.
The RiskManager checks flash crash status immediately after the Layer 1
kill-switch check in ``check_signal()``.

Usage::

    detector = FlashCrashDetector(
        config=FlashCrashConfig(cusum_threshold=8.0),
        vpin_estimator=vpin,
    )
    for price in price_stream:
        status = detector.update_price(price)
        if status.level == FlashCrashLevel.CRITICAL:
            kill_switch.manual_trigger("flash_crash")
"""

from __future__ import annotations

import enum
import logging
import time
from collections import deque
from dataclasses import dataclass

from sibyl.monitoring.cusum_detector import CUSUMConfig, CUSUMDetector

logger = logging.getLogger(__name__)


@dataclass
class FlashCrashConfig:
    """Configuration for the flash crash detector.

    Attributes:
        cusum_threshold: CUSUM threshold for structural break detection.
            Higher than the trading CUSUM (8.0 vs 5.0) to avoid false positives.
        cusum_drift: CUSUM drift allowance.
        vpin_threshold: VPIN level above which the toxicity signal fires.
        spread_multiplier: Spread must exceed baseline * this factor to trigger.
        cooldown_seconds: How long after a CRITICAL event before allowing new trades.
        spread_baseline_window: Number of recent spread observations for baseline.
    """

    cusum_threshold: float = 8.0
    cusum_drift: float = 0.5
    vpin_threshold: float = 0.6
    spread_multiplier: float = 3.0
    cooldown_seconds: int = 600
    spread_baseline_window: int = 50


class FlashCrashLevel(enum.IntEnum):
    """Severity level of flash crash detection.

    OK:       0 active signals -- normal operation.
    WARNING:  1 active signal  -- elevated risk, no action.
    CRITICAL: 2+ active signals -- trigger kill switch.
    """

    OK = 0
    WARNING = 1
    CRITICAL = 2


@dataclass(frozen=True)
class FlashCrashStatus:
    """Snapshot of the detector state after an update.

    Attributes:
        level: Current severity (OK / WARNING / CRITICAL).
        active_signals: Number of signals currently firing (0-3).
        cusum_triggered: True if CUSUM detected a structural break.
        vpin_elevated: True if VPIN exceeds the configured threshold.
        spread_blowout: True if the spread exceeds baseline * multiplier.
    """

    level: FlashCrashLevel
    active_signals: int
    cusum_triggered: bool
    vpin_elevated: bool
    spread_blowout: bool
    spread_collapsed: bool = False


class FlashCrashDetector:
    """Multi-signal flash crash detector.

    Owns an internal ``CUSUMDetector`` with a higher threshold (8.0) than
    the trading-level CUSUM (5.0).  Optionally holds references to an
    external ``VPINEstimator`` and tracks spread values for blow-out
    detection.

    The detector does NOT directly trigger the kill switch -- it reports
    status via ``update_price()`` and ``in_cooldown()``.  The RiskManager
    is responsible for acting on CRITICAL status.
    """

    def __init__(
        self,
        config: FlashCrashConfig | None = None,
        vpin_estimator: object | None = None,
        spread_decomp: object | None = None,
    ) -> None:
        self._config = config or FlashCrashConfig()

        # Internal CUSUM with stricter threshold for crash detection
        self._cusum = CUSUMDetector(
            CUSUMConfig(
                threshold=self._config.cusum_threshold,
                drift=self._config.cusum_drift,
                cooldown_seconds=self._config.cooldown_seconds,
            )
        )

        # External references (injected, may be None)
        self._vpin_estimator = vpin_estimator
        self._spread_decomp = spread_decomp

        # Spread tracking for blow-out detection
        self._spread_history: deque[float] = deque(
            maxlen=self._config.spread_baseline_window,
        )
        self._spread_baseline: float = 0.0

        # CUSUM break tracking (separate from CUSUM's own cooldown)
        self._cusum_break_active: bool = False

        # Cooldown tracking
        self._last_critical_time: float | None = None

        # Audit 2026-05-21 L1.2: track the previous level so the lessons
        # consult fires once per CRITICAL transition, not once per cycle
        # while CRITICAL persists. Mirrors the "fire-on-transition not
        # fire-per-cycle" lesson from PR #300 (kill-switch log spam).
        self._prev_level: FlashCrashLevel = FlashCrashLevel.OK

    # -- Public API ----------------------------------------------------------

    def update_price(self, price_cents: int) -> FlashCrashStatus:
        """Feed a new price observation and return current status.

        This should be called on every price update (e.g. in the poll cycle).
        It updates the internal CUSUM and checks all three signals.

        Args:
            price_cents: Current mid price in cents.

        Returns:
            FlashCrashStatus snapshot with the current level.
        """
        # Feed CUSUM
        broke = self._cusum.update(float(price_cents))
        if broke:
            self._cusum_break_active = True
        elif not self._cusum.in_cooldown():
            # Clear the break flag once cooldown expires
            self._cusum_break_active = False

        # Compute signal checks once and reuse
        vpin_elevated = self._check_vpin()
        spread_blowout = self._check_spread_blowout()
        spread_collapsed = self._check_spread_collapse()
        active = (
            int(self._cusum_break_active)
            + int(vpin_elevated)
            + int(spread_blowout)
            + int(spread_collapsed)
        )
        level = self._level_from_count(active)

        # Log level changes
        if level == FlashCrashLevel.CRITICAL:
            transitioned = self._prev_level != FlashCrashLevel.CRITICAL
            logger.critical(
                "flash_crash CRITICAL: %d/4 signals active "
                "(cusum=%s vpin=%s spread_blow=%s spread_collapse=%s) price=%d¢",
                active,
                self._cusum_break_active,
                vpin_elevated,
                spread_blowout,
                spread_collapsed,
                price_cents,
            )
            self._last_critical_time = time.monotonic()
            # Audit 2026-05-21 L1.2: best-effort lessons consult on the
            # OK/WARNING → CRITICAL transition. Skip when already
            # CRITICAL last cycle to avoid log spam (cf. PR #300).
            if transitioned:
                self._consult_lessons(
                    cusum=self._cusum_break_active,
                    vpin=vpin_elevated,
                    spread_blow=spread_blowout,
                    spread_collapse=spread_collapsed,
                )
        elif level == FlashCrashLevel.WARNING:
            logger.warning(
                "flash_crash WARNING: %d/4 signals active "
                "(cusum=%s vpin=%s spread_blow=%s spread_collapse=%s) price=%d¢",
                active,
                self._cusum_break_active,
                vpin_elevated,
                spread_blowout,
                spread_collapsed,
                price_cents,
            )

        self._prev_level = level

        return FlashCrashStatus(
            level=level,
            active_signals=active,
            cusum_triggered=self._cusum_break_active,
            vpin_elevated=vpin_elevated,
            spread_blowout=spread_blowout,
            spread_collapsed=spread_collapsed,
        )

    def _consult_lessons(
        self,
        *,
        cusum: bool,
        vpin: bool,
        spread_blow: bool,
        spread_collapse: bool,
    ) -> None:
        """Best-effort lessons-table lookup on CRITICAL transition.

        Audit 2026-05-21 L1.2: mirror the KillSwitch consult pattern
        (PR #329) so an operator seeing a flash-crash trip gets prior
        incident context inline with the alert.

        Topic: a composite signal name (``flash_crash:vpin+spread_blow``)
        plus a fallback to the bare topic ``flash_crash`` so any prior
        flash-crash lesson is recoverable even if the specific signal
        mix differs. Wrapped in the module-level ``lookup_by_topic``
        which catches all errors — consult exception cannot prevent the
        flash-crash event from being processed.
        """
        try:
            from sibyl.learning.lessons import lookup_by_topic

            active_signals = []
            if cusum:
                active_signals.append("cusum")
            if vpin:
                active_signals.append("vpin")
            if spread_blow:
                active_signals.append("spread_blow")
            if spread_collapse:
                active_signals.append("spread_collapse")

            # Topic 1: specific signal mix; Topic 2: bare "flash_crash"
            # for broader recall. Dedupe by lesson id.
            seen_ids: set[int | None] = set()
            consulted: list[dict] = []
            specific_topic = "flash_crash:" + "+".join(active_signals) if active_signals else None
            for topic in (specific_topic, "flash_crash"):
                if not topic:
                    continue
                for lesson in lookup_by_topic(topic=topic, limit=5):
                    if lesson.get("id") in seen_ids:
                        continue
                    seen_ids.add(lesson.get("id"))
                    consulted.append(lesson)

            if consulted:
                logger.warning(
                    "FLASH_CRASH consult: %d prior lessons for signals=%s",
                    len(consulted),
                    ",".join(active_signals) or "(none)",
                )
                for prior in consulted[:5]:
                    logger.warning(
                        "  lesson #%s (%s): %s",
                        prior.get("id"),
                        prior.get("created_at"),
                        prior.get("summary"),
                    )
        except Exception:
            logger.debug("FlashCrashDetector lessons-consult failed", exc_info=True)

    def update_spread(self, spread_cents: float) -> None:
        """Record a bid-ask spread observation for baseline computation.

        Should be called with the current quoted spread on each price update.

        Args:
            spread_cents: Current bid-ask spread in cents.
        """
        self._spread_history.append(spread_cents)
        # Baseline excludes latest observation so a spike doesn't inflate
        # its own threshold (self-referential baseline problem).
        if len(self._spread_history) > 1:
            prior = list(self._spread_history)[:-1]
            self._spread_baseline = sum(prior) / len(prior)
        elif len(self._spread_history) == 1:
            self._spread_baseline = spread_cents

    def in_cooldown(self) -> bool:
        """Check if the detector is in post-CRITICAL cooldown.

        Returns True if a CRITICAL event occurred within the last
        ``cooldown_seconds``.  While in cooldown, the RiskManager should
        keep the kill switch triggered.
        """
        if self._last_critical_time is None:
            return False
        elapsed = time.monotonic() - self._last_critical_time
        still_in = elapsed < self._config.cooldown_seconds
        if not still_in:
            logger.info(
                "flash_crash cooldown expired after %.1fs",
                elapsed,
            )
            self._last_critical_time = None
        return still_in

    def reset(self) -> None:
        """Clear all internal state."""
        self._cusum.reset()
        self._spread_history.clear()
        self._spread_baseline = 0.0
        self._cusum_break_active = False
        self._last_critical_time = None
        self._prev_level = FlashCrashLevel.OK

    # -- Introspection -------------------------------------------------------

    @property
    def config(self) -> FlashCrashConfig:
        """Current configuration."""
        return self._config

    @property
    def spread_baseline(self) -> float:
        """Current rolling spread baseline."""
        return self._spread_baseline

    @property
    def cusum_detector(self) -> CUSUMDetector:
        """Internal CUSUM detector (for inspection)."""
        return self._cusum

    # -- Internal ------------------------------------------------------------

    def _check_vpin(self) -> bool:
        """Check if VPIN exceeds the flash-crash threshold."""
        if self._vpin_estimator is None:
            return False
        try:
            import math

            vpin_val = self._vpin_estimator.vpin  # type: ignore[attr-defined]
            if math.isnan(vpin_val):
                return False
            return bool(vpin_val > self._config.vpin_threshold)
        except (AttributeError, TypeError):
            return False

    def _check_spread_blowout(self) -> bool:
        """Check if the current spread exceeds N x baseline."""
        if not self._spread_history or self._spread_baseline <= 0:
            return False
        current_spread = self._spread_history[-1]
        threshold = self._spread_baseline * self._config.spread_multiplier
        return current_spread > threshold

    def _check_spread_collapse(self) -> bool:
        """Check if the spread collapsed below baseline / 3.

        A sudden spread collapse may indicate a market halt, stale quotes,
        or crossed book — all conditions where new entries are risky.
        """
        if not self._spread_history or self._spread_baseline <= 0:
            return False
        current_spread = self._spread_history[-1]
        collapse_threshold = self._spread_baseline / 3.0
        return current_spread < collapse_threshold

    @staticmethod
    def _level_from_count(active: int) -> FlashCrashLevel:
        """Map signal count to severity level.

        With 4 signals (CUSUM, VPIN, spread_blowout, spread_collapsed),
        3/4 = 75% agreement for CRITICAL, 1-2/4 for WARNING.
        """
        if active >= 3:
            return FlashCrashLevel.CRITICAL
        elif active >= 1:
            return FlashCrashLevel.WARNING
        return FlashCrashLevel.OK
