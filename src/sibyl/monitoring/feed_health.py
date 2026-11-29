"""Market-data feed-outage detector with hysteresis alerting.

A long-running data feed (e.g. the Alpaca spot-price IPC writer in
``scripts/spot_prices_service.py``) polls an upstream quote API every cycle
and writes the result to an IPC file the OCaml DX engine consumes. When the
upstream feed fails for EVERY symbol — a data-plan entitlement / auth outage,
not one delisted ticker — the naive writer emits an empty payload that
downstream silently misreads as "no opportunities". That is the exact failure
mode behind the covered-call crash-loop documented in
``monitoring/dx_paper_health.py`` ("crash-looping on failed Alpaca quotes,
heartbeat-fresh-before-crash, signals_generated:0").

This module makes that outage LOUD without changing any trading logic:

  * classify each poll cycle OK / PARTIAL / OUTAGE by the *fraction* of
    requested symbols that returned a usable price — a single bad symbol
    leaves the fraction near 1.0 (tolerated), a feed-wide failure drops it to
    ~0 (outage);
  * drive a GREEN -> YELLOW -> RED hysteresis state machine (mirrors
    ``monitoring/ibkr_connectivity.py``) so a single transient cycle does not
    page;
  * fire a structured ``WebhookNotifier`` alert on every state transition;
  * write a JSON health artifact the ops dashboard can read;
  * tell the caller whether to write data this cycle — on a full outage the
    caller SKIPS the write, preserving the last-good IPC file (stale-but-real)
    instead of clobbering it with empties.

The pure classifier (:func:`classify_cycle`) is deliberately separated from
the IO (:meth:`FeedHealthMonitor.record_cycle`) so the decision logic is
unit-testable without a network or a webhook endpoint.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Consecutive *outage* cycles before we change alert state. Hysteresis keeps a
# single transient cycle (one slow poll, one momentary 5xx) from paging.
DEFAULT_WARNING_THRESHOLD = 2  # >= this many outage cycles -> YELLOW + warning webhook
DEFAULT_CRITICAL_THRESHOLD = 4  # >= this many outage cycles -> RED + critical webhook

# A poll cycle counts as a feed OUTAGE when the fraction of requested symbols
# that returned a usable price falls below this. One delisted/halted ticker
# leaves the fraction ~1.0 (tolerated); a feed-wide failure (auth, rate limit,
# an upstream 5xx) drops it to ~0 (loud). 0.10 == "at least 90% of symbols
# failed this cycle".
DEFAULT_OUTAGE_FRACTION = 0.10

STATE_GREEN = "green"
STATE_YELLOW = "yellow"
STATE_RED = "red"

CLASS_OK = "ok"
CLASS_PARTIAL = "partial"
CLASS_OUTAGE = "outage"
CLASS_EMPTY = "empty"


# ---------------------------------------------------------------------------
# Result + status types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeedCycleResult:
    """Outcome of classifying a single poll cycle."""

    classification: str  # CLASS_OK | CLASS_PARTIAL | CLASS_OUTAGE | CLASS_EMPTY
    requested: int
    received: int
    success_fraction: float
    is_outage: bool
    # Whether the caller should write its IPC data file this cycle. False on a
    # full outage so the last-good file is preserved rather than overwritten
    # with empties that downstream misreads as "no opportunities".
    should_write_data: bool


@dataclass
class FeedHealthStatus:
    """Serializable snapshot for the dashboard state file."""

    feed_name: str
    state: str = STATE_GREEN
    last_cycle_at: str | None = None
    last_ok_at: str | None = None
    last_outage_at: str | None = None
    consecutive_outages: int = 0
    consecutive_ok: int = 0
    cycle_count: int = 0
    ok_count: int = 0
    outage_count: int = 0
    last_requested: int = 0
    last_received: int = 0
    last_success_fraction: float = 0.0
    last_classification: str = ""
    last_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Pure classifier
# ---------------------------------------------------------------------------


def classify_cycle(
    requested: int,
    received: int,
    *,
    outage_fraction: float = DEFAULT_OUTAGE_FRACTION,
) -> FeedCycleResult:
    """Classify one poll cycle from request/response counts. No IO.

    * ``requested <= 0`` -> ``CLASS_EMPTY`` (empty universe / config issue, not
      a feed fault; nothing to write, no alert).
    * ``received == 0`` or ``received/requested < outage_fraction`` ->
      ``CLASS_OUTAGE`` (feed is down for ~all symbols; skip the write).
    * ``0 < received < requested`` (above the outage floor) -> ``CLASS_PARTIAL``
      (degraded but up; write what we got).
    * ``received >= requested`` -> ``CLASS_OK``.
    """
    if requested <= 0:
        return FeedCycleResult(
            classification=CLASS_EMPTY,
            requested=requested,
            received=received,
            success_fraction=0.0,
            is_outage=False,
            should_write_data=False,
        )

    fraction = received / requested
    is_outage = received == 0 or fraction < outage_fraction
    if is_outage:
        classification = CLASS_OUTAGE
    elif fraction < 1.0:
        classification = CLASS_PARTIAL
    else:
        classification = CLASS_OK

    return FeedCycleResult(
        classification=classification,
        requested=requested,
        received=received,
        success_fraction=fraction,
        is_outage=is_outage,
        # Write whenever the feed is up enough to return a real (non-outage)
        # quote set. Only a full outage suppresses the write.
        should_write_data=not is_outage,
    )


# ---------------------------------------------------------------------------
# Monitor
# ---------------------------------------------------------------------------


class FeedHealthMonitor:
    """Hysteresis-driven feed-outage detector with webhook + state-file IO.

    One instance lives for the life of a polling service so the consecutive-
    outage streak persists across cycles. Call :meth:`record_cycle` once per
    poll with the number of symbols requested and the number that returned a
    usable price; it updates the streak, writes the JSON health artifact, and
    fires a webhook on state transitions.
    """

    def __init__(
        self,
        feed_name: str,
        *,
        warning_threshold: int = DEFAULT_WARNING_THRESHOLD,
        critical_threshold: int = DEFAULT_CRITICAL_THRESHOLD,
        outage_fraction: float = DEFAULT_OUTAGE_FRACTION,
        state_path: str | Path = "/tmp/sibyl-dx/feed_health.json",
        notifier: Any | None = None,  # WebhookNotifier; lazy import keeps tests light
    ) -> None:
        self.feed_name = feed_name
        self.warning_threshold = warning_threshold
        self.critical_threshold = critical_threshold
        self.outage_fraction = outage_fraction
        self.state_path = Path(state_path)
        self._notifier = notifier
        self._status = FeedHealthStatus(feed_name=feed_name)
        self._alert_state = STATE_GREEN  # last severity actually fired

    # -- Public read API ----------------------------------------------------

    @property
    def state(self) -> str:
        return self._status.state

    @property
    def status(self) -> FeedHealthStatus:
        return self._status

    @property
    def in_outage(self) -> bool:
        """True once the streak has crossed the warning threshold (YELLOW/RED)."""
        return self._status.state in (STATE_YELLOW, STATE_RED)

    def snapshot(self) -> dict[str, Any]:
        return self._status.to_dict()

    @classmethod
    def read_state_file(cls, path: str | Path) -> dict[str, Any] | None:
        """Read the most recent snapshot written by a running monitor.

        Returns ``None`` if the file does not exist or is unparseable — a
        dashboard should treat absence as ``state="unknown"``.
        """
        try:
            return cast(dict[str, Any], json.loads(Path(path).read_text()))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

    def classify(self, requested: int, received: int) -> FeedCycleResult:
        return classify_cycle(requested, received, outage_fraction=self.outage_fraction)

    # -- Core ---------------------------------------------------------------

    async def record_cycle(
        self,
        requested: int,
        received: int,
        *,
        error: str = "",
    ) -> FeedCycleResult:
        """Record one poll cycle: classify, update state, persist, alert.

        Returns the :class:`FeedCycleResult` so the caller can honor
        ``should_write_data``.
        """
        result = self.classify(requested, received)
        self._update_status(result, error)
        self._write_state()
        await self._maybe_alert(result)
        return result

    # -- Internals ----------------------------------------------------------

    def _update_status(self, result: FeedCycleResult, error: str) -> None:
        s = self._status
        now = datetime.now(UTC).isoformat()
        s.last_cycle_at = now
        s.cycle_count += 1
        s.last_requested = result.requested
        s.last_received = result.received
        s.last_success_fraction = result.success_fraction
        s.last_classification = result.classification

        # An empty universe is a config issue, not a feed fault — leave the
        # outage streak/state untouched so an unrelated empty cycle can't mask
        # or trip the feed-health signal.
        if result.classification == CLASS_EMPTY:
            return

        if result.is_outage:
            s.outage_count += 1
            s.consecutive_outages += 1
            s.consecutive_ok = 0
            s.last_outage_at = now
            s.last_error = error or (
                f"{result.received}/{result.requested} symbols returned a price "
                f"({result.success_fraction:.0%})"
            )
            if s.consecutive_outages >= self.critical_threshold:
                s.state = STATE_RED
            elif s.consecutive_outages >= self.warning_threshold:
                s.state = STATE_YELLOW
            # else: stay GREEN until we cross the warning threshold (hysteresis)
        else:
            s.ok_count += 1
            s.consecutive_ok += 1
            s.consecutive_outages = 0
            s.last_ok_at = now
            s.last_error = ""
            s.state = STATE_GREEN

    def _write_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._status.to_dict(), indent=2))
            tmp.replace(self.state_path)
        except OSError:
            logger.debug("FeedHealthStatus write failed", exc_info=True)

    async def _maybe_alert(self, result: FeedCycleResult) -> None:
        """Fire a webhook only on state transitions to avoid alert storms."""
        new_state = self._status.state
        prev = self._alert_state
        if new_state == prev:
            return

        # Structured journald line on every transition (grep-friendly tags),
        # so "why did the feed panel go red?" is answerable from the unit
        # journal without reading the JSON state file.
        logger.warning(
            "feed-health transition: feed=%s state=%s prev=%s class=%s "
            "received=%d/%d consecutive_outages=%d",
            self.feed_name,
            new_state,
            prev,
            result.classification,
            result.received,
            result.requested,
            self._status.consecutive_outages,
        )

        notifier = self._notifier
        if notifier is None:
            try:
                from sibyl.monitoring.webhooks import WebhookNotifier

                notifier = WebhookNotifier.from_env()
                self._notifier = notifier
            except Exception:
                logger.debug("WebhookNotifier unavailable", exc_info=True)
                self._alert_state = new_state
                return

        msg, severity = self._compose_alert(prev, new_state)
        details = {
            "feed": self.feed_name,
            "state": new_state,
            "consecutive_outages": self._status.consecutive_outages,
            "received": self._status.last_received,
            "requested": self._status.last_requested,
            "success_fraction": round(self._status.last_success_fraction, 4),
            "last_ok_at": self._status.last_ok_at,
            "last_error": self._status.last_error,
        }
        try:
            from sibyl.monitoring.webhooks import EVENT_SYSTEM

            await notifier.notify(
                event_type=EVENT_SYSTEM,
                message=msg,
                details=details,
                severity=severity,
            )
        except Exception:
            logger.warning("feed-health notify failed", exc_info=True)

        self._alert_state = new_state

    def _compose_alert(self, prev: str, new: str) -> tuple[str, str]:
        s = self._status
        if new == STATE_RED:
            # Say what was OBSERVED, not a guessed cause. This text used to blame
            # "the data-plan entitlement (free tier is IEX-only)", but the spot
            # client sends no `feed` param, and sibyl-spot-prices-service's journal
            # for 2026-11-01..28 holds 487 rate-limit backoffs and no 403 or 422,
            # so the guess pointed the operator the wrong way. The monitor sees
            # only counts; the HTTP status is in the feed's journal.
            return (
                f"Market-data feed DOWN: {self.feed_name} — "
                f"{s.consecutive_outages} consecutive outage cycles "
                f"({s.last_received}/{s.last_requested} symbols returned a price). "
                "Downstream options/covered-call loop is starved. The cause is not "
                "classified here: the feed's journal has the HTTP status of the "
                "failing requests.",
                "critical",
            )
        if new == STATE_YELLOW:
            return (
                f"Market-data feed DEGRADED: {self.feed_name} — "
                f"{s.consecutive_outages} consecutive outage cycles "
                f"({s.last_received}/{s.last_requested} symbols returned a price).",
                "warning",
            )
        # GREEN — recovery
        return (
            f"Market-data feed RECOVERED: {self.feed_name} (was {prev}) — "
            f"{s.last_received}/{s.last_requested} symbols returned a price.",
            "info",
        )
