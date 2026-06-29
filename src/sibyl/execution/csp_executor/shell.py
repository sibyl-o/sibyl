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

from sibyl.execution.csp_executor.conviction import AllocationSource
from sibyl.execution.csp_executor.core import (
    CSPParams,
    RiskLimits,
    decide,
)
from sibyl.execution.csp_executor.ports import (
    BookSource,
    Broker,
    ChainSource,
    Clock,
    ExecResult,
    SystemClock,
    TradeLedger,
    client_order_id,
)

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
