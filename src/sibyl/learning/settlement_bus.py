"""Settlement event bus — lightweight pub/sub for settlement outcomes.

Subscribers implement the SettlementSubscriber protocol (just an
``on_settlement`` method). The bus isolates exceptions so one subscriber
crashing does not block others.

Persistence is best-effort JSONL, owned by one bus at a time. Explicit stable
subscriber IDs enable targeted ``replay_pending()`` after startup registration.
Legacy/unknown records remain pending; ``replay_events()`` only inspects them.
Queue overflow and retry exhaustion still discard active deliveries with logs.

Phase 1 of the futures expansion (ADR-003) adds a parallel ``MarkToMarketEvent``
channel for daily mark-to-market settlement. Futures positions don't *resolve*
daily — they *mark*. Variation margin debits/credits at session close, the
position's cost basis updates to the settlement price, but the position
remains open. Overloading ``SettlementEvent`` with an ``is_mtm`` discriminator
would force every existing ``SettlementSubscriber`` to learn a new path; a
parallel channel keeps the existing seven-domain consumers byte-identical.
``MtmSubscriber`` and ``publish_mtm`` are pure additions to ``SettlementBus``.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from collections import deque
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


def coerce_quantity(value: object) -> int | None:
    """The ONE quantity sanitizer for every SettlementEvent ingress path.

    Panel backfill (2026-08-06): validation was asymmetric — the live emit and
    the watcher JSONL replay coerced (strict non-bool int, > 0) while the bus
    retry replay and the PG deserialize passed raw store bytes through. The
    fee consumer carries its own guard, so nothing could fabricate — this is
    one-shape depth for the next consumer. Anything unprovable is None.
    """
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


@dataclass(frozen=True)
class SettlementEvent:
    """Immutable record of a settled contract outcome.

    ``trace_id`` is the originating signal's correlation ID (12-char hex
    from ``LiveTrader``'s structlog contextvar bind). Audit R-P1-1 /
    2026-05-13 traceability gap: without this field, settlement events in
    ``sibyl_events`` lose their link to the JSONL signal/order/fill chain
    that produced them — cross-process subscribers can only correlate
    fuzzily on ``(contract_id, time window)``. Optional + default None
    so legacy callers and historical PG rows remain valid.

    ``side_known`` is ``False`` when the originating position's side could
    not be determined or inferred (typically a position checkpointed before
    side-tracking existed). Audit MEDIUM-3 (2026-05-30): such settlements
    used to be *dropped* from the bus entirely to avoid the EXPLAIN cascade
    they triggered — but that also starved the money/learning subscribers
    (PerModelTracker, ValidatorOutcomeRecorder), undercounting realized P&L.
    Now the event is always published; EXPLAIN-class consumers opt OUT when
    ``side_known`` is False (they can't meaningfully explain a side-less
    loss) while counting subscribers still receive it. Defaults True so
    every existing caller and historical PG row is treated as side-known.
    """

    contract_id: str
    predicted_prob: float
    outcome: bool
    realized_pnl_cents: int
    side: str
    domain: str
    settled_at: datetime
    trace_id: str | None = None
    side_known: bool = True
    # Scalar-bracket geometry carried through to outcome rows so the tournament
    # and audits can distinguish a between-bracket settle from a threshold one.
    # Optional + None (trace_id precedent): legacy callers and historical PG/JSONL
    # rows deserialize unchanged.
    strike_type: str | None = None  # "greater" | "less" | "between" | "custom"
    floor_strike: float | None = None
    cap_strike: float | None = None
    # ADR-021 P1-1 provenance spine — carried prediction→settlement so the
    # alpha_event_ledger can join a settlement back to the (model_id,
    # model_version) that produced it (the root gap: settlements are model-blind
    # today). Optional + None (trace_id precedent): every existing caller and
    # historical PG/JSONL row deserializes unchanged. MUST be mirrored in BOTH
    # ``_serialize_settlement`` AND ``_deserialize_settlement`` (pg_event_bus.py)
    # and ``replay_events`` below, or the fields silently strip cross-process —
    # the documented strike_type round-trip trap.
    prediction_id: str | None = None
    model_id: str | None = None
    model_version: int | None = None
    opened_at: datetime | None = None  # = originating Signal.created_at
    entry_price_cents: int | None = None
    edge_cents: int | None = None
    regime_id: str | None = None
    cost_cents: int | None = None  # venue CostModel/TCA; NULL = un-costed (gross)
    # ADR-021 #52-weather (DECISION 1): the TRUE realized scalar the contract settled
    # against (e.g. the actual NWS daily-high temp in degrees), carried so the weather
    # CRPS scorer scores against the real value, not a value reconstructed from which
    # strikes settled (the boundary derivation is NOT ladder-density invariant). The
    # settler stamps it from the SAME observation it used to compute the YES/NO outcome,
    # so y is consistent-by-construction with the settled step. Optional + None
    # (trace_id precedent): every existing caller and historical PG/JSONL row
    # deserializes unchanged. MUST be mirrored in ``replay_events`` below AND in
    # ``pg_event_bus._serialize_settlement`` / ``_deserialize_settlement`` or it
    # silently strips cross-process (the documented strike_type round-trip trap).
    realized_value: float | None = None
    # WS-3 (master measurement plan): contracts FILLED for this settlement — the
    # missing input that let ``AlphaEventLedger._derive_cost_cents`` return None on
    # every live row, leaving cost_cents NULL ledger-wide and every gross-vs-net
    # comparison biased exactly where ADR-027's fee-honesty hunt lives. Populated
    # only by genuine position settles (the fill qty captured BEFORE
    # ``PnLTracker.settle_contract`` deletes the position); forecast-sweep and
    # crypto record-only publishes carry None (no position ⇒ no fee — and
    # ``FORECAST_SETTLE_REASONS`` refuses cost derivation for them anyway).
    # New-rows-forward: historical NULLs stay NULL. Optional + None (trace_id
    # precedent). MUST be mirrored in ``replay_events`` below AND in
    # ``pg_event_bus._serialize_settlement`` / ``_deserialize_settlement`` or it
    # silently strips cross-process (the documented strike_type round-trip trap).
    quantity: int | None = None
    # Immutable prediction target and separately fetched final scalar evidence.
    # Optional for legacy/non-weather events; never infer historical geometry.
    weather_target: dict[str, Any] | None = None
    realized_source: dict[str, Any] | None = None

    @property
    def prob_yes(self) -> float | None:
        """``predicted_prob`` normalized to YES-space, or ``None`` if unknowable.

        THE SPACE MISMATCH THIS EXISTS TO FIX (#1682, the #1161 side-flip class
        on the settle path): position publishers stamp ``predicted_prob`` from
        ``Signal.model_prob``, which is SIDE-relative — proven AT THE SOURCE,
        not inferred: ``directional.py``'s NO branch executes
        ``model_prob = 1.0 - model_prob``, and the ADR-021 #24 comment above it
        documents both spaces (the ledger deliberately snapshots the UNflipped
        ``forecast_prob`` because the flipped value corrupted measurement —
        this property is the same fix the bus path never got). Corroborated on
        31,140 live NO-side ledger rows: contract-space P(YES) ≈ 0.21 against
        YES ≈ 43¢, i.e. the side-relative value stamped on the bus was ≈ 0.79.

        PUBLISHER CONTRACT (panel round 2): ``predicted_prob`` with an explicit
        ``side="no"`` MUST be side-relative — never publish a YES-space
        probability with ``side="no"``, or this property double-flips it.

        ``outcome`` however is YES-space at every publisher (the settle
        sweep's ``favorable`` comes from the settler's ``== "yes"``; the trade
        logger param at the same site is literally named ``outcome_yes``).

        Consequence of pairing them raw: every NO trade contributes an
        ANTI-correlated observation by construction — a skilled model buys NO
        when P(YES) is low, i.e. HIGH predicted_prob paired with outcome=0. A
        mixed YES/NO book from a good model therefore shows Pearson r ≈ 0 and
        garbage Brier — exactly the false ``model_degradation`` alert stream
        this repaired (r ∈ [-0.06, +0.09], Brier 0.29-0.34, #1682).

        Every statistical consumer that pairs a probability against
        ``outcome`` MUST use this property, not ``predicted_prob``.
        ``predicted_prob`` stays side-relative on the wire deliberately —
        8 publish sites and historical PG/JSONL rows deserialize unchanged,
        and ``trade_reviewer`` renders it next to ``Side:`` where the
        side-relative reading is the natural one.

        Returns ``None`` when ``side_known`` is False — the space is
        unknowable and a consumer must SKIP the row, not guess. Only an
        explicit ``side == "no"`` flips: the observe-only ledger republishes
        hardcode ``side="yes"`` with a contract-space forecast (pass-through
        correct), and non-binary domains use other side vocabularies that
        must not be flipped by accident.
        """
        if not self.side_known:
            return None
        if str(self.side).strip().lower() == "no":
            return 1.0 - self.predicted_prob
        return self.predicted_prob


@dataclass(frozen=True)
class MarkToMarketEvent:
    """Immutable record of a daily mark-to-market settlement.

    Distinct from ``SettlementEvent`` — futures positions do not have a
    binary outcome. ``settlement_price_cents`` is the official daily settle
    published by the exchange; ``daily_pnl_cents`` is the variation
    transferred between long and short for the session; ``cumulative_pnl_cents``
    is running per-position P&L since open.

    Subscribers (``PnLTracker``, ``MarginManager``, ``DrawdownMonitor``,
    ``VolatilityTracker``) read this stream to keep equity, margin
    utilization, and vol-targeting features fresh on a daily cadence —
    independent of when individual positions are opened or closed.
    """

    instrument_id: str  # canonical id from sibyl.markets.instruments.instrument_id()
    contract_id: str  # legacy lookup key (e.g. "ESM26")
    settlement_date: date
    settlement_price_cents: int
    prior_settlement_cents: int
    quantity: int  # signed: + long, - short
    daily_pnl_cents: int  # = (settlement - prior) * qty * point_value, computed by publisher
    cumulative_pnl_cents: int  # running total since position opened
    margin_change_cents: int  # variation margin moved (= daily_pnl_cents in cash terms)
    venue: str  # "ibkr", "bybit", etc.
    settled_at: datetime  # wall-clock time the mark was published


@runtime_checkable
class SettlementSubscriber(Protocol):
    """Any object with an ``on_settlement`` method."""

    def on_settlement(self, event: SettlementEvent) -> None: ...


@runtime_checkable
class MtmSubscriber(Protocol):
    """Any object with an ``on_mark_to_market`` method.

    Distinct from ``SettlementSubscriber`` so a single class can implement
    both protocols without ambiguity.
    """

    def on_mark_to_market(self, event: MarkToMarketEvent) -> None: ...


@dataclass(frozen=True)
class PublicationReceipt:
    """A completed durable admission, separate from consumer completion."""

    event_key: str
    durable: bool = True


class SettlementBus:
    """Publish settlement events to registered subscribers."""

    _MAX_RETRIES = 3
    _MAX_RETRY_QUEUE = 1000

    def __init__(self, *, persistence_path: Path | str | None = None) -> None:
        self._subscribers: list[SettlementSubscriber] = []
        self._subscribers_by_id: dict[str, SettlementSubscriber] = {}
        self._subscriber_ids: dict[int, str] = {}
        self._mtm_subscribers: list[MtmSubscriber] = []
        # ADR-021 #52-weather: parallel MEASUREMENT channel for outcomes of contracts we
        # FORECAST but never traded (pre-gate forecast recording). Only the ledger
        # back-fill + the scoreboard subscribe here, so a forecast-only outcome NEVER
        # reaches the money / validator / anomaly / drift / domain-Bayesian subscribers
        # on the main channel (panel-endorsed parallel-channel design, mirrors
        # ``_mtm_subscribers``). Reuses ``SettlementEvent`` + ``on_settlement`` — a
        # measurement event IS a settlement of a forecast, just a restricted audience.
        self._measurement_subscribers: list[SettlementSubscriber] = []
        self._total_failures: int = 0
        self._total_mtm_failures: int = 0
        self._total_overflow_drops: int = 0
        self._retry_queue: deque[tuple[SettlementEvent, SettlementSubscriber, int]] = deque(
            maxlen=self._MAX_RETRY_QUEUE,
        )
        # Claimed deliveries stay visible to persistence until callbacks finish.
        self._retry_inflight: deque[tuple[SettlementEvent, SettlementSubscriber, int]] = deque()
        self._retry_draining = False
        self._lock = threading.Lock()
        # Keep unclaimed startup rows verbatim, even if this version cannot
        # interpret them. New publication must not erase unresolved evidence.
        self._persisted_rows: list[str] = []
        self._persistence_read_failed = False
        self._persistence_failures = 0
        # Persistence: write unresolved events to this file, replay on restart
        self._persistence_path: Path | None = Path(persistence_path) if persistence_path else None
        if self._persistence_path is not None:
            self._persistence_path.parent.mkdir(parents=True, exist_ok=True)
            self._replay_persisted()

    def subscribe(
        self, subscriber: SettlementSubscriber, *, subscriber_id: str | None = None
    ) -> None:
        """Register a main-channel subscriber without invoking it.

        An explicit stable ID opts into targeted restart recovery. The caller
        owns its meaning across releases; never reuse it for a different
        logical consumer. Class names and registration order are not identities.
        Anonymous registrations retain the existing in-process retry behavior.
        """
        if subscriber_id is not None and (
            not isinstance(subscriber_id, str)
            or not subscriber_id
            or subscriber_id != subscriber_id.strip()
        ):
            raise ValueError("subscriber_id must be a nonempty, unpadded string")
        with self._lock:
            if subscriber_id is not None and subscriber_id in self._subscribers_by_id:
                raise ValueError(f"subscriber_id already registered: {subscriber_id}")
            if id(subscriber) in self._subscriber_ids or (
                subscriber_id is not None and any(sub is subscriber for sub in self._subscribers)
            ):
                raise ValueError("subscriber already registered; identity cannot be reassigned")
            if subscriber_id is not None:
                self._subscribers_by_id[subscriber_id] = subscriber
                self._subscriber_ids[id(subscriber)] = subscriber_id
            self._subscribers.append(subscriber)
        logger.info("settlement_subscribe %s", type(subscriber).__name__)

    def subscribe_mtm(self, subscriber: MtmSubscriber) -> None:
        """Register for daily mark-to-market events (Phase 1 of futures
        expansion). Subscribers may implement both ``SettlementSubscriber``
        and ``MtmSubscriber`` and call both ``subscribe`` and ``subscribe_mtm``;
        the two channels are independent."""
        with self._lock:
            self._mtm_subscribers.append(subscriber)
        logger.info("mtm_subscribe %s", type(subscriber).__name__)

    def subscribe_measurement(self, subscriber: SettlementSubscriber) -> None:
        """Register for MEASUREMENT-channel settlements (ADR-021 #52-weather): outcomes
        of FORECAST-only contracts (predicted but never traded). This channel exists so a
        forecast-only outcome reaches ONLY the CRPS scoreboard's recompute trigger and
        never the main-channel money / learning / domain subscribers (which a ``pnl=0``
        settlement on an un-traded contract would pollute). The ledger is back-filled
        DIRECTLY by the settle sweep (``mark_settled_forecasts`` — every open row per
        contract, failure-aware), so it does NOT subscribe here. Lock-guarded to mirror
        ``publish_measurement`` (the publish snapshots this list under ``_lock``)."""
        with self._lock:
            self._measurement_subscribers.append(subscriber)
        logger.info("measurement_subscribe %s", type(subscriber).__name__)

    def publish(self, event: SettlementEvent) -> PublicationReceipt | None:
        # Callbacks, including retries, must run outside the state lock.
        with self._lock:
            subs = list(self._subscribers)
        self._drain_retry_queue()

        logger.debug(
            "settlement_publish %s to %d subscribers",
            event.contract_id,
            len(subs),
        )

        failed: list[str] = []
        for sub in subs:
            try:
                sub.on_settlement(event)
            except Exception:
                failed.append(type(sub).__name__)
                logger.exception(
                    "Subscriber %s failed on %s",
                    type(sub).__name__,
                    event.contract_id,
                )
                with self._lock:
                    self._enqueue_retry(event, sub, 1)
        if failed:
            with self._lock:
                self._total_failures += len(failed)
            logger.warning(
                "settlement_delivery_failures: %d/%d subscribers failed for %s: %s",
                len(failed),
                len(subs),
                event.contract_id,
                ", ".join(failed),
            )
        # Best-effort snapshot: a crash before this point can still lose work.
        self._persist_queue()
        return None

    def publish_mtm(self, event: MarkToMarketEvent) -> None:
        """Publish a daily mark-to-market event to MTM subscribers.

        Exception isolation matches ``publish``: a crashing subscriber does
        not block siblings. Unlike ``publish``, no retry queue is used —
        MTM events are idempotent at the (instrument, settlement_date) key,
        so a re-publish at the next session close re-surfaces the same
        information; the upstream ``MarkToMarketSettler`` (Phase 1 chunk D)
        is responsible for at-least-once delivery semantics.
        """
        with self._lock:
            subs = list(self._mtm_subscribers)

        logger.debug(
            "mtm_publish %s (%s) to %d subscribers",
            event.instrument_id,
            event.settlement_date.isoformat(),
            len(subs),
        )

        failed: list[str] = []
        for sub in subs:
            try:
                sub.on_mark_to_market(event)
            except Exception:
                failed.append(type(sub).__name__)
                logger.exception(
                    "MTM subscriber %s failed on %s/%s",
                    type(sub).__name__,
                    event.instrument_id,
                    event.settlement_date.isoformat(),
                )
        if failed:
            with self._lock:
                self._total_mtm_failures += len(failed)
            logger.warning(
                "mtm_delivery_failures: %d/%d subscribers failed for %s: %s",
                len(failed),
                len(subs),
                event.instrument_id,
                ", ".join(failed),
            )

    def publish_measurement(self, event: SettlementEvent) -> PublicationReceipt | None:
        """Publish a FORECAST-only outcome to the MEASUREMENT channel (ADR-021
        #52-weather). Delivered ONLY to ``subscribe_measurement`` subscribers (ledger
        back-fill + scoreboard) — never to the main settlement subscribers, so a
        contract we forecast but never traded does not register as a "settlement" in the
        money / validator / anomaly / drift / domain-Bayesian subsystems.

        Reuses ``on_settlement`` (a measurement event IS a settlement of a forecast).
        Exception isolation matches ``publish``; no retry queue — the upstream sweep
        re-emits on the next cycle for any contract still un-settled in the ledger, and
        ``mark_settled`` is idempotent (``settled_at IS NULL`` guard)."""
        with self._lock:
            subs = list(self._measurement_subscribers)

        logger.debug("measurement_publish %s to %d subscribers", event.contract_id, len(subs))

        failed: list[str] = []
        for sub in subs:
            try:
                sub.on_settlement(event)
            except Exception:
                failed.append(type(sub).__name__)
                logger.exception(
                    "Measurement subscriber %s failed on %s",
                    type(sub).__name__,
                    event.contract_id,
                )
        if failed:
            logger.warning(
                "measurement_delivery_failures: %d/%d subscribers failed for %s: %s",
                len(failed),
                len(subs),
                event.contract_id,
                ", ".join(failed),
            )

        return None

    def _enqueue_retry(
        self,
        event: SettlementEvent,
        sub: SettlementSubscriber,
        attempt: int,
    ) -> None:
        """Append to retry queue with overflow detection.

        The deque has a fixed maxlen. When full, deque silently drops the
        OLDEST entry, which is exactly the scenario audit H-I5 flagged as
        a silent data loss. We now detect this explicitly and log CRITICAL.
        """
        if len(self._retry_queue) >= self._MAX_RETRY_QUEUE:
            dropped_event, dropped_sub, _ = self._retry_queue[0]
            self._total_overflow_drops += 1
            logger.critical(
                "settlement_bus retry queue OVERFLOW (size=%d): dropping oldest "
                "event %s → %s. Total drops: %d. Consider increasing "
                "_MAX_RETRY_QUEUE or investigating stuck subscribers.",
                self._MAX_RETRY_QUEUE,
                dropped_event.contract_id,
                type(dropped_sub).__name__,
                self._total_overflow_drops,
            )
        self._retry_queue.append((event, sub, attempt))

    def _drain_retry_queue(self) -> None:
        """Claim one batch, invoke without locks, then reconcile each delivery."""
        with self._lock:
            if self._retry_draining or not self._retry_queue:
                return
            self._retry_draining = True
            self._retry_inflight.extend(self._retry_queue)
            self._retry_queue.clear()
            pending = list(self._retry_inflight)
        try:
            for event, sub, attempt in pending:
                failed = False
                try:
                    sub.on_settlement(event)
                    logger.info(
                        "Retry succeeded: %s → %s (attempt %d)",
                        event.contract_id,
                        type(sub).__name__,
                        attempt,
                    )
                except Exception:
                    failed = True
                with self._lock:
                    if failed and attempt < self._MAX_RETRIES:
                        self._enqueue_retry(event, sub, attempt + 1)
                    elif failed:
                        logger.error(
                            "Retry exhausted (%d attempts): %s → %s, discarding",
                            self._MAX_RETRIES,
                            event.contract_id,
                            type(sub).__name__,
                        )
                    self._retry_inflight.popleft()
        finally:
            with self._lock:
                # Preserve unfinished deliveries if a BaseException interrupts
                # the loop. Normal subscriber Exceptions are isolated above.
                for delivery in self._retry_inflight:
                    self._enqueue_retry(*delivery)
                self._retry_inflight.clear()
                self._retry_draining = False

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def mtm_subscriber_count(self) -> int:
        return len(self._mtm_subscribers)

    @property
    def total_failures(self) -> int:
        """Total number of failed subscriber deliveries since creation."""
        return self._total_failures

    @property
    def total_mtm_failures(self) -> int:
        """Total number of failed MTM subscriber deliveries since creation."""
        return self._total_mtm_failures

    @property
    def total_overflow_drops(self) -> int:
        """Count of events silently dropped due to retry-queue overflow.
        Should always be 0 in a healthy system."""
        return self._total_overflow_drops

    @property
    def retry_queue_depth(self) -> int:
        """Current number of events pending retry."""
        with self._lock:
            return len(self._retry_queue)

    def stats(self) -> dict[str, int]:
        """Metrics snapshot for monitoring dashboards."""
        with self._lock:
            return {
                "subscriber_count": len(self._subscribers),
                "mtm_subscriber_count": len(self._mtm_subscribers),
                "total_failures": self._total_failures,
                "total_mtm_failures": self._total_mtm_failures,
                "retry_queue_depth": len(self._retry_queue),
                "retry_inflight": len(self._retry_inflight),
                "retry_queue_capacity": self._MAX_RETRY_QUEUE,
                "total_overflow_drops": self._total_overflow_drops,
                "unclaimed_pending": len(self._persisted_rows),
                "persistence_failures": self._persistence_failures,
                "persistence_read_failed": int(self._persistence_read_failed),
            }

    # ── Persistence ─────────────────────────────────────────────────

    def _pending_rows_locked(self) -> list[str]:
        """Snapshot unclaimed, claimed and waiting deliveries under the state lock."""
        rows = list(self._persisted_rows)
        for event, sub, attempt in (*self._retry_inflight, *self._retry_queue):
            payload = asdict(event)
            payload["settled_at"] = event.settled_at.isoformat()
            payload["opened_at"] = event.opened_at.isoformat() if event.opened_at else None
            rows.append(
                json.dumps(
                    {
                        "schema_version": 1,
                        "channel": "settlement",
                        "subscriber_id": self._subscriber_ids.get(id(sub)),
                        "subscriber_type": type(sub).__name__,
                        "event": payload,
                        "attempt": attempt,
                    }
                )
            )
        return rows

    def _persist_queue(self) -> None:
        """Atomically replace the single-owner snapshot; failures stay observable.

        A replacement failure leaves the previous file intact and unresolved
        deliveries in memory. It cannot guarantee restart recovery for newly
        queued work until a later successful snapshot. No fsync guarantee.
        """
        if self._persistence_path is None:
            return
        try:
            with self._lock:
                if self._persistence_read_failed:
                    # An unreadable old snapshot is evidence, not an empty queue.
                    logger.error("settlement_bus snapshot disabled after startup read failure")
                    return
                rows = self._pending_rows_locked()
                tmp_path = self._persistence_path.with_suffix(
                    self._persistence_path.suffix + ".tmp"
                )
                with open(tmp_path, "w") as f:
                    for row in rows:
                        f.write(row + "\n")
                tmp_path.replace(self._persistence_path)
        except Exception:
            with self._lock:
                self._persistence_failures += 1
            logger.warning("settlement_bus persist failed", exc_info=True)

    def _replay_persisted(self) -> None:
        """Retain startup records before any new publication can replace the file."""
        if self._persistence_path is None:
            return
        try:
            self._persisted_rows = [
                line for line in self._persistence_path.read_text().splitlines() if line.strip()
            ]
            if self._persisted_rows:
                logger.warning(
                    "settlement_bus: %d unclaimed deliveries at %s; register stable IDs "
                    "then call replay_pending(). Legacy/unknown rows require manual recovery.",
                    len(self._persisted_rows),
                    self._persistence_path,
                )
        except FileNotFoundError:
            pass
        except Exception:
            self._persistence_read_failed = True
            self._persistence_failures += 1
            logger.error(
                "settlement_bus startup read failed; snapshot replacement disabled", exc_info=True
            )

    def replay_pending(self) -> None:
        """Retry compatible main-channel deliveries for registered stable IDs.

        Call after registration. Claims are atomic with respect to concurrent
        publication/recovery; callbacks run outside the state lock. Unknown,
        legacy and malformed rows remain unclaimed and persisted. Capacity
        overflow during recovery defers rows instead of dropping old records.
        This uses the normal retry budget and is not an exactly-once guarantee.
        """
        with self._lock:
            remaining = []
            for row in self._persisted_rows:
                if len(self._retry_queue) >= self._MAX_RETRY_QUEUE:
                    remaining.append(row)
                    continue
                try:
                    item = json.loads(row)
                    if (
                        type(item.get("schema_version")) is not int
                        or item["schema_version"] != 1
                        or item.get("channel") != "settlement"
                        or not isinstance(item.get("subscriber_id"), str)
                        or type(item.get("attempt")) is not int
                        or not 1 <= item["attempt"] <= self._MAX_RETRIES
                    ):
                        remaining.append(row)
                        continue
                    sub = self._subscribers_by_id.get(item["subscriber_id"])
                    if sub is None:
                        remaining.append(row)
                        continue
                    self._validate_replay_event(item["event"])
                    event = self._deserialize_event(item["event"])
                    self._enqueue_retry(event, sub, item["attempt"])
                except (KeyError, TypeError, ValueError, AttributeError):
                    logger.warning("settlement_bus retaining incompatible pending delivery")
                    remaining.append(row)
            self._persisted_rows = remaining
        try:
            self._drain_retry_queue()
        finally:
            self._persist_queue()

    def replay_events(self) -> list[SettlementEvent]:
        """Inspect readable unresolved events without acknowledging any delivery.

        This compatibility helper may return the same event more than once
        (one failed delivery per subscriber). Do not broadcast its result;
        use replay_pending() for targeted recovery. Unreadable rows remain in
        the snapshot for manual recovery and do not hide later readable rows.
        """
        with self._lock:
            rows = self._pending_rows_locked()
        events = []
        for row in rows:
            try:
                events.append(self._deserialize_event(json.loads(row)["event"]))
            except (KeyError, TypeError, ValueError, AttributeError):
                logger.warning("settlement_bus cannot inspect pending delivery; retained")
        return events

    @staticmethod
    def _validate_replay_event(ev: dict) -> None:
        """Fail closed before invoking consumers with a version-1 stored event.

        Dataclass construction does not enforce annotations: e.g. the JSON
        string "false" is truthy to a calibration subscriber. Inspection stays
        compatible with legacy payloads; automatic recovery requires valid
        scalars and timezone-aware timestamps. Optional absent/None fields and
        the historical quantity-to-None sanitizer remain supported.
        """
        if not isinstance(ev, dict):
            raise ValueError("event must be an object")
        for name in ("contract_id", "domain"):
            if not isinstance(ev[name], str) or not ev[name].strip():
                raise ValueError(f"{name} must be a nonblank string")
        if type(ev["outcome"]) is not bool or type(ev.get("side_known", True)) is not bool:
            raise ValueError("outcome and side_known must be booleans")
        # LiveTrader publishes an empty side when inference is impossible so
        # money/counting consumers still receive the settlement. Only the exact
        # empty string plus an explicit false marker carries that contract.
        side = ev["side"]
        if not isinstance(side, str) or (
            not side.strip() and not (side == "" and ev.get("side_known") is False)
        ):
            raise ValueError("side must be nonblank unless explicitly unknown and empty")
        probability = ev["predicted_prob"]
        if (
            type(probability) not in (int, float)
            or not 0 <= probability <= 1
            or not math.isfinite(probability)
        ):
            raise ValueError("predicted_prob must be finite and within [0, 1]")
        if type(ev["realized_pnl_cents"]) is not int:
            raise ValueError("realized_pnl_cents must be integer cents")
        for name in ("entry_price_cents", "edge_cents", "cost_cents", "model_version"):
            value = ev.get(name)
            if value is not None and type(value) is not int:
                raise ValueError(f"{name} must be an integer or null")
        if ev.get("model_version") is not None and ev["model_version"] < 0:
            raise ValueError("model_version must be nonnegative")
        for name in ("trace_id", "prediction_id", "model_id", "regime_id", "strike_type"):
            value = ev.get(name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be a string or null")
        for name in ("floor_strike", "cap_strike", "realized_value"):
            value = ev.get(name)
            if value is not None and (
                type(value) not in (int, float)
                or (isinstance(value, float) and not math.isfinite(value))
            ):
                raise ValueError(f"{name} must be finite or null")
        for name in ("settled_at", "opened_at"):
            value = ev.get(name)
            if name == "opened_at" and value is None:
                continue
            if not isinstance(value, str) or datetime.fromisoformat(value).utcoffset() is None:
                raise ValueError(f"{name} must be a timezone-aware ISO timestamp")

    @staticmethod
    def _deserialize_event(ev: dict) -> SettlementEvent:
        """Decode the event payload identically for inspection and recovery."""
        return SettlementEvent(
            contract_id=ev["contract_id"],
            predicted_prob=ev["predicted_prob"],
            outcome=ev["outcome"],
            realized_pnl_cents=ev["realized_pnl_cents"],
            side=ev["side"],
            domain=ev["domain"],
            settled_at=datetime.fromisoformat(ev["settled_at"]),
            # Optional fields: _persist_queue uses asdict() which
            # serializes ALL of these, so replay must read them back
            # or a crash-restart silently strips trace_id/side_known
            # AND the bracket geometry (the remediation's payload).
            trace_id=ev.get("trace_id"),
            side_known=ev.get("side_known", True),
            strike_type=ev.get("strike_type"),
            floor_strike=ev.get("floor_strike"),
            cap_strike=ev.get("cap_strike"),
            # ADR-021 provenance spine — same trap: asdict() in
            # _persist_queue serializes ALL of these, so replay
            # MUST read them back or a crash-restart silently
            # strips the model→settlement join.
            prediction_id=ev.get("prediction_id"),
            model_id=ev.get("model_id"),
            model_version=ev.get("model_version"),
            opened_at=(datetime.fromisoformat(ev["opened_at"]) if ev.get("opened_at") else None),
            entry_price_cents=ev.get("entry_price_cents"),
            edge_cents=ev.get("edge_cents"),
            regime_id=ev.get("regime_id"),
            cost_cents=ev.get("cost_cents"),
            # ADR-021 #52-weather: same asdict()-serializes-all trap —
            # read it back or a crash-restart strips the realized value.
            realized_value=ev.get("realized_value"),
            weather_target=ev.get("weather_target"),
            realized_source=ev.get("realized_source"),
            # WS-3: same trap — dropping it here would strip the fee
            # input on crash-restart replay.
            quantity=coerce_quantity(ev.get("quantity")),
        )
