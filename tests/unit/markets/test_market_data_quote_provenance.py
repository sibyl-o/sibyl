"""`MarketData` must say whether its touch is real.

`to_market_data()` has always returned a bid and an ask. When no fresh quote is
installed those are a synthetic `mid ± half_spread`, and nothing on the snapshot
distinguished the two — so any consumer pricing or recording against
`yes_bid_cents`/`yes_ask_cents` could not tell a market from an invention.

The field is TRI-STATE and the `None` is load-bearing. `MarketData` is built in
ten places: this paper book plus nine real-exchange adapters that set neither
field. A `bool = False` default would put the words "synthetic, stale" in the
mouth of an adapter that never spoke, so a genuine venue quote would be treated as
invented — and the first consumer to fail closed on it would silently disable
itself for every live venue at once.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sibyl.markets.base import MarketData
from sibyl.markets.paper_client import QUOTE_MAX_AGE_S, PaperMarketClient

CID = "KXHIGHNY-26AUG27-B84.5"


def _md(age_s: float | None) -> MarketData:
    c = PaperMarketClient()
    c.register_contract(CID, mid_price_cents=50)
    if age_s is not None:
        c.update_quote(CID, 30, 60, source="kalshi_live")
        c._markets[CID].quote_updated_at = datetime.now(UTC) - timedelta(seconds=age_s)
    return c._markets[CID].to_market_data()


class TestTheDefaultIsSilenceNotAClaim:
    def test_a_producer_that_sets_nothing_asserts_nothing(self):
        """Every exchange adapter's MarketData looks like this."""
        md = MarketData(
            contract_id=CID,
            last_price_cents=50,
            yes_bid_cents=40,
            yes_ask_cents=44,
            volume_24h=0,
            open_interest=0,
        )
        assert md.quote_fresh is None, "silence must not read as a claim of staleness"
        assert md.quote_observed_at is None


class TestThePaperBookAlwaysAsserts:
    """The one producer that fabricates is the one that must always declare."""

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

    def test_quote_quality_reports_freshness_too(self):
        c = PaperMarketClient()
        c.register_contract(CID, mid_price_cents=50)
        c.update_quote(CID, 30, 60, source="kalshi_live")
        assert c.quote_quality(CID)["fresh"] is True
        c._markets[CID].quote_updated_at = datetime.now(UTC) - timedelta(
            seconds=QUOTE_MAX_AGE_S + 60
        )
        assert c.quote_quality(CID)["fresh"] is False


class TestTheSnapshotIsAtomic:
    """One `to_market_data()` must describe ONE instant.

    `best_bid_cents`, `best_ask_cents`, `quote_fresh` and `quote_observed_at` each
    evaluated `quote_is_fresh` independently — five `datetime.now()` calls per
    snapshot. Two ways that diverges, and one is dangerous:

      * boundary straddle: a real bid copied at 899.9s, then `quote_fresh`
        evaluated at 900.1s -> a genuinely-quoted decision recorded as synthetic
        (conservative, but wrong);
      * a quote landing mid-construction: the prices come back as the SYNTHETIC
        fallback while the flag reads True -> a consumer stamps invented numbers
        as a real touch. That is reachable with no consumer bug at all.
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

    def test_the_flag_and_the_prices_can_never_disagree(self, monkeypatch):
        """Forces the dangerous direction: stale when the prices would be read,
        fresh on every subsequent evaluation. Asserted TOTALLY — both branches
        carry a claim, so the test cannot pass by falling into a vacuous one."""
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
        else:
            assert (md.yes_bid_cents, md.yes_ask_cents) != (30, 60), (
                "flag says synthetic but the real quote was copied through"
            )


class TestInlinePricesMatchThePropertiesTheyReplaced:
    """`to_market_data` no longer calls `best_bid_cents`/`best_ask_cents`.

    Six independent reviewers read that inlining as a silent re-pricing, all
    naming the same input: a FRESH one-sided quote. Their reasoning was right
    for the code they were shown — the properties decide each side
    independently, while the inline demands both sides before using either:

        if fresh and self.quote_bid_cents is not None and self.quote_ask_cents is not None

    The input is unreachable, but only because of an invariant living in a
    THIRD method: `quote_is_fresh` returns False when either side is None, so
    `fresh` already implies both are present. Equivalence therefore rests on a
    promise made somewhere else, which is exactly the kind of coupling that
    rots silently — relax that early return and the inline diverges from the
    properties with nothing to catch it.

    These tests pin the equivalence directly, including in the states the
    reviewers named, so the invariant cannot be quietly withdrawn.
    """

    @staticmethod
    def _market(**overrides):
        c = PaperMarketClient()
        c.register_contract(CID, mid_price_cents=50)
        m = c._markets[CID]
        for k, v in overrides.items():
            setattr(m, k, v)
        return m

    def test_fresh_two_sided_quote_matches(self):
        m = self._market()
        m.quote_bid_cents, m.quote_ask_cents = 30, 60
        m.quote_updated_at = datetime.now(UTC)
        md = m.to_market_data()
        assert (md.yes_bid_cents, md.yes_ask_cents) == (m.best_bid_cents, m.best_ask_cents)
        assert (md.yes_bid_cents, md.yes_ask_cents) == (30, 60)

    def test_no_quote_ever_installed_matches(self):
        m = self._market()
        md = m.to_market_data()
        assert (md.yes_bid_cents, md.yes_ask_cents) == (m.best_bid_cents, m.best_ask_cents)
        # Literal oracle. Property-equality alone is not enough: if the two ever
        # drift TOGETHER — a staleness mask added to both the property and the
        # inlined copy — the equality still holds and a silent re-pricing ships
        # under a green suite, which is the exact outcome this class exists to
        # prevent. mid 50 ± half_spread.
        assert (md.yes_bid_cents, md.yes_ask_cents) == (
            max(1, 50 - m.half_spread_cents),
            50 + m.half_spread_cents,
        )

    def test_aged_out_quote_matches(self):
        m = self._market()
        m.quote_bid_cents, m.quote_ask_cents = 30, 60
        m.quote_updated_at = datetime.now(UTC) - timedelta(seconds=QUOTE_MAX_AGE_S + 60)
        md = m.to_market_data()
        assert (md.yes_bid_cents, md.yes_ask_cents) == (m.best_bid_cents, m.best_ask_cents)
        assert md.yes_bid_cents != 30, "an aged quote must not be served as the touch"
        assert (md.yes_bid_cents, md.yes_ask_cents) == (
            max(1, 50 - m.half_spread_cents),
            50 + m.half_spread_cents,
        )

    def test_bid_only_matches_the_properties(self):
        # The input every reviewer named. `update_quote` refuses to install it,
        # but the fields are writable, so pin the state itself rather than
        # trusting that no path ever reaches it.
        m = self._market()
        m.quote_bid_cents, m.quote_ask_cents = 30, None
        m.quote_updated_at = datetime.now(UTC)
        md = m.to_market_data()
        assert (md.yes_bid_cents, md.yes_ask_cents) == (m.best_bid_cents, m.best_ask_cents)
        # Both sides synthetic: a half-quote is not a touch, so the real 30 is
        # NOT served. Pinned as a literal so the two accessors cannot drift
        # together into agreeing on something wrong.
        assert (md.yes_bid_cents, md.yes_ask_cents) == (
            max(1, 50 - m.half_spread_cents),
            50 + m.half_spread_cents,
        )

    def test_ask_only_matches_the_properties(self):
        m = self._market()
        m.quote_bid_cents, m.quote_ask_cents = None, 60
        m.quote_updated_at = datetime.now(UTC)
        md = m.to_market_data()
        assert (md.yes_bid_cents, md.yes_ask_cents) == (m.best_bid_cents, m.best_ask_cents)
        assert (md.yes_bid_cents, md.yes_ask_cents) == (
            max(1, 50 - m.half_spread_cents),
            50 + m.half_spread_cents,
        )

    def test_a_one_sided_book_is_never_reported_as_a_real_touch(self):
        # The equivalence above is only SAFE because a half-invented book also
        # declares itself invented. If `quote_is_fresh` ever stopped requiring
        # both sides, the inline would serve a synthetic bid beside
        # `quote_fresh=True` — the precise contract violation this PR exists to
        # remove, reintroduced through the back door.
        m = self._market()
        m.quote_bid_cents, m.quote_ask_cents = 30, None
        m.quote_updated_at = datetime.now(UTC)
        md = m.to_market_data()
        assert md.quote_fresh is False
        assert md.quote_observed_at is None
