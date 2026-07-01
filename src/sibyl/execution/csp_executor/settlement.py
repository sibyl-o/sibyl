"""Settlement with assignment realism — the bridge from CSP opens to closed trades.

The expert panel's single biggest paper-realism bias for a premium seller is that
*paper never gets assigned realistically*: it pockets every premium and the
expectancy looks systematically rosy. Two corrections live here:

- **Conservative settlement.** A short put settles at intrinsic (``realize_csp_outcome``)
  — no optimistic mid marks.
- **Assignment liquidation cost.** When assigned, you're put 100×qty shares and must
  cross the spread to liquidate; we deduct ``assignment_slippage_bps`` of the assigned
  notional. (The CSP *open* is already conservative — the executor sells at the bid,
  never the mid.)

``settle_due`` is pure: given the outstanding open lots, the spot at expiry, and
today, it produces the closed ``CSPTrade`` records for everything that has expired.
The executor's ``settle_expired`` wires the I/O (read open lots, fetch spot,
record_close) around it.

Money is integer cents.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sibyl.execution.csp_executor.expectancy import (
    ASSIGNED,
    OPTION_MULTIPLIER,
    CSPTrade,
    realize_csp_outcome,
)


@dataclass(frozen=True)
class SettlementParams:
    """Paper-realism knobs for settling a short put.

    ``assignment_slippage_bps`` — basis points of the assigned notional charged as a
    liquidation cost when a put is assigned (cross-the-spread + slippage to sell the
    shares you were put). 25 bps is a conservative retail default.
    """

    assignment_slippage_bps: int = 25


@dataclass(frozen=True)
class OpenLot:
    """An outstanding (unsettled) CSP open — the open ledger row, less anything
    already closed."""

    ticker: str
    festina_run_id: int
    occ_symbol: str
    strike_cents: int
    quantity: int
    premium_cents: int  # TOTAL premium collected
    expiry: date
    opened_at: str = ""
    iv_rank: float | None = None
    dte: int | None = None
    # Config identity from the csp_open row (""/1 for legacy unstamped rows) —
    # threaded through settle_csp so the closed trade stays per-config groupable.
    config_id: str = ""
    params_version: int = 1


def settle_csp(
    lot: OpenLot, *, spot_at_settle_cents: int, settled_at: str, params: SettlementParams
) -> CSPTrade:
    """Settle one expired short put into a closed ``CSPTrade``, with assignment
    realism. Expired-worthless keeps the premium; assigned nets premium − intrinsic
    − a liquidation cost (``assignment_slippage_bps`` of the assigned notional)."""
    outcome, pnl = realize_csp_outcome(
        premium_cents=lot.premium_cents,
        strike_cents=lot.strike_cents,
        quantity=lot.quantity,
        spot_at_settle_cents=spot_at_settle_cents,
    )
    if outcome == ASSIGNED and params.assignment_slippage_bps > 0:
        notional = spot_at_settle_cents * OPTION_MULTIPLIER * lot.quantity
        liquidation_cost = round(params.assignment_slippage_bps / 10_000 * notional)
        pnl -= liquidation_cost
    return CSPTrade(
        ticker=lot.ticker,
        festina_run_id=lot.festina_run_id,
        strike_cents=lot.strike_cents,
        quantity=lot.quantity,
        premium_cents=lot.premium_cents,
        outcome=outcome,
        realized_pnl_cents=pnl,
        occ_symbol=lot.occ_symbol,
        opened_at=lot.opened_at,
        settled_at=settled_at,
        iv_rank=lot.iv_rank,
        dte=lot.dte,
        config_id=lot.config_id,
        params_version=lot.params_version,
    )


def settle_due(
    open_lots: list[OpenLot],
    spot_by_ticker: dict[str, int],
    *,
    today: date,
    settled_at: str,
    params: SettlementParams,
) -> tuple[list[CSPTrade], list[OpenLot]]:
    """Pure: settle every lot whose expiry has passed AND for which a spot is known.

    Returns ``(closed, still_open)``. A lot whose expiry has passed but whose spot
    is unavailable is left in ``still_open`` (settled on a later pass once the price
    is known) rather than guessed — never fabricate a settlement price.
    """
    closed: list[CSPTrade] = []
    still_open: list[OpenLot] = []
    for lot in open_lots:
        if lot.expiry > today:
            still_open.append(lot)
            continue
        spot = spot_by_ticker.get(lot.ticker)
        if spot is None or spot <= 0:
            still_open.append(lot)  # expired but no price yet — settle later
            continue
        closed.append(
            settle_csp(lot, spot_at_settle_cents=spot, settled_at=settled_at, params=params)
        )
    return closed, still_open
