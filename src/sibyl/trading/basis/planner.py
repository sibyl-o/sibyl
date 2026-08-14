"""src/sibyl/trading/basis/planner.py — pure cash-and-carry planner.

Decision logic for a paper CME cash-and-carry basis harvest: long spot
BTC/ETH on Kraken, short the paired CME micro future (MBT/MET). Given a
market snapshot it emits one :class:`BasisOrder` per root (both legs are
carried by a single order — the orchestrator dispatches the spot buy/sell and
the futures short/cover together).

This module mirrors the pure-planner discipline of
``sibyl/trading/funding_harvest.py``: frozen dataclasses, machine-readable
snake_case ``reason`` strings, **zero I/O and zero clock** (``as_of`` is
injected). All staleness / timestamp-matching / BRR-validation is the
orchestrator's job; by the time a :class:`BasisQuote` reaches the planner it is
already timestamp-matched and its BRR is already validated (``brr_by_root``
carries ``None`` when the BRR gate is closed).

Money is integer cents throughout. The only float→int conversions are notional
and cash-need rounding, which use round-half-away-from-zero (RHAFZ) via
``margin._round_half_away`` — the shared house convention (never banker's
``round()`` on money).

Two passes, mirroring ``plan_funding_orders``:

1. **Held roots** → HOLD / CLOSE / ROLL. Precedence:
   ``dd_flatten`` (risk halt) → ``margin_utilization_breach`` (stressed headroom
   < 0) → ``no_quote_data`` → ``brr_gate_closed`` (never trade blind) →
   ``no_sigma_data`` → roll window → ``basis_inverted`` → ``carry_below_tbill`` →
   HOLD. ``dd_flatten`` and ``margin_utilization_breach`` are checked first so a
   risk flatten fires even without a quote, BRR, or sigma.  (The breach exit is a
   FULL flatten — a deliberate conservative strengthening of the spec's §3.4
   "partial unwind"; documented spec amendment.)  The roll window is checked
   before the inversion/carry exits because inside the window the near contract
   must be dealt with regardless (ROLL already closes it), and the near's
   ``days_to_expiry`` may be ≤ 0 there — the exit math is only ever evaluated
   when ``days_to_expiry >= 3``.
2. **Unheld roots** → OPEN / SKIP. Gate order (test-visible):
   ``dd_stop_entries`` → BRR presence → sigma presence → BRR tracking
   (root-level contemporaneous reference mid vs the print — 2026-08-14
   amendment #1805; unmeasurable ⇒ ``brr_tracking_unmeasurable``, fail-closed)
   → OI floor → ``degenerate_quote`` → carry threshold → sizing.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum

from sibyl.trading.basis.config import BasisHarvestConfig, ContractSpec
from sibyl.trading.basis.margin import _round_half_away, im_fraction
from sibyl.trading.basis.math import annualized_basis_bps, net_carry_bps

logger = logging.getLogger(__name__)


class BasisAction(Enum):
    """Decision emitted by the planner per root."""

    OPEN = "open"  # open long-spot + short-future pair
    HOLD = "hold"  # keep current position, no delta
    CLOSE = "close"  # flatten both legs
    ROLL = "roll"  # close the near future + open a later one, spot unchanged
    SKIP = "skip"  # no position, do not open (fails a gate)


@dataclass(frozen=True)
class BasisQuote:
    """One expiry of one root — a timestamp-matched futures/spot pair.

    Already validated by the orchestrator: prices are executable, the Kraken
    book is matched to ``quote_ts`` within tolerance, and the BRR for this root
    is supplied separately via ``brr_by_root``.
    """

    root: str  # "MBT" | "MET"
    expiry: date  # last-trade date from IBKR contract details
    futures_bid_cents: int
    futures_ask_cents: int
    quote_ts: datetime
    spot_bid_cents: int  # Kraken book at quote_ts (±tolerance)
    spot_ask_cents: int
    open_interest: int | None
    prior_settlement_cents: int | None  # delayed ticker.close


@dataclass(frozen=True)
class BasisPosition:
    """An open cash-and-carry pair (one per root)."""

    root: str
    expiry: date
    contracts: int  # short futures legs (positive count)
    spot_qty_coin: float  # long spot (== contracts * contract_size_coin)
    entry_futures_cents: int
    entry_spot_cents: int
    entry_gross_basis_bps: float  # BRR-anchored at entry (for capture ratio)
    opened_at_iso: str


@dataclass(frozen=True)
class BasisOrder:
    """Target action emitted by the planner; the orchestrator dispatches both legs.

    ``contracts`` is the number of futures legs the action pertains to: the new
    size for OPEN, the held size for CLOSE/ROLL, and 0 for the no-op HOLD/SKIP.
    """

    root: str
    expiry: date
    action: BasisAction
    contracts: int
    reason: str
    roll_to_expiry: date | None = None


# ---------------------------------------------------------------------------
# Cost / carry helpers (pure)
# ---------------------------------------------------------------------------


def _financing_drag_bps(sigma_daily: float, config: BasisHarvestConfig, tbill_bps: float) -> float:
    """Opportunity+debit cost of the cash locked as initial margin (bps of notional).

    IM cash earns nothing, so its cost is the IM fraction times the margin-loan
    rate (DTB3 + debit spread). ``im_fraction`` applies the pre-registered
    floor/vol-k.
    """
    im_frac = im_fraction(sigma_daily, floor=config.im_floor_fraction, k=config.im_vol_k)
    return im_frac * (tbill_bps + config.debit_spread_bps)


def _spot_round_trip_bps(config: BasisHarvestConfig) -> float:
    """Entry + exit taker fee on the spot leg (bps)."""
    return 2.0 * config.spot_taker_fee_bps


def _futures_round_trip_cents(spec: ContractSpec) -> int:
    """Entry + exit (fee + slippage) on one futures contract (cents)."""
    return 2 * (spec.futures_fee_per_side_cents + spec.slippage_cents_per_contract)


def _net_carry_one_contract(
    *,
    futures_cents: int,
    spot_cents: int,
    dte: int,
    spec: ContractSpec,
    config: BasisHarvestConfig,
    tbill_bps: float,
    sigma_daily: float,
) -> tuple[float, float]:
    """Return ``(gross_basis_bps, net_carry_bps)`` for a single contract.

    Per-contract basis is scale-invariant, so one-contract math decides entry.
    ``notional_cents`` is the per-contract futures notional
    (``futures_cents * contract_size_coin``, RHAFZ), which is what
    ``net_carry_bps`` amortizes the fixed futures cents against.
    """
    gross = annualized_basis_bps(
        futures_price_cents=futures_cents,
        spot_price_cents=spot_cents,
        days_to_expiry=dte,
    )
    notional_cents = _round_half_away(futures_cents * spec.contract_size_coin)
    net = net_carry_bps(
        gross_basis_bps=gross,
        days_to_expiry=dte,
        spot_round_trip_bps=_spot_round_trip_bps(config),
        futures_round_trip_cents=_futures_round_trip_cents(spec),
        notional_cents=notional_cents,
        financing_drag_bps=_financing_drag_bps(sigma_daily, config, tbill_bps),
    )
    return gross, net


def _entry_net_carry(
    quote: BasisQuote,
    spec: ContractSpec,
    config: BasisHarvestConfig,
    *,
    as_of: date,
    tbill_bps: float,
    sigma_daily: float,
) -> float:
    """Net carry to open, at executable entry prices (sell future @bid, buy spot @ask)."""
    dte = (quote.expiry - as_of).days
    _, net = _net_carry_one_contract(
        futures_cents=quote.futures_bid_cents,
        spot_cents=quote.spot_ask_cents,
        dte=dte,
        spec=spec,
        config=config,
        tbill_bps=tbill_bps,
        sigma_daily=sigma_daily,
    )
    return net


def _exit_gross_net(
    quote: BasisQuote,
    spec: ContractSpec,
    config: BasisHarvestConfig,
    *,
    as_of: date,
    tbill_bps: float,
    sigma_daily: float,
) -> tuple[float, float]:
    """Gross + net carry-to-exit at executable exit prices (cover @ask, sell spot @bid).

    Uses the full round-trip cost inputs (same as entry); this over-penalizes a
    still-open position slightly (entry costs are already sunk), which biases the
    exit gate conservatively toward flattening — acceptable for a risk gate.
    """
    dte = (quote.expiry - as_of).days
    return _net_carry_one_contract(
        futures_cents=quote.futures_ask_cents,
        spot_cents=quote.spot_bid_cents,
        dte=dte,
        spec=spec,
        config=config,
        tbill_bps=tbill_bps,
        sigma_daily=sigma_daily,
    )


# ---------------------------------------------------------------------------
# Gate helpers (pure)
# ---------------------------------------------------------------------------


def _spot_mid(quote: BasisQuote) -> int:
    return (quote.spot_bid_cents + quote.spot_ask_cents) // 2


def _brr_dev_bps(ref_mid_cents: int, brr_cents: int) -> float:
    """Reference-mid vs BRR deviation in bps (for reporting only).

    2026-08-14 amendment (#1805): ``ref_mid_cents`` is the Kraken mid measured
    CONTEMPORANEOUSLY with the reference-rate observation (the book at the
    BRR print's own timestamp for RR-type indices; the quote-matched book for
    real-time RTI-type) — supplied by the orchestrator, NOT the live quote
    spot. The old live-mid-vs-stale-print comparison measured drift since a
    ≤27h-old print, failed 65/77 live cycles with a 22 bps floor, and was
    anti-correlated with the harvest regime.
    """
    if brr_cents <= 0:
        return float("inf")
    return abs(ref_mid_cents - brr_cents) / brr_cents * 10_000.0


def _brr_gate_ok(ref_mid_cents: int, brr_cents: int, config: BasisHarvestConfig) -> bool:
    """Reject when ``|ref_mid - brr| * 10_000 > brr_gate_bps * brr`` (integer, boundary exact).

    Threshold unchanged by the 2026-08-14 amendment — only the MEASUREMENT
    moved to the contemporaneous reference mid (see ``_brr_dev_bps``).
    """
    return abs(ref_mid_cents - brr_cents) * 10_000 <= config.brr_gate_bps * brr_cents


def _oi_gate_ok(quote: BasisQuote, config: BasisHarvestConfig) -> bool:
    """OI floor only bites when enabled (min_open_interest > 0) AND the feed carries OI."""
    if config.min_open_interest <= 0 or quote.open_interest is None:
        return True
    return quote.open_interest >= config.min_open_interest


def _size_contracts(
    quote: BasisQuote,
    spec: ContractSpec,
    config: BasisHarvestConfig,
    *,
    sigma_daily: float,
    budget_cents: int,
    sleeve_cash_cents: int,
) -> int:
    """Whole contracts affordable under both the per-asset budget and sleeve cash.

    Per-contract cash need = spot cost (buy 0.1 coin @ask) + stress-safe IM
    (per-contract notional × im_frac × margin_stress_multiplier). Stressing IM at
    entry keeps the opener inside the ×2 margin buffer from day 0.
    """
    im_frac = im_fraction(sigma_daily, floor=config.im_floor_fraction, k=config.im_vol_k)
    spot_cost = _round_half_away(quote.spot_ask_cents * spec.contract_size_coin)
    notional = _round_half_away(quote.futures_bid_cents * spec.contract_size_coin)
    im_cents = _round_half_away(notional * im_frac * config.margin_stress_multiplier)
    per_contract_need = spot_cost + im_cents
    if per_contract_need <= 0:
        return 0
    affordable = min(budget_cents, sleeve_cash_cents)
    if affordable <= 0:
        return 0
    return affordable // per_contract_need


def _budget_cents(config: BasisHarvestConfig) -> int:
    """Per-asset dollar budget: sleeve equity split evenly across the roots."""
    return _round_half_away(config.sleeve_equity_usd * 100 / len(config.contracts))


# ---------------------------------------------------------------------------
# Held-root evaluation
# ---------------------------------------------------------------------------


def _best_roll_target(
    root_quotes: list[BasisQuote],
    pos: BasisPosition,
    spec: ContractSpec,
    config: BasisHarvestConfig,
    *,
    as_of: date,
    tbill_bps: float,
    sigma_daily: float,
    brr_cents: int,
    ref_mid_cents: int | None,
    observed_dd_pct: float,
) -> date | None:
    """Best strictly-later expiry passing the FULL entry rule, or None.

    Applies the same gates an OPEN would: no new entries under the stop-entries
    DD tier, BRR tracking, OI floor, and the carry threshold (net ≥ tbill+buffer).
    Sizing gate deliberately excluded — a roll re-uses the freed IM and buys no
    new spot (controller-approved).
    """
    if observed_dd_pct >= config.dd_stop_entries_pct:
        return None
    # BRR tracking is root-level under the 2026-08-14 amendment (one reference
    # deviation per root, not per quote); unmeasurable ⇒ fail-closed, no roll.
    if ref_mid_cents is None or not _brr_gate_ok(ref_mid_cents, brr_cents, config):
        return None
    threshold = tbill_bps + config.entry_buffer_bps
    candidates: list[tuple[float, date]] = []
    for q in root_quotes:
        if q.expiry <= pos.expiry:  # must roll strictly forward
            continue
        if (q.expiry - as_of).days <= 0:
            continue
        if not _oi_gate_ok(q, config):
            continue
        net = _entry_net_carry(
            q, spec, config, as_of=as_of, tbill_bps=tbill_bps, sigma_daily=sigma_daily
        )
        if net >= threshold:
            candidates.append((net, q.expiry))
    if not candidates:
        return None
    return max(candidates, key=lambda t: t[0])[1]


def _plan_held_root(
    root: str,
    pos: BasisPosition,
    root_quotes: list[BasisQuote],
    config: BasisHarvestConfig,
    *,
    tbill_bps: float,
    brr_cents: int | None,
    ref_mid_cents: int | None,
    sigma_daily: float | None,
    observed_dd_pct: float,
    stressed_headroom_cents: int,
    as_of: date,
) -> BasisOrder:
    hold = BasisOrder(root=root, expiry=pos.expiry, action=BasisAction.HOLD, contracts=0, reason="")
    close = lambda reason: BasisOrder(  # noqa: E731 — terse local factory
        root=root,
        expiry=pos.expiry,
        action=BasisAction.CLOSE,
        contracts=pos.contracts,
        reason=reason,
    )

    # Risk halt takes absolute precedence — flatten even without a quote, BRR, or sigma.
    if observed_dd_pct >= config.dd_flatten_pct:
        return close(f"dd_flatten={observed_dd_pct:.1f}")

    # Margin-utilization breach (§3.1/§3.4): stressed IM + VM exceeds usable cash.
    # A breach flatten, like dd, needs no quote — deleverage before the next cycle.
    # FULL flatten is a conservative superset of the spec's "partial unwind".
    if stressed_headroom_cents < 0:
        return close("margin_utilization_breach")

    quote = next((q for q in root_quotes if q.expiry == pos.expiry), None)
    if quote is None:
        logger.warning("basis_harvest: no quote for open position %s@%s", root, pos.expiry)
        return _replace_reason(hold, "no_quote_data")

    if brr_cents is None:
        return _replace_reason(hold, "brr_gate_closed")
    if sigma_daily is None:
        return _replace_reason(hold, "no_sigma_data")

    # Roll window: the near must be dealt with regardless of its exit basis.
    if as_of >= pos.expiry - timedelta(days=config.roll_days_before_ltd):
        roll_to = _best_roll_target(
            root_quotes,
            pos,
            config.contracts[root],
            config,
            as_of=as_of,
            tbill_bps=tbill_bps,
            sigma_daily=sigma_daily,
            brr_cents=brr_cents,
            ref_mid_cents=ref_mid_cents,
            observed_dd_pct=observed_dd_pct,
        )
        if roll_to is None:
            return close("roll_window_no_qualifying_expiry")
        return BasisOrder(
            root=root,
            expiry=pos.expiry,
            action=BasisAction.ROLL,
            contracts=pos.contracts,
            reason=f"roll_qualifying_expiry={roll_to.isoformat()}",
            roll_to_expiry=roll_to,
        )

    # Not in the roll window ⇒ dte >= roll_days+1 (>= 3) ⇒ exit math is safe.
    gross_exit, net_exit = _exit_gross_net(
        quote,
        config.contracts[root],
        config,
        as_of=as_of,
        tbill_bps=tbill_bps,
        sigma_daily=sigma_daily,
    )
    if gross_exit < 0:
        return close(f"basis_inverted={gross_exit:.1f}")
    if net_exit < tbill_bps:
        return close(f"carry_below_tbill={net_exit:.1f}")
    return _replace_reason(hold, f"carry_ok={net_exit:.1f}")


def _replace_reason(order: BasisOrder, reason: str) -> BasisOrder:
    return BasisOrder(
        root=order.root,
        expiry=order.expiry,
        action=order.action,
        contracts=order.contracts,
        reason=reason,
        roll_to_expiry=order.roll_to_expiry,
    )


# ---------------------------------------------------------------------------
# Unheld-root evaluation
# ---------------------------------------------------------------------------


def _plan_unheld_root(
    root: str,
    root_quotes: list[BasisQuote],
    config: BasisHarvestConfig,
    *,
    tbill_bps: float,
    brr_cents: int | None,
    ref_mid_cents: int | None,
    sigma_daily: float | None,
    sleeve_cash_cents: int,
    observed_dd_pct: float,
    as_of: date,
) -> BasisOrder | None:
    """Evaluate an unheld root. Returns None when there is simply no opportunity
    to act on (no future-dated quote); otherwise an OPEN or a SKIP with a reason."""
    candidates = [q for q in root_quotes if (q.expiry - as_of).days > 0]
    if not candidates:
        return None

    def skip(reason: str, expiry: date | None = None) -> BasisOrder:
        return BasisOrder(
            root=root,
            expiry=expiry or candidates[0].expiry,
            action=BasisAction.SKIP,
            contracts=0,
            reason=reason,
        )

    # Gate 1: drawdown stop-entries.
    if observed_dd_pct >= config.dd_stop_entries_pct:
        return skip(f"dd_stop_entries={observed_dd_pct:.1f}")

    # Gate 2: BRR presence, then sigma presence (both required to trade).
    if brr_cents is None:
        return skip("brr_gate_closed")
    if sigma_daily is None:
        return skip("no_sigma_data")

    # Gate 3: BRR tracking — root-level under the 2026-08-14 amendment: the
    # deviation is the CONTEMPORANEOUS reference mid vs the print (one number
    # per root), not each quote's live spot vs a stale print. Unmeasurable
    # (no book coverage at the print's timestamp) fails closed with its own
    # reason so the journal can tell "dislocated" from "couldn't measure".
    if ref_mid_cents is None:
        return skip("brr_tracking_unmeasurable")
    if not _brr_gate_ok(ref_mid_cents, brr_cents, config):
        return skip(f"brr_tracking_gate={_brr_dev_bps(ref_mid_cents, brr_cents):.1f}bps")
    brr_ok = candidates

    # Gate 4: open-interest floor.
    oi_ok = [q for q in brr_ok if _oi_gate_ok(q, config)]
    if not oi_ok:
        return skip("open_interest_below_floor")

    # Gate 4.5: degenerate-quote guard — filter quotes whose per-contract notional
    # rounds to ≤ 0 cents, which would cause net_carry_bps to raise ValueError.
    _spec = config.contracts[root]
    notional_ok = [
        q for q in oi_ok if _round_half_away(q.futures_bid_cents * _spec.contract_size_coin) > 0
    ]
    if not notional_ok:
        return skip("degenerate_quote", expiry=oi_ok[0].expiry)

    # Gate 5: carry threshold on the best-net expiry.
    scored = [
        (
            _entry_net_carry(
                q,
                config.contracts[root],
                config,
                as_of=as_of,
                tbill_bps=tbill_bps,
                sigma_daily=sigma_daily,
            ),
            q,
        )
        for q in notional_ok
    ]
    best_net, best_q = max(scored, key=lambda t: t[0])
    threshold = tbill_bps + config.entry_buffer_bps
    if best_net < threshold:
        return skip(f"carry_below_buffer={best_net:.1f}", expiry=best_q.expiry)

    # Gate 6: sizing.
    contracts = _size_contracts(
        best_q,
        config.contracts[root],
        config,
        sigma_daily=sigma_daily,
        budget_cents=_budget_cents(config),
        sleeve_cash_cents=sleeve_cash_cents,
    )
    if contracts < 1:
        return skip("budget_exhausted", expiry=best_q.expiry)

    return BasisOrder(
        root=root,
        expiry=best_q.expiry,
        action=BasisAction.OPEN,
        contracts=contracts,
        reason=f"net_carry_bps={best_net:.1f}",
    )


# ---------------------------------------------------------------------------
# Public planner
# ---------------------------------------------------------------------------


def plan_basis_orders(
    quotes: list[BasisQuote],
    positions: dict[str, BasisPosition],  # keyed by root
    config: BasisHarvestConfig,
    *,
    tbill_bps: float,
    brr_by_root: dict[str, int | None],  # validated BRR cents; None = gate closed
    ref_spot_mid_by_root: dict[str, int | None],  # contemporaneous ref mid; None = unmeasurable
    sigma_daily_by_root: dict[str, float],
    sleeve_cash_cents: int,
    observed_dd_pct: float,
    stressed_headroom_cents: int,
    as_of: date,
) -> list[BasisOrder]:
    """Pure planner: decide one action per root from a market snapshot.

    See the module docstring for pass structure and gate precedence. No I/O, no
    clock — everything time-dependent flows through ``as_of``.

    ``ref_spot_mid_by_root`` (2026-08-14 amendment, #1805) is the Kraken mid
    measured CONTEMPORANEOUSLY with the root's reference-rate observation —
    the book at the BRR print's own timestamp for RR-type indices, the
    quote-matched book for real-time RTI-type. The BRR tracking gate compares
    THIS mid to the print (threshold unchanged at ``brr_gate_bps``); ``None``
    means the deviation could not be measured and fails closed per root.

    ``stressed_headroom_cents`` is the sleeve-aggregate usable-cash-minus-stressed-IM
    figure (``margin.stressed_headroom_cents``, computed by the orchestrator). When
    negative, every held root is flattened with ``margin_utilization_breach``.
    """
    quotes_by_root: dict[str, list[BasisQuote]] = defaultdict(list)
    for q in quotes:
        quotes_by_root[q.root].append(q)

    orders: list[BasisOrder] = []

    # Pass 1: held roots → HOLD / CLOSE / ROLL.
    for root, pos in positions.items():
        if root not in config.contracts:
            logger.warning("basis_harvest: held position on unknown root %s — HOLD", root)
            orders.append(
                BasisOrder(
                    root=root,
                    expiry=pos.expiry,
                    action=BasisAction.HOLD,
                    contracts=0,
                    reason="unknown_root",
                )
            )
            continue
        orders.append(
            _plan_held_root(
                root,
                pos,
                quotes_by_root.get(root, []),
                config,
                tbill_bps=tbill_bps,
                brr_cents=brr_by_root.get(root),
                ref_mid_cents=ref_spot_mid_by_root.get(root),
                sigma_daily=sigma_daily_by_root.get(root),
                observed_dd_pct=observed_dd_pct,
                stressed_headroom_cents=stressed_headroom_cents,
                as_of=as_of,
            )
        )

    # Pass 2: unheld roots → OPEN / SKIP.  Roots are iterated alphabetically for
    # deterministic ordering across calls.  A shared ``remaining_cash_cents`` pool
    # tracks cross-root sleeve budget: each OPEN debits its cash need so a later
    # root (alphabetically) cannot over-draw the sleeve.
    remaining_cash_cents = sleeve_cash_cents
    for root in sorted(quotes_by_root):
        if root in positions or root not in config.contracts:
            continue
        order = _plan_unheld_root(
            root,
            quotes_by_root[root],
            config,
            tbill_bps=tbill_bps,
            brr_cents=brr_by_root.get(root),
            ref_mid_cents=ref_spot_mid_by_root.get(root),
            sigma_daily=sigma_daily_by_root.get(root),
            sleeve_cash_cents=remaining_cash_cents,
            observed_dd_pct=observed_dd_pct,
            as_of=as_of,
        )
        if order is not None:
            orders.append(order)
            if order.action is BasisAction.OPEN and order.contracts > 0:
                spec = config.contracts[root]
                sigma_val = sigma_daily_by_root.get(root) or 0.0
                opened_q = next(q for q in quotes_by_root[root] if q.expiry == order.expiry)
                im_frac_val = im_fraction(
                    sigma_val, floor=config.im_floor_fraction, k=config.im_vol_k
                )
                spot_cost = _round_half_away(opened_q.spot_ask_cents * spec.contract_size_coin)
                notional = _round_half_away(opened_q.futures_bid_cents * spec.contract_size_coin)
                im_cents = _round_half_away(
                    notional * im_frac_val * config.margin_stress_multiplier
                )
                per_contract_need = spot_cost + im_cents
                remaining_cash_cents = max(
                    0, remaining_cash_cents - order.contracts * per_contract_need
                )

    return orders
