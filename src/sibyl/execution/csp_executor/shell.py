"""FestinaCSPExecutor — the impure orchestrator.

One weekly pass: read conviction (PG) → read the open book (broker) → fetch put
chains for eligible names → ``decide`` (pure) → place (or dry-run log) the
sells → record provenance to the trade ledger. A oneshot, NOT a 60s-poll loop —
a cash-secured-put is a weekly decision, so there is no persistent process to
hang or SIGKILL on shutdown (this dissolves the OCaml engine's crash/shutdown
problem entirely).

The executor is constructed from ports (``ports.py``) so it unit-tests with
fakes. ``StaleConvictionError`` propagates — a stale allocation must fail loud,
never silently sell nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date

from sibyl.execution.csp_executor.conviction import AllocationSource
from sibyl.execution.csp_executor.core import (
    CSPParams,
    RiskLimits,
    decide,
)
from sibyl.execution.csp_executor.expectancy import CSPTrade
from sibyl.execution.csp_executor.ports import (
    BookSource,
    Broker,
    ChainSource,
    Clock,
    ExecResult,
    SpotSource,
    SystemClock,
    TradeLedger,
    client_order_id,
)
from sibyl.execution.csp_executor.settlement import OpenLot, SettlementParams, settle_due

logger = logging.getLogger(__name__)


class FestinaCSPExecutor:
    def __init__(
        self,
        *,
        conviction: AllocationSource,
        chains: ChainSource,
        broker: Broker,
        book: BookSource,
        ledger: TradeLedger,
        params: CSPParams | None = None,
        limits: RiskLimits | None = None,
        sector_of: dict[str, str] | None = None,
        iv_rank: dict[str, float] | None = None,
        clock: Clock | None = None,
        spot: SpotSource | None = None,
        settlement: SettlementParams | None = None,
        lot_source: Callable[[], list[OpenLot]] | None = None,
        market_event_dates: frozenset[date] | None = None,
        earnings_dates: dict[str, tuple[date, ...]] | None = None,
    ) -> None:
        self._conviction = conviction
        self._chains = chains
        self._broker = broker
        self._book = book
        self._ledger = ledger
        self._params = params or CSPParams()
        self._limits = limits or RiskLimits()
        self._sector_of = sector_of or {}
        self._iv_rank = iv_rank or {}
        self._clock = clock or SystemClock()
        self._market_event_dates = market_event_dates or frozenset()
        self._earnings_dates = earnings_dates or {}
        # Settlement deps (optional — the open-only path works without them).
        self._spot = spot
        self._settlement = settlement or SettlementParams()
        self._lot_source = lot_source

    async def settle_expired(self) -> list[CSPTrade]:
        """Settle any outstanding CSP opens that have reached expiry → record_close.

        Runs at the start of the weekly pass (settle, then sell). No-op when the
        settlement deps (a spot source + a lot source) aren't wired. A lot that's
        expired but whose spot can't be fetched is left for a later pass — never
        settled at a fabricated price.
        """
        if self._lot_source is None or self._spot is None:
            return []
        lots = self._lot_source()
        today = self._clock.now().date()
        due_tickers = {lot.ticker for lot in lots if lot.expiry <= today}
        if not due_tickers:
            return []
        spots: dict[str, int] = {}
        for ticker in due_tickers:
            try:
                spots[ticker] = await self._spot.get_spot_cents(ticker)
            except Exception:
                logger.warning("csp settle: spot fetch failed for %s", ticker, exc_info=True)
        settled_at = self._clock.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        closed, _still_open = settle_due(
            lots, spots, today=today, settled_at=settled_at, params=self._settlement
        )
        for trade in closed:
            self._ledger.record_close(trade)
        if closed:
            logger.info(
                "csp settle: closed %d expired CSP(s) — realized %dc",
                len(closed),
                sum(t.realized_pnl_cents for t in closed),
            )
        return closed

    async def run_once(self, *, dry_run: bool) -> ExecResult:
        now = self._clock.now()
        snap = self._conviction.latest(now=now)  # may raise StaleConvictionError
        book = await self._book.current_book()

        # Only fetch chains for eligible (not-already-open) names.
        eligible = [c for c in snap.lines if c.ticker not in book.active_tickers]
        chains = {}
        for c in eligible:
            chain = await self._chains.get_put_chain(
                c.ticker, min_dte=self._params.min_dte, max_dte=self._params.max_dte
            )
            if chain is not None:
                chains[c.ticker] = chain

        decision = decide(
            snap.lines,
            chains,
            book,
            self._limits,
            self._params,
            today=now.date(),
            iv_rank=self._iv_rank,
            sector_of=self._sector_of,
            market_event_dates=self._market_event_dates,
            earnings_dates=self._earnings_dates,
        )

        # Loud, NOT silent: eligible names but zero orders is the exact signature
        # that hid the 74-cycle/0-order bug. Surface it with the reasons.
        degenerate = bool(snap.lines) and not decision.orders
        if degenerate:
            logger.warning(
                "csp-executor: %d conviction names but 0 orders this run — reasons: %s",
                len(snap.lines),
                "; ".join(f"{r.ticker}:{r.reason}" for r in decision.rejections[:12]),
            )

        placed = []
        for o in decision.orders:
            cid = client_order_id(snap.run_id, o)
            result = None
            if dry_run:
                logger.info(
                    "csp-executor[DRY-RUN] would sell %dx %s @ %dc (premium ~$%.2f) cid=%s",
                    o.quantity,
                    o.occ_symbol,
                    o.limit_price_cents,
                    o.est_premium_cents / 100.0,
                    cid,
                )
            else:
                result = await self._broker.sell_put(o, client_order_id=cid)
                placed.append(result)
                logger.info(
                    "csp-executor sold %s cid=%s accepted=%s broker_id=%s",
                    o.occ_symbol,
                    cid,
                    result.accepted,
                    result.broker_order_id,
                )
            self._ledger.record_open(run_id=snap.run_id, intent=o, dry_run=dry_run, result=result)

        return ExecResult(
            run_id=snap.run_id,
            dry_run=dry_run,
            n_eligible=len(eligible),
            n_orders=len(decision.orders),
            n_placed=len(placed),
            rejections=tuple((r.ticker, r.reason) for r in decision.rejections),
            placed=tuple(placed),
            degenerate=degenerate,
        )
