"""Per-strategy options sleeve — isolated NAV from the strategy-tagged trade log.

The OCaml dx-paper strategies share ONE Alpaca paper account, so the broker
cannot attribute PnL per strategy. This read-model replays
``data/options_trades.jsonl`` (written by ``OptionsOrderProxy._log_trade``,
strategy-tagged via ``OrderRequest.strategy``) into per-strategy cash +
signed-position state. NAV = capital_base + cash + Σ(qty × mark) is
cost-basis-convention-free (mirrors festina/sleeve_nav.py's argument), so no
FIFO lot engine is needed — the PSR/drawdown consumers only read NAV.

Money is INTEGER CENTS throughout (.claude/rules/positions-ledger.md).
Option legs book at price × qty × 100 (contract multiplier); equity legs ×1.

Booking price hierarchy (Phase-5 W2-A): a SINGLE-LEG entry carrying a usable
NBBO quote (bid_cents/ask_cents both > 0, bid <= ask — the W1-C forward
capture) books at mid = (bid + ask) // 2 (deterministic half-cent FLOOR,
side-agnostic); a single-leg entry without a quote books at its fill price
(= the limit for resting orders — pre-registered legacy bias); multi-leg
entries book each leg at its LIMIT price (the entry-level quote, when one
ever appears, is a NET combo quote and is deliberately ignored per-leg).
Today only the OCaml tap attaches quotes, and it emits single-leg lines only.

Fills are booked CUMULATIVELY per request_id (``SleeveState.filled_by_request``):
a "partial" (filled 4) followed by "filled" (filled 10) books only the 6-contract
increment, never re-booking the first 4. Partial fills book
min(leg.qty, cum) - min(leg.qty, prior) per leg — exact for single-leg and
equal-qty spread legs (multi-leg spread orders fill as a unit); under-books
(approximates) the 2x leg of ratio spreads UNLESS the line carries per-leg
fills (below).

INCREMENTAL NOTIONAL, not increment × running average (#1881). A venue's
``filled_avg_price`` (Alpaca per-leg and package alike) is the CUMULATIVE
AVERAGE over everything filled so far, so pricing the new contracts at it
values them at the running VWAP instead of what they cost: two prints of
1 @ 100c then cum 2 @ avg 200c booked 10,000c + 1 × 200c × 100 = 30,000c,
when the second contract actually cost 300c and the truth is 10,000c +
30,000c = 40,000c. (Executed against the pre-fix ledger, single-leg buy of
2: cash −30,400c, i.e. 30,000c of notional and 400c of cost.) So the
cumulative BOOKED notional is tracked per ``request_id::symbol`` in
``SleeveState.notional_by_request`` (price-cents × contracts, PRE-multiplier)
and each print books ``cum_qty × cum_avg − prior_notional``. That telescopes
exactly — the booked notionals sum to the final ``cum_qty × cum_avg`` with no
division and therefore no residual cent, in either direction. It applies ONLY
where the price came from a ``fill_price_cents`` field, and only while EVERY
booking for that leg did: an NBBO mid, a per-leg limit and a duplicated leg
symbol are not running averages, so they book ``book_qty × price``, record no
anchor, and ERASE any anchor already recorded — a mid left as the anchor both
restates the mid-booked contract to the venue's average and, when it sits above
that average, wedges every later print of the request into a permanent skip.
A first print (prior 0) and a single-print
request are byte-identical to the pre-#1881 arithmetic, as is any checkpoint
predating the field (a prior notional we never recorded cannot be recovered,
so the legacy value is reconstructed as ``prior_qty × price`` — exactly what
the old model implied). A cumulative pair that would book a non-positive
increment is a venue restatement, not a fill: the entry is skipped WHOLE, like
an invalid price.

Per-leg fill schema (wave-3, ratio_spread prep — the sleeve itself seeds no
earlier than Aug-20 per the pre-registration protocol §7): when EVERY leg on a
line carries a non-null integer ``filled_qty``, booking is per-leg — each leg
books its own cumulative increment, tracked under ``request_id::symbol`` keys
in the SAME flat ``filled_by_request`` dict (checkpoint-compatible; '::' can
never collide with a bare request_id). A line with ANY null ``filled_qty``
books via the legacy entry-level path (mixed lines are ambiguous by
construction). Schema transitions are honest: a request first booked
entry-level treats min(qty, entry_prior) per leg as already booked; a
pre-tracking processed request treats every leg as fully booked.

An entry is skipped WHOLE (never partially booked, never marked processed) if
any leg that would be booked resolves to a non-positive price — a corrected
later entry (same request_id, fixed price) can still book.

Net-of-cost (Phase-5 W1-A): every booked leg also debits a per-side
transaction cost from sleeve cash — option legs at the spy_option preset
(1.5% half-spread, $0 commission), equity legs at us_equity (1bp) — via
sibyl.execution.strategy_cost_presets.cost_model_for, scaled qty × multiplier.
Booked entry-price fields are untouched; the NAV series (and every PSR/DSR
downstream) is therefore net of cost. Idempotent by construction: the debit
rides the same cumulative per-request_id increment as the notional.

Expiry settlement (RCA carry-forward #2, docs/audits/2026-08-01-control1n-rca-
and-m2-ruling.md): an expired leg CASH-settles at intrinsic and is retired from
the sleeve, so a held contract can never wedge the NAV series past its expiry.
Intrinsic is derived from the underlying's close on the contract's OWN expiry
date (never today's spot — that would re-price a settled contract forever), and
an unavailable close WITHHOLDS rather than settling to $0. No transaction cost
is debited: expiry crosses no spread. See ``mark_sleeve``.

Sole writer of checkpoints: scripts/write_options_sleeve_returns.py (oneshot).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from sibyl.execution.strategy_cost_presets import cost_model_for

logger = logging.getLogger(__name__)

# $10,000 pre-registered micro-size risk unit per sleeve (Phase-4 seeding sizes
# against this same base so PSRs are comparable across sleeves).
CAPITAL_BASE_CENTS = 1_000_000

# OCC option symbol: ROOT(1-6 alnum) + YYMMDD + C/P + 8-digit strike (mills).
_OCC_RE = re.compile(r"^([A-Z][A-Z0-9]{0,5})(\d{6})([CP])(\d{8})$")

_BOOKABLE_STATUSES = frozenset({"filled", "partial"})


def is_option_symbol(symbol: str) -> bool:
    """True when ``symbol`` is an OCC option symbol (else an equity leg)."""
    return bool(_OCC_RE.match(symbol or ""))


def _leg_multiplier(symbol: str) -> int:
    return 100 if is_option_symbol(symbol) else 1


def _per_side_cost_cents(symbol: str, price_cents: int) -> int:
    """Per-UNIT per-side transaction cost for one booked leg (integer cents).

    Phase-5 W1-A net-of-cost booking: option legs use the ``spy_option`` preset
    (1.5% half-spread, $0 Alpaca options commission); equity legs use
    ``us_equity`` (1bp + PFOF drag) — applying the options half-spread to a
    several-hundred-dollar stock leg would FABRICATE a cost no manifest row
    pre-registered. Scaled by qty × multiplier at the booking site, exactly
    like the notional itself.
    """
    if is_option_symbol(symbol):
        return cost_model_for("spy_option", price_cents=price_cents).per_side_cost_cents(
            price_cents
        )
    return cost_model_for("us_equity", price_cents=price_cents).per_side_cost_cents(price_cents)


def _occ_expiry(symbol: str) -> date | None:
    """Parse an OCC symbol's expiry date, or None if not an option / unparseable."""
    m = _OCC_RE.match(symbol or "")
    if not m:
        return None
    yymmdd = m.group(2)
    try:
        return date(2000 + int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6]))
    except ValueError:
        return None


def _occ_underlying(symbol: str) -> str | None:
    """OCC root, or None if not an OCC symbol.

    An adjusted root (post-split ``AAPL1``) is returned RAW, never remapped to
    the equity ticker — an unmappable root must surface as an unavailable
    settlement price (the sleeve withholds), never as a guess that would settle
    against the wrong underlying.
    """
    m = _OCC_RE.match(symbol or "")
    return m.group(1) if m else None


def _intrinsic_cents(symbol: str, underlying_cents: int) -> int | None:
    """Settled value of ONE expired contract, integer cents. None if not OCC.

    OCC strikes are 8 digits of MILLS ($0.001), so the comparison runs in tenths
    of a cent: ``10 × S − K`` is exact, and ×100 (the contract multiplier) //10
    is exact again — an intrinsic NEVER rounds, which is what makes a settled
    leg reproducible from (symbol, settlement price) alone. Reading the strike
    as cents instead of mills would be a silent 10× error.
    """
    m = _OCC_RE.match(symbol or "")
    if m is None:
        return None
    strike_mills = int(m.group(4))
    tenths = underlying_cents * 10
    diff = tenths - strike_mills if m.group(3) == "C" else strike_mills - tenths
    return max(0, diff) * _leg_multiplier(symbol) // 10


def _entry_mid_cents(entry: dict) -> int | None:
    """NBBO mid for one trade-log ENTRY, or None when its quote is unusable.

    Phase-5 W2-A: quotes are per-ENTRY fields (W1-C forward capture). Usable
    only when BOTH bid_cents and ask_cents are non-bool ints with bid > 0,
    ask > 0 and bid <= ask. mid = (bid + ask) // 2 — a deterministic integer
    FLOOR: an odd bid+ask floors the true mid by 0.5c, applied identically to
    buys and sells (side-agnostic; max error 0.5c/unit). None never means
    "zero" — an unusable quote falls back to limit booking at the call site.
    """
    bid = entry.get("bid_cents")
    ask = entry.get("ask_cents")
    if isinstance(bid, bool) or isinstance(ask, bool):
        return None
    if not isinstance(bid, int) or not isinstance(ask, int):
        return None
    if bid <= 0 or ask <= 0 or bid > ask:
        return None
    return (bid + ask) // 2


@dataclass
class SleeveState:
    """One strategy's isolated sleeve (integer cents; convention-free NAV)."""

    strategy: str
    cash_cents: int = 0
    positions: dict[str, int] = field(default_factory=dict)  # symbol → signed qty
    processed: set[str] = field(default_factory=set)  # booked request_ids (back-compat "seen" set)
    marks: dict[str, int] = field(default_factory=dict)  # symbol → cents/contract
    filled_by_request: dict[str, int] = field(default_factory=dict)  # request_id → cumulative qty
    # #1881: cumulative BOOKED notional per ``request_id::symbol``, in
    # price-cents × contracts (PRE-multiplier, so it is directly comparable to
    # ``cum_qty × cum_avg_price`` off the wire). Always '::'-keyed, in both the
    # per-leg and the entry-level path, so a request that changes schema
    # mid-flight keeps one continuous notional series. A key ABSENT means "not
    # recorded" — never zero: the fallback then reconstructs the pre-#1881
    # value rather than treating the leg as unbooked.
    notional_by_request: dict[str, int] = field(default_factory=dict)


class OptionsSleeveLedger:
    """Replay the strategy-tagged options trade log into per-strategy sleeves."""

    def __init__(self, states: dict[str, SleeveState] | None = None) -> None:
        self._states: dict[str, SleeveState] = states or {}
        # W2-A audit counters: legs booked at NBBO mid vs at limit/fill, per
        # ledger instance (run_once builds a fresh ledger per run -> per-run).
        self.legs_mid_booked = 0
        self.legs_limit_booked = 0

    @property
    def states(self) -> dict[str, SleeveState]:
        return self._states

    def replay(self, entries: Iterable[dict]) -> dict[str, SleeveState]:
        """Book unprocessed filled quantity; idempotent + cumulative on ``request_id``."""
        for e in entries:
            status = str(e.get("status") or "").lower()
            if status not in _BOOKABLE_STATUSES:
                continue
            strategy = str(e.get("strategy") or "").strip()
            request_id = str(e.get("request_id") or "").strip()
            legs = e.get("legs") or []
            if not strategy or not request_id or not legs:
                continue
            state = self._states.setdefault(strategy, SleeveState(strategy=strategy))

            # Wave-3 ratio_spread schema: the PER-LEG path applies only when
            # EVERY leg carries a non-null integer ``filled_qty`` (a mixed line
            # is ambiguous — it books via the legacy entry-level path). Unequal
            # legs (1x2 ratio spreads) then book their true per-leg fills
            # instead of the min(qty, cum) apportionment.
            per_leg_fills = all(
                isinstance(leg.get("filled_qty"), int)
                and not isinstance(leg.get("filled_qty"), bool)
                for leg in legs
            )
            # Computed for EVERY line, not just per-leg ones: the '::' key
            # namespace is shared by ``filled_by_request`` (per-leg path only)
            # and ``notional_by_request`` (BOTH paths), so a duplicate symbol
            # collides on the notional key even when the entry-level path is
            # the one running. The quantity fallback below is not enough on its
            # own — see the cumulative-average opt-out at the booking site.
            #
            # The duplicated SET, not a boolean: only a symbol that actually
            # repeats has a colliding key. A leg whose symbol is unique on the
            # line has a collision-free key and an honest venue average, and an
            # entry-wide flag would deny it the cumulative-average model for its
            # neighbours' sake. Measured on legs [A buy, A sell, B buy] with B
            # unique, prints at cum 1 then cum 2: B booked 45,000c against the
            # venue's 50,000c, while ``positions`` reconciled exactly — so
            # position-level reconciliation would never have surfaced it.
            # (Duplicates still disable the per-leg QUANTITY path line-wide,
            # which is why the ``bare_mirror`` write below cannot be reached
            # with duplicates present.)
            _symbols = [str(leg.get("symbol") or "") for leg in legs]
            dup_symbols = {s for s in _symbols if _symbols.count(s) > 1}
            if per_leg_fills and dup_symbols:
                # Duplicate symbols would collide on the request_id::symbol
                # cumulative key — never corrupt silently; the legacy path's
                # entry-level apportionment stays well-defined for QUANTITY.
                logger.warning(
                    "options sleeve: request %s has duplicate leg symbols — per-leg "
                    "booking refused, falling back to entry-level apportionment",
                    request_id,
                )
                per_leg_fills = False

            cum = int(e.get("filled_quantity") or 0)
            if cum <= 0 and status == "filled":
                cum = max(int(leg.get("qty") or 0) for leg in legs)  # legacy: no filled_quantity
            prior = state.filled_by_request.get(request_id, 0)
            if request_id in state.processed and request_id not in state.filled_by_request:
                prior = cum  # already fully booked under the pre-tracking scheme — never re-book
            if not per_leg_fills:
                inc = cum - prior
                if inc <= 0:
                    continue  # idempotent: nothing new filled

            single_leg = len(legs) == 1
            # W2-A: NBBO-mid booking — SINGLE-LEG lines only. A quote on a
            # multi-leg line would be the NET combo quote; applying it per-leg
            # would fabricate leg prices, so multi-leg keeps per-leg limits.
            mid_cents = _entry_mid_cents(e) if single_leg else None
            if (
                single_leg
                and mid_cents is None
                and (e.get("bid_cents") is not None or e.get("ask_cents") is not None)
            ):
                logger.warning(
                    "options sleeve: request %s quotes unusable (bid=%r ask=%r) — "
                    "falling back to limit booking",
                    request_id,
                    e.get("bid_cents"),
                    e.get("ask_cents"),
                )
            qtys = {int(leg.get("qty") or 0) for leg in legs}
            if not per_leg_fills and status == "partial" and len(legs) > 1 and len(qtys) > 1:
                logger.warning(
                    "options sleeve: request %s unequal-leg partial fill — per-leg "
                    "apportionment approximate (line carries no per-leg filled_qty)",
                    request_id,
                )

            # CRITICAL: scans the PERSISTED map, never the current line's legs.
            # Computed from the current line, cascade step (2) would
            # short-circuit step (3) on a legacy→per-leg transition and
            # double-book the request (panel finding, #1244).
            request_has_leg_keys = any(
                k.startswith(f"{request_id}::") for k in state.filled_by_request
            )

            def _leg_prior(symbol: str, qty: int) -> int:
                """Per-leg booked-so-far, honest across the schema transition.

                Cascade: (1) this leg's own per-leg key; (2) per-leg-tracked
                request but a symbol never booked → 0; (3) booked ENTRY-level
                before its lines grew per-leg ``filled_qty`` → min(qty,
                entry_prior), exactly what the legacy apportionment booked;
                (4) pre-tracking fully-booked request → the whole leg.
                """
                key = f"{request_id}::{symbol}"
                if key in state.filled_by_request:
                    return state.filled_by_request[key]
                if request_has_leg_keys:
                    return 0  # per-leg tracked; this symbol simply hasn't booked yet
                if request_id in state.filled_by_request:
                    return min(qty, state.filled_by_request[request_id])
                if request_id in state.processed:
                    return qty  # pre-tracking scheme booked the full leg
                return 0

            # Resolve every bookable leg's (symbol, side, book_qty, cost ref,
            # incremental notional) BEFORE booking any of them — an invalid
            # price must skip the WHOLE entry, never half-book it.
            leg_plan: list[tuple[str, str, int, int, int]] = []
            leg_cums: dict[str, int] = {}  # symbol → cumulative to record post-book
            # symbol → cumulative BOOKED notional, or None meaning "this leg
            # did NOT book on the cumulative-average basis, so forget any
            # anchor recorded for it" (see the opt-out below).
            leg_notionals: dict[str, int | None] = {}
            invalid_symbol = ""
            invalid_reason = ""
            for leg in legs:
                symbol = str(leg.get("symbol") or "")
                side = str(leg.get("side") or "").lower()
                qty = int(leg.get("qty") or 0)
                if per_leg_fills:
                    prior_leg = _leg_prior(symbol, qty)
                    cum_leg = min(qty, int(leg.get("filled_qty") or 0))
                    # A REGRESSING fill (venue restates lower: cum_leg <
                    # prior_leg) yields book_qty < 0 → the shared <= 0 guard
                    # below skips it, and the high-water max() keeps replays
                    # of the regressed line a permanent no-op — the same
                    # ignore-regressions policy as the legacy path (which
                    # skips on inc <= 0 and never lowers its stored prior).
                    book_qty = cum_leg - prior_leg
                    leg_cums[symbol] = max(cum_leg, prior_leg)
                else:
                    # Same shape spelled out (was inline min()s): the #1881
                    # incremental-notional arithmetic needs this leg's PRIOR
                    # cumulative as a named value, not just their difference.
                    prior_leg = min(qty, prior)
                    cum_leg = min(qty, cum)
                    book_qty = cum_leg - prior_leg
                if not symbol or book_qty <= 0 or side not in ("buy", "sell"):
                    continue
                # Booking price hierarchy (W2-A): single-leg with a usable NBBO
                # quote -> the mid; single-leg without -> actual fill price;
                # multi-leg -> per-leg FILL price, falling back to the per-leg
                # limit.
                #
                # The per-leg fill tier was added 2026-08-17 and is what makes
                # multi-leg arms measurable at all. An Alpaca `mleg` order
                # carries only a NET package price — its legs have
                # symbol/ratio_qty/side and no price — so pricing from
                # `limit_price_cents` alone gave 0, tripped the invalid-price
                # guard below, and SKIPPED every spread entry. No spread arm
                # could accrue a single NAV row.
                #
                # The broker reports something strictly better, verified live:
                # per-leg `filled_avg_price` (3.14 / 2.62 on the 2026-08-17
                # 752/747 spread). Those are the prices the position was
                # actually established at, so booking them also removes the
                # "documented legacy bias" of pricing a fill at its limit.
                # A limit remains the fallback for legacy rows, never a
                # preference, and a leg with neither is still invalid rather
                # than free.
                #
                # ``price_is_cum_avg`` decides which booking model applies
                # below (#1881). A ``fill_price_cents`` is the venue's
                # CUMULATIVE AVERAGE over everything filled so far, so a later
                # print restates the earlier contracts' price and only the
                # cumulative-notional difference is new money. A mid and a
                # limit are per-ENTRY reference prices — the running-average
                # correction would be nonsense on them (it would restate
                # already-booked contracts at a fresh quote), so they keep
                # booking book_qty × price. The OCaml tap and FillTracker put
                # an order LIMIT in the entry-level ``fill_price_cents`` (their
                # own documented approximation); that is classified as a
                # cumulative average here, which is a no-op whenever the value
                # is unchanged across prints — the only shape those writers
                # produce.
                if mid_cents is not None:
                    price_cents = mid_cents
                    price_is_cum_avg = False
                elif single_leg:
                    price_cents = int(e.get("fill_price_cents") or 0)
                    price_is_cum_avg = True
                else:
                    price_cents = int(leg.get("fill_price_cents") or 0)
                    price_is_cum_avg = price_cents > 0
                    if not price_is_cum_avg:
                        price_cents = int(leg.get("limit_price_cents") or 0)
                if symbol in dup_symbols:
                    # TWO legs of THIS symbol share one ``request_id::symbol``
                    # key, so no honest cumulative notional exists for either —
                    # whichever leg resolved last would overwrite the other, and
                    # the next print would difference against a number that
                    # describes half the booking. Measured on this shape (buy
                    # 2 @300 / sell 2 @100, cum 1, then cum 2 @400/@120): the
                    # buy leg's second increment came out 700c against a true
                    # 500c, moving 57,200c of cash where 28,700c was right. So
                    # a duplicated symbol opts OUT of the cumulative-average
                    # model and books the pre-#1881 arithmetic — exactly what
                    # the quantity fallback above already does. Per SYMBOL, not
                    # per line: a unique leg sharing the entry keeps its exact
                    # anchor (see the note on ``dup_symbols`` above).
                    price_is_cum_avg = False
                if price_cents <= 0:
                    invalid_symbol = symbol
                    invalid_reason = "non-positive price"
                    break

                # #1881: book the INCREMENT's own notional, not book_qty ×
                # running average. Integer throughout — no division, so the
                # booked notionals telescope to exactly cum_qty × cum_avg and
                # no residual cent can vanish or duplicate.
                #
                # An ABSENT prior notional (a checkpoint written before this
                # field existed, or a leg the schema-transition cascade credits
                # with a prior it never booked here) is reconstructed as
                # prior_leg × price_cents. That is precisely the prior the OLD
                # model implied, so the increment reduces to book_qty ×
                # price_cents and in-flight requests keep booking exactly as
                # they did. It is also why a first print needs no special case:
                # prior_leg is 0, so the reconstruction is 0.
                #
                # A NON-cumulative-average booking records no anchor and ERASES
                # any anchor already recorded for the leg (the ``None``
                # sentinel). The telescope is valid only while EVERY booking for
                # a leg was on the cumulative-average basis. Mixing bases is
                # what silently restates a mid-booked contract to the venue's
                # average, and — when the mid sits ABOVE that average — what
                # makes every later print of the request compute a non-positive
                # increment and skip forever. Measured before this opt-out: a
                # mid of 200c followed by a cumulative average of 90c on a
                # 2-lot left the sleeve holding 1 contract against the venue's
                # 2, permanently, with only a log line.
                nkey = f"{request_id}::{symbol}"
                if price_is_cum_avg:
                    prior_notional = state.notional_by_request.get(nkey)
                    if prior_notional is None:
                        prior_notional = prior_leg * price_cents
                    incr_notional = cum_leg * price_cents - prior_notional
                    leg_notionals[symbol] = prior_notional + incr_notional
                else:
                    # book_qty > 0 and price_cents > 0 here, so this branch can
                    # never reach the non-positive guard below; prior_notional
                    # exists only to keep the two branches' locals aligned.
                    prior_notional = prior_leg * price_cents
                    incr_notional = book_qty * price_cents
                    # One slot per SYMBOL. Two legs of a duplicated symbol both
                    # land here (they are forced off the cumulative-average
                    # basis above), so the second's None overwrites the first's
                    # None — harmless only because both are None.
                    leg_notionals[symbol] = None
                if incr_notional <= 0:
                    # book_qty > 0 and price_cents > 0, so a well-formed
                    # cumulative pair ALWAYS yields a positive increment. A
                    # non-positive one means the venue restated the average
                    # downward far enough to contradict what we already booked.
                    # Booking it would CREDIT cash on a buy — money from a data
                    # inconsistency. Fail closed like an invalid price: skip the
                    # entry whole and stay unprocessed so a corrected line still
                    # books (a missing point, never a fabricated one).
                    invalid_symbol = symbol
                    invalid_reason = (
                        f"non-positive incremental notional ({incr_notional}c) — "
                        f"cum {cum_leg}x{price_cents}c vs booked {prior_notional}c"
                    )
                    break
                # Reference price for the COST model only — never a booking
                # price. FLOOR (//), matching _entry_mid_cents' deterministic
                # half-cent floor, and clamped to >= 1c: cost_model_for reads a
                # 0 as "unspecified" and substitutes its $2.00 default ref,
                # which would fabricate a cost out of a sub-cent increment.
                # Exactly equal to price_cents whenever prior_leg is 0 or the
                # price is not a running average, i.e. everywhere except a
                # genuine progressive cumulative-average print.
                cost_ref_cents = max(1, incr_notional // book_qty)
                leg_plan.append((symbol, side, book_qty, cost_ref_cents, incr_notional))
            if invalid_symbol:
                logger.warning(
                    "options sleeve: request %s has %s for leg %s — entry SKIPPED, not processed",
                    request_id,
                    invalid_reason,
                    invalid_symbol,
                )
                continue  # do NOT book, do NOT mark processed — a corrected entry can still book

            booked_any = False
            for symbol, side, book_qty, cost_ref_cents, incr_notional in leg_plan:
                multiplier = _leg_multiplier(symbol)
                notional = incr_notional * multiplier
                signed_qty = book_qty if side == "buy" else -book_qty
                state.cash_cents += -notional if side == "buy" else notional
                # Phase-5 W1-A: per-side cost debit — the persisted NAV series
                # (and every PSR/DSR downstream) is NET of transaction cost.
                # Booked price fields stay as-is; only cash carries the debit.
                cost = _per_side_cost_cents(symbol, cost_ref_cents) * book_qty * multiplier
                state.cash_cents -= cost
                new_qty = state.positions.get(symbol, 0) + signed_qty
                if new_qty == 0:
                    state.positions.pop(symbol, None)
                    state.marks.pop(symbol, None)  # a reopen must not inherit a stale mark
                else:
                    state.positions[symbol] = new_qty
                booked_any = True
            if booked_any:
                # #1881 cumulative booked notional, '::'-keyed in BOTH paths
                # (so a legacy→per-leg transition keeps one continuous series).
                # Only legs actually booked appear here; a skipped leg keeps
                # whatever was recorded before, which is what it booked.
                # Pre-#1881 ledger code ignores this dict entirely, so a
                # rollback simply reverts to the running-average model — there
                # is no bare-key mirror to write, and none would help.
                # A ``None`` value ERASES the key: that leg booked on a basis
                # the telescope cannot continue from, and an anchor left behind
                # would be differenced against a later cumulative average.
                for sym, sym_notional in leg_notionals.items():
                    nk = f"{request_id}::{sym}"
                    if sym_notional is None:
                        state.notional_by_request.pop(nk, None)
                    else:
                        state.notional_by_request[nk] = sym_notional
                if per_leg_fills:
                    # Per-leg cumulative keys (checkpoint-compatible: same flat
                    # str→int dict, '::'-separated so they can never collide
                    # with a bare request_id; OCC symbols are alnum, so '::'
                    # can never appear inside a symbol either).
                    for sym, cum_leg in leg_cums.items():
                        state.filled_by_request[f"{request_id}::{sym}"] = cum_leg
                    # ROLLBACK MIRROR (panel finding, #1244): older ledger code
                    # only looks up the bare request_id — without it, a
                    # rollback would see prior=0 and re-book the request in
                    # full. Mirror the max leg cumulative: pre-PR code books
                    # min(qty, cum) − min(qty, prior) per leg, so a max-cum
                    # bare prior makes every already-booked leg a no-op there
                    # (at worst it UNDER-books a later increment — the safe
                    # direction). New code ignores this key whenever '::' keys
                    # exist (cascade step 2).
                    bare_mirror = max(leg_cums.values(), default=0)
                    if bare_mirror > state.filled_by_request.get(request_id, 0):
                        state.filled_by_request[request_id] = bare_mirror
                else:
                    state.filled_by_request[request_id] = cum
                state.processed.add(request_id)
                if mid_cents is not None:
                    self.legs_mid_booked += len(leg_plan)
                else:
                    self.legs_limit_booked += len(leg_plan)
        return self._states


def load_trade_log(path: Path) -> list[dict]:
    """Parse the JSONL trade log; a corrupt line is skipped loudly, never fatal.

    A torn last line (concurrently appended by the writer mid-flush, no
    trailing newline yet) is deferred whole to the next run, not half-parsed.
    """
    if not path.exists():
        return []
    text = path.read_text()
    if text and not text.endswith("\n"):
        text = text[: text.rfind("\n") + 1]
    out: list[dict] = []
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            logger.warning("options sleeve: corrupt trade-log line %d in %s — skipped", i, path)
    return out


class SleeveMarkUnavailable(RuntimeError):
    """An open position has no live quote and no saved mark — withhold the point."""


def _quote_mid_cents(snap, multiplier: int) -> int | None:
    """Mid-quote in integer cents × multiplier (per contract for options, per share
    for equities), or None if unusable.

    Full float precision is preserved through the multiplier BEFORE rounding to
    an integer — rounding to cents/share first (as the old
    ``_quote_mid_cents_per_contract`` did) quantized option marks to whole
    dollars per contract, so a $1.505 mid rounded to $1.50 → $150 instead of
    $150.50, and a sub-cent deep-OTM mid (e.g. $0.005) rounded to $0.00 and was
    falsely reported unavailable.

    A non-positive quote is UNAVAILABLE (never a $0 mark) — mirrors
    festina/sleeve_nav._close_cents: fall through to the saved mark rather than
    collapsing a position to zero and fabricating a drawdown.
    """
    bid = float(getattr(snap, "bid_price", 0.0) or 0.0)
    ask = float(getattr(snap, "ask_price", 0.0) or 0.0)
    mid = (
        (bid + ask) / 2 if (bid > 0 and ask > 0) else float(getattr(snap, "last_price", 0.0) or 0.0)
    )
    if mid <= 0:
        return None
    cents = int(round(mid * 100 * multiplier))  # full precision BEFORE rounding
    return cents if cents > 0 else None


async def mark_sleeve(
    state: SleeveState,
    snapshot_fn,
    *,
    as_of: str | None = None,
    settlement_price_cents_fn=None,
) -> int:
    """Mark every open position (live mid → saved mark → raise); return NAV cents.

    Equity legs (non-OCC symbols) mark per-share (×1) via the same snapshot_fn
    quote if present, else saved mark. Raises SleeveMarkUnavailable on any
    position with neither — the caller WITHHOLDS the day's point (a missing
    point, never a fabricated one — ADR-021).

    ``as_of`` (the run date, ISO ``YYYY-MM-DD``) is optional so existing
    direct-call sites/tests keep working unchanged; when given, an OPEN option
    position whose OCC expiry is strictly before ``as_of`` SETTLES to cash at
    intrinsic (below) instead of being marked. ``as_of=None`` disables the
    whole expiry path, settlement included.

    ``settlement_price_cents_fn`` is the injected price port:
    ``await settlement_price_cents_fn(root: str, expiry: date) -> int | None``,
    returning the underlying's CLOSE on the contract's OWN expiry date in
    integer cents PER SHARE (not today's spot — an intrinsic that moved daily
    would re-price a settled contract forever). It is looked up once per
    (root, expiry) and reused across legs, so two legs of one underlying can
    never settle at two different prices. Unwired, or a price that is None or
    non-positive, raises — an unfetchable price must never become a $0
    settlement, which would fabricate a total loss on a possibly deep-ITM leg
    (same non-positive-is-unavailable policy as ``_quote_mid_cents`` and
    festina/sleeve_nav._close_cents).

    Settlement CASH-settles and RETIRES the contract: cash += signed qty ×
    intrinsic (a short's intrinsic is a liability), position and mark dropped.
    NAV STEPS by ``qty × (intrinsic − prior mark)`` — it is NOT continuous: the
    last mark was an estimate and settlement replaces it with the realized
    value. For a short leg that step is downward and can cross zero, the very
    condition returns are undefined on, so it must not be described away.
    Settlement is idempotent because the position is gone rather than because of
    a flag, and the sleeve can never wedge on that symbol again even if the
    price source later breaks. No
    transaction cost is debited — expiry crosses no spread. Assignment/exercise
    is modelled as cash settlement: options_trades.jsonl records orders, never
    assignments, so a delivered share leg could never enter the sleeve and
    would re-wedge it daily. That convention is a degree of freedom and must be
    named in the successor campaign's pre-registration, not only here.

    Marks, settled cash and retired positions are all staged and applied only
    after every symbol resolves — a raise anywhere leaves ``state`` completely
    untouched, never half-settled.
    """
    symbols = sorted(state.positions)
    as_of_date = date.fromisoformat(as_of) if as_of is not None else None
    # Expired symbols are never quoted. ``AlpacaClient.get_options_snapshot``
    # issues ONE batched request, so a single delisted contract can 4xx the whole
    # call — which would withhold the sleeve one hop before the settlement path
    # built to un-wedge it ever ran.
    quotable = [
        s
        for s in symbols
        if as_of_date is None or not ((e := _occ_expiry(s)) is not None and e < as_of_date)
    ]
    snaps = await snapshot_fn(quotable) if quotable else {}
    new_marks = dict(state.marks)
    settled_cash = 0
    settled: list[str] = []
    settle_px: dict[tuple[str, date], int] = {}
    for sym in symbols:
        if as_of_date is not None:
            expiry = _occ_expiry(sym)
            if expiry is not None and expiry < as_of_date:
                if settlement_price_cents_fn is None:
                    raise SleeveMarkUnavailable(
                        f"{sym} EXPIRED {expiry.isoformat()} — no settlement price "
                        "source wired; sleeve withheld"
                    )
                # A non-OCC symbol never reaches here (its expiry is None), so
                # the root is always parseable; "" would fail closed at the port.
                root = _occ_underlying(sym) or ""
                key = (root, expiry)
                if key not in settle_px:
                    px = await settlement_price_cents_fn(root, expiry)
                    # Type FIRST, before any coercion: int(240.70) is 240, which
                    # clears a >0 guard and is then read as 240 CENTS — a 24.76x
                    # intrinsic overstatement that drives NAV negative, i.e. the
                    # exact condition that froze control_1n. Dollars-as-float is
                    # the natural shape of an equity close, so this port must
                    # reject rather than coerce. bool is an int; exclude it.
                    if px is not None and (not isinstance(px, int) or isinstance(px, bool)):
                        raise SleeveMarkUnavailable(
                            f"{sym} EXPIRED {expiry.isoformat()} — {root} settlement "
                            f"price is non-integer ({px!r}); integer CENTS required, "
                            "sleeve withheld"
                        )
                    if px is None or px <= 0:
                        raise SleeveMarkUnavailable(
                            f"{sym} EXPIRED {expiry.isoformat()} — {root} settlement "
                            "price unavailable; sleeve withheld"
                        )
                    settle_px[key] = px
                intrinsic = _intrinsic_cents(sym, settle_px[key])
                if intrinsic is None:
                    raise SleeveMarkUnavailable(
                        f"{sym} EXPIRED {expiry.isoformat()} — unparseable OCC strike; "
                        "sleeve withheld"
                    )
                settled_cash += state.positions[sym] * intrinsic
                settled.append(sym)
                new_marks.pop(sym, None)
                continue
        mark: int | None = None
        snap = snaps.get(sym)
        if snap is not None:
            cents = _quote_mid_cents(snap, _leg_multiplier(sym))
            if cents is not None:
                mark = cents
        if mark is None:
            saved = new_marks.get(sym)
            mark = saved if (saved is not None and saved > 0) else None
        if mark is None:
            raise SleeveMarkUnavailable(sym)
        new_marks[sym] = mark
    state.marks = new_marks
    for sym in settled:
        state.positions.pop(sym, None)
    state.cash_cents += settled_cash
    return nav_cents(state)


def nav_cents(state: SleeveState) -> int:
    """NAV = capital base + cash + Σ(signed qty × mark). Integer cents."""
    marked = sum(qty * state.marks[sym] for sym, qty in state.positions.items())
    return CAPITAL_BASE_CENTS + state.cash_cents + marked


def _checkpoint_path(dir_path: Path, strategy: str) -> Path:
    return Path(dir_path) / f"options_{strategy}.json"


def save_state(state: SleeveState, dir_path: Path) -> Path:
    """Atomically persist one sleeve checkpoint (tmp+rename)."""
    path = _checkpoint_path(dir_path, state.strategy)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "strategy": state.strategy,
        "cash_cents": state.cash_cents,
        "positions": state.positions,
        "processed": sorted(state.processed),
        "marks": state.marks,
        "filled_by_request": state.filled_by_request,
        "notional_by_request": state.notional_by_request,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
    tmp.replace(path)
    return path


def load_states(dir_path: Path) -> dict[str, SleeveState]:
    """Load every options_<strategy>.json checkpoint under ``dir_path``."""
    out: dict[str, SleeveState] = {}
    d = Path(dir_path)
    if not d.exists():
        return out
    for p in sorted(d.glob("options_*.json")):
        try:
            raw = json.loads(p.read_text())
            s = SleeveState(
                strategy=str(raw["strategy"]),
                cash_cents=int(raw["cash_cents"]),
                positions={k: int(v) for k, v in (raw.get("positions") or {}).items()},
                processed=set(raw.get("processed") or []),
                marks={k: int(v) for k, v in (raw.get("marks") or {}).items()},
                filled_by_request={
                    k: int(v) for k, v in (raw.get("filled_by_request") or {}).items()
                },
                # #1881: absent on every checkpoint written before the field
                # existed. Empty means "not recorded", not "nothing booked" —
                # replay reconstructs the pre-#1881 prior per leg, so an
                # in-flight request keeps booking exactly as it did.
                notional_by_request={
                    k: int(v) for k, v in (raw.get("notional_by_request") or {}).items()
                },
            )
            out[s.strategy] = s
        except (ValueError, KeyError, TypeError):
            logger.warning("options sleeve: corrupt checkpoint %s — skipped", p)
    return out
