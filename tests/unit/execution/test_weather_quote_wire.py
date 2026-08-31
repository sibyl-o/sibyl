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
