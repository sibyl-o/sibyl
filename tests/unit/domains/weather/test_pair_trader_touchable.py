"""pair_trader must price against the touch too, without losing its spatial edge.

It was the one weather strategy left on mid-based sizing, and a mixed domain — 3
strategies pricing against the touch, 1 against the mid — makes the series
incomparable across strategies.

Its shape differs from the others in two ways that need preserving:

  * total edge is model edge PLUS a spatial component (`estimated_edge_cents`);
  * when pure model edge is insufficient it retries with the probability bumped
    by that spatial edge, and the old code did the NO case by flipping
    `c = 1-c; p = 1-p` — the transformation `touchable_entry` performs
    internally, so the flip disappears rather than being reimplemented.

`_bounded_kelly(p, c)` is `(p-c)/(1-c)`: the YES form, with the caller supplying
the flip for NO. `touchable_entry` subsumes both.
"""

from __future__ import annotations

from sibyl.domains.weather.touchable import touchable_entry


class TestSpatialBumpAgainstTheTouch:
    def test_a_bump_can_carry_a_model_across_the_ask(self):
        """The fallback's purpose: spatial edge justifying a take the raw model
        does not. Against the TOUCH the bar is the ask, not the mid."""
        bid, ask = 40, 50
        assert touchable_entry(model_prob=0.48, bid_cents=bid, ask_cents=ask) is None
        bumped = touchable_entry(model_prob=0.48 + 0.06, bid_cents=bid, ask_cents=ask)
        assert bumped is not None and bumped.side_yes
        assert bumped.price_cents == ask

    def test_a_downward_bump_reaches_the_no_side(self):
        """The old code expressed this by flipping c and p. The helper does it."""
        bid, ask = 40, 50
        assert touchable_entry(model_prob=0.42, bid_cents=bid, ask_cents=ask) is None
        bumped = touchable_entry(model_prob=0.42 - 0.06, bid_cents=bid, ask_cents=ask)
        assert bumped is not None and not bumped.side_yes
        assert bumped.price_cents == 100 - bid

    def test_a_bump_too_small_to_reach_either_touch_still_declines(self):
        """A bump that only clears the MID is not a tradeable edge."""
        bid, ask = 40, 60
        assert touchable_entry(model_prob=0.51, bid_cents=bid, ask_cents=ask) is None


class TestWiring:
    def test_pair_trader_sizes_through_the_shared_helper(self):
        """A helper that is correct but unwired is indistinguishable from no
        helper — every other test in this domain passed unchanged when the
        sizing of three sibling strategies was rewritten."""
        import inspect

        from sibyl.domains.weather import pair_trader

        src = inspect.getsource(pair_trader)
        assert "touchable_entry(" in src, "still sizing off the mid"
        assert "c = 1.0 - c" not in src, "the manual NO flip should be gone"

    def test_the_recorded_edge_is_the_executable_one(self):
        """Sizing against the touch while recording a mid-based edge would put an
        edge in the ledger no order could have captured."""
        import inspect

        from sibyl.domains.weather import pair_trader

        src = inspect.getsource(pair_trader.CrossCityPairTrader.on_market_data)
        assert "entry.edge_cents" in src
