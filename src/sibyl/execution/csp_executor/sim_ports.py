"""Simulation ports — run the CSP executor on real data with NO broker.

In simulation (dry-run) mode the executor reads real Public.com chains, records
its intended opens to the trade ledger, and ``settle_expired`` settles them at
expiry against the real Public spot. There is no broker round-trip, so:

- the "open book" (which names already have a CSP, for the no-double-sell + sector
  gates) comes from the LEDGER's outstanding open lots, not a broker — ``LedgerBookSource``;
- the broker port is a ``NoopBroker`` that refuses to place an order, a hard guard
  against a half-wired live path.

This produces real, trustworthy closed-trade data (real premiums in, real spot at
settle) with zero live money and zero options-fill dependency — exactly the data
the Move-1 expectancy scorer and the Move-4b bandit need.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from sibyl.execution.csp_executor.core import BookState, OrderIntent
from sibyl.execution.csp_executor.ports import OrderResult
from sibyl.execution.csp_executor.settlement import OpenLot


class LedgerBookSource:
    """Open CSP book derived from the ledger's outstanding open lots (the simulated
    opens not yet settled), rather than from a broker's positions."""

    def __init__(
        self,
        lot_source: Callable[[], list[OpenLot]],
        sector_of: Mapping[str, str] | None = None,
    ) -> None:
        self._lot_source = lot_source
        self._sector_of = sector_of or {}

    async def current_book(self) -> BookState:
        lots = self._lot_source()
        tickers = [lot.ticker for lot in lots]
        sectors = tuple(self._sector_of.get(t, "_unmapped") for t in tickers)
        return BookState(active_tickers=frozenset(tickers), active_sectors=sectors)


class NoopBroker:
    """Refuses to place orders — the executor must run dry-run with this broker.
    Live placement (a real PublicBroker) is a separate, deliberate step."""

    async def sell_put(self, intent: OrderIntent, *, client_order_id: str) -> OrderResult:
        raise RuntimeError(
            f"NoopBroker: refusing to place {intent.occ_symbol} (cid={client_order_id}). "
            "The CSP executor is wired for simulation/dry-run only; live placement is unwired."
        )
