"""Daily mark-to-market settler — emits MarkToMarketEvent for held futures positions.

The producer side of the chunk B MTM channel. Once per session close (per venue
because energy / rates / equity index settle at different cutovers), the settler:

  1. Pulls the day's official settlement price for each held futures contract
     from the underlying ``MarketClient``. The interface used is
     ``client.get_settlement_price(instrument, settlement_date)`` — exposed by
     futures-capable clients via the ``FuturesMarketClient`` Protocol.
  2. Computes ``daily_pnl_cents = (settlement - prior) * quantity * multiplier``
     using the position's instrument-aware multiplier, with the sign of the
     side baked in.
  3. Updates the position's running ``cumulative_pnl_cents``.
  4. Publishes a ``MarkToMarketEvent`` per (instrument, venue) onto the
     ``SettlementBus`` MTM channel.

This module deliberately does NOT itself talk to brokers. It takes a
``MarkPriceFetcher`` callable so the unit tests can drive it from a fixture
dict, and the production wiring (Phase 1 chunk D.4 + IBKR client extension)
will inject a fetcher backed by ``IBKRClient.get_settlement_price``.

Idempotency: each (instrument_id, settlement_date) pair is the natural key
for an MTM event. ``MarkToMarketSettler`` tracks the most-recent settlement
date applied per instrument so re-running on the same date is a no-op (the
event still publishes, but ``daily_pnl_cents = 0`` because prior == current).
At-least-once semantics are intentional — subscribers must be idempotent at
the same key (the new ``mtm_events`` table from Alembic 017 will enforce this
with a UNIQUE constraint when chunk D.4 lands).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sibyl.learning.settlement_bus import MarkToMarketEvent, SettlementBus
from sibyl.markets.base import Position, Side

logger = logging.getLogger(__name__)


# Pure function injected by callers — production injects the IBKR-backed
# version, tests inject a fixture dict accessor. Returning None means
# "settlement not yet published for this contract on this date" — the
# settler will skip the position rather than publishing a stale event.
MarkPriceFetcher = Callable[[str, date], int | None]


# Resolves a position's contract id to the canonical instrument_id used in
# the MTM event. Production wiring inflates this from ``FuturesContractRegistry``;
# tests pass a simple lambda.
InstrumentIdResolver = Callable[[Position], str | None]


# ---------------------------------------------------------------------------
# Settler
# ---------------------------------------------------------------------------


@dataclass
class MarkToMarketSettler:
    """Drives daily mark-to-market emission onto a SettlementBus's MTM channel.

    Stateless across runs except for the ``_prior_marks`` cache, which holds
    the most-recent settlement price per instrument so the next run can
    compute daily P&L. The cache survives in-process restarts only — for
    cross-restart durability the caller should hydrate it from the
    ``mtm_events`` table at startup (Phase 1 chunk D.4).
    """

    bus: SettlementBus
    fetch_settlement_price: MarkPriceFetcher
    resolve_instrument_id: InstrumentIdResolver
    venue: str = "ibkr"
    _prior_marks: dict[str, int] = field(default_factory=dict)
    _last_settled_date: dict[str, date] = field(default_factory=dict)
    _cumulative_pnl: dict[str, int] = field(default_factory=dict)

    def settle(
        self,
        positions: list[Position],
        settlement_date: date,
    ) -> list[MarkToMarketEvent]:
        """Run a single EOD settlement pass.

        Walks the held positions, skips non-futures (``resolve_instrument_id``
        returns None), pulls the day's settlement price (skips if None),
        computes daily P&L using the position's multiplier, publishes an
        ``MarkToMarketEvent`` per position, and updates internal caches.

        Returns the list of events published — useful for tests and for the
        caller's audit trail.
        """
        published: list[MarkToMarketEvent] = []
        for pos in positions:
            if pos.quantity == 0:
                continue
            instrument_id = self.resolve_instrument_id(pos)
            if instrument_id is None:
                continue  # non-futures position — skip silently
            if self._last_settled_date.get(instrument_id) == settlement_date:
                # Already settled this position for this date in this run.
                # Idempotency at the (instrument, date) key.
                continue

            settle_cents = self.fetch_settlement_price(pos.contract_id, settlement_date)
            if settle_cents is None:
                logger.debug(
                    "MtM: settlement price not yet published for %s on %s; skipping",
                    pos.contract_id,
                    settlement_date,
                )
                continue

            prior_cents = self._prior_marks.get(instrument_id, pos.avg_entry_cents)
            signed_qty = pos.quantity if self._is_long(pos) else -pos.quantity
            daily_pnl_cents = self._compute_daily_pnl(
                prior_cents=prior_cents,
                settle_cents=settle_cents,
                signed_qty=signed_qty,
                multiplier=pos.multiplier,
            )
            cumulative = self._cumulative_pnl.get(instrument_id, 0) + daily_pnl_cents

            event = MarkToMarketEvent(
                instrument_id=instrument_id,
                contract_id=pos.contract_id,
                settlement_date=settlement_date,
                settlement_price_cents=settle_cents,
                prior_settlement_cents=prior_cents,
                quantity=signed_qty,
                daily_pnl_cents=daily_pnl_cents,
                cumulative_pnl_cents=cumulative,
                margin_change_cents=daily_pnl_cents,
                venue=self.venue,
                settled_at=datetime.now(UTC),
            )
            self.bus.publish_mtm(event)
            published.append(event)

            # Advance per-position state for the next pass.
            self._prior_marks[instrument_id] = settle_cents
            self._cumulative_pnl[instrument_id] = cumulative
            self._last_settled_date[instrument_id] = settlement_date

        return published

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _is_long(position: Position) -> bool:
        return position.side in (Side.BUY, Side.YES)

    @staticmethod
    def _compute_daily_pnl(
        *,
        prior_cents: int,
        settle_cents: int,
        signed_qty: int,
        multiplier: int,
    ) -> int:
        """P&L_cents = (settle - prior) * signed_qty * multiplier.

        Mirrors the formula in ``Position.unrealized_pnl_cents`` after the
        Phase 0 hotfix; the same multiplier semantics flow through.
        """
        return (settle_cents - prior_cents) * signed_qty * multiplier

    # -- state hydration / introspection ---------------------------------

    def hydrate_prior_marks(self, marks: dict[str, int]) -> None:
        """Seed the prior-settle cache from durable storage at startup.

        The Phase 1 chunk D.4 wiring will call this after reading the most
        recent ``mtm_events`` row per instrument from PostgreSQL.
        """
        self._prior_marks.update(marks)

    def prior_mark(self, instrument_id: str) -> int | None:
        """Return the cached prior settlement price for an instrument."""
        return self._prior_marks.get(instrument_id)

    def cumulative_pnl_cents(self, instrument_id: str) -> int:
        """Return running cumulative P&L per instrument since first settlement."""
        return self._cumulative_pnl.get(instrument_id, 0)
