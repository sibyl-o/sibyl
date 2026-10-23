"""Fractional-Kelly sizing of a hunt PASS: YES at the ask, held to settlement.

A pure function of a PASS's bound, the book's ask and size, and a bankroll; it reads
nothing and writes nothing. Money is integer cents; the Kelly arithmetic is exact
rationals (:class:`fractions.Fraction`), so no float can tip a boundary.

**The bound.** ``lb_net_c`` is the hunt's live bootstrap-t bound
(:func:`sibyl.research.hunt.ratio_bootstrap_t_lb` via ``live_bound``): NET cents PER
CONTRACT at the size the PASS was validated at, ``v``. Each fill's P&L is
``size * (100 * won - ask) - kalshi_fee_cents(ask, size) - size * buffer``
(``hunt.trade_pnl_cents``) at ``size = trade_rule.size = v``, and the ratio statistic
divides cluster totals by contracts. It already prices estimation uncertainty, so no
Baker-McHale or other shrinkage is applied on top. The exact Clopper-Pearson bound
(``hunt.EXACT_TEST``) is per CLUSTER, not per contract, and is refused.

**Re-pricing at n.** The venue fee rounds up ONCE on the order total, so the per-contract
fee depends on n. At ``n != v`` the bound is re-priced to the fee at n (the buffer
cancels), and only DOWNWARD::

    LB_net(n) = LB_net(v) + min(0, fee(ask, v) / v - fee(ask, n) / n)

and the all-in price is ``k(n) = ask + fee(ask, n) / n + buffer``. Usually the round-up
costs small n more per contract, but not always (at ask 1, fee(9)/9 = 1/9 < fee(15)/15
= 2/15); a fee saving at an untested size is not credited, so ``LB_net(n) <= LB_net(v)``
at every n and a bound <= 0 never sizes a bet.

**The fraction.** Binary Kelly at all-in cost ``k`` with a net edge::

    f(n) = min(max_fraction, lam * max(0, LB_net(n)) / (100 - k(n)))

(0 when ``k(n) >= 100``). The fee appears once in the numerator (inside ``LB_net``) and
once in ``k`` as the loss leg: that is the payoff, not a double count.

**n.** For a single leg, n is the LARGEST integer in ``[0, min(ask_size, v)]`` with
``n * k(n) <= f(n) * B``, i.e. the whole cost ``n * ask + fee(ask, n) + n * buffer``
(integer cents) within the Kelly budget at n. Both sides move with n and the fee rounds
unevenly, so affordability is not monotone in n: the scan runs DOWN from the cap.

**One budget per cluster.** The legs of one ``cluster_key`` share ONE budget::

    B_c = B * min_i f_i(cap_i),    cap_i = min(ask_size_i, validated_size)

the most conservative fraction any leg reaches at its tested/allocable size (a leg with
``cap_i = 0`` cannot be allocated and does not enter the min; no allocable leg means
``B_c = 0``). The legs are allocated in SORTED ``contract_id`` order, so the result does
not depend on the caller's order; leg i takes the largest n satisfying BOTH (a) its own
Kelly, ``n * k_i(n) <= f_i(n) * B``, and (b) ``spent + n * k_i(n) <= B_c``, where
``spent`` is the integer cost of the legs before it. The fraction is taken at the cap,
not the min over n: the 1-lot fee (fee(ask, 1) is the highest per contract) can make
``LB_net(1) <= 0 < LB_net(v)``, which a min over n would turn into a zero budget; small-n
fees are already charged by (a) through the downward re-price. A binary event (``kind="binary"``)
is held in a :class:`~sibyl.exchanges.kalshi.dedup.BinaryPortfolio` under
``on_conflict="reject"``, so a second leg on one event (``NO on A`` == ``YES on B``)
raises :class:`~sibyl.exchanges.kalshi.dedup.CorrelatedBetError`. A scalar-bracket
partition (``kind="bracket"``) holds each event's legs in one
:class:`~sibyl.exchanges.kalshi.dedup.BracketExposure`; its legs are legal together and
are charged against the same single budget (the shared budget is the conservative
reading of "one exposure unit"; it is not a joint partition Kelly). The ``kind`` label
is checked against the ticker: a contract whose id alone names a binary game
(:func:`~sibyl.exchanges.kalshi.dedup.is_unambiguous_binary_game`) under
``kind="bracket"`` raises CorrelatedBetError. Series whose ids omit the game (e.g.
``KXMLB-{YY}-WIN-{TEAM}``) are not recognisable from the id, so for them ``kind`` rests
on the caller.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

from sibyl.exchanges.kalshi.dedup import (
    BinaryPortfolio,
    BracketExposure,
    CorrelatedBetError,
    EventBet,
    EventId,
    event_id_of,
    is_unambiguous_binary_game,
)
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research.hunt import BOOTSTRAP_TEST

#: A real number as the API takes it. A float is read as its shortest round-trip decimal
#: (``Fraction(str(x))``), so ``0.3`` is 3/10 and not 0.29999999999999998889...
Real = int | float | Fraction

#: The default Kelly multiplier (quarter Kelly).
DEFAULT_LAMBDA = 0.25

KINDS = ("binary", "bracket")


@dataclass(frozen=True)
class Leg:
    """One YES-at-ask leg: the contract, its ask in cents and the displayed ask size."""

    contract_id: str
    ask_c: int
    ask_size: int


@dataclass(frozen=True)
class LegSizing:
    contract_id: str
    event: EventId
    n: int
    ask_c: int
    #: ``kalshi_fee_cents(ask, n)``: the fee on the order total (0 at n = 0).
    fee_c: int
    #: ``n * ask + fee + n * buffer``: the leg's whole cost in integer cents.
    cost_c: int
    #: The all-in price per contract at n (None at n = 0).
    k: Fraction | None
    #: The bound re-priced to the fee at n (None at n = 0).
    lb_net: Fraction | None
    #: The Kelly fraction at n (0 at n = 0).
    f: Fraction


@dataclass(frozen=True)
class ClusterSizing:
    cluster_key: str
    legs: tuple[LegSizing, ...]
    #: The cluster's whole outlay, integer cents (<= ``budget``).
    cost_c: int
    bankroll_c: int
    #: ``B_c = B * min_i f_i(cap_i)``: the cluster's one Kelly budget, exact cents.
    budget: Fraction


def _is_int(x: object) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _exact(x: Real) -> Fraction:
    """``x`` as an exact rational. A float is read as the decimal it prints as
    (``Fraction(str(x))``): the value a caller wrote (``max_fraction=0.3``) or a bound
    computed in floats is taken at its shortest round-trip decimal, not at the binary
    expansion, so ``0.3 * 10`` is exactly 3 at a money boundary."""
    if isinstance(x, bool):
        raise TypeError(f"{x!r} is a bool, not a number")
    if isinstance(x, float):
        return Fraction(str(x))
    if isinstance(x, (int, Fraction)):
        return Fraction(x)
    raise TypeError(f"{x!r} is not an int, float or Fraction")


def effective_price(ask_c: int, n: int, buffer_c: int) -> Fraction:
    """``k(n) = ask + fee(ask, n) / n + buffer``: cents per contract, the fee recomputed
    on the order total of n contracts."""
    return ask_c + Fraction(kalshi_fee_cents(ask_c, n), n) + buffer_c


def lb_net_at(lb_net_c: Real, *, ask_c: int, validated_size: int, n: int) -> Fraction:
    """The bound at ``validated_size`` re-priced to the fee at ``n`` (buffer cancels),
    never above the validated bound: ``min(LB, LB + fee(v)/v - fee(n)/n)``. A smaller
    per-contract fee at n (the ceiling can land that way: at ask 1, fee(9)/9 = 1/9 <
    fee(15)/15 = 2/15) is not credited, so a bound <= 0 stays <= 0 at every n."""
    v = validated_size
    lb = _exact(lb_net_c)
    reprice = Fraction(kalshi_fee_cents(ask_c, v), v) - Fraction(kalshi_fee_cents(ask_c, n), n)
    return lb + min(Fraction(0), reprice)


def kelly_fraction(
    lb_net_c: Real, *, ask_c: int, validated_size: int, n: int, buffer_c: int,
    lam: Real, max_fraction: Real,
) -> Fraction:  # fmt: skip
    """``f(n) = min(max_fraction, lam * max(0, LB_net(n)) / (100 - k(n)))``; 0 when the
    all-in price leaves nothing to win."""
    k = effective_price(ask_c, n, buffer_c)
    if k >= 100:
        return Fraction(0)
    edge = max(Fraction(0), lb_net_at(lb_net_c, ask_c=ask_c, validated_size=validated_size, n=n))
    return min(_exact(max_fraction), _exact(lam) * edge / (100 - k))


def _check(
    lb_net_c: Real, lb_test: str, validated_size: int, bankroll_c: int, buffer_c: int,
    lam: Real, max_fraction: Real, kind: str,
) -> None:  # fmt: skip
    if lb_test != BOOTSTRAP_TEST:
        raise ValueError(
            f"lb_test {lb_test!r}: only the bootstrap-t bound is net cents per contract"
            " (the exact bound is per cluster)"
        )
    if not math.isfinite(float(lb_net_c)):
        raise ValueError(f"lb_net_c {lb_net_c!r} is not finite")
    if not _is_int(validated_size) or validated_size < 1:
        raise ValueError(f"validated_size {validated_size!r} is not a positive int")
    if not _is_int(bankroll_c) or bankroll_c < 0:
        raise ValueError(f"bankroll_c {bankroll_c!r} is not a non-negative int (cents)")
    if not _is_int(buffer_c) or buffer_c < 0:
        raise ValueError(f"buffer_c {buffer_c!r} is not a non-negative int (cents)")
    if not 0 < _exact(lam) <= 1:
        raise ValueError(f"lam {lam!r} is not in (0, 1]")
    if not 0 < _exact(max_fraction) <= 1:
        raise ValueError(f"max_fraction {max_fraction!r} is not in (0, 1]")
    if kind not in KINDS:
        raise ValueError(f"kind {kind!r} is not one of {KINDS}")


def _held(legs: Sequence[Leg], kind: str) -> list[EventBet]:
    """The legs as EventBets, through the dedup structures: a binary event holds ONE leg
    (a second raises CorrelatedBetError); a bracket event holds distinct legs."""
    for leg in legs:
        if not (_is_int(leg.ask_c) and 0 < leg.ask_c < 100):
            raise ValueError(f"{leg.contract_id}: ask {leg.ask_c!r} is not an int in 1..99")
        if not _is_int(leg.ask_size) or leg.ask_size < 0:
            raise ValueError(f"{leg.contract_id}: ask_size {leg.ask_size!r} is not an int >= 0")
    bets = [EventBet(event_id_of(g.contract_id), g.contract_id, 0, g) for g in legs]
    if kind == "binary":
        portfolio = BinaryPortfolio()
        for bet in bets:
            portfolio.add(bet, on_conflict="reject")
        return portfolio.bets()
    exposures: dict[EventId, BracketExposure] = {}
    for bet in bets:
        if is_unambiguous_binary_game(bet.contract_id):
            # The caller's label is checked against the ticker: a binary game's two
            # sides are one bet, never two partition legs (the 2026-04-16 trap).
            raise CorrelatedBetError(
                f"{bet.contract_id} is a binary game contract; kind='bracket' is refused"
            )
        exposure = exposures.setdefault(bet.event, BracketExposure(bet.event))
        if bet.contract_id in exposure.legs:
            raise ValueError(f"bracket leg {bet.contract_id} given twice")
        exposure.add_leg(bet)
    held = {id(b) for e in exposures.values() for b in e.legs.values()}
    return [b for b in bets if id(b) in held]


def size_cluster(
    cluster_key: str,
    legs: Sequence[Leg],
    *,
    lb_net_c: Real,
    lb_test: str,
    validated_size: int,
    bankroll_c: int,
    buffer_c: int,
    max_fraction: Real,
    lam: Real = DEFAULT_LAMBDA,
    kind: str = "binary",
) -> ClusterSizing:
    """Size every leg of one cluster against ONE fractional-Kelly budget.

    ``lb_net_c`` is the PASS's bootstrap-t bound (net cents per contract at
    ``validated_size``, the size the PASS was tested at; ``lb_test`` must be
    ``hunt.BOOTSTRAP_TEST``), ``buffer_c`` the spec's slippage buffer it was computed
    with, ``bankroll_c`` the bankroll B in integer cents.

    ``B_c = B * min_i f_i(cap_i)`` with ``cap_i = min(ask_size_i, validated_size)``
    (legs with ``cap_i = 0`` excluded; none allocable means ``B_c = 0``). In SORTED
    ``contract_id`` order, each leg's n is the LARGEST integer in ``[0, cap_i]`` with
    BOTH ``n * k(n) <= f(n) * B`` (its own Kelly; :func:`effective_price` and
    :func:`kelly_fraction` at n, the fee recomputed on the order total of n) and
    ``spent + n * k(n) <= B_c`` (``spent`` the integer cost of the earlier legs). The
    result does not depend on the order of ``legs``; ``legs`` comes back sorted. Floats
    are read as ``Fraction(str(x))``. Raises CorrelatedBetError for two legs on one
    binary event.
    """
    _check(lb_net_c, lb_test, validated_size, bankroll_c, buffer_c, lam, max_fraction, kind)
    held = sorted(_held(legs, kind), key=lambda b: b.contract_id)

    def f_at(leg: Leg, n: int) -> Fraction:
        return kelly_fraction(lb_net_c, ask_c=leg.ask_c, validated_size=validated_size, n=n,
                              buffer_c=buffer_c, lam=lam, max_fraction=max_fraction)  # fmt: skip

    caps = [(bet, min(bet.signal.ask_size, validated_size)) for bet in held]
    at_cap = [f_at(bet.signal, cap) for bet, cap in caps if cap > 0]
    budget = bankroll_c * min(at_cap) if at_cap else Fraction(0)
    out: list[LegSizing] = []
    spent = 0
    for bet, cap in caps:
        leg: Leg = bet.signal
        chosen = LegSizing(leg.contract_id, bet.event, 0, leg.ask_c, 0, 0, None, None,
                           Fraction(0))  # fmt: skip
        for n in range(cap, 0, -1):
            fee = kalshi_fee_cents(leg.ask_c, n)
            cost = n * leg.ask_c + fee + n * buffer_c
            f = f_at(leg, n)
            own_kelly = cost <= f * bankroll_c
            within_cluster = spent + cost <= budget
            if own_kelly and within_cluster:
                chosen = LegSizing(
                    leg.contract_id, bet.event, n, leg.ask_c, fee, cost,
                    effective_price(leg.ask_c, n, buffer_c),
                    lb_net_at(lb_net_c, ask_c=leg.ask_c, validated_size=validated_size, n=n),
                    f,
                )  # fmt: skip
                break
        spent += chosen.cost_c
        out.append(chosen)
    return ClusterSizing(cluster_key, tuple(out), spent, bankroll_c, budget)
