"""A multi-leg entry books at each leg's ACTUAL fill price when it has one.

THE BLOCKER THIS CLEARS. `options_sleeve` prices a multi-leg leg from
`leg["limit_price_cents"]`. An Alpaca `mleg` order carries only a NET package
price — the legs on the wire have `symbol`/`ratio_qty`/`side` and no price at
all. So every multi-leg entry would price at 0, trip the invalid-price guard,
and be SKIPPED. No spread arm could accrue a single NAV row, which makes the
whole multi-leg capability inert for measurement.

The fix is not to allocate the net across legs. The broker already reports
something strictly better — verified live on 2026-08-17:

    leg SPY260911P00752000 side=sell filled_avg_price=3.14
    leg SPY260911P00747000 side=buy  filled_avg_price=2.62
    (package filled_avg_price -0.52, i.e. a net credit of 0.52)

Those are the prices the position was actually established at. Booking them
also removes what the existing code calls its "documented legacy bias" —
pricing a multi-leg fill at the LIMIT rather than the fill.

Precedence is deliberate: per-leg fill > per-leg limit > invalid. A limit is a
fallback for legacy rows, never a preference, and an entry with neither is
still skipped rather than booked at zero.
"""

from __future__ import annotations

from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger

_MULT = 100


def _entry(legs, request_id="r1", strategy="spread_arm", **kw):
    base = {
        "timestamp": "2026-08-17T15:00:00+00:00",
        "request_id": request_id,
        "strategy": strategy,
        "underlying": "SPY",
        "legs": legs,
        "status": "filled",
        "fill_price_cents": 0,
        "filled_quantity": 1,
        "order_id": f"oid-{request_id}",
        "error": None,
    }
    base.update(kw)
    return base


def _cash(states, strategy="spread_arm") -> int:
    return states[strategy].cash_cents


def test_a_credit_spread_books_at_the_PER_LEG_FILL_prices() -> None:
    """The real 2026-08-17 spread, in the shape the writer must emit.

    Sold the 752P at 3.14 and bought the 747P at 2.62 → the sleeve receives
    (314 - 262) x 1 x 100 = 5,200c gross, and holds -1/+1.
    """
    e = _entry(
        [
            {
                "symbol": "SPY260911P00752000",
                "side": "sell",
                "qty": 1,
                "fill_price_cents": 314,
            },
            {
                "symbol": "SPY260911P00747000",
                "side": "buy",
                "qty": 1,
                "fill_price_cents": 262,
            },
        ]
    )
    states = OptionsSleeveLedger().replay([e])
    s = states["spread_arm"]
    assert s.positions == {"SPY260911P00752000": -1, "SPY260911P00747000": 1}
    gross = (314 - 262) * _MULT
    assert _cash(states) < gross, "net of the per-side cost debit"
    assert _cash(states) > 0, "a credit spread must still leave the sleeve in credit"


def test_a_leg_with_NO_price_at_all_is_still_SKIPPED_not_booked_at_zero() -> None:
    """The failure mode this whole test file exists for. An mleg order's legs
    carry no price; booking them at 0 would fabricate a free position, so the
    entry must be skipped exactly as an invalid-price entry always was."""
    e = _entry(
        [
            {"symbol": "SPY260911P00752000", "side": "sell", "qty": 1},
            {"symbol": "SPY260911P00747000", "side": "buy", "qty": 1},
        ]
    )
    states = OptionsSleeveLedger().replay([e])
    assert states["spread_arm"].positions == {}
    assert _cash(states) == 0


def test_the_per_leg_FILL_price_WINS_over_the_per_leg_limit() -> None:
    """Precedence, pinned. A limit is what we asked for; a fill is what
    happened, and the position was established at the latter."""
    e = _entry(
        [
            {
                "symbol": "SPY260911P00752000",
                "side": "sell",
                "qty": 1,
                "limit_price_cents": 300,
                "fill_price_cents": 314,
            },
            {
                "symbol": "SPY260911P00747000",
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 280,
                "fill_price_cents": 262,
            },
        ]
    )
    gross_at_fills = (314 - 262) * _MULT
    gross_at_limits = (300 - 280) * _MULT
    cash = _cash(OptionsSleeveLedger().replay([e]))
    assert abs(cash - gross_at_fills) < abs(cash - gross_at_limits)


def test_a_LEGACY_entry_with_only_limit_prices_still_books(tmp_path=None) -> None:
    """Back-compat is load-bearing: the existing history replays through this
    same path, and changing what it books would silently restate every arm's
    NAV series."""
    e = _entry(
        [
            {
                "symbol": "AAPL260117P00200000",
                "side": "sell",
                "qty": 1,
                "limit_price_cents": 300,
            },
            {
                "symbol": "AAPL260117P00190000",
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 120,
            },
        ],
        strategy="iron_condor",
    )
    states = OptionsSleeveLedger().replay([e])
    assert states["iron_condor"].positions == {
        "AAPL260117P00200000": -1,
        "AAPL260117P00190000": 1,
    }
    assert _cash(states, "iron_condor") > 0


def test_a_MIXED_entry_takes_each_leg_on_its_own_merits() -> None:
    """One leg reporting a fill price must not force the other to be dropped,
    nor silently borrow it."""
    e = _entry(
        [
            {
                "symbol": "SPY260911P00752000",
                "side": "sell",
                "qty": 1,
                "fill_price_cents": 314,
            },
            {
                "symbol": "SPY260911P00747000",
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 262,
            },
        ]
    )
    states = OptionsSleeveLedger().replay([e])
    assert states["spread_arm"].positions == {
        "SPY260911P00752000": -1,
        "SPY260911P00747000": 1,
    }


def test_a_non_positive_per_leg_fill_price_falls_back_rather_than_invalidating() -> None:
    """A zero/absent fill price on an otherwise-priced leg is missing data, not
    a zero price — the limit still describes the trade."""
    e = _entry(
        [
            {
                "symbol": "SPY260911P00752000",
                "side": "sell",
                "qty": 1,
                "fill_price_cents": 0,
                "limit_price_cents": 300,
            },
            {
                "symbol": "SPY260911P00747000",
                "side": "buy",
                "qty": 1,
                "fill_price_cents": 262,
            },
        ]
    )
    states = OptionsSleeveLedger().replay([e])
    assert states["spread_arm"].positions == {
        "SPY260911P00752000": -1,
        "SPY260911P00747000": 1,
    }


def test_a_four_leg_iron_condor_books_all_four_legs() -> None:
    """The structure that could never be submitted before, all the way through
    to sleeve state."""
    e = _entry(
        [
            {"symbol": "SPY260918P00830000", "side": "buy", "qty": 1, "fill_price_cents": 90},
            {"symbol": "SPY260918P00840000", "side": "sell", "qty": 1, "fill_price_cents": 150},
            {"symbol": "SPY260918C00860000", "side": "sell", "qty": 1, "fill_price_cents": 160},
            {"symbol": "SPY260918C00870000", "side": "buy", "qty": 1, "fill_price_cents": 95},
        ],
        strategy="iron_condor",
    )
    states = OptionsSleeveLedger().replay([e])
    assert states["iron_condor"].positions == {
        "SPY260918P00830000": 1,
        "SPY260918P00840000": -1,
        "SPY260918C00860000": -1,
        "SPY260918C00870000": 1,
    }
    assert _cash(states, "iron_condor") > 0, "a condor opens for a net credit"
