"""Ports (seams) + result types for the CSP executor's impure shell.

The orchestrator (``shell.FestinaCSPExecutor``) depends only on these
Protocols, so it is fully unit-testable with fakes — no Alpaca, no Postgres.
The concrete adapters live in ``alpaca_ports`` (broker/chain/book) and
``ledger`` (trade ledger); the conviction adapter is ``conviction.PgConvictionSource``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from sibyl.execution.csp_executor.core import BookState, ChainData, OrderIntent
from sibyl.execution.csp_executor.expectancy import CSPTrade


@dataclass(frozen=True)
class OrderResult:
    """Outcome of submitting one sell-to-open put."""

    client_order_id: str
    accepted: bool
    broker_order_id: str = ""
    status: str = ""
    error: str = ""


@dataclass(frozen=True)
class ExecResult:
    """Summary of one executor pass — what was eligible, decided, placed."""

    run_id: int
    dry_run: bool
    n_eligible: int
    n_orders: int
    n_placed: int
    rejections: tuple[tuple[str, str], ...]  # (ticker, reason)
    placed: tuple[OrderResult, ...] = ()
    degenerate: bool = False  # eligible names but 0 orders → loud, not silent


class ChainSource(Protocol):
    """Fetch the live put chain (with greeks) for one underlying."""

    async def get_put_chain(
        self, ticker: str, *, min_dte: int, max_dte: int
    ) -> ChainData | None: ...


class BookSource(Protocol):
    """Current open CSP book, derived from the broker's positions."""

    async def current_book(self) -> BookState: ...


class Broker(Protocol):
    """Place a sell-to-open cash-secured put."""

    async def sell_put(self, intent: OrderIntent, *, client_order_id: str) -> OrderResult: ...


class TradeLedger(Protocol):
    """Durable record of CSP opens (provenance) + settlements (realized P&L)."""

    def record_open(
        self,
        *,
        run_id: int,
        intent: OrderIntent,
        dry_run: bool,
        result: OrderResult | None,
    ) -> None: ...

    def record_close(self, trade: CSPTrade) -> None: ...


class SpotSource(Protocol):
    """Latest underlying spot (mid) in integer cents, for settling expirations."""

    async def get_spot_cents(self, ticker: str) -> int: ...


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def client_order_id(run_id: int, intent: OrderIntent) -> str:
    """Deterministic, idempotent client order id.

    Keyed by (run_id, ticker, expiry, strike) so a re-run of the SAME Festina
    run never double-sells the same put — Alpaca rejects a duplicate
    client_order_id, which is exactly the restart-safety we want. Stays well
    under Alpaca's length limit, e.g. ``csp-90-AAPL-20260803-9000``.
    """
    return f"csp-{run_id}-{intent.ticker}-{intent.expiry.strftime('%Y%m%d')}-{intent.strike_cents}"
