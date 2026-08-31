"""A synthetic touch must never be recorded as a real one.

`to_market_data()` sets `yes_bid_cents = best_bid_cents`, and that property
returns a SYNTHETIC `mid ± half_spread` once the quote goes stale. `MarketData`
carried no freshness, so a strategy stamping `entry.bid_cents` unconditionally
stamped synthetic numbers into the very columns whose contract is:

    quote_bid_cents IS NOT NULL  <=>  priced against a real fresh two-sided quote

Worse, the trader's fallback marker was guarded on `"quote_bid_cents" not in
metadata` — and the strategy always inserted that key, even with a `None` value —
so `synthetic_stale` became unreachable for the entire weather book.

That is the round-3 fix making things worse: it moved the stamp to pricing time
(right) while stamping whatever the fallback produced (wrong) and silencing the
marker that would have said so.

Live exposure at the time: 16 of 50 weather contracts unquoted, observed quote
ages past 5500s against a 900s expiry.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sibyl.markets.paper_client import QUOTE_MAX_AGE_S, PaperMarketClient

CID = "KXHIGHNY-26AUG27-B84.5"


def _md(age_s: float | None):
    c = PaperMarketClient()
    c.register_contract(CID, mid_price_cents=50)
    if age_s is not None:
        c.update_quote(CID, 30, 60, source="kalshi_live")
        c._markets[CID].quote_updated_at = datetime.now(UTC) - timedelta(seconds=age_s)
    return c._markets[CID].to_market_data()


class TestMarketDataCarriesProvenance:
    def test_a_fresh_quote_is_marked_fresh(self):
        md = _md(age_s=1.0)
        assert md.quote_fresh is True
        assert (md.yes_bid_cents, md.yes_ask_cents) == (30, 60)
        assert md.quote_observed_at is not None

    def test_a_stale_quote_is_NOT_marked_fresh(self):
        """The prices still come through — the book must keep quoting — but they
        are the synthetic fallback and must be labelled as such."""
        md = _md(age_s=QUOTE_MAX_AGE_S + 60)
        assert md.quote_fresh is False
        assert (md.yes_bid_cents, md.yes_ask_cents) != (30, 60)

    def test_a_contract_that_never_had_a_quote_is_not_fresh(self):
        md = _md(age_s=None)
        assert md.quote_fresh is False
        assert md.quote_observed_at is None


class TestStrategiesOnlyStampRealTouches:
    def _stamped(self, md):
        from sibyl.domains.weather.touchable import touchable_entry

        entry = touchable_entry(
            model_prob=0.90, bid_cents=md.yes_bid_cents, ask_cents=md.yes_ask_cents
        )
        assert entry is not None
        return entry

    def test_the_source_gates_the_stamp_on_freshness(self):
        """Every converted strategy must consult `quote_fresh` before stamping —
        a stamp that ignores it records the fallback as a market."""
        import inspect

        from sibyl.domains.weather import (
            cycle_sniper,
            hrrr_override,
            pair_trader,
            precip_timing,
        )

        for mod in (cycle_sniper, hrrr_override, precip_timing, pair_trader):
            src = inspect.getsource(mod)
            # Delegating is the point: freshness is checked ONCE, in the builder,
            # rather than four times in four strategies that can drift apart.
            assert "quote_provenance(market_data, entry)" in src, (
                f"{mod.__name__} stamps without consulting provenance"
            )
            assert '"quote_bid_cents": entry.bid_cents' not in src, (
                f"{mod.__name__} still stamps the touch unconditionally"
            )

    def test_a_stale_book_yields_a_synthetic_marker_not_a_touch(self):
        from sibyl.domains.weather.touchable import quote_provenance

        md = _md(age_s=QUOTE_MAX_AGE_S + 60)
        meta = quote_provenance(md, self._stamped(md))
        assert "quote_bid_cents" not in meta, "a synthetic touch must not be recorded"
        assert meta.get("quote_source") == "synthetic_stale"

    def test_a_fresh_book_yields_the_touch_and_its_own_timestamp(self):
        from sibyl.domains.weather.touchable import quote_provenance

        md = _md(age_s=1.0)
        meta = quote_provenance(md, self._stamped(md))
        assert (meta["quote_bid_cents"], meta["quote_ask_cents"]) == (30, 60)
        assert meta["quote_observed_at"] == md.quote_observed_at, (
            "the timestamp must come from the SAME snapshot as the prices"
        )
        assert "quote_source" not in meta or meta["quote_source"] != "synthetic_stale"

    def test_a_one_sided_touch_is_not_recorded_as_two_sided(self):
        """The ledger is all-or-nothing; metadata must match rather than insert a
        None that silences the marker."""
        from sibyl.domains.weather.touchable import quote_provenance, touchable_entry

        md = _md(age_s=1.0)
        entry = touchable_entry(model_prob=0.90, bid_cents=None, ask_cents=45)
        meta = quote_provenance(md, entry)
        assert "quote_bid_cents" not in meta
        assert meta.get("quote_source") == "one_sided"
