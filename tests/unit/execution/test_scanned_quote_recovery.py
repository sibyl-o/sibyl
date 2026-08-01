"""A full-ladder bracket must record the REAL quote when the scan cache has one.

The scan that produces the ladder already fetches every bracket's book in one
bulk ``get_markets`` call, so a genuine two-sided quote is usually already in
memory — and it was being discarded, leaving ``market_price_cents`` unknown for
the whole domain. Edge-vs-market (the ADR-027 mandate) is not computable without
it, so recovering it is the difference between a measurable and an unmeasurable
objective. It costs no additional API call.

The recovery must be conservative in three specific ways, each tested here:

* a one-sided or crossed book yields NO quote, never an invented midpoint (an
  invented mid becomes an invented edge downstream);
* a quote carries its OBSERVATION TIME, and a stale one stops counting — a
  stalled scanner leaves a fully-populated cache whose rows look perfectly
  healthy to any row-count check, and those frozen quotes would otherwise be
  recorded as current market prices forever;
* an empty scan does NOT refresh the observation time, so "upstream returned
  nothing" can never read as "freshly observed".
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.domains.crypto import bracket_scan
from sibyl.execution.live_trader import _SCAN_QUOTE_MAX_AGE_S, _scanned_quote_cents

TICKER = "KXBTCD-26AUG0112-B60000"


def _market(ticker: str = TICKER, *, bid: object = 40, ask: object = 44) -> dict:
    return {
        "ticker": ticker,
        "strike_type": "between",
        "floor_strike": 60000.0,
        "cap_strike": 61000.0,
        "yes_bid": bid,
        "yes_ask": ask,
    }


@pytest.fixture(autouse=True)
def _clean_cache():
    bracket_scan.clear_scanned_markets()
    yield
    bracket_scan.clear_scanned_markets()


# ── the observation-time stamp ───────────────────────────────────────────────


def test_stamp_is_none_before_any_scan():
    assert bracket_scan.scanned_at() is None


def test_stamp_is_set_by_a_scan_that_returned_rows():
    bracket_scan.register_scanned_markets([_market()])
    at = bracket_scan.scanned_at()
    assert at is not None
    assert at.tzinfo is not None, "a naive stamp would mis-compare against now(UTC)"
    assert (datetime.now(UTC) - at).total_seconds() < 5


def test_an_empty_scan_does_not_refresh_the_stamp():
    """Freshness must be measured on the DATUM, not on the attempt.

    Stamping unconditionally is the bug that makes a successful-but-empty
    upstream read as perfectly fresh.
    """
    bracket_scan.register_scanned_markets([_market()])
    first = bracket_scan.scanned_at()
    bracket_scan.register_scanned_markets([])
    assert bracket_scan.scanned_at() == first


def test_clearing_the_cache_clears_the_stamp():
    bracket_scan.register_scanned_markets([_market()])
    bracket_scan.clear_scanned_markets()
    assert bracket_scan.scanned_at() is None


# ── quote recovery ──────────────────────────────────────────────────────────


def test_no_scan_means_no_quote():
    assert _scanned_quote_cents(TICKER) is None


def test_a_fresh_two_sided_book_yields_the_mid_and_its_timestamp():
    bracket_scan.register_scanned_markets([_market(bid=40, ask=44)])
    got = _scanned_quote_cents(TICKER)
    assert got is not None
    mid, observed_at = got
    assert mid == 42
    assert observed_at == bracket_scan.scanned_at()


def test_an_unscanned_ticker_yields_no_quote():
    bracket_scan.register_scanned_markets([_market()])
    assert _scanned_quote_cents("KXBTCD-26AUG0112-B99999") is None


@pytest.mark.parametrize(
    ("bid", "ask", "why"),
    [
        (None, 44, "no bid: one-sided"),
        (40, None, "no ask: one-sided"),
        (0, 44, "zero bid is absence, not a price"),
        (44, 40, "crossed book"),
        (0, 0, "empty book"),
        (40, 100, "ask out of range"),
        ("40", "44", "strings are not cents"),
    ],
)
def test_a_degenerate_book_never_becomes_a_midpoint(bid, ask, why):
    bracket_scan.register_scanned_markets([_market(bid=bid, ask=ask)])
    assert _scanned_quote_cents(TICKER) is None, why


# ── staleness ───────────────────────────────────────────────────────────────


def test_a_stale_scan_stops_counting_as_an_observation(monkeypatch):
    """The dead-producer case: rows are present, they are just old."""
    bracket_scan.register_scanned_markets([_market()])
    stale = datetime.now(UTC) - timedelta(seconds=_SCAN_QUOTE_MAX_AGE_S + 60)
    monkeypatch.setattr(bracket_scan, "_SCANNED_AT", stale)
    assert _scanned_quote_cents(TICKER) is None


def test_a_quote_just_inside_the_age_bound_is_still_usable(monkeypatch):
    bracket_scan.register_scanned_markets([_market()])
    fresh_enough = datetime.now(UTC) - timedelta(seconds=_SCAN_QUOTE_MAX_AGE_S - 60)
    monkeypatch.setattr(bracket_scan, "_SCANNED_AT", fresh_enough)
    got = _scanned_quote_cents(TICKER)
    assert got is not None and got[0] == 42


def test_a_future_stamp_is_rejected_rather_than_trusted(monkeypatch):
    """Clock skew must not create an infinitely-fresh quote."""
    bracket_scan.register_scanned_markets([_market()])
    monkeypatch.setattr(bracket_scan, "_SCANNED_AT", datetime.now(UTC) + timedelta(hours=1))
    assert _scanned_quote_cents(TICKER) is None


# ── rounding ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("bid", "ask", "mid"),
    [(1, 1, 1), (1, 2, 2), (98, 99, 98), (99, 99, 99), (40, 43, 42), (7, 8, 8)],
)
def test_mid_stays_inside_the_legal_cent_range(bid, ask, mid):
    bracket_scan.register_scanned_markets([_market(bid=bid, ask=ask)])
    got = _scanned_quote_cents(TICKER)
    assert got is not None
    assert got[0] == mid
    assert 1 <= got[0] <= 99
