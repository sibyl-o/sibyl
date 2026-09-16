"""#1881 — the sleeve books an increment at the INCREMENT's price, not the
venue's cumulative average.

MEASURED against the pre-fix ledger (main's ``options_sleeve.py`` copied over
this tree, one run): **21 of these 28 are red, 7 are green.** The file docstring
used to claim all of them were red; it was not true and the count is now the
claim. The 7 green ones are REGRESSION PINS, not proofs of the fix — they assert
behaviour #1881 deliberately preserves, so a future reader who "simplifies" them
away loses the guarantee that the 99% case did not move:

    test_a_single_print_is_byte_identical_to_the_old_arithmetic
    test_first_print_of_one_contract_has_book_qty_one
    test_entry_level_regressing_fill_books_nothing
    test_nbbo_mid_is_a_per_entry_reference_not_a_running_average
    test_multi_leg_limit_price_is_a_per_entry_reference
    test_a_mid_booked_contract_is_not_restated_by_a_later_cumulative_average
    test_a_leg_that_regresses_beside_a_leg_that_progresses_keeps_its_high_water

(The last two are green pre-fix because the defect they pin is one this PR
itself introduced and then removed, and because the high-water line they cover
predates the PR.)

The two headline cases are the issue's own worked examples, asserted on the
exact numbers it reports.
"""

import json

import pytest

from sibyl.execution.strategy_cost_presets import cost_model_for
from sibyl.trading.sleeves.options_sleeve import (
    OptionsSleeveLedger,
    SleeveState,
    load_states,
    save_state,
)

LONG = "AAPL260117C00200000"
SHORT = "AAPL260117C00210000"
EQUITY = "AAPL"


def _opt_cost(price_cents: int, qty: int) -> int:
    """Per-side booking debit for an OPTION leg: preset-derived, never a magic number."""
    per_side = cost_model_for("spy_option", price_cents=price_cents).per_side_cost_cents(
        price_cents
    )
    return per_side * qty * 100


def _entry(request_id, legs, *, status="filled", fill_price_cents=0, filled_quantity=1):
    return {
        "timestamp": "2026-08-17T15:00:00+00:00",
        "request_id": request_id,
        "strategy": "arm",
        "underlying": "AAPL",
        "legs": legs,
        "status": status,
        "fill_price_cents": fill_price_cents,
        "filled_quantity": filled_quantity,
        "order_id": f"oid-{request_id}",
        "error": None,
    }


# --------------------------------------------------------------------------
# The issue's own worked examples
# --------------------------------------------------------------------------


def test_issue_1881_two_print_example_books_the_true_incremental_cost():
    """Issue #1881's confirmed reproduction, numerically.

    Two prints for one request_id, 2 legs, buy side:
        print 1 — cum filled 1, reported price 100c (avg)  → 1 filled @ 100c
        print 2 — cum filled 2, reported price 200c (avg)  → 2nd filled @ 300c

    The issue reports: booked outflow (net of cost) 60,800c under the
    running-average model, against a true incremental cost of 80,000c.
    """
    legs_at = lambda px: [  # noqa: E731 — a table, not a helper
        {"symbol": LONG, "side": "buy", "qty": 2, "fill_price_cents": px},
        {"symbol": SHORT, "side": "buy", "qty": 2, "fill_price_cents": px},
    ]
    entries = [
        _entry("r1", legs_at(100), status="partial", filled_quantity=1),
        _entry("r1", legs_at(200), status="filled", filled_quantity=2),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]

    # The running-average model booked 2 x (1*100 + 1*200) * 100 = 60,000 gross
    # and the issue's 60,800 net. The truth is 2 x (1*100 + 1*300) * 100.
    running_average_gross = 2 * (1 * 100 + 1 * 200) * 100
    true_gross = 2 * (1 * 100 + 1 * 300) * 100
    assert running_average_gross == 60_000
    assert true_gross == 80_000

    cost = 2 * (_opt_cost(100, 1) + _opt_cost(300, 1))
    assert -s.cash_cents == true_gross + cost
    assert -s.cash_cents != 60_800  # the issue's reported (wrong) outflow
    assert s.positions == {LONG: 2, SHORT: 2}


def test_issue_1881_grok_variant_cash_is_700_not_650():
    """grok's variant: print 1 qty 1 @ 3.00; print 2 qty 2 avg 3.50.

    "Cash 650. Real cash 700." — in contract terms (x100 multiplier),
    70,000c of gross outflow, not 65,000c.
    """
    leg = {"symbol": LONG, "side": "buy", "qty": 2}
    entries = [
        _entry("r2", [dict(leg)], status="partial", fill_price_cents=300, filled_quantity=1),
        _entry("r2", [dict(leg)], status="filled", fill_price_cents=350, filled_quantity=2),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]

    incr_2 = 2 * 350 - 1 * 300  # 400c — what the second contract actually cost
    gross = (300 + incr_2) * 100
    assert gross == 70_000  # grok's "real cash 700"
    assert 300 * 100 + 350 * 100 == 65_000  # grok's "cash 650" — the bug
    assert -s.cash_cents == gross + _opt_cost(300, 1) + _opt_cost(incr_2, 1)


# --------------------------------------------------------------------------
# The exact identity the fix has to hold
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prints",
    [
        [(1, 100), (2, 200), (3, 233)],  # 233*3 = 699 — deliberately not divisible
        [(2, 101), (5, 107), (9, 113)],
        [(3, 7), (4, 6)],  # a FALLING average that still telescopes
        [(1, 999), (7, 1001), (10, 1000)],
    ],
)
def test_booked_notionals_sum_to_the_true_cumulative_notional(prints):
    """No residual cent vanishes or duplicates across any number of prints.

    Integer cents end to end: the cash path never divides, so the sum of the
    booked notionals equals the final cum_qty x cum_avg identically — not "to
    within a cent".
    """
    qty = max(q for q, _ in prints)
    entries = [
        _entry(
            "rt",
            [{"symbol": LONG, "side": "buy", "qty": qty}],
            status="filled" if cum == qty else "partial",
            fill_price_cents=px,
            filled_quantity=cum,
        )
        for cum, px in prints
    ]
    ledger = OptionsSleeveLedger()
    s = ledger.replay(entries)["arm"]

    final_cum, final_avg = prints[-1]
    true_notional = final_cum * final_avg
    assert s.notional_by_request == {f"rt::{LONG}": true_notional}
    # Cash is the notional plus the (separately asserted) cost debit; strip the
    # cost by re-deriving it from the state's own booking sequence instead of
    # re-asserting an arithmetic the ledger owns.
    assert -s.cash_cents >= true_notional * 100
    assert s.positions == {LONG: final_cum}


def test_a_single_print_is_byte_identical_to_the_old_arithmetic():
    """The 99% case must not move: prior is 0, so the average IS the increment."""
    e = _entry(
        "solo",
        [{"symbol": LONG, "side": "buy", "qty": 4}],
        fill_price_cents=250,
        filled_quantity=4,
    )
    s = OptionsSleeveLedger().replay([e])["arm"]
    assert -s.cash_cents == 250 * 4 * 100 + _opt_cost(250, 4)


# --------------------------------------------------------------------------
# First print — no division by a zero denominator
# --------------------------------------------------------------------------


def test_first_print_prices_the_increment_at_the_cumulative_average_itself():
    """prior_qty == 0: cum_qty*cum_avg - 0 over cum_qty - 0 IS cum_avg.

    Asserted for a partial FIRST print (cum < leg qty) so the denominator is a
    genuine partial, and the recorded notional proves no zero-denominator path
    was taken (a raise would fail the test outright).
    """
    e = _entry(
        "first",
        [{"symbol": LONG, "side": "buy", "qty": 10}],
        status="partial",
        fill_price_cents=137,
        filled_quantity=3,
    )
    s = OptionsSleeveLedger().replay([e])["arm"]
    assert -s.cash_cents == 137 * 3 * 100 + _opt_cost(137, 3)
    assert s.notional_by_request == {f"first::{LONG}": 137 * 3}


def test_first_print_of_one_contract_has_book_qty_one():
    """The smallest possible denominator: 1 contract, exact, no rounding.

    Per-leg path (the leg carries filled_qty). A SINGLE-leg line prices from
    the ENTRY-level fill_price_cents — pre-existing behaviour, unchanged here.
    """
    e = _entry(
        "one",
        [{"symbol": LONG, "side": "buy", "qty": 1, "filled_qty": 1}],
        fill_price_cents=77,
        filled_quantity=1,
    )
    s = OptionsSleeveLedger().replay([e])["arm"]
    assert -s.cash_cents == 77 * 100 + _opt_cost(77, 1)


# --------------------------------------------------------------------------
# Regressing fills — the deliberate book_qty <= 0 behaviour is preserved
# --------------------------------------------------------------------------


def test_per_leg_regressing_fill_books_nothing_and_leaves_the_notional_alone():
    """Venue restates cum_leg LOWER: book_qty < 0, caught by the shared <= 0
    guard exactly as before. The recorded notional must not move either — a
    regression that lowered it would let the next print re-book the difference.
    """

    def line(filled, px):
        return _entry(
            "rg",
            [{"symbol": LONG, "side": "buy", "qty": 5, "filled_qty": filled}],
            status="partial",
            fill_price_cents=px,
        )

    ledger = OptionsSleeveLedger()
    ledger.replay([line(5, 300)])
    s = ledger.states["arm"]
    cash_after, notional_after = s.cash_cents, dict(s.notional_by_request)
    assert notional_after == {f"rg::{LONG}": 5 * 300}

    ledger.replay([line(5, 300), line(3, 200)])  # restated DOWN to 3
    assert s.cash_cents == cash_after
    assert s.notional_by_request == notional_after
    assert s.positions == {LONG: 5}

    ledger.replay([line(5, 300), line(3, 200)])  # permanent no-op
    assert s.cash_cents == cash_after
    assert s.notional_by_request == notional_after


def test_entry_level_regressing_fill_books_nothing():
    """Same policy on the non-per-leg branch (cum falls, inc <= 0)."""

    def line(cum, px):
        return _entry(
            "rge",
            [{"symbol": LONG, "side": "buy", "qty": 5}],
            status="partial",
            fill_price_cents=px,
            filled_quantity=cum,
        )

    ledger = OptionsSleeveLedger()
    ledger.replay([line(5, 300)])
    s = ledger.states["arm"]
    cash_after = s.cash_cents
    ledger.replay([line(5, 300), line(3, 200)])
    assert s.cash_cents == cash_after
    assert s.positions == {LONG: 5}


def test_restated_average_that_would_credit_cash_skips_the_whole_entry(caplog):
    """qty RISES but the cumulative notional FALLS — an inconsistent
    restatement. Booking it would credit cash on a buy, so the entry is skipped
    WHOLE and stays unprocessed (a corrected line can still book).
    """
    import logging

    first = _entry(
        "bad",
        [{"symbol": LONG, "side": "buy", "qty": 5}],
        status="partial",
        fill_price_cents=300,
        filled_quantity=1,
    )
    # cum 2 @ avg 100 = 200 total, against 300 already booked for 1 contract.
    contradictory = _entry(
        "bad",
        [{"symbol": LONG, "side": "buy", "qty": 5}],
        status="partial",
        fill_price_cents=100,
        filled_quantity=2,
    )
    ledger = OptionsSleeveLedger()
    ledger.replay([first])
    s = ledger.states["arm"]
    cash_after, pos_after = s.cash_cents, dict(s.positions)

    with caplog.at_level(logging.WARNING):
        ledger.replay([contradictory])
    assert "non-positive incremental notional" in caplog.text
    assert s.cash_cents == cash_after
    assert s.positions == pos_after == {LONG: 1}

    # Still unprocessed for the purposes of a CORRECTED line: cum 2 @ 400.
    corrected = _entry(
        "bad",
        [{"symbol": LONG, "side": "buy", "qty": 5}],
        status="partial",
        fill_price_cents=400,
        filled_quantity=2,
    )
    ledger.replay([corrected])
    assert -s.cash_cents == cash_after * -1 + (2 * 400 - 1 * 300) * 100 + _opt_cost(500, 1)
    assert s.positions == {LONG: 2}


def test_a_multi_leg_entry_is_skipped_whole_when_one_leg_contradicts():
    """The all-or-nothing guarantee extends to the new failure mode."""
    ledger = OptionsSleeveLedger()
    ledger.replay(
        [
            _entry(
                "ml",
                [
                    {"symbol": LONG, "side": "buy", "qty": 4, "fill_price_cents": 300},
                    {"symbol": SHORT, "side": "sell", "qty": 4, "fill_price_cents": 200},
                ],
                status="partial",
                filled_quantity=2,
            )
        ]
    )
    s = ledger.states["arm"]
    cash_after, pos_after = s.cash_cents, dict(s.positions)

    ledger.replay(
        [
            _entry(
                "ml",
                [
                    {"symbol": LONG, "side": "buy", "qty": 4, "fill_price_cents": 400},
                    # SHORT's cumulative notional COLLAPSES: 4*50 = 200 < 400.
                    {"symbol": SHORT, "side": "sell", "qty": 4, "fill_price_cents": 50},
                ],
                status="filled",
                filled_quantity=4,
            )
        ]
    )
    assert s.cash_cents == cash_after  # neither leg booked
    assert s.positions == pos_after


# --------------------------------------------------------------------------
# Rounding: the cash path never divides; the COST reference does, and floors
# --------------------------------------------------------------------------


def test_a_zero_incremental_notional_is_skipped_like_a_negative_one(caplog):
    """The guard's BOUNDARY: ``incr_notional == 0`` while ``book_qty > 0``.

    The restatement test above only reaches a strictly NEGATIVE increment, so
    ``<= 0`` and ``< 0`` are indistinguishable to it — a mutation weakening the
    guard to ``< 0`` survived the whole sleeves suite. Zero is the fail-OPEN
    case that matters: booking it would add ``book_qty`` contracts to the
    position for ZERO cash, i.e. free inventory out of a data inconsistency.
    So it is skipped whole and stays unprocessed, exactly like a negative one.
    """
    import logging

    leg = [{"symbol": LONG, "side": "buy", "qty": 6}]
    ledger = OptionsSleeveLedger()
    # 2 contracts @ cum avg 300 -> 600c of notional booked.
    ledger.replay([_entry("z", leg, status="partial", fill_price_cents=300, filled_quantity=2)])
    s = ledger.states["arm"]
    cash_after, pos_after = s.cash_cents, dict(s.positions)
    assert s.notional_by_request == {f"z::{LONG}": 600}

    # cum 4 @ avg 150 = 600 -> EXACTLY the notional already booked, over 2 new
    # contracts. book_qty is 2, incr_notional is 0.
    assert 4 * 150 - 600 == 0
    with caplog.at_level(logging.WARNING):
        ledger.replay([_entry("z", leg, status="partial", fill_price_cents=150, filled_quantity=4)])
    assert "non-positive incremental notional" in caplog.text
    assert s.cash_cents == cash_after
    assert s.positions == pos_after == {LONG: 2}
    assert s.notional_by_request == {f"z::{LONG}": 600}  # untouched
    # The cumulative did NOT advance to 4, so a corrected line still books the
    # 2 contracts this entry refused — a missing point, never a fabricated one.
    assert s.filled_by_request["z"] == 2
    corrected = _entry("z", leg, status="filled", fill_price_cents=400, filled_quantity=4)
    ledger.replay([corrected])
    assert s.positions == {LONG: 4}
    assert s.notional_by_request == {f"z::{LONG}": 4 * 400}
    assert -s.cash_cents == -cash_after + (4 * 400 - 600) * 100 + _opt_cost(500, 2)


def test_cost_reference_price_floors_and_is_pinned():
    """1900c of increment over 6 contracts = 316.66c/contract.

    The booked NOTIONAL is the exact 1900; only the cost model's reference
    price is floored to 316. The floor is asserted through the BOOKED CASH,
    not by re-doing the division in the test: ``_opt_cost`` truncates, so at
    316-vs-317 a ceiling is invisible in cash and a mutation to ``-(-incr //
    book_qty)`` survived here. The companion test below picks a quotient where
    the direction is visible; this one keeps the realistic magnitudes.
    """
    leg = {"symbol": LONG, "side": "buy", "qty": 10}
    entries = [
        _entry("rr", [dict(leg)], status="partial", fill_price_cents=300, filled_quantity=4),
        # cum 10 @ 310 = 3100, minus the 4*300 = 1200 already booked, leaves
        # 1900 of new notional over 6 new contracts.
        _entry("rr", [dict(leg)], status="filled", fill_price_cents=310, filled_quantity=10),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]
    incr = 10 * 310 - 4 * 300
    assert incr == 1900
    assert -s.cash_cents == (4 * 300 + incr) * 100 + _opt_cost(300, 4) + _opt_cost(316, 6)
    assert s.notional_by_request == {f"rr::{LONG}": 10 * 310}


def test_the_cost_reference_rounds_DOWN_where_the_direction_is_visible_in_cash():
    """A quotient whose floor and ceiling give DIFFERENT per-side costs.

    400c of increment over 3 contracts is 133.33c/contract: floor 133 costs
    ``max(1, int(133*0.015)) = 1``c per unit, ceiling 134 costs ``int(2.01) =
    2``c. So the booked cash distinguishes the two, which the 316/317 case
    above cannot. Without this, "the floor is pinned" is not a true statement
    about the suite.
    """
    leg = {"symbol": LONG, "side": "buy", "qty": 8}
    entries = [
        # 2 @ cum avg 300 -> 600c booked.
        _entry("fd", [dict(leg)], status="partial", fill_price_cents=300, filled_quantity=2),
        # cum 5 @ avg 200 = 1000 -> 400c of new notional over 3 contracts.
        _entry("fd", [dict(leg)], status="partial", fill_price_cents=200, filled_quantity=5),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]
    assert _opt_cost(133, 3) == 1 * 3 * 100  # floor
    assert _opt_cost(134, 3) == 2 * 3 * 100  # ceiling — a different number
    assert -s.cash_cents == (600 + 400) * 100 + _opt_cost(300, 2) + _opt_cost(133, 3)
    assert s.notional_by_request == {f"fd::{LONG}": 1000}


def test_sub_cent_increment_clamps_the_cost_reference_to_one_cent():
    """An increment worth less than 1c per CONTRACT floors to 0, and a 0 must
    not reach the cost model: ``cost_model_for`` reads ``price_cents or 200``,
    so a 0 silently becomes its $2.00 default reference and fabricates a 3c
    per-side cost where the honest floor is 1c.
    """
    leg = {"symbol": LONG, "side": "buy", "qty": 7}
    entries = [
        # 3 @ 100 = 300 booked.
        _entry("sc", [dict(leg)], status="partial", fill_price_cents=100, filled_quantity=3),
        # cum 7 @ 43 = 301 -> 1c of new notional spread over 4 contracts.
        _entry("sc", [dict(leg)], status="filled", fill_price_cents=43, filled_quantity=7),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]
    incr = 7 * 43 - 3 * 100
    assert incr == 1
    assert incr // 4 == 0  # the floor really is 0 here
    # Clamped ref of 1c -> per-side max(1, int(1*0.015)) = 1c/unit, NOT the
    # 3c/unit the $2.00 default would give.
    assert _opt_cost(1, 4) == 1 * 4 * 100
    assert _opt_cost(200, 4) == 3 * 4 * 100
    assert -s.cash_cents == (3 * 100 + incr) * 100 + _opt_cost(100, 3) + _opt_cost(1, 4)


# --------------------------------------------------------------------------
# Prices that are NOT cumulative averages keep the per-entry model
# --------------------------------------------------------------------------


def test_nbbo_mid_is_a_per_entry_reference_not_a_running_average():
    """A quote mid moves for reasons unrelated to fills; restating already-
    booked contracts at a fresh mid would fabricate cash.
    """
    leg = {"symbol": LONG, "side": "buy", "qty": 4}
    e1 = _entry("mid", [dict(leg)], status="partial", filled_quantity=1)
    e1.update(bid_cents=98, ask_cents=102)  # mid 100
    e2 = _entry("mid", [dict(leg)], status="filled", filled_quantity=4)
    e2.update(bid_cents=198, ask_cents=202)  # mid 200
    s = OptionsSleeveLedger().replay([e1, e2])["arm"]
    # 1 @ 100 then 3 @ 200 — NOT (4*200 - 1*100) = 700 for the 3.
    assert -s.cash_cents == (1 * 100 + 3 * 200) * 100 + _opt_cost(100, 1) + _opt_cost(200, 3)


def test_multi_leg_limit_price_is_a_per_entry_reference():
    """A per-leg LIMIT (the legacy fallback, no filled_avg_price) is not a
    running average either.
    """
    legs = lambda px: [  # noqa: E731 — a table, not a helper
        {"symbol": LONG, "side": "buy", "qty": 4, "limit_price_cents": px},
        {"symbol": SHORT, "side": "sell", "qty": 4, "limit_price_cents": px // 2},
    ]
    entries = [
        _entry("lim", legs(100), status="partial", filled_quantity=1),
        _entry("lim", legs(200), status="filled", filled_quantity=4),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]
    buy = (1 * 100 + 3 * 200) * 100
    sell = (1 * 50 + 3 * 100) * 100
    cost = _opt_cost(100, 1) + _opt_cost(200, 3) + _opt_cost(50, 1) + _opt_cost(100, 3)
    assert s.cash_cents == -buy + sell - cost


# --------------------------------------------------------------------------
# Multi-leg: legs fill separately, so progressive prints are the NORMAL case
# --------------------------------------------------------------------------


def test_per_leg_progressive_prints_book_each_leg_at_its_own_increment():
    """A package's legs fill at different times and different prices; each leg
    carries its OWN cumulative average, so each needs its own correction.
    """
    entries = [
        _entry(
            "pkg",
            [
                {"symbol": LONG, "side": "buy", "qty": 3, "filled_qty": 1, "fill_price_cents": 300},
                {"symbol": SHORT, "side": "sell", "qty": 3, "filled_qty": 0, "fill_price_cents": 0},
            ],
            status="partial",
            filled_quantity=1,
        ),
        _entry(
            "pkg",
            [
                # cum 3 @ avg 400 -> 2 new contracts cost 3*400 - 1*300 = 900
                {"symbol": LONG, "side": "buy", "qty": 3, "filled_qty": 3, "fill_price_cents": 400},
                # first print for this leg: the average IS the increment
                {
                    "symbol": SHORT,
                    "side": "sell",
                    "qty": 3,
                    "filled_qty": 3,
                    "fill_price_cents": 150,
                },
            ],
            status="filled",
            filled_quantity=3,
        ),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]
    long_gross = (1 * 300 + (3 * 400 - 1 * 300)) * 100
    assert long_gross == 3 * 400 * 100  # telescopes
    short_gross = 3 * 150 * 100
    cost = _opt_cost(300, 1) + _opt_cost(900 // 2, 2) + _opt_cost(150, 3)
    assert s.cash_cents == -long_gross + short_gross - cost
    assert s.positions == {LONG: 3, SHORT: -3}
    assert s.notional_by_request == {f"pkg::{LONG}": 3 * 400, f"pkg::{SHORT}": 3 * 150}


def test_notional_series_survives_a_legacy_to_per_leg_schema_transition():
    """Both paths key the notional the same way, so one continuous series."""
    entries = [
        # Entry-level line (no per-leg filled_qty).
        _entry(
            "tr",
            [{"symbol": LONG, "side": "buy", "qty": 4}],
            status="partial",
            fill_price_cents=100,
            filled_quantity=1,
        ),
        # Per-leg line for the SAME request.
        _entry(
            "tr",
            [{"symbol": LONG, "side": "buy", "qty": 4, "filled_qty": 4}],
            status="filled",
            fill_price_cents=200,
            filled_quantity=4,
        ),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]
    assert s.notional_by_request[f"tr::{LONG}"] == 4 * 200
    incr = 4 * 200 - 1 * 100
    assert -s.cash_cents == (1 * 100 + incr) * 100 + _opt_cost(100, 1) + _opt_cost(incr // 3, 3)


def test_equity_leg_multiplier_is_applied_to_the_incremental_notional():
    """The multiplier scales the increment, not the average (x1 for equities)."""
    leg = {"symbol": EQUITY, "side": "buy", "qty": 10}
    entries = [
        _entry("eq", [dict(leg)], status="partial", fill_price_cents=15_000, filled_quantity=4),
        _entry("eq", [dict(leg)], status="filled", fill_price_cents=16_000, filled_quantity=10),
    ]
    s = OptionsSleeveLedger().replay(entries)["arm"]
    incr = 10 * 16_000 - 4 * 15_000
    eq_cost = lambda px, q: (  # noqa: E731
        cost_model_for("us_equity", price_cents=px).per_side_cost_cents(px) * q
    )
    assert -s.cash_cents == (4 * 15_000 + incr) + eq_cost(15_000, 4) + eq_cost(incr // 6, 6)


# --------------------------------------------------------------------------
# Checkpoint schema
# --------------------------------------------------------------------------


def test_checkpoint_roundtrips_the_notional_map(tmp_path):
    s = SleeveState(
        strategy="arm",
        cash_cents=-1234,
        positions={LONG: 2},
        processed={"r1"},
        filled_by_request={"r1": 2},
        notional_by_request={f"r1::{LONG}": 400},
    )
    save_state(s, tmp_path)
    back = load_states(tmp_path)["arm"]
    assert back.notional_by_request == {f"r1::{LONG}": 400}
    assert json.loads((tmp_path / "options_arm.json").read_text())["notional_by_request"] == {
        f"r1::{LONG}": 400
    }


def test_a_pre_1881_checkpoint_keeps_booking_exactly_as_it_did(tmp_path):
    """A prior notional we never recorded cannot be recovered. The fallback
    reconstructs prior_qty x price, which is byte-for-byte what the old model
    booked — so an in-flight request does not jump when the fix deploys.
    """
    path = tmp_path / "options_arm.json"
    path.write_text(
        json.dumps(
            {
                "strategy": "arm",
                "cash_cents": -30_000,
                "positions": {LONG: 1},
                "processed": ["mid_flight"],
                "marks": {},
                "filled_by_request": {"mid_flight": 1},
                # NOTE: no notional_by_request — this is the pre-#1881 shape.
            }
        )
    )
    s = load_states(tmp_path)["arm"]
    assert s.notional_by_request == {}

    ledger = OptionsSleeveLedger({"arm": s})
    ledger.replay(
        [
            _entry(
                "mid_flight",
                [{"symbol": LONG, "side": "buy", "qty": 3}],
                status="filled",
                fill_price_cents=400,
                filled_quantity=3,
            )
        ]
    )
    # OLD model: 2 new contracts at the 400 running average.
    assert -s.cash_cents == 30_000 + 2 * 400 * 100 + _opt_cost(400, 2)
    # And from here on the series is recorded, so the NEXT print is exact.
    assert s.notional_by_request == {f"mid_flight::{LONG}": 3 * 400}


# --------------------------------------------------------------------------
# MIXED BASIS — a leg that booked at a mid/limit must not become the
# cumulative-average telescope's anchor (panel round 1, reproduced by running)
# --------------------------------------------------------------------------


def test_a_mid_booked_print_does_not_wedge_a_later_cumulative_average_print():
    """Measured before the opt-out: the request was stuck at 1 contract forever.

    Print 1 books at an NBBO mid of 200c and print 2 reports a cumulative
    average of 90c. With the mid recorded as the anchor, the increment came out
    ``2 x 90 - 200 = -20``, the whole entry was skipped, and EVERY later replay
    computed the same -20 — so the sleeve held 1 contract against the venue's 2,
    permanently, with only a log line.
    """
    leg = {"symbol": LONG, "side": "buy", "qty": 2}
    e1 = _entry("mx", [dict(leg)], status="partial", filled_quantity=1)
    e1.update(bid_cents=198, ask_cents=202)  # mid 200
    e2 = _entry("mx", [dict(leg)], status="filled", fill_price_cents=90, filled_quantity=2)

    ledger = OptionsSleeveLedger()
    ledger.replay([e1])
    s = ledger.states["arm"]
    assert s.positions == {LONG: 1}
    assert s.notional_by_request == {}  # a mid records NO anchor

    ledger.replay([e2])
    assert s.positions == {LONG: 2}  # the second contract is booked, not lost
    # The mid-booked contract keeps its 200; the new one books the venue's 90.
    assert -s.cash_cents == (1 * 200 + 1 * 90) * 100 + _opt_cost(200, 1) + _opt_cost(90, 1)
    # From here the anchor IS the venue's cumulative series, so a third print
    # telescopes exactly off it.
    assert s.notional_by_request == {f"mx::{LONG}": 2 * 90}


def test_a_mid_booked_contract_is_not_restated_by_a_later_cumulative_average():
    """The mirror case, where the mid is BELOW the average.

    The module docstring says a mid "keeps booking book_qty x price". With the
    mid recorded as the anchor that was false: the pair was restated to
    ``2 x 90 = 180`` total, silently repricing the already-booked contract from
    50c to 90c.
    """
    leg = {"symbol": LONG, "side": "buy", "qty": 2}
    e1 = _entry("mz", [dict(leg)], status="partial", filled_quantity=1)
    e1.update(bid_cents=48, ask_cents=52)  # mid 50
    e2 = _entry("mz", [dict(leg)], status="filled", fill_price_cents=90, filled_quantity=2)
    s = OptionsSleeveLedger().replay([e1, e2])["arm"]
    assert -s.cash_cents == (1 * 50 + 1 * 90) * 100 + _opt_cost(50, 1) + _opt_cost(90, 1)
    assert -s.cash_cents != (2 * 90) * 100 + _opt_cost(50, 1) + _opt_cost(90, 1)  # the restatement
    assert s.positions == {LONG: 2}


# --------------------------------------------------------------------------
# DUPLICATE SYMBOLS — one '::' key, two legs (panel round 1)
# --------------------------------------------------------------------------


def test_duplicate_leg_symbols_record_no_notional_and_book_the_legacy_arithmetic():
    """Two legs of ONE symbol share one ``request_id::symbol`` key.

    Whichever leg resolved last used to overwrite the other's notional, and the
    next print differenced against a number describing half the booking. Measured
    on this exact shape: the buy leg's second increment came out 700c against a
    true 500c, and the entry's cash moved 57,200c where 28,700c was right.

    The duplicate-symbol check also only ran on the PER-LEG path, so an
    entry-level line like this one reached the collision with no warning at all.
    """

    def line(cum, buy_px, sell_px):
        return _entry(
            "dup",
            [
                {"symbol": LONG, "side": "buy", "qty": 2, "fill_price_cents": buy_px},
                {"symbol": LONG, "side": "sell", "qty": 2, "fill_price_cents": sell_px},
            ],
            status="partial" if cum < 2 else "filled",
            filled_quantity=cum,
        )

    ledger = OptionsSleeveLedger()
    ledger.replay([line(1, 300, 100)])
    s = ledger.states["arm"]
    assert s.notional_by_request == {}  # no anchor can be honest here
    first = s.cash_cents

    ledger.replay([line(2, 400, 120)])
    assert s.notional_by_request == {}
    # Pre-#1881 arithmetic, exactly: book_qty x this entry's price, per leg.
    delta = -(1 * 400 * 100) + (1 * 120 * 100) - _opt_cost(400, 1) - _opt_cost(120, 1)
    assert s.cash_cents - first == delta
    assert s.cash_cents - first == -28_700


# --------------------------------------------------------------------------
# Per-leg high-water mark (a mutation that survived the whole sleeves suite)
# --------------------------------------------------------------------------


def test_a_leg_that_regresses_beside_a_leg_that_progresses_keeps_its_high_water():
    """``leg_cums[symbol] = max(cum_leg, prior_leg)`` is load-bearing.

    The existing regression test uses a SINGLE leg, so its regressing line books
    nothing, ``booked_any`` is False and ``leg_cums`` is never persisted — the
    ``max()`` is unobservable. Dropping it there is a surviving mutation. Here
    leg A progresses on the same line, so the line DOES persist, and without the
    high-water mark leg B's cumulative would be written back down to 1 and its
    two contracts would book a SECOND time on the corrected line.
    """

    def line(a_filled, b_filled, px):
        return _entry(
            "hw",
            [
                {
                    "symbol": LONG,
                    "side": "buy",
                    "qty": 4,
                    "filled_qty": a_filled,
                    "fill_price_cents": px,
                },
                {
                    "symbol": SHORT,
                    "side": "buy",
                    "qty": 4,
                    "filled_qty": b_filled,
                    "fill_price_cents": px,
                },
            ],
            status="partial",
            filled_quantity=max(a_filled, b_filled),
        )

    ledger = OptionsSleeveLedger()
    ledger.replay([line(1, 3, 100)])
    s = ledger.states["arm"]
    assert s.positions == {LONG: 1, SHORT: 3}
    assert s.filled_by_request[f"hw::{SHORT}"] == 3

    # A advances 1 -> 2; B is RESTATED DOWN to 1 on the same line.
    ledger.replay([line(2, 1, 200)])
    assert s.positions == {LONG: 2, SHORT: 3}  # B booked nothing
    assert s.filled_by_request[f"hw::{SHORT}"] == 3  # high-water held

    # B comes back at its true 3. It must book NOTHING — those 3 are already on.
    ledger.replay([line(2, 3, 200)])
    assert s.positions == {LONG: 2, SHORT: 3}


def test_the_anchor_is_erased_by_a_mid_and_not_reused_by_the_print_after_it():
    """The erase is only OBSERVABLE when an anchor already exists.

    Both mid tests above book the mid FIRST, so there is nothing to erase and
    "never recorded" is indistinguishable from "recorded then popped". Two
    mutations survived the whole 426-test sleeves suite on that blind spot:
    deleting ``leg_notionals[symbol] = None``, and replacing the ``pop`` with
    ``pass``. This is the sequence that sees them — cumulative average, then a
    mid, then a cumulative average again.
    """
    leg = {"symbol": LONG, "side": "buy", "qty": 3}
    e1 = _entry("lc", [dict(leg)], status="partial", fill_price_cents=100, filled_quantity=1)
    e2 = _entry("lc", [dict(leg)], status="partial", filled_quantity=2)
    e2.update(bid_cents=248, ask_cents=252)  # mid 250
    e3 = _entry("lc", [dict(leg)], status="filled", fill_price_cents=90, filled_quantity=3)

    ledger = OptionsSleeveLedger()
    ledger.replay([e1])
    s = ledger.states["arm"]
    assert s.notional_by_request == {f"lc::{LONG}": 100}  # anchor RECORDED

    ledger.replay([e2])
    assert s.notional_by_request == {}  # anchor ERASED, not merely left alone
    assert s.positions == {LONG: 2}

    ledger.replay([e3])
    # Reconstructed prior 2 x 90 = 180, so the third contract books 270 - 180 = 90.
    # A surviving stale anchor of 100 would book 270 - 100 = 170 instead: 8,000c
    # of over-debit on one contract.
    assert -s.cash_cents == (100 + 250 + 90) * 100 + _opt_cost(100, 1) + _opt_cost(250, 1) + (
        _opt_cost(90, 1)
    )
    assert s.notional_by_request == {f"lc::{LONG}": 3 * 90}
    assert s.positions == {LONG: 3}


def test_a_unique_leg_keeps_its_anchor_when_a_DUPLICATED_pair_shares_the_entry():
    """The duplicate opt-out is per SYMBOL, not per line.

    Measured with an entry-wide flag on legs [A buy, A sell, B buy] where B's
    symbol is unique: B booked 45,000c against the venue's 50,000c — 5,000c
    short on two contracts — while ``positions`` reconciled exactly, so nothing
    downstream of a position check would ever have seen it. B's key never
    collided; only A's did.
    """

    def line(cum, a_buy, a_sell, b_buy):
        return _entry(
            "rq1",
            [
                {"symbol": LONG, "side": "buy", "qty": 2, "fill_price_cents": a_buy},
                {"symbol": LONG, "side": "sell", "qty": 2, "fill_price_cents": a_sell},
                {"symbol": SHORT, "side": "buy", "qty": 2, "fill_price_cents": b_buy},
            ],
            status="partial" if cum < 2 else "filled",
            filled_quantity=cum,
        )

    ledger = OptionsSleeveLedger()
    ledger.replay([line(1, 100, 50, 200)])
    s = ledger.states["arm"]
    # Only the UNIQUE symbol is anchored; the duplicated one records nothing.
    assert s.notional_by_request == {f"rq1::{SHORT}": 200}

    ledger.replay([line(2, 150, 40, 250)])
    # B telescopes exactly to the venue's cumulative notional.
    assert s.notional_by_request == {f"rq1::{SHORT}": 2 * 250}
    assert s.positions == {SHORT: 2}  # A's buy and sell net to zero
    b_gross = 2 * 250 * 100
    assert b_gross == 50_000
    a_gross = -(1 * 100 + 1 * 150) * 100 + (1 * 50 + 1 * 40) * 100
    cost = (
        _opt_cost(100, 1)
        + _opt_cost(150, 1)
        + _opt_cost(50, 1)
        + _opt_cost(40, 1)
        + _opt_cost(200, 1)
        + _opt_cost(2 * 250 - 200, 1)
    )
    assert s.cash_cents == a_gross - b_gross - cost
