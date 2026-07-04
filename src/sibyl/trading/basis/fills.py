"""src/sibyl/trading/basis/fills.py — paper fill engine for basis harvest.

Converts a :class:`BasisOrder` (from the planner) into a :class:`PairedFill`
with per-component integer-cent cost lines.  All arithmetic is integer cents
throughout; the only float→int conversions use :func:`margin._round_half_away`
(RHAFZ convention — round-half-away-from-zero, never banker's ``round()``).

Futures-fill economics note
---------------------------
Futures positions are **MARKED, not paid** at trade time: the fill price is
recorded in the ``detail`` field of the ``futures_fill`` ``LedgerLine`` but its
``amount_cents`` is always **0**.  Variation-margin (VM) sweeps carry the P&L
day by day (see ``margin.apply_vm_sweep``).  Recording ``amount_cents=0`` here
prevents double-counting the futures gain/loss against the VM ledger.

Slippage embedding note
-----------------------
Slippage is already embedded in the fill price (bid−slip for sells, ask+slip
for buys), so the ``slippage_futures`` and ``slippage_spot`` ledger lines carry
``amount_cents=0`` as well.  Their ``detail`` field records the embedded cents
for forensic purposes only — the cost is already captured in the fill price.

Fill-side conventions
---------------------
OPEN:  futures SELL at ``futures_bid − slippage``; spot BUY at ``spot_ask + spot_slip``
       where ``spot_slip = max(1, (spot_ask − spot_bid) // 2)``.
CLOSE: futures BUY at ``futures_ask + slippage``; spot SELL at ``spot_bid − spot_slip``.
ROLL:  near futures BUY at ``ask + slip`` from the near ``quote``;
       far futures SELL at ``bid − slip`` from ``far_quote``.
       Spot is **not touched** on a roll; no spot lines are emitted.
HOLD / SKIP: raise :exc:`ValueError` — the orchestrator must filter these before
       dispatching to fill_pair.
"""

from __future__ import annotations

from dataclasses import dataclass

from sibyl.trading.basis.config import BasisHarvestConfig, ContractSpec
from sibyl.trading.basis.margin import _round_half_away
from sibyl.trading.basis.planner import BasisAction, BasisOrder, BasisQuote


@dataclass(frozen=True)
class LedgerLine:
    """One integer-cent cost/cash component of a paper fill.

    Attributes
    ----------
    kind:
        ``"futures_fill"`` | ``"spot_fill"`` | ``"futures_fee"`` |
        ``"spot_fee"`` | ``"slippage_futures"`` | ``"slippage_spot"``
    amount_cents:
        Signed integer cents.  Negative = cash out (cost); positive = cash in.
        ``futures_fill`` and both slippage lines always carry ``0`` — see the
        module docstring for why.
    detail:
        Human-readable forensic string.  Always populated; never empty.
    """

    kind: str
    amount_cents: int
    detail: str


@dataclass(frozen=True)
class PairedFill:
    """One executed paper fill: order + resolved prices + per-component cost lines.

    Attributes
    ----------
    order:
        The planner :class:`BasisOrder` that generated this fill (unchanged).
    futures_price_cents:
        Adverse-side futures fill price (bid−slip for OPEN/far-ROLL sell,
        ask+slip for CLOSE/near-ROLL buy).  For ROLL this is the near-leg
        close price.
    spot_price_cents:
        Adverse-side spot fill price.  ``0`` for ROLL (spot not touched).
    far_futures_price_cents:
        Far-leg sell price for ROLL (far_quote bid − slip).  ``0`` for OPEN
        and CLOSE (no far leg).  Ledger reads this directly to update the VM
        baseline; avoids string-parsing the detail field.
    lines:
        Immutable tuple of :class:`LedgerLine` objects, one per cost component.
    leg_risk_shadow_cents:
        Signed shadow-lag P&L on the spot leg in cents.  Non-zero only when
        ``shadow_spot_next_cents`` is supplied **and** the order touches spot
        (OPEN or CLOSE).  Positive = the non-atomic world would be worse for us
        (spot moved adversely between the decision tick and the next poll).
    """

    order: BasisOrder
    futures_price_cents: int
    spot_price_cents: int
    lines: tuple[LedgerLine, ...]
    leg_risk_shadow_cents: int
    far_futures_price_cents: int = 0


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _spot_slip(quote: BasisQuote) -> int:
    """Half-spread spot slippage, floored to 1 cent."""
    return max(1, (quote.spot_ask_cents - quote.spot_bid_cents) // 2)


def _spot_notional_cents(spot_price_cents: int, spec: ContractSpec, contracts: int) -> int:
    """RHAFZ( spot_price × contract_size_coin × contracts ) → integer cents."""
    return _round_half_away(spot_price_cents * spec.contract_size_coin * contracts)


def _futures_fill_line(
    price_cents: int,
    contracts: int,
    *,
    buy: bool,
    detail_suffix: str = "",
) -> LedgerLine:
    """Futures fill line — amount always 0 (marked, not paid; VM carries P&L)."""
    direction = "buy" if buy else "sell"
    suffix = f" {detail_suffix}" if detail_suffix else ""
    return LedgerLine(
        kind="futures_fill",
        amount_cents=0,
        detail=f"futures {direction} {contracts}ct @{price_cents}¢{suffix}",
    )


def _spot_fill_line(
    spot_price_cents: int,
    spec: ContractSpec,
    contracts: int,
    *,
    buy: bool,
) -> LedgerLine:
    """Spot fill line.  BUY → negative (cash out).  SELL → positive (cash in)."""
    notional = _spot_notional_cents(spot_price_cents, spec, contracts)
    amount = -notional if buy else notional
    direction = "buy" if buy else "sell"
    return LedgerLine(
        kind="spot_fill",
        amount_cents=amount,
        detail=(f"spot {direction} {contracts}×{spec.contract_size_coin}coin @{spot_price_cents}¢"),
    )


def _futures_fee_line(
    spec: ContractSpec,
    contracts: int,
    *,
    detail_suffix: str = "",
) -> LedgerLine:
    """Exchange/clearing fee on one futures leg — always a cost."""
    fee = spec.futures_fee_per_side_cents * contracts
    suffix = f" {detail_suffix}" if detail_suffix else ""
    return LedgerLine(
        kind="futures_fee",
        amount_cents=-fee,
        detail=(f"ibkr+cme fee {spec.futures_fee_per_side_cents}¢/ct × {contracts}ct{suffix}"),
    )


def _spot_fee_line(spot_notional_abs_cents: int, config: BasisHarvestConfig) -> LedgerLine:
    """Kraken taker fee on the spot leg (RHAFZ)."""
    fee = _round_half_away(spot_notional_abs_cents * config.spot_taker_fee_bps / 10_000)
    return LedgerLine(
        kind="spot_fee",
        amount_cents=-fee,
        detail=(
            f"kraken taker {config.spot_taker_fee_bps}bps on {spot_notional_abs_cents}¢ notional"
        ),
    )


def _slippage_futures_line(
    spec: ContractSpec,
    contracts: int,
    *,
    detail_suffix: str = "",
) -> LedgerLine:
    """Futures slippage record — amount 0 (already embedded in fill price)."""
    embedded = spec.slippage_cents_per_contract * contracts
    suffix = f" {detail_suffix}" if detail_suffix else ""
    return LedgerLine(
        kind="slippage_futures",
        amount_cents=0,
        detail=(
            f"embedded {spec.slippage_cents_per_contract}¢/ct × {contracts}ct = {embedded}¢{suffix}"
        ),
    )


def _slippage_spot_line(
    spot_slip_cents: int,
    spec: ContractSpec,
    contracts: int,
) -> LedgerLine:
    """Spot slippage record — amount 0 (already embedded in fill price)."""
    embedded = _round_half_away(spot_slip_cents * spec.contract_size_coin * contracts)
    return LedgerLine(
        kind="slippage_spot",
        amount_cents=0,
        detail=(
            f"embedded {spot_slip_cents}¢"
            f" × {spec.contract_size_coin}coin × {contracts}ct = {embedded}¢"
        ),
    )


def _compute_shadow_risk(
    spot_price_cents: int,
    shadow_spot_next_cents: int | None,
    spec: ContractSpec,
    contracts: int,
    *,
    buy: bool,
) -> int:
    """Shadow leg-risk in signed cents.

    Returns 0 when *shadow_spot_next_cents* is ``None``.

    Positive = the non-atomic world is worse for us (spot moved adversely
    between the decision tick and the next poll):
    - BUY (OPEN): worse if shadow > atomic fill (we'd have paid more).
    - SELL (CLOSE): worse if shadow < atomic fill (we'd have received less).
    """
    if shadow_spot_next_cents is None:
        return 0
    if buy:
        # BUY: higher shadow price = would cost more = adverse
        delta = shadow_spot_next_cents - spot_price_cents
    else:
        # SELL: lower shadow price = would receive less = adverse
        delta = spot_price_cents - shadow_spot_next_cents
    return _round_half_away(delta * spec.contract_size_coin * contracts)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def fill_pair(
    order: BasisOrder,
    quote: BasisQuote,
    spec: ContractSpec,
    config: BasisHarvestConfig,
    *,
    far_quote: BasisQuote | None = None,
    shadow_spot_next_cents: int | None = None,
) -> PairedFill:
    """Convert a planner order into a paper fill with per-component cost lines.

    Parameters
    ----------
    order:
        Planner decision.  Must be OPEN, CLOSE, or ROLL; HOLD/SKIP raise
        :exc:`ValueError` (the orchestrator must filter them beforehand).
    quote:
        Timestamp-matched futures/spot quote for ``order.expiry``.
    spec:
        Contract specification (size, fees, slippage) for the order's root.
    config:
        Basis harvest config (spot taker fee, etc.).
    far_quote:
        Required for ROLL: the quote for the far expiry
        (``order.roll_to_expiry``).  :exc:`ValueError` is raised when
        ``action == ROLL`` and ``far_quote`` is ``None`` or its expiry does
        not match ``order.roll_to_expiry``.
    shadow_spot_next_cents:
        Optional next-poll spot mid price for shadow leg-risk measurement.
        When supplied and the order touches spot (OPEN/CLOSE), the returned
        ``leg_risk_shadow_cents`` is the signed non-atomic-world P&L
        difference.  Positive = the non-atomic world is worse for us.

    Returns
    -------
    PairedFill
        Immutable record of the fill: prices, cost lines, shadow risk.

    Raises
    ------
    ValueError
        When ``action`` is HOLD or SKIP, or when a ROLL is missing / has a
        mismatched ``far_quote``.
    """
    action = order.action
    contracts = order.contracts

    # ------------------------------------------------------------------
    # Guard: orchestrator must never send non-executing actions here.
    # ------------------------------------------------------------------
    if action is BasisAction.HOLD or action is BasisAction.SKIP:
        raise ValueError(
            f"fill_pair called with non-executing action {action.value!r} —"
            " orchestrator must filter HOLD/SKIP before dispatching"
        )

    # ------------------------------------------------------------------
    # OPEN: sell futures at bid−slip, buy spot at ask+spot_slip
    # ------------------------------------------------------------------
    if action is BasisAction.OPEN:
        slip_fut = spec.slippage_cents_per_contract
        slip_spot = _spot_slip(quote)
        fut_price = quote.futures_bid_cents - slip_fut
        spot_price = quote.spot_ask_cents + slip_spot

        spot_notional = _spot_notional_cents(spot_price, spec, contracts)
        lines: list[LedgerLine] = [
            _futures_fill_line(fut_price, contracts, buy=False),
            _spot_fill_line(spot_price, spec, contracts, buy=True),
            _futures_fee_line(spec, contracts),
            _spot_fee_line(spot_notional, config),
            _slippage_futures_line(spec, contracts),
            _slippage_spot_line(slip_spot, spec, contracts),
        ]
        shadow = _compute_shadow_risk(spot_price, shadow_spot_next_cents, spec, contracts, buy=True)
        return PairedFill(
            order=order,
            futures_price_cents=fut_price,
            spot_price_cents=spot_price,
            lines=tuple(lines),
            leg_risk_shadow_cents=shadow,
        )

    # ------------------------------------------------------------------
    # CLOSE: buy futures at ask+slip, sell spot at bid−spot_slip
    # ------------------------------------------------------------------
    if action is BasisAction.CLOSE:
        slip_fut = spec.slippage_cents_per_contract
        slip_spot = _spot_slip(quote)
        fut_price = quote.futures_ask_cents + slip_fut
        spot_price = quote.spot_bid_cents - slip_spot

        spot_notional = _spot_notional_cents(spot_price, spec, contracts)
        lines = [
            _futures_fill_line(fut_price, contracts, buy=True),
            _spot_fill_line(spot_price, spec, contracts, buy=False),
            _futures_fee_line(spec, contracts),
            _spot_fee_line(spot_notional, config),
            _slippage_futures_line(spec, contracts),
            _slippage_spot_line(slip_spot, spec, contracts),
        ]
        shadow = _compute_shadow_risk(
            spot_price, shadow_spot_next_cents, spec, contracts, buy=False
        )
        return PairedFill(
            order=order,
            futures_price_cents=fut_price,
            spot_price_cents=spot_price,
            lines=tuple(lines),
            leg_risk_shadow_cents=shadow,
        )

    # ------------------------------------------------------------------
    # ROLL: close near futures + open far futures; spot unchanged
    # ------------------------------------------------------------------
    assert action is BasisAction.ROLL  # exhaustive after HOLD/SKIP/OPEN/CLOSE

    if far_quote is None:
        raise ValueError("fill_pair: ROLL order requires far_quote (far_quote=None)")
    if far_quote.expiry != order.roll_to_expiry:
        raise ValueError(
            f"fill_pair: far_quote.expiry {far_quote.expiry!r} does not match"
            f" order.roll_to_expiry {order.roll_to_expiry!r}"
        )

    slip_fut = spec.slippage_cents_per_contract
    near_price = quote.futures_ask_cents + slip_fut  # close near: BUY at ask+slip
    far_price = far_quote.futures_bid_cents - slip_fut  # open far:   SELL at bid−slip

    near_iso = order.expiry.isoformat()
    far_iso = order.roll_to_expiry.isoformat()  # type: ignore[union-attr]
    pair_id = f"roll:{order.root}:{near_iso}->{far_iso}"

    lines = [
        # Near leg: buy to close
        _futures_fill_line(near_price, contracts, buy=True, detail_suffix=f"[{pair_id}]"),
        _futures_fee_line(spec, contracts, detail_suffix=f"[{pair_id}]"),
        _slippage_futures_line(spec, contracts, detail_suffix=f"near-close [{pair_id}]"),
        # Far leg: sell to open
        _futures_fill_line(far_price, contracts, buy=False, detail_suffix=f"[{pair_id}]"),
        _futures_fee_line(spec, contracts, detail_suffix=f"[{pair_id}]"),
        _slippage_futures_line(spec, contracts, detail_suffix=f"far-open [{pair_id}]"),
    ]
    return PairedFill(
        order=order,
        futures_price_cents=near_price,
        spot_price_cents=0,  # ROLL does not touch the spot leg
        far_futures_price_cents=far_price,  # new short baseline; ledger reads this directly
        lines=tuple(lines),
        leg_risk_shadow_cents=0,  # no spot leg → no spot shadow risk
    )
