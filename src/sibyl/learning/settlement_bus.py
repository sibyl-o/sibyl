"""Settlement event bus — lightweight pub/sub for settlement outcomes.

Subscribers implement the SettlementSubscriber protocol (just an
``on_settlement`` method). The bus isolates exceptions so one subscriber
crashing does not block others.

Persistence (audit H-I5 fix):
Failed events are optionally persisted to a JSONL file, and counted (with a
WARNING) at startup. They are NOT replayed: ``replay_events()`` has no caller
(#2418), so an event still pending at shutdown is dropped at the next start.
Queue overflow (maxlen reached) logs CRITICAL — previously silent drop.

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
import os
import threading
from collections import deque
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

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
    # #2349: WHERE the outcome came from, when the settler says so. The weather settler
    # returns it as its 4th tuple element (``venue_determination`` /
    # ``venue_determined_unfinalized``: a verdict COPIED from the venue), and the
    # position path now carries it onto the one ledger row it settles. Without it that
    # row read as a verdict our settler DERIVED, so the agreement check counted the
    # venue agreeing with itself. None for every settler that names no reason (every
    # other domain): those rows keep NULL. Optional + None (trace_id precedent). MUST
    # be mirrored in ``replay_events`` below AND in ``pg_event_bus`` (the strike_type
    # round-trip trap).
    settle_reason: str | None = None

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


class SettlementBus:
    """Publish settlement events to registered subscribers."""

    _MAX_RETRIES = 3
    _MAX_RETRY_QUEUE = 1000

    def __init__(self, *, persistence_path: Path | str | None = None) -> None:
        self._subscribers: list[SettlementSubscriber] = []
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
        self._lock = threading.Lock()
        # Persistence: write unresolved events to this file (counted at startup, NOT
        # replayed: replay_events() has no caller, #2418)
        self._persistence_path: Path | None = Path(persistence_path) if persistence_path else None
        if self._persistence_path is not None:
            self._persistence_path.parent.mkdir(parents=True, exist_ok=True)
            self._replay_persisted()

    def subscribe(self, subscriber: SettlementSubscriber) -> None:
        self._subscribers.append(subscriber)
        logger.info("settlement_subscribe %s", type(subscriber).__name__)

    def subscribe_mtm(self, subscriber: MtmSubscriber) -> None:
        """Register for daily mark-to-market events (Phase 1 of futures
        expansion). Subscribers may implement both ``SettlementSubscriber``
        and ``MtmSubscriber`` and call both ``subscribe`` and ``subscribe_mtm``;
        the two channels are independent."""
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

    def publish(self, event: SettlementEvent) -> None:
        # Snapshot subscriber list and drain retry queue under lock,
        # then release lock before iterating — prevents slow subscribers
        # from blocking other publishers.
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
        # Persist after every publish so nothing is lost across restarts
        self._persist_queue()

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

    def publish_measurement(self, event: SettlementEvent) -> None:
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
        """Attempt to redeliver previously failed events."""
        if not self._retry_queue:
            return
        pending = list(self._retry_queue)
        self._retry_queue.clear()
        for event, sub, attempt in pending:
            try:
                sub.on_settlement(event)
                logger.info(
                    "Retry succeeded: %s → %s (attempt %d)",
                    event.contract_id,
                    type(sub).__name__,
                    attempt,
                )
            except Exception:
                if attempt < self._MAX_RETRIES:
                    self._enqueue_retry(event, sub, attempt + 1)
                else:
                    logger.error(
                        "Retry exhausted (%d attempts): %s → %s, discarding",
                        self._MAX_RETRIES,
                        event.contract_id,
                        type(sub).__name__,
                    )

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
                "retry_queue_capacity": self._MAX_RETRY_QUEUE,
                "total_overflow_drops": self._total_overflow_drops,
            }

    # ── Persistence ─────────────────────────────────────────────────

    def _persist_queue(self) -> None:
        """Write the current retry queue to disk as JSONL.
        Called after each publish. Best-effort — never raises.

        Note: subscribers can't be serialized (they're objects), so we persist
        only (event, attempt) tuples, and nothing re-publishes them: replay_events()
        has no caller (#2418).

        The write goes through ``<file>.<pid>.tmp`` then ``os.replace``. A process that
        dies between the two leaves its ``.tmp`` behind; nothing reads a ``.tmp``, and
        the next write by that path's owner replaces the file itself.
        """
        if self._persistence_path is None:
            return
        try:
            with self._lock:
                items = [
                    {
                        # ADR-021: ``opened_at`` is a datetime like ``settled_at``
                        # — render it via isoformat too or ``json.dumps`` below
                        # raises and the whole retry queue silently fails to
                        # persist (the strike_type round-trip trap, datetime
                        # flavor). ``asdict`` would otherwise hand a raw datetime
                        # to ``json.dumps``.
                        "event": {
                            **{
                                k: v
                                for k, v in asdict(event).items()
                                if k not in ("settled_at", "opened_at")
                            },
                            "settled_at": event.settled_at.isoformat(),
                            "opened_at": (
                                event.opened_at.isoformat() if event.opened_at is not None else None
                            ),
                        },
                        "subscriber_type": type(sub).__name__,
                        "attempt": attempt,
                    }
                    for event, sub, attempt in self._retry_queue
                ]
            # A temp name per PROCESS: two writers of one path must not share it (#2165 c).
            tmp_path = self._persistence_path.with_name(
                f"{self._persistence_path.name}.{os.getpid()}.tmp"
            )
            with open(tmp_path, "w") as f:
                for item in items:
                    f.write(json.dumps(item) + "\n")
            tmp_path.replace(self._persistence_path)
        except Exception:
            logger.warning("settlement_bus persist failed", exc_info=True)

    def _replay_persisted(self) -> None:
        """Count the persistence file's events at startup, and log them.

        Returns None. Nothing re-publishes them: replay_events() has no caller (#2418),
        so the logged events are dropped.
        """
        if self._persistence_path is None or not self._persistence_path.exists():
            return
        try:
            with open(self._persistence_path) as f:
                count = 0
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    count += 1
            if count > 0:
                logger.warning(
                    "settlement_bus: %d events pending from previous session "
                    "at %s; they are not replayed (replay_events() has no caller, #2418).",
                    count,
                    self._persistence_path,
                )
        except Exception:
            logger.warning("settlement_bus replay scan failed", exc_info=True)

    def replay_events(self) -> list[SettlementEvent]:
        """Load pending events from the persistence file.

        Returns:
            List of events that were in the retry queue at last shutdown.
            Caller should re-publish each after all subscribers are registered.
            The persistence file is cleared after a successful read.
        """
        events: list[SettlementEvent] = []
        if self._persistence_path is None or not self._persistence_path.exists():
            return events
        try:
            with open(self._persistence_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    item = json.loads(line)
                    ev = item["event"]
                    events.append(
                        SettlementEvent(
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
                            opened_at=(
                                datetime.fromisoformat(ev["opened_at"])
                                if ev.get("opened_at")
                                else None
                            ),
                            entry_price_cents=ev.get("entry_price_cents"),
                            edge_cents=ev.get("edge_cents"),
                            regime_id=ev.get("regime_id"),
                            cost_cents=ev.get("cost_cents"),
                            # ADR-021 #52-weather: same asdict()-serializes-all trap —
                            # read it back or a crash-restart strips the realized value.
                            realized_value=ev.get("realized_value"),
                            # WS-3: same trap — dropping it here would strip the fee
                            # input on crash-restart replay.
                            quantity=coerce_quantity(ev.get("quantity")),
                            # #2349: same trap — a replayed position settle would
                            # otherwise land its row with settle_reason NULL.
                            settle_reason=ev.get("settle_reason"),
                        )
                    )
            # Clear the file after successful read
            self._persistence_path.unlink()
        except Exception:
            logger.error("settlement_bus replay failed", exc_info=True)
        return events
