"""Edge and Kelly must price against what you can actually trade.

Every weather strategy computed `market_cents = (yes_bid + yes_ask) // 2` and
then derived edge, side, Kelly fraction and order price from that mid. You cannot
trade at the mid: a YES buy pays the ASK, a NO buy costs `100 - BID`. So edge was
overstated by half the spread on every entry, and Kelly was sized off a price no
order would ever get.

That was harmless while the spread was SYNTHETIC — `mid ± half_spread` around a
model-derived mid, where the mid was the only meaningful number and the spread
was invented. It stops being harmless the moment a real two-sided quote arrives,
which is what the quote wire does. On thin weather books, routinely 10-15c wide
near resolution, half the spread can be the entire "edge".

`trading/directional.py::compute_touchable_edge` already had the edge math, but
it reaches only `DirectionalStrategy` via `use_touchable_edge` — the weather
strategies are not directional and carry their own copy of the mid version.
"""

from __future__ import annotations

import pytest

from sibyl.domains.weather.touchable import touchable_entry


class TestSideAndEdge:
    def test_a_model_above_the_ask_buys_yes_at_the_ask(self):
        e = touchable_entry(model_prob=0.70, bid_cents=40, ask_cents=45)
        assert e is not None
        assert e.side_yes is True
        assert e.price_cents == 45, "a YES buy pays the ask"
        assert e.edge_cents == 70 - 45

    def test_a_model_below_the_bid_buys_no_at_the_complement(self):
        e = touchable_entry(model_prob=0.20, bid_cents=40, ask_cents=45)
        assert e is not None
        assert e.side_yes is False
        assert e.price_cents == 60, "a NO buy costs 100 - bid"
        assert e.edge_cents == 40 - 20

    def test_a_model_inside_the_spread_has_no_touchable_edge(self):
        """The case edge-vs-mid invents. A model at 42 against a 40/45 book looks
        like +2c of edge on the mid and is unexecutable on either side."""
        assert touchable_entry(model_prob=0.42, bid_cents=40, ask_cents=45) is None

    def test_the_mid_would_have_manufactured_edge_here(self):
        """Pins the size of what was being manufactured, on a wide book."""
        bid, ask, prob = 30, 60, 0.50
        mid = (bid + ask) // 2
        assert abs(round(prob * 100) - mid) == 5, "edge-vs-mid sees 5c"
        assert touchable_entry(model_prob=prob, bid_cents=bid, ask_cents=ask) is None


class TestKelly:
    def test_yes_kelly_uses_the_ask_not_the_mid(self):
        """The existing formula was structurally right and fed the wrong price:
        `(p - c) / (1 - c)` with c = mid/100 instead of ask/100."""
        e = touchable_entry(model_prob=0.70, bid_cents=40, ask_cents=45)
        c = 0.45
        assert e.kelly_fraction == pytest.approx((0.70 - c) / (1 - c))

    def test_no_kelly_uses_the_bid_not_the_mid(self):
        e = touchable_entry(model_prob=0.20, bid_cents=40, ask_cents=45)
        c = 0.40
        assert e.kelly_fraction == pytest.approx((c - 0.20) / c)

    def test_kelly_is_smaller_than_the_mid_based_figure(self):
        """The whole point: sizing against a real touch is strictly more
        conservative than sizing against a price nobody can trade."""
        bid, ask, prob = 40, 50, 0.70
        mid_c = ((bid + ask) // 2) / 100.0
        mid_kelly = (prob - mid_c) / (1 - mid_c)
        e = touchable_entry(model_prob=prob, bid_cents=bid, ask_cents=ask)
        assert e.kelly_fraction < mid_kelly

    def test_kelly_is_never_negative(self):
        for prob in (0.01, 0.5, 0.99):
            e = touchable_entry(model_prob=prob, bid_cents=40, ask_cents=45)
            if e is not None:
                assert e.kelly_fraction >= 0.0


class TestGuards:
    def test_a_crossed_book_yields_nothing(self):
        assert touchable_entry(model_prob=0.7, bid_cents=60, ask_cents=40) is None

    def test_a_certainty_does_not_divide_by_zero(self):
        """ask=100 would make (1 - c) zero; bid=0 would make c zero."""
        assert touchable_entry(model_prob=0.99, bid_cents=1, ask_cents=100) is None
        assert touchable_entry(model_prob=0.01, bid_cents=0, ask_cents=99) is None

    def test_a_missing_quote_yields_nothing(self):
        assert touchable_entry(model_prob=0.7, bid_cents=None, ask_cents=45) is None
        assert touchable_entry(model_prob=0.7, bid_cents=40, ask_cents=None) is None
