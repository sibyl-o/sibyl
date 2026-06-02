"""SHADOW-gated mark-to-market producer for the paper ledger (ADR-009 A2).

Bridges the futures daily-variation stream onto the append-only event log: a
:class:`~sibyl.learning.settlement_bus.MtmSubscriber` that, when
``SIBYL_PAPER_LEDGER_SHADOW=1``, appends one ``mtm`` :class:`LedgerEvent` per
:class:`~sibyl.learning.settlement_bus.MarkToMarketEvent` — the daily variation
margin in ``realized_pnl_cents``. The fold (``fold_to_tracker``) already consumes
``mtm`` via ``record_mtm``, so once this subscriber is registered the futures
book's daily P&L is captured by construction — completing ledger coverage for
the one book that realizes via variation margin rather than FIFO open/close
fills (every other book is covered by the fill/settlement/adjustment producers).

Registered on the bus in ``factory.build_settlement_bus`` for the futures
domain. Fail-soft + off by default: nothing is written unless SHADOW is on, and
an append failure never propagates back to the publisher. The upstream
``MarkToMarketSettler`` is only driven from backtests today, so this is
ready-but-dormant on the live path — it starts logging the moment daily-MTM
futures accounting goes live.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from sibyl.learning.paper_ledger import LedgerEvent, append_event

if TYPE_CHECKING:
    from sibyl.learning.settlement_bus import MarkToMarketEvent

logger = logging.getLogger(__name__)


class LedgerMtmSubscriber:
    """Appends one ``mtm`` ledger event per daily mark, behind SHADOW.

    ``domain`` / ``account`` tag the events to the book they belong to (the
    paper futures book by default). ``db`` is injectable for tests; ``None``
    uses the shared pool via ``append_event``.
    """

    def __init__(
        self,
        *,
        domain: str = "futures",
        account: str = "paper",
        db: object | None = None,
    ) -> None:
        self._domain = domain
        self._account = account
        self._db = db

    def on_mark_to_market(self, event: MarkToMarketEvent) -> None:
        if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
            return
        try:
            append_event(
                LedgerEvent(
                    domain=self._domain,
                    account=self._account,
                    event_type="mtm",
                    contract_id=event.contract_id,
                    # signed quantity → side; magnitude in quantity (informational —
                    # the fold maps mtm via realized_pnl_cents only).
                    side="buy" if event.quantity >= 0 else "sell",
                    quantity=abs(event.quantity),
                    price_cents=event.settlement_price_cents,
                    realized_pnl_cents=event.daily_pnl_cents,
                    occurred_at=event.settled_at,
                    # Idempotent at the (instrument, settlement_date) key — a
                    # re-publish of the same session's mark is a no-op.
                    idempotency_key=f"mtm|{event.instrument_id}|{event.settlement_date.isoformat()}",
                ),
                db=self._db,
            )
        except Exception:  # noqa: BLE001 — shadow path must never break settlement
            logger.debug("paper_ledger mtm shadow append failed", exc_info=True)
