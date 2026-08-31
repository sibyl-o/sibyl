"""The recorded quote must be the quote the DECISION used.

`quote_quality()` returns whatever quote is installed, regardless of age.
`best_bid_cents`/`best_ask_cents` — what the strategy actually prices against —
fall back to a synthetic `mid ± half_spread` once the quote goes stale.

So on a stale quote the ledger recorded a real-looking two-sided touch while the
strategy priced against invented numbers. That is worse than recording nothing:
a NULL is honestly unknown, but a stale quote stamped as if it were used looks
authoritative and would silently justify an edge that was never available.

With the stamp made freshness-aware, the persisted columns become a clean
biconditional, and no migration is needed to separate the populations:

    quote_bid_cents IS NOT NULL  <=>  a real, fresh, two-sided quote was used
    quote_bid_cents IS NULL      <=>  the synthetic fallback was used
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sibyl.execution import live_trader as lt
from sibyl.markets.paper_client import QUOTE_MAX_AGE_S, PaperMarketClient

CID = "KXHIGHNY-26AUG27-B84.5"


def _client(age_s: float | None):
    c = PaperMarketClient()
    c.register_contract(CID, mid_price_cents=50)
    if age_s is not None:
        c.update_quote(CID, 30, 60, source="kalshi_live")
        c._markets[CID].quote_updated_at = datetime.now(UTC) - timedelta(seconds=age_s)
    return c


def _trader(client):
    t = lt.LiveTrader.__new__(lt.LiveTrader)
    t._cycle_max_quote_age_s = None
    t._client = client
    return t


def _sig():
    return SimpleNamespace(contract_id=CID, metadata={})


def test_a_fresh_quote_is_recorded():
    t = _trader(_client(age_s=1.0))
    sig = _sig()
    t._stamp_quote_metadata(sig)
    assert lt._ledger_quote_fields(sig)[:2] == (30, 60)


def test_a_stale_quote_is_NOT_recorded_because_it_was_not_used():
    """The provenance lie. The strategy priced against the synthetic fallback,
    so stamping the stale touch would attribute the decision to a market that
    was not consulted."""
    t = _trader(_client(age_s=QUOTE_MAX_AGE_S + 60))
    sig = _sig()
    t._stamp_quote_metadata(sig)
    assert lt._ledger_quote_fields(sig) == (None, None, None)


def test_the_recorded_quote_matches_what_the_strategy_saw():
    """The biconditional, driven end to end: whatever `best_bid/ask` returns is
    what gets recorded, or nothing gets recorded."""
    for age, expect_real in ((1.0, True), (QUOTE_MAX_AGE_S + 60, False)):
        client = _client(age_s=age)
        market = client._markets[CID]
        strategy_saw = (market.best_bid_cents, market.best_ask_cents)

        sig = _sig()
        _trader(client)._stamp_quote_metadata(sig)
        recorded = lt._ledger_quote_fields(sig)[:2]

        if expect_real:
            assert recorded == strategy_saw == (30, 60)
        else:
            assert recorded == (None, None)
            assert strategy_saw != (30, 60), "strategy should be on the synthetic touch"


def test_no_quote_at_all_records_nothing():
    t = _trader(_client(age_s=None))
    sig = _sig()
    t._stamp_quote_metadata(sig)
    assert lt._ledger_quote_fields(sig) == (None, None, None)


def test_the_provenance_marker_rides_along_for_diagnostics():
    """`quote_source` is already stamped; it must say SYNTHETIC when the touch
    was synthetic, not repeat the source of a quote nobody used."""
    t = _trader(_client(age_s=QUOTE_MAX_AGE_S + 60))
    sig = _sig()
    t._stamp_quote_metadata(sig)
    assert sig.metadata.get("quote_source") == "synthetic_stale"


def test_a_writers_own_touch_is_not_relabelled_synthetic():
    """`directional.py` and the crypto ladder recorder stamp the exact touch they
    priced against BEFORE this runs, which is why the bid/ask use `setdefault`.

    The `synthetic_stale` marker used plain assignment, so a row carrying a real
    stamped touch would be relabelled synthetic whenever the paper client's own
    installed quote happened to be stale — mislabelling a genuine touch and
    breaking the biconditional for exactly the domain that already works.
    """
    t = _trader(_client(age_s=QUOTE_MAX_AGE_S + 60))
    sig = _sig()
    sig.metadata.update(
        quote_bid_cents=41, quote_ask_cents=43, quote_observed_at="2026-08-31T12:00:00+00:00"
    )
    t._stamp_quote_metadata(sig)

    assert lt._ledger_quote_fields(sig)[:2] == (41, 43), "the writer's touch must survive"
    assert sig.metadata["quote_source"] != "synthetic_stale", (
        "a row with a real stamped touch must not be labelled synthetic"
    )
