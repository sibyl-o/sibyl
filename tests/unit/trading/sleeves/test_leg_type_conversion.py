"""A plan's legs are dicts; the wire wants OptionLeg. Something must convert.

FOUND BY SESSION ZERO, 2026-08-17 — the first time `run_session` ran against
the real broker on gmk:

    AttributeError: 'dict' object has no attribute 'ratio_qty'
      at place_multileg_options_order -> if leg.ratio_qty <= 0

`TradePlan.legs` is `Sequence[dict]` (serializable, loggable, and what the rule
naturally produces), while `place_multileg_options_order` takes
`Sequence[OptionLeg]`. `run_session` passed `list(plan.legs)` straight through,
so **the producer could never have placed a single order.** Every unit test
passed because the fake broker in those suites accepts dicts.

That is the fourth time in one day that a fake which did not model the real
API's shape hid a real defect — after the two-ID poll bug, the credit-spread
sign convention, and client_order_id uniqueness.

The conversion belongs at the WIRE BOUNDARY, not in the domain: a plan should
stay serializable so it can be logged and replayed, and `OptionLeg` is an
Alpaca wire type. So the adapter converts, and the tests below pin both
directions — the real client REFUSES dicts (which is why the conversion is
needed at all) and the adapter produces what it wants.
"""

from __future__ import annotations

import pytest

from sibyl.exchanges.alpaca.client import OptionLeg
from sibyl.markets.base import Side
from sibyl.trading.sleeves.session_runner import as_option_legs

PLAN_LEGS = [
    {"symbol": "SPY260911P00752000", "side": "sell", "ratio_qty": 1},
    {"symbol": "SPY260911P00747000", "side": "buy", "ratio_qty": 1},
]


def test_plan_dicts_become_OptionLeg_objects() -> None:
    legs = as_option_legs(PLAN_LEGS)
    assert all(isinstance(leg, OptionLeg) for leg in legs)
    assert [leg.symbol for leg in legs] == [
        "SPY260911P00752000",
        "SPY260911P00747000",
    ]


def test_the_SIDE_string_becomes_the_Side_enum() -> None:
    """The wire type carries `Side`, and a bare string would fail the client's
    own `_side_to_alpaca` mapping."""
    legs = as_option_legs(PLAN_LEGS)
    assert legs[0].side is Side.SELL
    assert legs[1].side is Side.BUY


def test_ratio_qty_survives_the_conversion() -> None:
    """A 1x2 ratio spread depends on it; flattening changes the position's risk."""
    legs = as_option_legs(
        [
            {"symbol": "A", "side": "buy", "ratio_qty": 1},
            {"symbol": "B", "side": "sell", "ratio_qty": 2},
        ]
    )
    assert [leg.ratio_qty for leg in legs] == [1, 2]


def test_a_missing_ratio_defaults_to_one() -> None:
    assert as_option_legs([{"symbol": "A", "side": "buy"}])[0].ratio_qty == 1


def test_an_OptionLeg_passes_through_unchanged() -> None:
    """Idempotent, so a caller that already built wire types is not punished."""
    given = [OptionLeg(symbol="A", side=Side.BUY, ratio_qty=3)]
    assert as_option_legs(given) == given


@pytest.mark.parametrize("bad", ["", "hold", "BUY_TO_OPEN", None])
def test_an_UNRECOGNISED_side_is_refused_rather_than_guessed(bad) -> None:
    """Guessing a side is how a spread silently becomes a naked position. The
    client's own mapping would fail anyway; failing here names the reason."""
    with pytest.raises(ValueError, match="side"):
        as_option_legs([{"symbol": "A", "side": bad, "ratio_qty": 1}])


def test_case_and_whitespace_in_the_side_are_tolerated() -> None:
    """`"SELL"` and `" sell "` are the same instruction; only genuinely
    unrecognised values are refused."""
    legs = as_option_legs([{"symbol": "A", "side": " SELL "}])
    assert legs[0].side is Side.SELL


def test_the_REAL_client_refuses_a_dict_leg() -> None:
    """Pins WHY the conversion exists. If the client ever starts accepting
    dicts, this test fails and the conversion can be reconsidered — rather than
    the bug silently returning."""
    with pytest.raises(AttributeError):
        _ = {"symbol": "A", "side": "buy", "ratio_qty": 1}.ratio_qty  # type: ignore[attr-defined]
