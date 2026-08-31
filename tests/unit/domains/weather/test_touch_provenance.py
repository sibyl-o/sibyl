"""The strategy must record the touch IT priced against, not a later re-sample.

`_stamp_quote_metadata` runs after `on_market_data` returns and calls
`quote_quality()` again. That is a SECOND sample of a time-varying value, and
only the first one set the price. Both divergences are reachable:

  * strategy prices against the synthetic fallback at T0 (a stale quote), the
    sweep installs a fresh quote before the stamp at T1, the stamp records real
    bid/ask -> the ledger claims a real basis for a synthetic trade. This is the
    dangerous direction, and the exposure is live: 16 of 50 weather contracts are
    currently unquoted with observed quote ages past 5500s;
  * strategy prices against a fresh touch at T0, the quote crosses the 900s
    boundary before T1, the stamp records nothing -> a real basis recorded NULL.

`directional.py` already solves this by stamping the exact touch at pricing time,
which `_stamp_quote_metadata`'s `setdefault` then preserves. These pin the same
contract for weather.
"""

from __future__ import annotations

from sibyl.domains.weather.touchable import touchable_entry


class TestEntryCarriesItsTouch:
    def test_the_entry_reports_the_bid_and_ask_it_priced_against(self):
        e = touchable_entry(model_prob=0.80, bid_cents=40, ask_cents=44)
        assert e is not None
        assert (e.bid_cents, e.ask_cents) == (40, 44)

    def test_a_one_sided_entry_reports_only_the_side_that_existed(self):
        """Never fabricate the missing side — a NULL is honestly unknown."""
        e = touchable_entry(model_prob=0.90, bid_cents=None, ask_cents=45)
        assert e is not None
        assert (e.bid_cents, e.ask_cents) == (None, 45)

    def test_the_touch_matches_the_price_actually_used(self):
        yes = touchable_entry(model_prob=0.80, bid_cents=40, ask_cents=44)
        assert yes.price_cents == yes.ask_cents

        no = touchable_entry(model_prob=0.20, bid_cents=40, ask_cents=44)
        assert no.price_cents == 100 - no.bid_cents


class TestStrategiesStampWhatTheyUsed:
    def test_every_converted_strategy_stamps_its_touch(self):
        """A strategy that leaves this to the trader records a re-sample, not a
        decision — and the re-sample can disagree in the dangerous direction."""
        import inspect

        from sibyl.domains.weather import (
            cycle_sniper,
            hrrr_override,
            pair_trader,
            precip_timing,
        )

        for mod in (cycle_sniper, hrrr_override, precip_timing, pair_trader):
            src = inspect.getsource(mod)
            assert "quote_bid_cents" in src, f"{mod.__name__} does not stamp its touch"
            assert "entry.bid_cents" in src, f"{mod.__name__} stamps something else"
