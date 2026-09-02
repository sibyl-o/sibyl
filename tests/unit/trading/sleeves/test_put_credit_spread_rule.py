"""The reference arm: a defined-risk short put vertical sized to a $10k sleeve.

WHY THIS STRUCTURE. On a $10k sleeve at the 10% cap the most a position may
risk is $1,000, and that constraint eliminates almost everything:

* a short single option has undefined risk far beyond the sleeve;
* a long single option is a pure premium-decay bet — which is what `butterfly`
  was accidentally running when it decayed to zero in 8 days;
* a $5-wide put vertical risks at most (500 − credit) and expresses a real
  hypothesis (short-dated index put premium is systematically rich).

MIN CREDIT IS THE POINT, not a detail. The verification spread placed on
2026-08-17 collected 34c/share against $466 of risk — ~14:1 risk/reward that no
edge could justify. That was fine for proving a wire and would be indefensible
as a strategy, so the rule refuses anything below a pre-declared floor. This
is the parameter most likely to be argued about, so it is a named constant with
its own test rather than a literal buried in a comparison.

Every parameter here is a PRE-REGISTRATION decision that a §9 amendment must
freeze before the arm accrues. They are module constants, deliberately, so the
amendment can cite them and a later change is a visible diff rather than a
tuning knob.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from sibyl.markets.base import Side
from sibyl.trading.sleeves.rules.put_credit_spread import (
    CONTRACT_MULTIPLIER,
    MIN_CREDIT_RATIO,
    SPREAD_WIDTH_DOLLARS,
    NoUsableQuote,
    PutCreditSpreadRule,
    min_credit_cents,
)

NOW = datetime(2026, 8, 17, 18, 0, tzinfo=UTC)


class FakeMarket:
    """Chain + quotes, in the shapes the Alpaca client returns."""

    def __init__(self, *, spot=775.23, strikes=None, quotes=None, expiry="2026-09-11"):
        self.spot = spot
        self.expiry = expiry
        self._strikes = strikes if strikes is not None else [735 + 5 * i for i in range(12)]
        self._quotes = quotes or {}

    async def spot_cents(self, underlying: str) -> int:
        return int(round(self.spot * 100))

    async def put_chain(self, underlying: str, *, dte_min: int, dte_max: int):
        return [
            {"symbol": self._occ(k), "strike_price": float(k), "expiration_date": self.expiry}
            for k in self._strikes
        ]

    async def quotes(self, symbols):
        out = {}
        for s in symbols:
            if s in self._quotes:
                out[s] = self._quotes[s]
        return out

    def _occ(self, strike: int) -> str:
        return f"SPY{self.expiry.replace('-', '')[2:]}P{int(strike * 1000):08d}"

    def set_quote(self, strike: int, bid: float, ask: float) -> None:
        self._quotes[self._occ(strike)] = {"bid_price": bid, "ask_price": ask}


def _market_with_credit(short_bid: float, long_ask: float, *, short_k=750, long_k=745):
    m = FakeMarket()
    m.set_quote(short_k, bid=short_bid, ask=short_bid + 0.05)
    m.set_quote(long_k, bid=long_ask - 0.05, ask=long_ask)
    return m


def _run(market, **kw):
    rule = PutCreditSpreadRule(market=market, underlying="SPY", **kw)
    return asyncio.run(rule(arm="a", now=NOW, sleeve_base_cents=1_000_000))


# --- the produced plan ------------------------------------------------------


def test_a_healthy_market_produces_a_defined_risk_plan() -> None:
    plan = _run(_market_with_credit(short_bid=3.10, long_ask=2.40))  # 50c credit
    assert plan is not None
    assert plan.side is Side.SELL
    assert plan.net_price_cents < 0, "a credit spread is submitted NEGATIVE"
    assert len(plan.legs) == 2
    sides = [leg["side"] for leg in plan.legs]
    assert sides == ["sell", "buy"], "sell the nearer strike, buy the further one"


def test_max_loss_is_width_minus_credit_and_fits_the_sleeve() -> None:
    plan = _run(_market_with_credit(short_bid=3.10, long_ask=2.40))
    credit = abs(plan.net_price_cents)
    assert plan.max_loss_cents == (SPREAD_WIDTH_DOLLARS * 100 - credit) * CONTRACT_MULTIPLIER
    assert plan.max_loss_cents <= 100_000, "must fit the 10% cap on a $10k sleeve"


def test_the_short_strike_is_BELOW_spot() -> None:
    """A put credit spread is a bullish-to-neutral structure; a short strike
    above spot would be deep ITM and is a different trade entirely."""
    plan = _run(_market_with_credit(short_bid=3.10, long_ask=2.40))
    short_leg = next(leg for leg in plan.legs if leg["side"] == "sell")
    strike = int(short_leg["symbol"][-8:]) / 1000
    assert strike < 775.23


def test_the_legs_are_the_declared_width_apart() -> None:
    plan = _run(_market_with_credit(short_bid=3.10, long_ask=2.40))
    strikes = sorted(int(leg["symbol"][-8:]) / 1000 for leg in plan.legs)
    assert strikes[1] - strikes[0] == SPREAD_WIDTH_DOLLARS


# --- the refusals -----------------------------------------------------------


def test_a_credit_BELOW_the_floor_is_no_signal() -> None:
    """The 2026-08-17 verification spread: 34c/share against $466 of risk, ~14:1
    risk/reward. Fine for proving a wire, indefensible as a strategy."""
    assert min_credit_cents() > 34, "the floor must actually exclude that trade"
    plan = _run(_market_with_credit(short_bid=3.00, long_ask=2.66))  # 34c
    assert plan is None


def test_the_amendment_calibration_table_through_the_real_rule() -> None:
    """§9 amendment #2's calibration quotes, run through the RULE, not arithmetic:
    43c/48c decline, 57c trades; 49c declines and 50c trades pin the inclusive
    boundary (panel F16 — a one-character `<` → `<=` typo must redden here)."""
    for cents, trades in ((43, False), (48, False), (49, False), (50, True), (57, True)):
        plan = _run(_market_with_credit(short_bid=3.00, long_ask=3.00 - cents / 100))
        assert (plan is not None) is trades, f"{cents}c should {'trade' if trades else 'decline'}"


def test_a_credit_exactly_AT_the_floor_is_accepted() -> None:
    """Inclusive boundary — the floor is the minimum ACCEPTABLE credit."""
    m = FakeMarket()
    m.set_quote(750, bid=2.00 + min_credit_cents() / 100, ask=2.05 + min_credit_cents() / 100)
    m.set_quote(745, bid=1.95, ask=2.00)
    plan = _run(m)
    assert plan is not None
    assert abs(plan.net_price_cents) >= min_credit_cents()


def test_a_NEGATIVE_net_credit_is_no_signal_not_an_inverted_plan() -> None:
    """If the further-out strike costs more than the nearer one collects, the
    quotes are crossed or stale. Submitting it would pay a debit for a
    structure that only makes sense for a credit."""
    plan = _run(_market_with_credit(short_bid=2.00, long_ask=2.50))
    assert plan is None


def test_MISSING_quotes_raise_NoUsableQuote_rather_than_guessing() -> None:
    """A missing NBBO is `quote_unavailable`, which is a GREEN coded decline —
    distinct from `no_signal`, which means the rule evaluated and declined.
    Conflating them would hide a data outage as a strategy decision."""
    m = FakeMarket()  # no quotes set at all
    with pytest.raises(NoUsableQuote):
        _run(m)


def test_an_EMPTY_chain_raises_NoUsableQuote() -> None:
    with pytest.raises(NoUsableQuote):
        _run(FakeMarket(strikes=[]))


def test_no_strike_at_the_declared_WIDTH_is_no_signal() -> None:
    """A chain with 10-point spacing cannot express a 5-wide spread. That is a
    market-structure fact, not an error — decline rather than substitute a
    different width, which would silently change the position's risk."""
    m = FakeMarket(strikes=[730, 740, 750, 760, 770])
    m.set_quote(750, bid=3.10, ask=3.15)
    assert _run(m) is None


def test_a_plan_that_would_breach_the_sleeve_cap_is_refused_here_too() -> None:
    """Belt and braces with the order-path assertion: a rule that could emit an
    over-cap plan should not, even though run_session would refuse it."""
    m = _market_with_credit(short_bid=3.10, long_ask=2.40)
    plan = asyncio.run(
        PutCreditSpreadRule(market=m, underlying="SPY")(arm="a", now=NOW, sleeve_base_cents=100_000)
    )
    assert plan is None, "a $5-wide spread cannot fit a $1,000 sleeve"


# --- parameters are pre-registration decisions ------------------------------


def test_the_frozen_parameters_are_named_constants() -> None:
    """They must be citable by a §9 amendment, and a later change must be a
    visible diff rather than a tuning knob."""
    assert SPREAD_WIDTH_DOLLARS == 5
    # §9 amendment #2 Decision 1 (operator 2026-08-18; panel 6/6): the floor is
    # a RATIO on executable credit — 1 − (binary-worst-case breakeven), pinning
    # the worst-case required win rate at 90% at ANY width. The retired 60c
    # absolute floor was a width filter in disguise.
    assert MIN_CREDIT_RATIO == 0.10
    assert min_credit_cents() == 50  # derived at the frozen $5 width
    # The amendment's own calibration table, checked against the frozen floor:
    # 43c and 48c (2026-08-17 manual quotes) still decline; 57c, 59c and 73c trade.
    for cents, trades in ((43, False), (48, False), (57, True), (59, True), (73, True)):
        assert (cents >= min_credit_cents()) is trades, cents
    # Risk/reward at the floor: risk 450c to make 50c is 9:1. Stated so the
    # amendment records what was actually pre-registered.
    worst = (SPREAD_WIDTH_DOLLARS * 100 - min_credit_cents()) * CONTRACT_MULTIPLIER
    reward = min_credit_cents() * CONTRACT_MULTIPLIER
    assert worst == 45_000 and reward == 5_000
    assert worst / reward == 9
