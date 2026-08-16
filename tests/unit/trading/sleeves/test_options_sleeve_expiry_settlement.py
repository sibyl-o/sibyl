"""tests/unit/trading/sleeves/test_options_sleeve_expiry_settlement.py

Intrinsic-at-expiry settlement (RCA carry-forward #2, 2026-08-01 control_1n RCA).
An expired contract must settle DETERMINISTICALLY to cash at intrinsic so the
sleeve keeps marking; an unavailable settlement price must still withhold.
"""

import asyncio
from dataclasses import dataclass as _dc
from datetime import date

import pytest

from sibyl.trading.sleeves.options_sleeve import (
    SleeveMarkUnavailable,
    SleeveState,
    mark_sleeve,
)

# Real symbols from the two frozen Phase-4 sleeves (gamma_scalp / butterfly).
AAPL_C310 = "AAPL260731C00310000"  # strike $310, expires 2026-07-31
AAPL_C310_SEP = "AAPL260930C00310000"  # same root + strike, expires 2026-09-30
ABBV_P250 = "ABBV260731P00250000"  # strike $250, expires 2026-07-31
ABBV_P260 = "ABBV260731P00260000"  # strike $260, expires 2026-07-31


@_dc
class _Snap:
    bid_price: float
    ask_price: float
    last_price: float


def _snap_fn(quotes, asked=None):
    async def fn(symbols):
        if asked is not None:
            asked.append(list(symbols))
        return {s: quotes[s] for s in symbols if s in quotes}

    return fn


def _settle_fn(prices, calls=None):
    """Fake settlement port: (root, expiry) -> underlying close, integer cents/SHARE."""

    async def fn(root, expiry):
        if calls is not None:
            calls.append((root, expiry))
        return prices.get((root, expiry))

    return fn


def test_an_expired_symbol_is_never_sent_to_the_quote_port():
    """``get_options_snapshot`` batches ALL symbols into one request, so a single
    delisted contract can 4xx the whole call — withholding the sleeve one hop
    before the settlement path built to un-wedge it ever runs."""
    live = "ZZZZ271231C00100000"
    s = SleeveState(strategy="butterfly", cash_cents=0, positions={AAPL_C310: 1, live: 1})
    s.marks[live] = 4_242
    asked: list = []
    asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}, asked),
            as_of="2026-08-01",
            settlement_price_cents_fn=_settle_fn({("AAPL", date(2026, 7, 31)): 31_500}),
        )
    )
    assert asked == [[live]], f"expired symbol was quoted: {asked}"


def test_expired_long_call_settles_to_intrinsic_cash_and_leaves_the_sleeve():
    # $315 settle vs $310 strike -> $5.00/share -> 50_000¢ per contract, ×2 long.
    s = SleeveState(strategy="gamma_scalp", cash_cents=0, positions={AAPL_C310: 2})
    s.marks[AAPL_C310] = 5_000
    nav = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}),
            as_of="2026-08-01",
            settlement_price_cents_fn=_settle_fn({("AAPL", date(2026, 7, 31)): 31_500}),
        )
    )
    # Exact cash pin also proves NO transaction cost is debited — expiry crosses
    # no spread, so a cost model here would fabricate one.
    assert s.cash_cents == 100_000
    assert s.positions == {}
    assert AAPL_C310 not in s.marks
    assert nav == 1_000_000 + 100_000


def test_expired_short_put_intrinsic_is_a_liability():
    # $240 settle vs $250 strike -> $10.00/share -> 100_000¢/contract, ×3 SHORT.
    s = SleeveState(strategy="butterfly", cash_cents=0, positions={ABBV_P250: -3})
    nav = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}),
            as_of="2026-08-01",
            settlement_price_cents_fn=_settle_fn({("ABBV", date(2026, 7, 31)): 24_000}),
        )
    )
    # Exact pin, not a bare inequality: a flipped sign yields +300_000 / 1_300_000.
    assert s.cash_cents == -300_000
    assert nav == 700_000


def test_expired_otm_leg_settles_to_zero_and_leaves_the_sleeve():
    # $290 settle vs $310 strike -> worthless. Discriminates a missing max(0, …)
    # clamp, which would CREDIT a negative intrinsic to a long.
    s = SleeveState(strategy="gamma_scalp", cash_cents=12_345, positions={AAPL_C310: 1})
    s.marks[AAPL_C310] = 5_000
    nav = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}),
            as_of="2026-08-01",
            settlement_price_cents_fn=_settle_fn({("AAPL", date(2026, 7, 31)): 29_000}),
        )
    )
    assert s.cash_cents == 12_345  # unchanged, NOT zeroed
    assert s.positions == {}
    assert AAPL_C310 not in s.marks
    assert nav == 1_000_000 + 12_345


@pytest.mark.parametrize("px", [None, 0, -1])
def test_settlement_price_unavailable_withholds_and_never_settles_to_zero(px):
    # The anti-fabricated-loss test: an unfetchable price must NEVER become a $0
    # settlement — that would book a total loss on a possibly deep-ITM contract.
    s = SleeveState(strategy="gamma_scalp", cash_cents=7_000, positions={AAPL_C310: 2})
    s.marks[AAPL_C310] = 5_000
    with pytest.raises(SleeveMarkUnavailable, match="AAPL.*unavailable"):
        asyncio.run(
            mark_sleeve(
                s,
                _snap_fn({}),
                as_of="2026-08-01",
                settlement_price_cents_fn=_settle_fn({("AAPL", date(2026, 7, 31)): px}),
            )
        )
    assert s.cash_cents == 7_000
    assert s.positions == {AAPL_C310: 2}
    assert s.marks == {AAPL_C310: 5_000}


def test_no_settlement_source_wired_still_fails_closed_on_an_expired_leg():
    # An un-run check is never a pass: a caller that wires no port must still
    # withhold, and must say so — never settle against a defaulted price.
    s = SleeveState(strategy="gamma_scalp", cash_cents=7_000, positions={AAPL_C310: 2})
    s.marks[AAPL_C310] = 5_000
    with pytest.raises(SleeveMarkUnavailable, match="EXPIRED.*no settlement price source"):
        asyncio.run(mark_sleeve(s, _snap_fn({}), as_of="2026-08-01"))
    assert s.cash_cents == 7_000
    assert s.positions == {AAPL_C310: 2}
    assert s.marks == {AAPL_C310: 5_000}


def test_marking_twice_does_not_double_count_settlement():
    s = SleeveState(strategy="gamma_scalp", cash_cents=0, positions={AAPL_C310: 2})
    calls: list = []
    fn = _settle_fn({("AAPL", date(2026, 7, 31)): 31_500}, calls)
    nav1 = asyncio.run(
        mark_sleeve(s, _snap_fn({}), as_of="2026-08-01", settlement_price_cents_fn=fn)
    )
    nav2 = asyncio.run(
        mark_sleeve(s, _snap_fn({}), as_of="2026-08-04", settlement_price_cents_fn=fn)
    )
    assert nav1 == nav2 == 1_100_000
    assert s.cash_cents == 100_000
    # Exactly ONE lookup total: the second run has no expired position left to
    # settle, which is what makes settlement idempotent by construction.
    assert calls == [("AAPL", date(2026, 7, 31))]


def test_settlement_is_atomic_with_an_unmarkable_live_leg():
    # ORDERING DEPENDENCY: mark_sleeve iterates sorted(positions), and
    # "AAPL260731…" < "ZZZZ271231…", so the expired leg is resolved BEFORE the
    # unmarkable one. Renaming either symbol silently disarms this test.
    s = SleeveState(
        strategy="butterfly",
        cash_cents=7_000,
        positions={AAPL_C310: 2, "ZZZZ271231C00100000": -1},
    )
    # The expired leg carries a SAVED MARK on purpose: settlement retires it, so
    # an empty-marks assertion on a never-marked fixture is vacuous — it holds
    # whether the staged marks are published mid-loop or only after every symbol
    # resolves. Seeding it makes the assertion discriminate the half-settled
    # state (retired mark already dropped from `state` when the raise lands).
    s.marks[AAPL_C310] = 5_000
    with pytest.raises(SleeveMarkUnavailable):
        asyncio.run(
            mark_sleeve(
                s,
                _snap_fn({}),  # ZZZZ has no quote and no saved mark
                as_of="2026-08-01",
                settlement_price_cents_fn=_settle_fn({("AAPL", date(2026, 7, 31)): 31_500}),
            )
        )
    assert s.cash_cents == 7_000
    assert s.positions == {AAPL_C310: 2, "ZZZZ271231C00100000": -1}
    assert s.marks == {AAPL_C310: 5_000}


def test_nav_is_continuous_across_settlement():
    # Settlement moves value between the marked leg and cash; it must neither
    # create nor destroy any. Fails on a 100× multiplier error, a 10× mills/cents
    # error, a sign error, or a double credit.
    s = SleeveState(strategy="gamma_scalp", cash_cents=0, positions={AAPL_C310: 2})
    s.marks[AAPL_C310] = 50_000  # $500/contract on the expiry date itself
    nav_on_expiry = asyncio.run(mark_sleeve(s, _snap_fn({}), as_of="2026-07-31"))
    nav_after = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}),
            as_of="2026-08-03",
            settlement_price_cents_fn=_settle_fn({("AAPL", date(2026, 7, 31)): 31_500}),
        )
    )
    assert nav_on_expiry == 1_100_000
    assert nav_after == nav_on_expiry


def test_expiry_equal_to_as_of_marks_normally_and_never_calls_settlement():
    # Boundary pin for `expiry < as_of` vs `<=`: settling on the contract's own
    # trading day would settle at a close that has not happened yet.
    s = SleeveState(strategy="gamma_scalp", cash_cents=0, positions={AAPL_C310: 2})
    calls: list = []
    nav = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({AAPL_C310: _Snap(4.90, 5.10, 5.00)}),
            as_of="2026-07-31",
            settlement_price_cents_fn=_settle_fn({("AAPL", date(2026, 7, 31)): 31_500}, calls),
        )
    )
    assert s.positions == {AAPL_C310: 2}
    assert s.marks[AAPL_C310] == 50_000
    assert nav == 1_100_000
    assert calls == []


def test_two_legs_of_one_underlying_share_one_settlement_lookup():
    # The real butterfly shape. One lookup keyed on (root, expiry) reused across
    # legs — two lookups could settle two legs at two DIFFERENT prices if the
    # source is non-deterministic.
    s = SleeveState(strategy="butterfly", cash_cents=0, positions={ABBV_P250: 1, ABBV_P260: -1})
    calls: list = []
    nav = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}),
            as_of="2026-08-01",
            settlement_price_cents_fn=_settle_fn({("ABBV", date(2026, 7, 31)): 24_000}, calls),
        )
    )
    # +1 × 100_000 (P250 ITM by $10) − 1 × 200_000 (P260 ITM by $20)
    assert s.cash_cents == -100_000
    assert s.positions == {}
    assert nav == 900_000
    assert calls == [("ABBV", date(2026, 7, 31))]


def test_two_distinct_roots_sharing_one_expiry_settle_at_their_OWN_closes():
    # The memo key must be the (root, expiry) PAIR. Keyed on expiry alone, the
    # two roots collide and the second leg silently settles against the FIRST
    # underlying's close — a wrong-underlying settlement that never raises.
    s = SleeveState(strategy="butterfly", cash_cents=0, positions={AAPL_C310: 1, ABBV_P250: 1})
    calls: list = []
    nav = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}),
            as_of="2026-08-01",
            settlement_price_cents_fn=_settle_fn(
                {
                    ("AAPL", date(2026, 7, 31)): 31_500,  # $5 ITM  -> 50_000¢
                    ("ABBV", date(2026, 7, 31)): 24_000,  # $10 ITM -> 100_000¢
                },
                calls,
            ),
        )
    )
    # Exact pin: a collided key settles ABBV's $250 put against AAPL's $315
    # close, which is OTM -> 0¢, so the sum silently drops to 50_000.
    assert s.cash_cents == 150_000
    assert s.positions == {}
    assert nav == 1_150_000
    # One lookup PER ROOT — a single call means one price was reused for both.
    assert sorted(calls) == [("AAPL", date(2026, 7, 31)), ("ABBV", date(2026, 7, 31))]


def test_two_expiries_of_one_root_settle_at_their_OWN_closes():
    # The other half of the same key: keyed on root alone, the July leg's close
    # is reused for the September leg, so a contract settles at a price from two
    # months before its own expiry.
    s = SleeveState(
        strategy="gamma_scalp", cash_cents=0, positions={AAPL_C310: 1, AAPL_C310_SEP: 1}
    )
    calls: list = []
    nav = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}),
            as_of="2026-10-01",
            settlement_price_cents_fn=_settle_fn(
                {
                    ("AAPL", date(2026, 7, 31)): 31_500,  # $5 ITM  -> 50_000¢
                    ("AAPL", date(2026, 9, 30)): 32_000,  # $10 ITM -> 100_000¢
                },
                calls,
            ),
        )
    )
    # A root-only key reuses 31_500 for the September leg -> 50_000 + 50_000.
    assert s.cash_cents == 150_000
    assert s.positions == {}
    assert nav == 1_150_000
    assert sorted(calls) == [("AAPL", date(2026, 7, 31)), ("AAPL", date(2026, 9, 30))]


def test_a_float_settlement_price_is_REJECTED_not_silently_truncated():
    """Dollars-as-float must fail closed, never coerce into a cents integer.

    ``int(240.70)`` is 240, which passes a ``<= 0`` guard and is then read as
    240 CENTS ($2.40) — a 24.76x intrinsic overstatement that drives NAV
    NEGATIVE, which is precisely the condition that froze control_1n and made
    M2 unreachable. This port is the only unvalidated external entry point on
    the money path, and the project rule is integer cents, never floats.
    """
    s = SleeveState(strategy="butterfly", cash_cents=0, positions={ABBV_P250: -3})
    with pytest.raises(SleeveMarkUnavailable, match="non-integer"):
        asyncio.run(
            mark_sleeve(
                s,
                _snap_fn({}),
                as_of="2026-08-01",
                settlement_price_cents_fn=_settle_fn({("ABBV", date(2026, 7, 31)): 240.70}),
            )
        )


def test_a_bool_settlement_price_is_REJECTED():
    """``True`` is an ``int`` in Python and would settle at 1 cent. Reject it."""
    s = SleeveState(strategy="butterfly", cash_cents=0, positions={ABBV_P250: -3})
    with pytest.raises(SleeveMarkUnavailable, match="non-integer"):
        asyncio.run(
            mark_sleeve(
                s,
                _snap_fn({}),
                as_of="2026-08-01",
                settlement_price_cents_fn=_settle_fn({("ABBV", date(2026, 7, 31)): True}),
            )
        )


def test_strike_is_parsed_as_mills_not_cents():
    # Strike 00002505 = $2.505. Settle $3.00 -> $0.495/share -> 4_950¢/contract.
    # Reading the strike as CENTS ($25.05) yields 0; as DOLLARS yields nonsense.
    s = SleeveState(strategy="gamma_scalp", cash_cents=0, positions={"F260731C00002505": 1})
    nav = asyncio.run(
        mark_sleeve(
            s,
            _snap_fn({}),
            as_of="2026-08-01",
            settlement_price_cents_fn=_settle_fn({("F", date(2026, 7, 31)): 300}),
        )
    )
    assert s.cash_cents == 4_950
    assert nav == 1_004_950
