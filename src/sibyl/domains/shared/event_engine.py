"""Event-driven calendar engine for macro event awareness.

Provides structured event types, windowed event detection, and
macro-surprise detection for prediction market strategies.  Events
from the static calendar (FOMC, CPI, Jobs, GDP) are loaded by default;
custom events (options expiry, crypto settlement) can be injected.

Usage:
    from sibyl.domains.shared.event_engine import (
        EventType,
        Event,
        EventCalendar,
        MacroSurpriseDetector,
    )
    cal = EventCalendar()
    now = datetime.now(UTC)
    if cal.is_in_event_window(now, EventType.FOMC):
        print("Inside FOMC window — widen risk limits")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from sibyl.domains.shared.calendar import (
    CPI_DATES,
    FOMC_DATES,
    GDP_DATES,
    JOBS_DATES,
)

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Event types
# ------------------------------------------------------------------


class EventType(StrEnum):
    """Enumeration of macro and market event types."""

    FOMC = "fomc"
    CPI = "cpi"
    JOBS = "jobs"
    GDP = "gdp"
    OPTIONS_EXPIRY = "options_expiry"
    CRYPTO_SETTLEMENT = "crypto_settlement"


# ------------------------------------------------------------------
# Event dataclass
# ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Event:
    """A single scheduled event with a configurable window.

    The *window* defines the time range around the event during which
    market behaviour is expected to deviate from normal.  Strategies
    may widen risk limits or suppress trading during windows.

    Parameters
    ----------
    event_type : EventType
        Category of the event.
    scheduled_at : datetime
        Exact scheduled release / announcement time (UTC).
    window_hours_before : float
        Hours before ``scheduled_at`` that the window opens.
    window_hours_after : float
        Hours after ``scheduled_at`` that the window closes.
    metadata : dict
        Arbitrary extra data (e.g. quarter label, prior consensus).
    """

    event_type: EventType
    scheduled_at: datetime
    window_hours_before: float = 4.0
    window_hours_after: float = 2.0
    metadata: dict[str, Any] = field(default_factory=dict)

    # -- derived properties ------------------------------------------

    @property
    def window_start(self) -> datetime:
        """Start of the event window (before the announcement)."""
        return self.scheduled_at - timedelta(hours=self.window_hours_before)

    @property
    def window_end(self) -> datetime:
        """End of the event window (after the announcement)."""
        return self.scheduled_at + timedelta(hours=self.window_hours_after)

    def is_in_window(self, now: datetime) -> bool:
        """Return ``True`` if *now* falls inside the event window."""
        return self.window_start <= now <= self.window_end

    def hours_until(self, now: datetime) -> float:
        """Hours until the scheduled event time.

        Negative values indicate the event is in the past.
        """
        return (self.scheduled_at - now).total_seconds() / 3600.0


# ------------------------------------------------------------------
# EventCalendar
# ------------------------------------------------------------------


class EventCalendar:
    """Calendar of macro and market events with window-based queries.

    By default loads static FOMC, CPI, Jobs, and GDP dates from
    :mod:`sibyl.domains.shared.calendar`.  Custom events can be
    injected at construction or added later via :meth:`add_event`.

    Parameters
    ----------
    events : list[Event] | None
        Custom event list.  If ``None`` (the default), events are
        loaded from the static calendar module.
    """

    def __init__(self, events: list[Event] | None = None) -> None:
        if events is not None:
            self._events: list[Event] = sorted(
                events, key=lambda e: e.scheduled_at
            )
        else:
            self._events = self._load_default_events()

    # -- public API --------------------------------------------------

    @property
    def events(self) -> list[Event]:
        """All events, sorted by scheduled time."""
        return list(self._events)

    def add_event(self, event: Event) -> None:
        """Insert an event in sorted order via bisect."""
        import bisect

        keys = [e.scheduled_at for e in self._events]
        idx = bisect.bisect_left(keys, event.scheduled_at)
        self._events.insert(idx, event)

    def get_upcoming_events(
        self, now: datetime, hours_ahead: float = 24.0
    ) -> list[Event]:
        """Events whose ``scheduled_at`` falls within *hours_ahead* from *now*.

        Only returns future events (scheduled_at > now).
        """
        cutoff = now + timedelta(hours=hours_ahead)
        return [
            e
            for e in self._events
            if now < e.scheduled_at <= cutoff
        ]

    def get_recent_events(
        self, now: datetime, hours_behind: float = 4.0
    ) -> list[Event]:
        """Events that occurred within *hours_behind* before *now*."""
        cutoff = now - timedelta(hours=hours_behind)
        return [
            e
            for e in self._events
            if cutoff <= e.scheduled_at <= now
        ]

    def is_in_event_window(
        self,
        now: datetime,
        event_type: EventType | None = None,
    ) -> bool:
        """Return ``True`` if *now* is inside any event's window.

        If *event_type* is specified, only events of that type are
        considered.
        """
        for e in self._events:
            if event_type is not None and e.event_type != event_type:
                continue
            if e.is_in_window(now):
                return True
        return False

    def next_event(
        self,
        now: datetime,
        event_type: EventType | None = None,
    ) -> Event | None:
        """Return the next upcoming event (optionally filtered by type).

        Returns ``None`` when no future event matches.
        """
        for e in self._events:
            if e.scheduled_at <= now:
                continue
            if event_type is not None and e.event_type != event_type:
                continue
            return e
        return None

    def hours_until_next(
        self,
        now: datetime,
        event_type: EventType | None = None,
    ) -> float | None:
        """Hours until the next event, or ``None`` if none remain."""
        nxt = self.next_event(now, event_type)
        if nxt is None:
            return None
        return nxt.hours_until(now)

    # -- private helpers ---------------------------------------------

    @staticmethod
    def _load_default_events() -> list[Event]:
        """Build Event objects from the static calendar date lists."""
        events: list[Event] = []

        mapping: list[tuple[EventType, list[datetime]]] = [
            (EventType.FOMC, FOMC_DATES),
            (EventType.CPI, CPI_DATES),
            (EventType.JOBS, JOBS_DATES),
            (EventType.GDP, GDP_DATES),
        ]

        for event_type, date_list in mapping:
            for dt in date_list:
                events.append(
                    Event(event_type=event_type, scheduled_at=dt)
                )

        events.sort(key=lambda e: e.scheduled_at)
        return events


# ------------------------------------------------------------------
# MacroSurpriseDetector
# ------------------------------------------------------------------


class MacroSurpriseDetector:
    """Detect macro event surprises via post-event price movements.

    Compares the price change in the window after a macro event to
    the contract's rolling standard deviation.  A large move (measured
    in std devs) indicates the market was surprised by the release.

    Parameters
    ----------
    price_tracker : Any
        A :class:`PriceHistoryTracker` (or compatible) instance.
        Must expose ``get_history(contract_id) -> list`` returning
        objects with ``.timestamp`` and ``.price_cents`` attributes,
        and ``get_stats(contract_id) -> obj | None`` returning an
        object with a ``.std`` attribute.
    surprise_threshold_std : float
        Minimum std-dev move to be considered a surprise (only used
        as documentation default; callers may apply their own filter).
    """

    def __init__(
        self,
        price_tracker: Any,
        surprise_threshold_std: float = 2.0,
    ) -> None:
        self._tracker = price_tracker
        self._threshold = surprise_threshold_std

    @property
    def surprise_threshold_std(self) -> float:
        """Configured surprise threshold in standard deviations."""
        return self._threshold

    def detect_surprise(
        self,
        contract_id: str,
        event: Event,
        now: datetime,
    ) -> float | None:
        """Measure the post-event price move in standard deviations.

        Compares the price just before ``event.scheduled_at`` to the
        latest price after the event, divided by the rolling std.

        Returns ``None`` when:
        - No price history exists for the contract.
        - No observation exists before or after the event time.
        - The rolling std is near zero (< 1e-9).

        Parameters
        ----------
        contract_id : str
            Market contract identifier.
        event : Event
            The macro event to evaluate.
        now : datetime
            Current time — history is filtered to observations at or
            before this timestamp to avoid look-ahead bias.

        Returns
        -------
        float | None
            Surprise magnitude in standard deviations (absolute value).
        """
        stats = self._tracker.get_stats(contract_id)
        if stats is None or stats.std < 1e-9:
            logger.debug(
                "Cannot detect surprise for %s: insufficient stats",
                contract_id,
            )
            return None

        history = [
            obs for obs in self._tracker.get_history(contract_id)
            if obs.timestamp <= now
        ]
        if not history:
            return None

        # Find the last observation before the event and the first after
        pre_price: int | None = None
        post_price: int | None = None

        for obs in history:
            if obs.timestamp <= event.scheduled_at:
                pre_price = obs.price_cents
            elif post_price is None:
                post_price = obs.price_cents

        if pre_price is None or post_price is None:
            logger.debug(
                "Cannot detect surprise for %s: missing pre/post prices "
                "around event at %s",
                contract_id,
                event.scheduled_at,
            )
            return None

        move = abs(post_price - pre_price)
        return float(move / stats.std)
