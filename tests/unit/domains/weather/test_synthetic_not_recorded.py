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


class TestTheTraderRespectsADecidedBasis:
    """A decision-time provenance verdict is FINAL; the trader must not revise it.

    `quote_provenance` deliberately OMITS bid/ask when the decision priced
    against a synthetic touch. But `_stamp_quote_metadata` still runs afterwards
    and cannot tell "the strategy declined to stamp" from "this strategy does not
    stamp at all", so its `setdefault` filled the omitted keys from a SECOND read
    and its `quote_source` assignment erased the marker:

        T0 strategy : {'quote_source': 'synthetic_stale'}
        T1 sweep installs a fresh quote
        after stamp : {'quote_source': 'kalshi_live', 'quote_bid_cents': 30, ...}
        ledger      : (30, 60)   <- a synthetic-priced decision recorded as real

    That is the same contract violation as the previous round, arriving through
    the fallback path instead of the stamping path. `quote_basis` states plainly
    that provenance was already decided, so the trader has something to respect
    rather than a gap to fill.
    """

    def _replay(self, *, stale_at_t0: bool, fresh_at_t1: bool):
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace

        from sibyl.domains.weather.touchable import quote_provenance, touchable_entry
        from sibyl.execution import live_trader as lt

        c = PaperMarketClient()
        c.register_contract(CID, mid_price_cents=50)
        c.update_quote(CID, 30, 60, source="kalshi_live")
        m = c._markets[CID]

        m.quote_updated_at = datetime.now(UTC) - timedelta(
            seconds=(QUOTE_MAX_AGE_S + 60) if stale_at_t0 else 1
        )
        md = m.to_market_data()
        entry = touchable_entry(
            model_prob=0.90, bid_cents=md.yes_bid_cents, ask_cents=md.yes_ask_cents
        )
        meta = dict(quote_provenance(md, entry))

        m.quote_updated_at = datetime.now(UTC) - timedelta(
            seconds=1 if fresh_at_t1 else (QUOTE_MAX_AGE_S + 60)
        )
        sig = SimpleNamespace(contract_id=CID, metadata=meta)
        t = lt.LiveTrader.__new__(lt.LiveTrader)
        t._cycle_max_quote_age_s = None
        t._client = c
        t._stamp_quote_metadata(sig)
        return sig, lt._ledger_quote_fields(sig)

    def test_synthetic_at_pricing_stays_synthetic_after_a_fresh_sweep(self):
        """The dangerous direction, and the one live today: 16/50 contracts
        unquoted while the sweep refreshes others mid-cycle."""
        sig, cols = self._replay(stale_at_t0=True, fresh_at_t1=True)
        assert cols == (None, None, None), "a synthetic-priced decision was recorded as real"
        assert sig.metadata["quote_basis"] == "synthetic_stale"

    def test_a_real_touch_at_pricing_survives_going_stale_later(self):
        sig, cols = self._replay(stale_at_t0=False, fresh_at_t1=False)
        assert cols[:2] == (30, 60), "a real basis was erased by a later staleness"
        assert sig.metadata["quote_basis"] == "real_fresh"

    def test_the_basis_marker_is_always_present_for_a_stamping_strategy(self):
        from sibyl.domains.weather.touchable import quote_provenance, touchable_entry

        md = _md(age_s=1.0)
        entry = touchable_entry(
            model_prob=0.90, bid_cents=md.yes_bid_cents, ask_cents=md.yes_ask_cents
        )
        assert "quote_basis" in quote_provenance(md, entry)


class TestTheSnapshotIsAtomic:
    """One `to_market_data()` must describe ONE instant.

    `best_bid_cents`, `best_ask_cents`, `quote_fresh` and `quote_observed_at`
    each evaluated `quote_is_fresh` independently — five `datetime.now()` calls
    per snapshot. Two ways that diverges, and one is dangerous:

      * boundary straddle: a real bid copied at 899.9s, then `quote_fresh`
        evaluated at 900.1s -> a genuinely-quoted decision recorded as synthetic
        (conservative, but wrong);
      * a quote landing mid-construction: `best_bid_cents` returns the SYNTHETIC
        fallback, then `quote_fresh` evaluates True -> `quote_provenance` stamps
        the synthetic numbers as a real touch. That is the contract violation
        this PR exists to prevent, reachable without the trader stamp at all.
    """

    def test_freshness_is_sampled_once_per_snapshot(self, monkeypatch):
        c = PaperMarketClient()
        c.register_contract(CID, mid_price_cents=50)
        c.update_quote(CID, 30, 60, source="kalshi_live")
        m = c._markets[CID]

        calls = {"n": 0}
        real = type(m).quote_is_fresh.fget

        def counting(self):
            calls["n"] += 1
            return real(self)

        monkeypatch.setattr(type(m), "quote_is_fresh", property(counting))
        m.to_market_data()
        assert calls["n"] == 1, (
            f"freshness sampled {calls['n']} times in one snapshot — the prices "
            "and the flag can describe different instants"
        )

    def test_a_quote_landing_mid_snapshot_cannot_stamp_synthetic_as_real(self, monkeypatch):
        """The dangerous direction, forced: stale when the prices are read, fresh
        when the flag is read."""
        c = PaperMarketClient()
        c.register_contract(CID, mid_price_cents=50)
        c.update_quote(CID, 30, 60, source="kalshi_live")
        m = c._markets[CID]

        seq = iter([False, True, True, True, True])
        monkeypatch.setattr(type(m), "quote_is_fresh", property(lambda self: next(seq, True)))
        md = m.to_market_data()
        if md.quote_fresh:
            assert (md.yes_bid_cents, md.yes_ask_cents) == (30, 60), (
                "flag says fresh but the prices are the synthetic fallback"
            )


class TestUnassertedProvenanceIsNotAClaim:
    """A producer that says nothing must not be read as saying "synthetic".

    `MarketData` is built in ten places — the paper client and nine exchange
    adapters — and only the paper client sets the provenance fields. With a
    `False` default, a genuine venue quote from any real-exchange client would be
    labelled `synthetic_stale`: fail-safe in direction (it under-claims) but
    factually a lie, and it would silently produce zero real-quote rows for the
    first domain that runs against a real client.

    Unreachable today, since weather is paper-only — which is precisely the shape
    of the five wiring incidents this repo has already had. A tri-state costs
    nothing and makes the silence honest.
    """

    def _md(self, **kw):
        from sibyl.markets.base import MarketData

        base = dict(
            contract_id=CID,
            last_price_cents=50,
            yes_bid_cents=40,
            yes_ask_cents=44,
            volume_24h=0,
            open_interest=0,
        )
        base.update(kw)
        return MarketData(**base)

    def _entry(self, md):
        from sibyl.domains.weather.touchable import touchable_entry

        return touchable_entry(
            model_prob=0.90, bid_cents=md.yes_bid_cents, ask_cents=md.yes_ask_cents
        )

    def test_a_producer_that_asserts_nothing_reads_as_unknown(self):
        from sibyl.domains.weather.touchable import quote_provenance

        md = self._md()  # every exchange adapter's MarketData looks like this
        meta = quote_provenance(md, self._entry(md))
        assert meta["quote_basis"] == "provenance_unknown"
        assert "quote_bid_cents" not in meta, "an unasserted touch is still not recorded"

    def test_an_explicit_false_still_means_synthetic(self):
        from sibyl.domains.weather.touchable import quote_provenance

        md = self._md(quote_fresh=False)
        meta = quote_provenance(md, self._entry(md))
        assert meta["quote_basis"] == "synthetic_stale"

    def test_an_explicit_true_still_records_the_touch(self):
        from datetime import UTC, datetime

        from sibyl.domains.weather.touchable import quote_provenance

        seen = datetime.now(UTC)
        md = self._md(quote_fresh=True, quote_observed_at=seen)
        meta = quote_provenance(md, self._entry(md))
        assert meta["quote_basis"] == "real_fresh"
        assert (meta["quote_bid_cents"], meta["quote_ask_cents"]) == (40, 44)

    def test_the_paper_client_always_asserts(self):
        """The one producer weather actually uses must never leave it unknown."""
        md = _md(age_s=1.0)
        assert md.quote_fresh is True
        md = _md(age_s=QUOTE_MAX_AGE_S + 60)
        assert md.quote_fresh is False
