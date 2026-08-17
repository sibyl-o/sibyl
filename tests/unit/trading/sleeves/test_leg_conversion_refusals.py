"""The conversion must not COERCE away errors the client would have caught.

Self-review of the session-zero fix, before it merged. `as_option_legs` was
written with `max(1, int(leg.get("ratio_qty") or 1))` and
`str(leg.get("symbol") or "")`, and both quietly repair malformed input:

    ratio_qty=0   -> 1      (0 is falsy, so `or 1` fires)
    ratio_qty=-2  -> 1      (max() clamps)
    symbol=""     -> ""     (passes through)

The client validates `ratio_qty > 0` and rejects duplicate symbols — but a
coercion UPSTREAM of a validator means the validator never sees the bad value.
A 1x2 ratio spread whose second leg carries `ratio_qty=0` would silently become
1x1: half the intended size on that leg, a different risk profile, and no error
anywhere. And a single empty symbol slips the duplicate check too (`["", "B"]`
has no repeats), so it would reach the broker.

That is the same class as the bug this whole fix exists for — a wrong value
travelling silently to the wire — so it must not be reintroduced by the repair.
Refuse, do not repair.
"""

from __future__ import annotations

import pytest

from sibyl.exchanges.alpaca.client import OptionLeg
from sibyl.markets.base import Side
from sibyl.trading.sleeves.session_runner import as_option_legs


@pytest.mark.parametrize("bad", [0, -1, -2])
def test_a_NON_POSITIVE_ratio_is_refused_not_clamped_to_one(bad) -> None:
    """The client refuses ratio <= 0. Clamping here means it never gets to."""
    with pytest.raises(ValueError, match="ratio"):
        as_option_legs([{"symbol": "A", "side": "buy", "ratio_qty": bad}])


def test_a_1x2_spread_cannot_silently_become_1x1() -> None:
    """The consequence, stated as the position it would create."""
    with pytest.raises(ValueError, match="ratio"):
        as_option_legs(
            [
                {"symbol": "A", "side": "buy", "ratio_qty": 1},
                {"symbol": "B", "side": "sell", "ratio_qty": 0},
            ]
        )


def test_an_absent_ratio_still_defaults_to_one() -> None:
    """Absent is not the same as invalid: a leg that simply omits the ratio is
    a normal 1:1 leg, and refusing that would break every ordinary spread."""
    assert as_option_legs([{"symbol": "A", "side": "buy"}])[0].ratio_qty == 1


def test_a_NON_INTEGER_ratio_is_refused() -> None:
    """`int("1.5")` raises anyway, but the message should name the field."""
    with pytest.raises(ValueError, match="ratio"):
        as_option_legs([{"symbol": "A", "side": "buy", "ratio_qty": "1.5"}])


@pytest.mark.parametrize("bad", ["", None, "   "])
def test_an_EMPTY_symbol_is_refused(bad) -> None:
    """A single empty symbol slips the client's duplicate check (`["", "B"]`
    has no repeats), so it would reach the broker."""
    with pytest.raises(ValueError, match="symbol"):
        as_option_legs([{"symbol": bad, "side": "buy", "ratio_qty": 1}])


def test_a_prebuilt_OptionLeg_is_VALIDATED_not_waved_through() -> None:
    """Idempotency must not become a bypass: a caller that hands over a
    malformed wire type gets the same refusal a dict would."""
    with pytest.raises(ValueError, match="ratio"):
        as_option_legs([OptionLeg(symbol="A", side=Side.BUY, ratio_qty=0)])


def test_a_prebuilt_OptionLeg_with_an_empty_symbol_is_refused() -> None:
    with pytest.raises(ValueError, match="symbol"):
        as_option_legs([OptionLeg(symbol="", side=Side.SELL, ratio_qty=1)])


def test_a_VALID_prebuilt_OptionLeg_still_passes_through_unchanged() -> None:
    given = [OptionLeg(symbol="A", side=Side.BUY, ratio_qty=3)]
    assert as_option_legs(given) == given


def test_a_leg_that_is_neither_dict_nor_OptionLeg_is_refused_by_TYPE() -> None:
    """The message should say the shape is wrong, not blame the side field —
    a misleading error costs the next reader an hour."""
    with pytest.raises(ValueError, match="dict|OptionLeg|leg type"):
        as_option_legs(["SPY260911P00750000"])


def test_conversion_preserves_ORDER_and_COUNT() -> None:
    """No reordering, no drops, no duplicates — the position is defined by the
    set of legs and their sides."""
    legs = [
        {"symbol": "A", "side": "sell", "ratio_qty": 1},
        {"symbol": "B", "side": "buy", "ratio_qty": 2},
        {"symbol": "C", "side": "sell", "ratio_qty": 1},
    ]
    out = as_option_legs(legs)
    assert [leg.symbol for leg in out] == ["A", "B", "C"]
    assert [leg.ratio_qty for leg in out] == [1, 2, 1]
    assert [leg.side for leg in out] == [Side.SELL, Side.BUY, Side.SELL]


def test_a_malformed_plan_is_refused_BEFORE_submit_and_labelled_as_such(tmp_path) -> None:
    """Panel finding (kimi): the conversion used to be evaluated as an ARGUMENT
    inside the submit ``try``, so a malformed plan was logged as "order
    submission FAILED" and recorded as "submit raised" — for something that
    never reached the broker. Misattribution sends the next debugger at the
    network instead of at the rule.

    It stays NON-GREEN, against a 2-of-7 minority who wanted ``risk_blocked``:
    a malformed plan is a producer BUG, not a risk refusal, and
    ``risk_blocked`` is green — a strategy emitting a bad side every day would
    record green sessions daily, complete the five-session streak, and register
    the arm having submitted zero orders ever.
    """
    import asyncio
    from datetime import UTC, datetime

    from sibyl.trading.sleeves.session_runner import TradePlan, run_session

    class NeverCalled:
        placed = 0

        async def place_multileg_options_order(self, **kw):
            NeverCalled.placed += 1
            raise AssertionError("the broker must never be reached")

        async def get_order_raw(self, order_id):
            raise AssertionError("unreachable")

    async def bad_rule(**_):
        return TradePlan(
            legs=[
                {"symbol": "A", "side": "shrt", "ratio_qty": 1},  # typo
                {"symbol": "B", "side": "buy", "ratio_qty": 1},
            ],
            qty=1,
            net_price_cents=-52,
            side=Side.SELL,
            max_loss_cents=44_800,
            underlying="SPY",
        )

    out = asyncio.run(
        run_session(
            arm="a",
            rule=bad_rule,
            broker=NeverCalled(),
            now=datetime(2026, 8, 17, 18, 0, tzinfo=UTC),
            sessions_path=tmp_path / "s.jsonl",
            trade_log_path=tmp_path / "t.jsonl",
            poll_interval_s=0,
        )
    )
    assert not out.green, "a producer bug must never advance the streak"
    assert NeverCalled.placed == 0, "refused BEFORE the broker"
    assert "refused before submit" in out.reason
    assert "submit raised" not in out.reason, "must not blame the broker"
