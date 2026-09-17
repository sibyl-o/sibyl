"""Settlement → lessons store write-back subscriber.

Closes the loop the consolidation plan (2026-05-24, Phase 4A) opens up:
every settled position with |realized_pnl_cents| > LESSON_THRESHOLD lands
in the cross-side ``lessons`` table so the weekly synthesizer + lessons MCP
search have real outcome data to learn from.

Pre-PR-#361 this was infeasible — the settlement bridge wasn't writing
validator outcomes for binary domains, the tournament rec publisher had
no wiring, and the settlement stream was effectively dark for non-equity
flows. Post-#361 we have a clean stream of ``SettlementEvent`` objects
from ``SettlementBus``; this subscriber is a thin bridge between that
stream and ``LessonsStore``.

Design choices
--------------
* **Threshold** — `|realized_pnl_cents| > 500` (= $5) by default. Sub-cent
  noise isn't worth a row; the threshold is a configurable knob.
* **Kind** — uses the existing ``routine_outcome`` kind (PG CHECK constraint
  in migration 011 doesn't allow new values without a migration). Source
  ``auto:settlement_writeback`` is the real discriminator. Future migration
  could split ``settlement_outcome`` out.
* **Source format** — ``auto:settlement_writeback`` follows the
  ``<host>:<actor>`` convention from ``lessons.py`` (``host=auto`` for
  non-human writes).
* **Fail-soft** — never raises from ``on_settlement``. The bus already
  isolates exceptions but defense in depth keeps the trader from being
  taken down by a transient PG failure.
* **No DB pool blocking on the hot path** — the write goes through
  ``LessonsStore`` which holds the connection only briefly; the bus is
  called from the trader thread so the call must be quick.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


DEFAULT_LESSON_THRESHOLD_CENTS = 500  # $5 absolute realized pnl
SOURCE_TAG = "auto:settlement_writeback"
KIND = "routine_outcome"


class LessonsWritebackSubscriber:
    """Subscribes to ``SettlementBus``; writes a lesson row per significant settlement.

    Construct once at trader startup and hand to ``SettlementBus.subscribe()``.
    The lessons store is resolved lazily on first event so unit tests that
    don't touch PG don't pay the import cost.
    """

    def __init__(
        self,
        *,
        threshold_cents: int | None = None,
        store: object | None = None,
        source: str = SOURCE_TAG,
    ) -> None:
        if threshold_cents is None:
            try:
                threshold_cents = int(
                    os.environ.get(
                        "SIBYL_LESSONS_THRESHOLD_CENTS",
                        str(DEFAULT_LESSON_THRESHOLD_CENTS),
                    )
                )
            except ValueError:
                threshold_cents = DEFAULT_LESSON_THRESHOLD_CENTS
        self.threshold_cents = int(threshold_cents)
        self._store = store
        self._source = source
        self._writes = 0
        self._skipped_below_threshold = 0
        self._errors = 0

    @property
    def stats(self) -> dict[str, int]:
        """Counters for ops dashboard / diagnostics."""
        return {
            "writes": self._writes,
            "skipped_below_threshold": self._skipped_below_threshold,
            "errors": self._errors,
            "threshold_cents": self.threshold_cents,
        }

    def _get_store(self) -> object | None:
        """Lazy resolution of ``LessonsStore`` — None when PG unavailable."""
        if self._store is not None:
            return self._store
        try:
            from sibyl.learning.lessons import LessonsStore

            self._store = LessonsStore()
            return self._store
        except Exception:  # noqa: BLE001 - PG unavailable, monitoring offline, etc.
            logger.debug("LessonsStore unavailable", exc_info=True)
            return None

    def on_settlement(self, event: SettlementEvent) -> None:
        """Write a lesson row for every settlement above threshold.

        Defensive — catches every exception. ``SettlementBus`` isolates
        subscriber failures but the trader thread should never see one.
        """
        self.on_settlement_durable(event)

    def on_settlement_durable(self, event: SettlementEvent) -> bool:
        """Require a committed lesson, or an explicit below-threshold skip.

        LessonsStore.write returns after the PG transaction commits; its vector
        sidecar is best effort. There is no effect idempotency key: a crash after
        commit but before the bus receipt may insert another lesson on replay.
        """
        try:
            if abs(int(event.realized_pnl_cents)) <= self.threshold_cents:
                self._skipped_below_threshold += 1
                return True

            store = self._get_store()
            if store is None:
                self._errors += 1
                return False

            summary = self._compose_summary(event)
            detail = self._compose_detail(event)
            links = self._compose_links(event)

            # write() is the lesson store's public CRUD. Domain is the trading
            # domain (equities/crypto/...), source is auto:settlement_writeback,
            # kind is routine_outcome (see module docstring).
            store.write(  # type: ignore[attr-defined]
                source=self._source,
                kind=KIND,
                summary=summary,
                detail=detail,
                domain=event.domain,
                links=links,
            )
            self._writes += 1
            return True
        except Exception:  # noqa: BLE001 - defense in depth, must not propagate
            logger.warning("lessons writeback failed", exc_info=True)
            self._errors += 1
            return False

    @staticmethod
    def _compose_summary(event: SettlementEvent) -> str:
        sign = "win" if event.realized_pnl_cents > 0 else "loss"
        dollars = abs(event.realized_pnl_cents) / 100.0
        # Truncate contract_id to keep summary scannable; full id is in detail.
        cid = event.contract_id if len(event.contract_id) <= 40 else event.contract_id[:37] + "..."
        return (
            f"settlement {sign} ${dollars:.2f} on {cid} "
            f"(pred={event.predicted_prob:.2f}, outcome={'Y' if event.outcome else 'N'}, "
            f"side={event.side})"
        )

    @staticmethod
    def _compose_detail(event: SettlementEvent) -> dict[str, object]:
        p_yes = event.prob_yes
        return {
            "contract_id": event.contract_id,
            "predicted_prob": float(event.predicted_prob),
            "outcome": bool(event.outcome),
            "realized_pnl_cents": int(event.realized_pnl_cents),
            "side": event.side,
            "domain": event.domain,
            "settled_at": event.settled_at.isoformat()
            if hasattr(event.settled_at, "isoformat")
            else str(event.settled_at),
            "prediction_error": p_yes - float(event.outcome) if p_yes is not None else None,
        }

    @staticmethod
    def _compose_links(event: SettlementEvent) -> dict[str, object] | None:
        trace_id = getattr(event, "trace_id", None)
        if not trace_id:
            return None
        return {"trace_id": trace_id}
