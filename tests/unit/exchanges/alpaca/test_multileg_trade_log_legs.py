"""Broker order -> trade-log legs, carrying each leg's ACTUAL fill price.

THE WIRE THIS CONNECTS. `options_sleeve` now books a multi-leg entry from
per-leg `fill_price_cents`, and `append_trade_log_entry` writes whatever leg
dicts it is handed — but NOTHING produced those dicts from a broker response.
Without this, a spread order still logs legs with no price and the ledger skips
the entry, so the multi-leg capability stays inert for measurement.

The fixtures below are the VERBATIM shape Alpaca returned for the two live
orders on 2026-08-17 (`GET /v2/orders/{id}?nested=true`), not an invented one.
A fake that does not model the real API cannot catch a bug about the real API —
the two-ID incident the same morning made that concrete.

Money stays integer cents throughout: Alpaca reports prices as decimal STRINGS
in dollars, and they are parsed with Decimal, never float. `float("3.14")*100`
is 313.99999999999994, which truncates to 313 — a one-cent error per leg per
fill, silently biased downward, on the input to every NAV and PSR number.
"""

from __future__ import annotations

import pytest

from sibyl.exchanges.alpaca.client import multileg_trade_log_legs

# The real open: SELL 752P @3.14 / BUY 747P @2.62, net credit 0.52.
LIVE_OPEN = {
    "id": "47c1cee1-afe8-4e3f-b0ea-384cb1cbe4ec",
    "order_class": "mleg",
    "status": "filled",
    "limit_price": "0.34",
    "qty": "1",
    "filled_avg_price": "-0.52",
    "legs": [
        {
            "symbol": "SPY260911P00752000",
            "side": "sell",
            "position_intent": "sell_to_open",
            "ratio_qty": "1",
            "filled_qty": "1",
            "filled_avg_price": "3.14",
        },
        {
            "symbol": "SPY260911P00747000",
            "side": "buy",
            "position_intent": "buy_to_open",
            "ratio_qty": "1",
            "filled_qty": "1",
            "filled_avg_price": "2.62",
        },
    ],
}

# The real close: BUY 752P @3.17 / SELL 747P @2.61, net debit 0.56.
LIVE_CLOSE = {
    "id": "1b4b7aa1-4062-482b-99ee-c7fff6342e1f",
    "order_class": "mleg",
    "status": "filled",
    "limit_price": "0.7",
    "qty": "1",
    "filled_avg_price": "0.56",
    "legs": [
        {
            "symbol": "SPY260911P00752000",
            "side": "buy",
            "position_intent": "buy_to_close",
            "ratio_qty": "1",
            "filled_qty": "1",
            "filled_avg_price": "3.17",
        },
        {
            "symbol": "SPY260911P00747000",
            "side": "sell",
            "position_intent": "sell_to_close",
            "ratio_qty": "1",
            "filled_qty": "1",
            "filled_avg_price": "2.61",
        },
    ],
}


def test_the_REAL_open_order_converts_to_priced_legs() -> None:
    legs = multileg_trade_log_legs(LIVE_OPEN)
    assert legs == [
        {
            "symbol": "SPY260911P00752000",
            "side": "sell",
            "qty": 1,
            "filled_qty": 1,
            "fill_price_cents": 314,
        },
        {
            "symbol": "SPY260911P00747000",
            "side": "buy",
            "qty": 1,
            "filled_qty": 1,
            "fill_price_cents": 262,
        },
    ]


def test_the_REAL_close_order_converts_too() -> None:
    """Both directions, because an entry that can be opened but not closed
    leaves the sleeve holding a position its ledger cannot retire."""
    legs = multileg_trade_log_legs(LIVE_CLOSE)
    assert [leg["side"] for leg in legs] == ["buy", "sell"]
    assert [leg["fill_price_cents"] for leg in legs] == [317, 261]


def test_prices_are_parsed_as_DECIMAL_not_float() -> None:
    """`float("3.14") * 100` is 313.99999999999994 and truncates to 313 — a
    one-cent error per leg per fill, silently biased DOWN, on the input to
    every NAV and PSR number downstream. These are the values that actually
    misbehave under binary floating point."""
    payload = {
        "legs": [
            {
                "symbol": "A",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": p,
            }
            for p in ("3.14", "1.15", "8.87", "0.29", "10.05")
        ]
    }
    assert [leg["fill_price_cents"] for leg in multileg_trade_log_legs(payload)] == [
        314,
        115,
        887,
        29,
        1005,
    ]


def test_a_sub_cent_price_is_rounded_not_truncated() -> None:
    """Alpaca can report sub-cent option prices. Truncating always loses value
    in the same direction; rounding is unbiased."""
    payload = {
        "legs": [
            {
                "symbol": "A",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": "0.125",
            },
            {
                "symbol": "B",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": "0.124",
            },
        ]
    }
    assert [leg["fill_price_cents"] for leg in multileg_trade_log_legs(payload)] == [13, 12]


def test_ratio_qty_becomes_the_legs_qty() -> None:
    """A 1x2 ratio spread's second leg trades twice per package — flattening it
    would understate the position's size and its risk."""
    payload = {
        "qty": "1",
        "legs": [
            {
                "symbol": "A",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": "1.00",
            },
            {
                "symbol": "B",
                "side": "sell",
                "ratio_qty": "2",
                "filled_qty": "2",
                "filled_avg_price": "0.50",
            },
        ],
    }
    legs = multileg_trade_log_legs(payload)
    assert [leg["qty"] for leg in legs] == [1, 2]
    assert [leg["filled_qty"] for leg in legs] == [1, 2]


def test_multiple_PACKAGES_multiply_the_per_leg_quantity() -> None:
    """qty is the number of packages; each leg trades qty x ratio_qty."""
    payload = {
        "qty": "3",
        "legs": [
            {
                "symbol": "A",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "3",
                "filled_avg_price": "1.00",
            },
            {
                "symbol": "B",
                "side": "sell",
                "ratio_qty": "2",
                "filled_qty": "6",
                "filled_avg_price": "0.50",
            },
        ],
    }
    assert [leg["qty"] for leg in multileg_trade_log_legs(payload)] == [3, 6]


def test_an_UNFILLED_leg_carries_no_price_and_is_kept_visible() -> None:
    """A partially-filled package must not silently drop its unfilled leg —
    the ledger's own guard skips a priceless leg, and hiding it here would make
    a partial look complete."""
    payload = {
        "legs": [
            {
                "symbol": "A",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": "1.00",
            },
            {
                "symbol": "B",
                "side": "sell",
                "ratio_qty": "1",
                "filled_qty": "0",
                "filled_avg_price": None,
            },
        ]
    }
    legs = multileg_trade_log_legs(payload)
    assert len(legs) == 2
    assert legs[1]["filled_qty"] == 0
    assert legs[1]["fill_price_cents"] == 0


@pytest.mark.parametrize("bad", ["", "not-a-number", None, "NaN"])
def test_an_unparseable_price_becomes_zero_rather_than_raising(bad) -> None:
    """Zero is the ledger's own "invalid, skip this entry" signal. Raising here
    would take down the order path over a logging concern."""
    payload = {
        "legs": [
            {
                "symbol": "A",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": bad,
            }
        ]
    }
    assert multileg_trade_log_legs(payload)[0]["fill_price_cents"] == 0


def test_a_payload_with_NO_legs_yields_no_legs() -> None:
    assert multileg_trade_log_legs({"legs": []}) == []
    assert multileg_trade_log_legs({}) == []
    assert multileg_trade_log_legs(None) == []


def test_a_NEGATIVE_leg_price_is_refused_as_zero() -> None:
    """A single option leg cannot have a negative price. The NET package price
    can be (that is how a credit is expressed), so a negative here means the
    net was written into a leg field by mistake."""
    payload = {
        "legs": [
            {
                "symbol": "A",
                "side": "buy",
                "ratio_qty": "1",
                "filled_qty": "1",
                "filled_avg_price": "-0.52",
            }
        ]
    }
    assert multileg_trade_log_legs(payload)[0]["fill_price_cents"] == 0


def test_the_output_feeds_the_sleeve_ledger_end_to_end() -> None:
    """The whole point: these legs must book in the ledger rather than be
    skipped. Closes the loop broker -> trade log -> sleeve NAV."""
    from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger

    entry = {
        "timestamp": "2026-08-17T16:00:00+00:00",
        "request_id": "live-1",
        "strategy": "spy_put_credit_spread",
        "underlying": "SPY",
        "legs": multileg_trade_log_legs(LIVE_OPEN),
        "status": "filled",
        "fill_price_cents": 0,
        "filled_quantity": 1,
        "order_id": LIVE_OPEN["id"],
        "error": None,
    }
    states = OptionsSleeveLedger().replay([entry])
    s = states["spy_put_credit_spread"]
    assert s.positions == {"SPY260911P00752000": -1, "SPY260911P00747000": 1}
    assert s.cash_cents > 0, "a credit spread leaves the sleeve in credit"
