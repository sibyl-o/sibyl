"""Weather needs a real two-sided quote, and nothing was giving it one.

`PaperMarketClient.quote_quality` is populated only by `update_quote`, whose
three call sites were all crypto-scoped — two reading crypto's scan cache, the
third a `KalshiQuoteFeed` built under a literal `if "crypto" in domain_names`. So
for a weather book `best_bid_cents` fell back to `mid ± half_spread`: a SYNTHETIC
spread painted around a real last-trade price.

That left weather with a market observable (the last trade) but no touch, so
entry cost was unknowable and the traded side could not be separated from the
mid. It also meant the quote-quality gate — itself defaulting to
`domains: ["crypto"]` — could never bind for weather, so the absence had no
detector either.

`KalshiQuoteFeed` was already domain-parameterised (`contract_prefixes` is a
constructor argument) and already price-feed-interface compatible, throttled and
circuit-broken. The wire is therefore a universe change, not a new venue caller:
one batched sweep serving both domains.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))


class TestQuoteFeedPrefixes:
    """Which tickers a shared sweep must cover, given the enabled domains."""

    def test_crypto_only_is_unchanged(self):
        from sibyl.execution.quote_feed import quote_feed_prefixes

        assert quote_feed_prefixes(["crypto"]) == ("KXBTC", "KXETH")

    def test_weather_alone_gets_a_sweep(self):
        """The defect, directly: a weather-only book had no quote producer."""
        from sibyl.execution.quote_feed import quote_feed_prefixes

        assert quote_feed_prefixes(["weather"]) == ("KXHIGH",)

    def test_both_domains_share_one_sweep(self):
        """One batched caller, not two. A second venue client is how you get
        rate-limit jitter and two notions of 'now'."""
        from sibyl.execution.quote_feed import quote_feed_prefixes

        assert set(quote_feed_prefixes(["crypto", "weather"])) == {"KXBTC", "KXETH", "KXHIGH"}

    def test_a_domain_with_no_quote_source_gets_no_sweep(self):
        """Empty means 'do not build the feed' — not 'sweep everything'."""
        from sibyl.execution.quote_feed import quote_feed_prefixes

        assert quote_feed_prefixes(["nfl", "mlb"]) == ()


class TestFeedAcceptsWeatherTickers:
    def test_a_weather_ticker_is_swept_when_weather_is_enabled(self):
        from sibyl.execution.quote_feed import KalshiQuoteFeed, quote_feed_prefixes

        feed = KalshiQuoteFeed(
            paper_client=object(), contract_prefixes=quote_feed_prefixes(["weather"])
        )
        assert feed._tracked("KXHIGHNY-26AUG27-B84.5")

    def test_a_crypto_ticker_is_not_swept_by_a_weather_only_feed(self):
        from sibyl.execution.quote_feed import KalshiQuoteFeed, quote_feed_prefixes

        feed = KalshiQuoteFeed(
            paper_client=object(), contract_prefixes=quote_feed_prefixes(["weather"])
        )
        assert not feed._tracked("KXBTCD-26AUG2712-B63950")

    def test_every_tracked_weather_series_matches_the_prefix(self):
        """The prefix must cover the universe the factory actually discovers —
        a prefix that misses a series silently drops it from the sweep."""
        from sibyl.cli.factory import _WEATHER_SERIES
        from sibyl.execution.quote_feed import KalshiQuoteFeed, quote_feed_prefixes

        feed = KalshiQuoteFeed(
            paper_client=object(), contract_prefixes=quote_feed_prefixes(["weather"])
        )
        for series in _WEATHER_SERIES:
            assert feed._tracked(f"{series}-26AUG27-B84.5"), series


class TestProducerCensus:
    def test_the_census_now_finds_a_weather_producer(self):
        """The acceptance test for this wire, and the one the incident showed was
        missing: it asserts the PRODUCTION resolution path, not an injected fake.

        This test failed before the wire — `update_quote` had three call sites,
        every one scoped to crypto, while weather consumed the state.
        """
        from producer_census import check_entry, load_registry, load_source_trees

        trees = load_source_trees()
        entries = [e for e in load_registry() if "quote_quality" in e.name]
        assert entries, "the quote_quality entry must stay declared"
        for entry in entries:
            verdict = check_entry(entry, trees)
            assert verdict.ok, verdict.message


# ── a quote that stops arriving must stop being authoritative ────────────────
#
# Panel review, CRITICAL. `update_quote` installs `quote_bid_cents` and sets
# `quote_source = kalshi_live`. Two things then hold FOREVER, because nothing
# expires a quote:
#
#   * `best_bid_cents` returns the installed touch rather than the synthetic one;
#   * `set_price` returns EARLY on a kalshi_live contract, so the mid stops
#     tracking the venue's last trade.
#
# So one successful quote freezes the whole book for that contract at that
# instant. `KalshiQuoteFeed` deliberately refuses to degrade an installed quote
# on a failed fetch, and only calls `update_quote` on sane two-sided data —
# routine for crypto, but weather books are frequently one-sided near
# resolution, so the freeze is reachable on a HEALTHY sweep, not just a dead one.
#
# Crypto survives this because its quote-quality gate reads the age and refuses
# to trade. Weather's gate is inert (`require_real_quotes` False, domains
# ["crypto"]) — which is exactly why the wire cannot rely on it. Pre-wire, an
# inert gate was harmless because there was no touch to go stale. Post-wire it is
# the whole exposure.


class TestStaleQuoteDoesNotFreezeTheBook:
    def _mkt(self, monkeypatch, age_s: float):
        from datetime import UTC, datetime, timedelta

        from sibyl.markets.paper_client import PaperMarketClient

        c = PaperMarketClient()
        c.register_contract("KXHIGHNY-26AUG27-B84.5", mid_price_cents=50)
        # A WIDE quote on purpose. `update_quote` sets mid from the quote, so a
        # 4c-wide quote makes the synthetic fallback (mid ± half_spread, 2c)
        # numerically identical to the frozen touch — a fixture that cannot tell
        # the two outcomes apart. 30/60 gives mid 45 and a 43/47 fallback.
        c.update_quote("KXHIGHNY-26AUG27-B84.5", 30, 60, source="kalshi_live")
        m = c._markets["KXHIGHNY-26AUG27-B84.5"]
        m.quote_updated_at = datetime.now(UTC) - timedelta(seconds=age_s)
        return c, m

    def test_a_fresh_quote_is_authoritative(self):
        _, m = self._mkt(None, age_s=1.0)
        assert (m.best_bid_cents, m.best_ask_cents) == (30, 60)

    def test_a_stale_quote_falls_back_to_the_synthetic_touch(self):
        """Not 'keep the last good touch forever'. A touch nobody refreshed is
        not a market — the synthetic spread around a live mid is at least
        honest about being derived."""
        _, m = self._mkt(None, age_s=10_000.0)
        assert (m.best_bid_cents, m.best_ask_cents) != (30, 60), "still frozen"
        assert m.best_bid_cents == max(1, m.mid_price_cents - m.half_spread_cents)
        assert m.best_ask_cents == min(m._ceiling_cents, m.mid_price_cents + m.half_spread_cents)

    def test_a_stale_quote_stops_blocking_set_price(self):
        """The freeze's other half: the mid must resume tracking last trade."""
        c, m = self._mkt(None, age_s=10_000.0)
        c.set_price("KXHIGHNY-26AUG27-B84.5", 77)
        assert m.mid_price_cents == 77

    def test_a_fresh_quote_still_protects_the_mid(self):
        """The kalshi_live protection is correct while the quote is fresh — a
        last trade must not displace a live two-sided touch."""
        c, m = self._mkt(None, age_s=1.0)
        before = m.mid_price_cents
        c.set_price("KXHIGHNY-26AUG27-B84.5", 77)
        assert m.mid_price_cents == before
