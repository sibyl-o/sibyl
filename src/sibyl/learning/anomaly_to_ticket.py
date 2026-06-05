"""Subscriber that turns anomaly events into ``research_queue`` tickets.

Listens to the in-process settlement bus (and, in the future, any other
anomaly publishers) and forwards qualifying events through the pure
:mod:`sibyl.learning.anomaly_router` to enqueue research-loop work.

Closed loop the subscriber participates in:

    1. Trader settles a contract; loss > $10 → settlement_bus emits
       ``SettlementEvent``.
    2. ``AnomalyToTicketSubscriber.on_settlement`` calls
       ``route_anomaly("settlement", payload)`` → :class:`RouteDecision`.
    3. Subscriber gates the decision against:
         - the per-day dedup window (one ticket per ``dedup_key`` per UTC day)
         - the global daily rate cap (default 50/day; configurable)
    4. Surviving decisions hit ``ResearchQueue.enqueue(...)`` and are
       logged to the audit trail with ``actor='auto:anomaly_subscriber'``.

Dedup + rate-limit state is **PG-backed** via the ``anomaly_dedup``
table (migration 020 / plan item #15); each subscriber instance also
keeps an in-memory copy as a fallback for environments where PG is
unavailable (CI without a database, the JSON-file legacy mode). The
PG layer is what gives cross-process consistency: the dashboard and
any concurrent OpenClaw routine share the same dedup truth instead of
each operating on a private JSON copy.

If PG is unreachable, the subscriber transparently falls back to the
in-memory + JSON-sidecar path it shipped with before; degraded mode
is fine because the per-day volume is low enough (<50/day cap) and a
duplicate ticket is cheaper than a missed anomaly.

Other anomaly publishers wired via :meth:`AnomalyToTicketSubscriber.handle`,
sharing the same dedup/rate-limit budget:

* ``flash_crash`` — emitted by ``RiskManager._publish_flash_crash_anomaly``
  on the first cooldown observation that trips the kill switch (see
  ``risk/risk_manager.py``).

Drift detector, alpha decay analyzer, and regime detector don't yet emit
through any bus — when they're wired they'll follow the same pattern.
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.learning.anomaly_dedup_store import PgDedupStore
from sibyl.learning.anomaly_router import (
    DEFAULT_DAILY_CAP,
    RouteDecision,
    route_anomaly,
)

logger = logging.getLogger(__name__)


def _settlement_event_to_payload(event: Any) -> dict[str, Any]:
    """Coerce a SettlementEvent dataclass to the router's payload dict shape."""
    return {
        "contract_id": getattr(event, "contract_id", None),
        "realized_pnl_cents": getattr(event, "realized_pnl_cents", None),
        "predicted_prob": getattr(event, "predicted_prob", None),
        "outcome": getattr(event, "outcome", None),
        "side": getattr(event, "side", None),
        "domain": getattr(event, "domain", None),
        # MEDIUM-3: side-less settlements are published (so counting
        # subscribers see them) but must NOT generate EXPLAIN tickets — the
        # router opts out on side_known=False. Defaults True for events
        # without the field (legacy callers).
        "side_known": getattr(event, "side_known", True),
        "settled_at": (
            event.settled_at.isoformat()
            if hasattr(event, "settled_at")
            and isinstance(getattr(event, "settled_at", None), datetime)
            else None
        ),
    }


def _mtm_event_to_payload(event: Any) -> dict[str, Any]:
    """Coerce a MarkToMarketEvent dataclass to the router's payload dict shape."""
    return {
        "instrument_id": getattr(event, "instrument_id", None),
        "contract_id": getattr(event, "contract_id", None),
        "daily_pnl_cents": getattr(event, "daily_pnl_cents", None),
        "cumulative_pnl_cents": getattr(event, "cumulative_pnl_cents", None),
        "quantity": getattr(event, "quantity", None),
        "venue": getattr(event, "venue", None),
    }


class AnomalyToTicketSubscriber:
    """Anomaly bus subscriber that forwards qualifying events to the queue.

    Two state machines:

    * **Dedup window**: the last ``_DEDUP_WINDOW_S`` seconds of dispatched
      ``dedup_key``s — same key inside the window is suppressed.
    * **Rate limit**: a sliding 24h count of enqueues. Past the cap,
      decisions are dropped with a warning until the window slides.
    """

    _DEDUP_WINDOW_S = 24 * 3600  # 24 hours
    _RATE_WINDOW_S = 24 * 3600
    _DEFAULT_STATE_PATH = "data/anomaly_subscriber_state.json"

    def __init__(
        self,
        *,
        queue: Any | None = None,
        audit: Any | None = None,
        daily_cap: int = DEFAULT_DAILY_CAP,
        state_path: str | None = None,
        dedup_store: PgDedupStore | None = None,
    ) -> None:
        self._queue = queue
        self._audit = audit
        self._daily_cap = daily_cap

        # dedup_key → ts when last enqueued.
        self._dedup: dict[str, datetime] = {}
        # ts of each enqueue in the rolling 24h window.
        self._rate_window: deque[datetime] = deque()

        # Stats — exposed for the portal Auto-actions pane to surface.
        self.dispatched_count = 0
        self.deduped_count = 0
        self.rate_limited_count = 0

        # Persist dedup + rate state across dashboard restarts. Pre-fix
        # a restart cleared the 50/day cap → operator could see a burst
        # of 50 tickets after recovery (audit white-space, 2026-04-30).
        self._state_path = state_path or self._DEFAULT_STATE_PATH
        self._load_state()

        # PG-backed dedup substrate (plan item #15). Default-constructed
        # store resolves SibylDatabase lazily on first query, so this is
        # safe to instantiate in test contexts where PG isn't running.
        # Tests can inject a mock store via the ``dedup_store`` kwarg.
        self._dedup_store: PgDedupStore | None = (
            dedup_store if dedup_store is not None else PgDedupStore()
        )

    # ── SettlementSubscriber Protocol implementation ────────────────

    def on_settlement(self, event: Any) -> None:
        """Settlement bus calls this for every settled contract."""
        self.handle("settlement", _settlement_event_to_payload(event))

    # ── Generic anomaly handler ─────────────────────────────────────

    def handle(self, event_type: str, payload: dict[str, Any]) -> int | None:
        """Route, gate, enqueue.

        Returns the new ticket_id on success; None if the event was
        no-routed, deduped, or rate-limited.
        """
        try:
            decision = route_anomaly(event_type, payload)
        except Exception:  # noqa: BLE001 — never break the publisher
            logger.warning("anomaly_router raised on %s", event_type, exc_info=True)
            return None

        if decision is None:
            return None  # below threshold or unknown event_type

        now = datetime.now(UTC)
        if self._is_deduped(decision.dedup_key, now):
            self.deduped_count += 1
            logger.debug("anomaly deduped: %s", decision.dedup_key)
            return None

        # W7.2: low-severity decisions write a lessons row only — no ticket,
        # no rate-limit consumption, no Telegram. Dashboards read the lessons
        # store for trend tracking. Keeps the daily ticket cap available for
        # high-severity events.
        if getattr(decision, "severity", "high") == "low":
            self._record_low_severity_lesson(decision, now)
            self._dedup[decision.dedup_key] = now
            self._save_state()
            return None

        if self._is_rate_limited(now):
            self.rate_limited_count += 1
            logger.warning(
                "anomaly rate-limited (~%d/%d in 24h)",
                self._rate_window_count_for_log(),
                self._daily_cap,
            )
            return None

        ticket_id = self._enqueue(decision)
        if ticket_id is not None:
            self._dedup[decision.dedup_key] = now
            self._rate_window.append(now)
            self.dispatched_count += 1
            self._save_state()  # persist counters + fallback state
            # PG-backed record — cross-process consistency. Failure is
            # silent: in-memory + JSON sidecar still recorded the enqueue
            # above, so a flapping PG never blocks the path.
            if self._dedup_store is not None:
                self._dedup_store.record(
                    key=decision.dedup_key,
                    ticket_id=ticket_id,
                    kind=decision.kind,
                    origin=str(decision.payload.get("origin") or ""),
                    payload=decision.payload,
                    now=now,
                )
            logger.info(
                "anomaly→ticket: kind=%s dedup_key=%s ticket_id=%d",
                decision.kind,
                decision.dedup_key,
                ticket_id,
            )
        return ticket_id

    # ── Persistence ─────────────────────────────────────────────────

    def _load_state(self) -> None:
        """Best-effort load of dedup + rate-window state.

        Schema is forward-compatible: missing keys are silently ignored.
        Bad JSON or missing file → fresh state (no exception bubbles).
        """
        import json
        from pathlib import Path

        p = Path(self._state_path)
        if not p.is_file():
            return
        try:
            data = json.loads(p.read_text())
        except Exception:
            logger.warning("anomaly state load failed (corrupt JSON?); starting fresh")
            return
        try:
            self._dedup = {
                k: datetime.fromisoformat(v) for k, v in (data.get("dedup") or {}).items()
            }
            self._rate_window = deque(
                datetime.fromisoformat(v) for v in (data.get("rate_window") or [])
            )
            self.dispatched_count = int(data.get("dispatched_count", 0))
            self.deduped_count = int(data.get("deduped_count", 0))
            self.rate_limited_count = int(data.get("rate_limited_count", 0))
        except Exception:
            logger.warning("anomaly state parse failed; starting fresh", exc_info=True)
            self._dedup = {}
            self._rate_window = deque()

    def _save_state(self) -> None:
        """Best-effort write — never raises into the caller's path."""
        import json
        import tempfile
        from pathlib import Path

        p = Path(self._state_path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "dedup": {k: v.isoformat() for k, v in self._dedup.items()},
                "rate_window": [v.isoformat() for v in self._rate_window],
                "dispatched_count": self.dispatched_count,
                "deduped_count": self.deduped_count,
                "rate_limited_count": self.rate_limited_count,
            }
            # Atomic rename so a half-written file never corrupts state.
            with tempfile.NamedTemporaryFile(
                mode="w", dir=str(p.parent), prefix=".tmp.", suffix=".json", delete=False
            ) as tmp:
                json.dump(payload, tmp)
                tmp_path = tmp.name
            Path(tmp_path).replace(p)
        except Exception:
            logger.debug("anomaly state save failed", exc_info=True)

    # ── Internal ────────────────────────────────────────────────────

    def _is_deduped(self, key: str, now: datetime) -> bool:
        # PG is the cross-process source of truth when reachable; a
        # positive answer from PG short-circuits the in-memory check.
        # PG None (unavailable) → fall through to the in-memory window.
        if self._dedup_store is not None:
            pg_answer = self._dedup_store.is_recently_seen(key, self._DEDUP_WINDOW_S)
            if pg_answer is True:
                return True
            # pg_answer is False (definite "no") or None (unavailable).
            # In both cases we still consult the in-memory dict: if PG
            # said False, in-memory agrees because every successful
            # enqueue writes to both; if PG was None we *must* fall back.
        last = self._dedup.get(key)
        if last is None:
            return False
        if (now - last).total_seconds() >= self._DEDUP_WINDOW_S:
            # Window expired; the next enqueue will overwrite.
            return False
        return True

    def _is_rate_limited(self, now: datetime) -> bool:
        # PG count is authoritative across processes; in-memory is the
        # fallback for the "PG down" path and also stays current so
        # ``rate_limited_count`` / log messages keep meaningful numbers.
        cutoff = now - timedelta(seconds=self._RATE_WINDOW_S)
        while self._rate_window and self._rate_window[0] < cutoff:
            self._rate_window.popleft()
        if self._dedup_store is not None:
            pg_count = self._dedup_store.count_in_window(self._RATE_WINDOW_S)
            if pg_count is not None:
                return pg_count >= self._daily_cap
        return len(self._rate_window) >= self._daily_cap

    def _rate_window_count_for_log(self) -> int:
        """Best-effort recent-enqueue count for log messages.

        Uses PG when available so the warning reflects the cross-process
        count operators actually care about; falls back to the in-memory
        deque length when PG is unreachable.
        """
        if self._dedup_store is not None:
            pg_count = self._dedup_store.count_in_window(self._RATE_WINDOW_S)
            if pg_count is not None:
                return pg_count
        return len(self._rate_window)

    def _record_low_severity_lesson(self, decision: RouteDecision, now: datetime) -> None:
        """Write a lessons row for a low-severity anomaly. Failures are silent —
        lessons are best-effort summaries, not a control-plane primitive.
        """
        try:
            from sibyl.learning.lessons import LessonsStore

            origin = decision.payload.get("origin") or decision.kind
            domain = decision.payload.get("domain")
            LessonsStore().write(
                source="auto:anomaly_subscriber",
                kind="anomaly_low_severity",
                summary=f"{origin} (low-severity, no ticket): {decision.dedup_key}",
                detail={
                    "would_be_ticket_kind": decision.kind,
                    "dedup_key": decision.dedup_key,
                    "severity": "low",
                    **decision.payload,
                },
                domain=domain,
            )
            self.dispatched_count += 1  # count as dispatched for ops visibility
            logger.info(
                "anomaly→lesson (low-severity): dedup_key=%s origin=%s",
                decision.dedup_key,
                origin,
            )
        except Exception:  # noqa: BLE001 — lessons are best-effort
            logger.debug("low-severity lesson write failed", exc_info=True)

    def _enqueue(self, decision: RouteDecision) -> int | None:
        if self._queue is None:
            try:
                from sibyl.research.queue import ResearchQueue

                self._queue = ResearchQueue()
            except Exception:  # noqa: BLE001
                logger.warning("ResearchQueue unavailable; anomaly dropped")
                return None
        # Write the lesson FIRST so the ticket can carry caused_by_lesson_id.
        # Best-effort: if PG hiccups on the lesson, we still enqueue (just
        # without the FK). Lessons are summaries, never load-bearing.
        lesson_id: int | None = None
        try:
            from sibyl.learning.lessons import LessonsStore

            origin = decision.payload.get("origin") or decision.kind
            domain = decision.payload.get("domain")
            lesson_id = LessonsStore().write(
                source="auto:anomaly_subscriber",
                kind="anomaly",
                summary=f"{origin} → {decision.kind} (anomaly)",
                detail={
                    "ticket_kind": decision.kind,
                    "dedup_key": decision.dedup_key,
                    **decision.payload,
                },
                domain=domain,
            )
        except Exception:  # noqa: BLE001 — never break the enqueue path
            logger.debug("anomaly lesson write failed", exc_info=True)

        try:
            ticket_id = int(
                self._queue.enqueue(
                    decision.kind,
                    decision.payload,
                    caused_by_lesson_id=lesson_id,
                )
            )
        except Exception:  # noqa: BLE001
            logger.warning("queue.enqueue failed for kind=%s", decision.kind, exc_info=True)
            return None

        # Best-effort audit log entry. Failures here never break the path.
        if self._audit is None:
            try:
                from sibyl.monitoring.audit_trail import AuditTrail

                self._audit = AuditTrail.get_instance()
            except Exception:  # noqa: BLE001
                self._audit = None
        if self._audit is not None:
            try:
                self._audit.log_operator_override(
                    override_type="anomaly_to_ticket",
                    reason=f"auto-enqueued {decision.kind} ticket {ticket_id}",
                    context={
                        "actor": "auto:anomaly_subscriber",
                        "ticket_id": ticket_id,
                        "kind": decision.kind,
                        "dedup_key": decision.dedup_key,
                        "origin": decision.payload.get("origin"),
                        "lesson_id": lesson_id,
                    },
                )
            except Exception:  # noqa: BLE001
                logger.debug("audit_trail log failed", exc_info=True)

        return ticket_id


# ── Module singleton helpers ─────────────────────────────────────────

_SUBSCRIBER: AnomalyToTicketSubscriber | None = None


class MtmAnomalySubscriber(AnomalyToTicketSubscriber):
    """Continuous-PnL flywheel consumer (WS-FLY, ADR-015): daily mark-to-market
    losses → research tickets, on the SettlementBus MTM channel.

    A SEPARATE instance from the settlement ``AnomalyToTicketSubscriber`` so it
    keeps its OWN dedup window + rate-limit budget (a distinct default
    ``state_path``): a high-frequency daily-MTM stream must never starve the
    binary-domain settlement ticket budget. Routing uses the SEPARATE
    ``MTM_DRAWDOWN_THRESHOLD_CENTS`` (never the settlement threshold). Register
    via ``bus.subscribe_mtm`` (the MTM channel), not ``subscribe``.
    """

    _DEFAULT_STATE_PATH = "data/mtm_anomaly_subscriber_state.json"

    def on_mark_to_market(self, event: Any) -> None:
        """MTM bus calls this for each daily mark of a held instrument."""
        self.handle("mtm_drawdown", _mtm_event_to_payload(event))


def get_subscriber() -> AnomalyToTicketSubscriber | None:
    return _SUBSCRIBER


def set_subscriber(s: AnomalyToTicketSubscriber | None) -> None:
    global _SUBSCRIBER  # noqa: PLW0603
    _SUBSCRIBER = s


def reset_subscriber() -> None:
    """Drop the singleton (test-only)."""
    global _SUBSCRIBER  # noqa: PLW0603
    _SUBSCRIBER = None
