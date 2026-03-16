"""T+0 event impact measurement tied to JaccardDedup new-event detection.

When a new (non-duplicate) headline is detected, record price at T+0 and
measure impact at T+15m, T+1h, T+2h.  Runs in the same thread as the
trading loop — no background timer needed.

Reference: event-impact-measurement-jaccard-dedup [feature_engineering, P3].
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class EventRecord:
    """Record of a detected event and its measured impacts.

    Not frozen because ``impacts`` is intentionally mutated as measurement
    horizons elapse (see ``EventImpactTracker.update_pending_impacts``).
    """

    event_id: str
    text: str
    source: str  # e.g. "cryptocompare", "polygon", "fred"
    category: str  # e.g. "crypto", "equities", "economics"
    detected_at: float  # monotonic timestamp
    wall_clock_at: float  # wall-clock epoch seconds
    price_at_t0: float
    impacts: dict[str, float]  # {"T+0": 0.0, "T+15m": NaN, ...}
    tokens: frozenset[str]


@dataclass
class EventImpactConfig:
    """Configuration for event impact measurement."""

    measurement_offsets_seconds: tuple[int, ...] = (0, 900, 3600, 7200)
    measurement_labels: tuple[str, ...] = ("T+0", "T+15m", "T+1h", "T+2h")
    max_events: int = 1000

    def __post_init__(self) -> None:
        if len(self.measurement_offsets_seconds) != len(self.measurement_labels):
            raise ValueError(
                f"offsets ({len(self.measurement_offsets_seconds)}) and "
                f"labels ({len(self.measurement_labels)}) must have same length"
            )
        if self.max_events < 1:
            raise ValueError(f"max_events must be >= 1, got {self.max_events}")


@dataclass(frozen=True)
class ImpactSummary:
    """Aggregated impact statistics across all recorded events."""

    n_events: int
    n_complete: int  # events with all horizons filled
    mean_impact_by_label: dict[str, float]
    median_impact_by_label: dict[str, float]
    by_source: dict[str, int]
    by_category: dict[str, int]


class EventImpactTracker:
    """Track event impacts at configurable time horizons.

    Designed to integrate with :class:`JaccardDedup` via its ``on_new_event``
    callback.  Call :meth:`update_pending_impacts` periodically (e.g. every
    tick) to fill in elapsed horizons.
    """

    def __init__(self, config: EventImpactConfig | None = None) -> None:
        self._config = config or EventImpactConfig()
        self._events: deque[EventRecord] = deque(maxlen=self._config.max_events)
        # Pending: event_id → {label: (mono_deadline, filled?)}
        self._pending: dict[str, dict[str, float]] = {}

    def record_event(
        self,
        text: str,
        source: str,
        category: str,
        current_price: float,
        *,
        wall_clock: float | None = None,
        tokens: frozenset[str] | None = None,
    ) -> str:
        """Record a new event at the current price.

        Returns the event UUID.
        """
        event_id = uuid.uuid4().hex[:12]
        now_mono = time.monotonic()
        wall = wall_clock if wall_clock is not None else time.time()

        cfg = self._config
        impacts: dict[str, float] = {}
        deadlines: dict[str, float] = {}

        for offset, label in zip(cfg.measurement_offsets_seconds, cfg.measurement_labels):
            if offset == 0:
                impacts[label] = 0.0  # T+0 impact is always 0
            else:
                impacts[label] = float("nan")
                deadlines[label] = now_mono + offset

        record = EventRecord(
            event_id=event_id,
            text=text,
            source=source,
            category=category,
            detected_at=now_mono,
            wall_clock_at=wall,
            price_at_t0=current_price,
            impacts=impacts,
            tokens=tokens or frozenset(),
        )
        self._events.append(record)

        if deadlines:
            self._pending[event_id] = deadlines

        logger.debug(
            "Event recorded: id=%s source=%s category=%s price=%.4f",
            event_id,
            source,
            category,
            current_price,
        )
        return event_id

    def update_pending_impacts(self, current_price: float) -> int:
        """Fill in impacts for events whose time horizons have elapsed.

        Call this periodically (e.g. every tick).  Returns the number of
        individual impact measurements that were filled in this call.
        """
        now_mono = time.monotonic()
        filled_count = 0
        completed_ids: list[str] = []

        for event_id, deadlines in self._pending.items():
            record = self._find_event(event_id)
            if record is None:
                completed_ids.append(event_id)
                continue

            remaining = {}
            for label, deadline in deadlines.items():
                if now_mono >= deadline:
                    # Fill this horizon
                    if record.price_at_t0 != 0:
                        impact = (current_price - record.price_at_t0) / record.price_at_t0
                    else:
                        impact = 0.0
                    record.impacts[label] = impact
                    filled_count += 1
                else:
                    remaining[label] = deadline

            if remaining:
                self._pending[event_id] = remaining
            else:
                completed_ids.append(event_id)

        for eid in completed_ids:
            self._pending.pop(eid, None)

        return filled_count

    def compute_summary(self) -> ImpactSummary:
        """Compute aggregate statistics across all recorded events."""
        import math

        events = list(self._events)
        n_events = len(events)

        if n_events == 0:
            return ImpactSummary(
                n_events=0,
                n_complete=0,
                mean_impact_by_label={},
                median_impact_by_label={},
                by_source={},
                by_category={},
            )

        labels = self._config.measurement_labels
        label_values: dict[str, list[float]] = {lbl: [] for lbl in labels}
        n_complete = 0
        by_source: dict[str, int] = {}
        by_category: dict[str, int] = {}

        for ev in events:
            by_source[ev.source] = by_source.get(ev.source, 0) + 1
            by_category[ev.category] = by_category.get(ev.category, 0) + 1

            all_filled = True
            for lbl in labels:
                val = ev.impacts.get(lbl, float("nan"))
                if math.isnan(val):
                    all_filled = False
                else:
                    label_values[lbl].append(val)
            if all_filled:
                n_complete += 1

        mean_impact: dict[str, float] = {}
        median_impact: dict[str, float] = {}
        for lbl in labels:
            vals = label_values[lbl]
            if vals:
                mean_impact[lbl] = sum(vals) / len(vals)
                sorted_vals = sorted(vals)
                mid = len(sorted_vals) // 2
                if len(sorted_vals) % 2 == 0:
                    median_impact[lbl] = (sorted_vals[mid - 1] + sorted_vals[mid]) / 2
                else:
                    median_impact[lbl] = sorted_vals[mid]
            else:
                mean_impact[lbl] = float("nan")
                median_impact[lbl] = float("nan")

        return ImpactSummary(
            n_events=n_events,
            n_complete=n_complete,
            mean_impact_by_label=mean_impact,
            median_impact_by_label=median_impact,
            by_source=by_source,
            by_category=by_category,
        )

    def get_events(
        self,
        *,
        category: str | None = None,
        source: str | None = None,
        limit: int = 100,
    ) -> list[EventRecord]:
        """Return recent events, optionally filtered."""
        result: list[EventRecord] = []
        for ev in reversed(self._events):
            if category is not None and ev.category != category:
                continue
            if source is not None and ev.source != source:
                continue
            result.append(ev)
            if len(result) >= limit:
                break
        return result

    @property
    def n_pending(self) -> int:
        """Number of events with unfilled impact measurements."""
        return len(self._pending)

    @property
    def n_events(self) -> int:
        """Total number of recorded events."""
        return len(self._events)

    def _find_event(self, event_id: str) -> EventRecord | None:
        """Find an event by ID (linear scan, bounded by max_events)."""
        for ev in self._events:
            if ev.event_id == event_id:
                return ev
        return None
