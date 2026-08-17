"""Panel findings, 2026-08-17 round 3. Five defects, each named with its legs.

The sharpest one is Gemini's #1 CRITICAL, and my own measured data proves it:
the trade log booked `abs(plan.net_price_cents)` — the price we ASKED for. On
2026-08-17 I submitted at 0.34 and filled at -0.52. Booking the plan would have
recorded a 52c error on a trade whose whole credit was 52c, and every NAV, PSR
and DSR figure downstream is computed from that number.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.markets.base import Order, Side
from sibyl.trading.sleeves.producer import SessionOutcome, evaluate_registration
from sibyl.trading.sleeves.rules.put_credit_spread import (
    NoUsableQuote,
    PutCreditSpreadRule,
)
from sibyl.trading.sleeves.session_runner import TradePlan, run_session

SPREAD = [
    {"symbol": "SPY260911P00752000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260911P00747000", "side": "buy", "ratio_qty": 1},
]


class Broker:
    def __init__(self, *, legs=None, package_price="-0.52", qty="1"):
        self.legs = legs
        self.package_price = package_price
        self.qty = qty

    async def place_multileg_options_order(self, *, legs, qty, net_price_cents, side, order_id=""):
        return Order(
            contract_id="x",
            order_id=order_id or "cid",
            side=side,
            price_cents=abs(net_price_cents),
            quantity=qty,
            status="new",
            exchange_order_id="srv-1",
        )

    async def get_order_raw(self, order_id: str) -> dict:
        return {
            "id": "srv-1",
            "status": "filled",
            "qty": self.qty,
            "filled_avg_price": self.package_price,
            "legs": self.legs
            or [
                {
                    "symbol": "SPY260911P00752000",
                    "side": "sell",
                    "ratio_qty": "1",
                    "filled_qty": "1",
                    "filled_avg_price": "3.14",
                },
                {
                    "symbol": "SPY260911P00747000",
                    "side": "buy",
                    "ratio_qty": "1",
                    "filled_qty": "1",
                    "filled_avg_price": "2.62",
                },
            ],
        }


async def _rule(**_):
    # The PLAN asked for 34c. The broker filled at 52c. They must not be conflated.
    return TradePlan(
        legs=SPREAD,
        qty=1,
        net_price_cents=-34,
        side=Side.SELL,
        max_loss_cents=44_800,
        underlying="SPY",
    )


def _run(tmp_path: Path, broker):
    return asyncio.run(
        run_session(
            arm="a",
            rule=_rule,
            broker=broker,
            now=datetime(2026, 8, 17, 18, 0, tzinfo=UTC),
            sessions_path=tmp_path / "s.jsonl",
            trade_log_path=tmp_path / "t.jsonl",
            poll_interval_s=0,
            max_polls=2,
        )
    )


def _row(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "t.jsonl").read_text().splitlines()[0])


# --- 6/7 legs: the trade log booked the PLAN, not the FILL -------------------


def test_the_trade_log_books_the_ACTUAL_fill_price_not_the_plan(tmp_path: Path) -> None:
    """Gemini's #1 CRITICAL, and my own 2026-08-17 data proves it: submitted
    0.34, filled -0.52. Booking the plan records a 52c error on a trade whose
    entire credit is 52c."""
    _run(tmp_path, Broker(package_price="-0.52"))
    assert _row(tmp_path)["fill_price_cents"] == 52, "the FILL, not the 34c plan"


def test_a_package_price_the_broker_did_not_report_falls_back_to_the_plan(
    tmp_path: Path,
) -> None:
    """Degrade rather than fabricate: an absent package price is missing data,
    and the plan is the only other number available."""
    _run(tmp_path, Broker(package_price=None))
    assert _row(tmp_path)["fill_price_cents"] == 34


# --- 7/7 legs: max(filled_qty) is wrong for a package -----------------------


def test_package_quantity_is_the_MIN_normalised_by_RATIO_not_the_max(
    tmp_path: Path,
) -> None:
    """A 1x2 ratio spread filling completely is ONE package, not two. `max`
    picks the most optimistic leg — the worst aggregation for exactly the case
    that matters."""
    legs = [
        {
            "symbol": "A",
            "side": "sell",
            "ratio_qty": "1",
            "filled_qty": "1",
            "filled_avg_price": "3.00",
        },
        {
            "symbol": "B",
            "side": "buy",
            "ratio_qty": "2",
            "filled_qty": "2",
            "filled_avg_price": "1.00",
        },
    ]
    out = _run(tmp_path, Broker(legs=legs))
    assert out.status == "filled"
    assert out.filled_qty == 1, "one PACKAGE, even though a leg shows 2 contracts"


def test_the_recorded_quantity_is_the_filled_packages_not_the_planned_ones(
    tmp_path: Path,
) -> None:
    """`filled_quantity` was `plan.qty` — what we asked for. If the venue fills
    fewer packages than requested the log must say so."""
    legs = [
        {
            "symbol": "A",
            "side": "sell",
            "ratio_qty": "1",
            "filled_qty": "2",
            "filled_avg_price": "3.00",
        },
        {
            "symbol": "B",
            "side": "buy",
            "ratio_qty": "1",
            "filled_qty": "2",
            "filled_avg_price": "2.00",
        },
    ]
    _run(tmp_path, Broker(legs=legs, qty="3"))  # asked 3 packages, 2 filled
    assert _row(tmp_path)["filled_quantity"] == 2


# --- 6/7 legs: quote_unavailable can green a dead producer ------------------


def _q(date_iso: str, reason: str = "quote_unavailable") -> SessionOutcome:
    return SessionOutcome(session_date=date_iso, arm="a", status="no_trade", reason=reason)


def _fill(date_iso: str) -> SessionOutcome:
    return SessionOutcome(
        session_date=date_iso,
        arm="a",
        status="filled",
        reason="filled",
        exchange_order_id="oid",
        filled_qty=1,
        max_loss_cents=44_800,
    )


WEEK = ["2026-08-17", "2026-08-18", "2026-08-19", "2026-08-20", "2026-08-21"]


def test_a_streak_made_mostly_of_quote_unavailable_cannot_register() -> None:
    """Gemini's scenario: market data breaks Tuesday, the producer appends
    `quote_unavailable` Wed-Fri, and the gate sees five green days while the
    thing has been dead for 80% of the window. A streak of "I could not read
    the market" is not evidence that a producer works."""
    outcomes = [_fill(WEEK[0])] + [_q(d) for d in WEEK[1:]]
    v = evaluate_registration(outcomes, arm="a", as_of="2026-08-21")
    assert v.green_streak == 5
    assert not v.may_register
    assert "quote_unavailable" in v.reason


def test_an_occasional_quote_outage_does_NOT_block_registration() -> None:
    """The bar must not be so tight that one bad data day disqualifies a
    working producer."""
    outcomes = [_fill(WEEK[0]), _q(WEEK[1]), _fill(WEEK[2]), _fill(WEEK[3]), _fill(WEEK[4])]
    assert evaluate_registration(outcomes, arm="a", as_of="2026-08-21").may_register


# --- Grok: a crossed book still submits ------------------------------------


class FakeMarket:
    def __init__(self, quotes, expiry="2026-09-11", strikes=None):
        self._q = quotes
        self.expiry = expiry
        self._strikes = strikes if strikes is not None else [735 + 5 * i for i in range(12)]

    def occ(self, k, expiry=None):
        e = (expiry or self.expiry).replace("-", "")[2:]
        return f"SPY{e}P{int(k * 1000):08d}"

    async def spot_cents(self, u):
        return 77523

    async def put_chain(self, u, *, dte_min, dte_max):
        return [
            {"symbol": self.occ(k), "strike_price": float(k), "expiration_date": self.expiry}
            for k in self._strikes
        ]

    async def quotes(self, symbols):
        return {s: self._q[s] for s in symbols if s in self._q}


def test_an_ABSURD_credit_wider_than_the_spread_is_refused() -> None:
    """A credit >= the width means a crossed or garbage book: max loss would be
    zero or negative, which is a free-money claim, and the plan still submitted."""
    m = FakeMarket({})
    m._q[m.occ(750)] = {"bid_price": 9.00, "ask_price": 9.05}  # 600c credit on a 500c width
    m._q[m.occ(745)] = {"bid_price": 2.95, "ask_price": 3.00}
    plan = asyncio.run(
        PutCreditSpreadRule(market=m, underlying="SPY")(
            arm="a", now=datetime(2026, 8, 17, tzinfo=UTC), sleeve_base_cents=1_000_000
        )
    )
    assert plan is None


# --- 3/7 legs CRITICAL: legs from DIFFERENT expiries ------------------------


def test_legs_from_DIFFERENT_expiries_are_refused() -> None:
    """A diagonal is not a vertical. `by_strike` keyed on strike alone across a
    25-50 DTE window can pair a short and long from different expiries, and the
    max-loss arithmetic (width x 100 - credit) is then simply false.

    The production adapter already restricts to the nearest expiry, so this is
    defence in depth — but the rule must not depend on an adapter's manners for
    a risk-critical invariant.
    """

    class MixedExpiry(FakeMarket):
        async def put_chain(self, u, *, dte_min, dte_max):
            return [
                {
                    "symbol": self.occ(750, "2026-09-11"),
                    "strike_price": 750.0,
                    "expiration_date": "2026-09-11",
                },
                {
                    "symbol": self.occ(745, "2026-10-16"),
                    "strike_price": 745.0,
                    "expiration_date": "2026-10-16",
                },
            ]

    m = MixedExpiry({})
    m._q[m.occ(750, "2026-09-11")] = {"bid_price": 3.10, "ask_price": 3.15}
    m._q[m.occ(745, "2026-10-16")] = {"bid_price": 2.35, "ask_price": 2.40}
    plan = asyncio.run(
        PutCreditSpreadRule(market=m, underlying="SPY")(
            arm="a", now=datetime(2026, 8, 17, tzinfo=UTC), sleeve_base_cents=1_000_000
        )
    )
    assert plan is None


def test_a_chain_with_NO_expiry_field_is_refused_rather_than_assumed() -> None:
    """Missing expiry data cannot be treated as "same expiry" — that is the
    assumption the finding is about."""

    class NoExpiry(FakeMarket):
        async def put_chain(self, u, *, dte_min, dte_max):
            return [{"symbol": self.occ(k), "strike_price": float(k)} for k in (750, 745)]

    m = NoExpiry({})
    m._q[m.occ(750)] = {"bid_price": 3.10, "ask_price": 3.15}
    m._q[m.occ(745)] = {"bid_price": 2.35, "ask_price": 2.40}
    with pytest.raises(NoUsableQuote):
        asyncio.run(
            PutCreditSpreadRule(market=m, underlying="SPY")(
                arm="a", now=datetime(2026, 8, 17, tzinfo=UTC), sleeve_base_cents=1_000_000
            )
        )
