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


def test_a_fresh_two_sided_book_yields_BOTH_TOUCH_SIDES_and_its_timestamp():
    """Both sides, never a mid.

    ``market_price_cents`` is the TRADED-SIDE price (#1606): a YES entry pays the
    ask, a NO entry costs ``100 - bid``. Returning a mid here would put a third
    convention into a column that has exactly one, and
    ``canonical_market_p_yes_cents`` — which complements NO rows to recover the
    bid — would then be mixing mids with touch prices.
    """
    bracket_scan.register_scanned_markets([_market(bid=40, ask=44)])
    got = _scanned_quote_cents(TICKER)
    assert got is not None
    bid, ask, observed_at = got
    assert (bid, ask) == (40, 44)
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
    assert got is not None and got[:2] == (40, 44)


def test_a_future_stamp_is_rejected_rather_than_trusted(monkeypatch):
    """Clock skew must not create an infinitely-fresh quote."""
    bracket_scan.register_scanned_markets([_market()])
    monkeypatch.setattr(bracket_scan, "_SCANNED_AT", datetime.now(UTC) + timedelta(hours=1))
    assert _scanned_quote_cents(TICKER) is None


# ── rounding ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("bid", "ask"),
    [(1, 1), (1, 2), (98, 99), (99, 99), (40, 43), (7, 8)],
)
def test_the_touch_is_passed_through_unmodified_and_in_range(bid, ask):
    """No arithmetic here — the caller decides the side and therefore the price."""
    bracket_scan.register_scanned_markets([_market(bid=bid, ask=ask)])
    got = _scanned_quote_cents(TICKER)
    assert got is not None
    assert got[:2] == (bid, ask)
    assert 1 <= got[0] <= got[1] <= 99


# ── traded-side selection ────────────────────────────────────────────────────


class TestTradedSidePricing:
    """`market_price_cents` is the TRADED-SIDE price, never a mid (#1606).

    `directional.py` prices a YES entry at the ask and a NO entry at `100 - bid`,
    and the executed block reuses that column as the fill COST BASIS. Recording a
    mid here would split the ledger into two conventions and would silently
    corrupt `canonical_market_p_yes_cents`, which complements NO rows expecting to
    recover the bid.
    """

    def test_model_above_the_mid_takes_yes_and_pays_the_ask(self):
        from sibyl.execution.live_trader import _traded_side_quote

        side, price, edge = _traded_side_quote(60, bid=40, ask=44)
        assert side.value == "yes"
        assert price == 44, "a YES entry must pay the ask, not the mid"
        assert edge == 60 - 44

    def test_model_below_the_mid_takes_no_and_pays_100_minus_bid(self):
        from sibyl.execution.live_trader import _traded_side_quote

        side, price, edge = _traded_side_quote(20, bid=40, ask=44)
        assert side.value == "no"
        assert price == 100 - 40, "a NO entry costs 100 - bid"
        assert edge == 40 - 20, "edge on the side taken: bid - model"

    def test_the_recorded_price_is_never_the_mid(self):
        """The mid (42) must not appear on either branch."""
        from sibyl.execution.live_trader import _traded_side_quote

        for model in range(1, 100):
            _, price, _ = _traded_side_quote(model, bid=40, ask=44)
            assert price in (44, 60), f"model={model} produced {price}"

    def test_a_negative_edge_is_preserved_not_clamped(self):
        """A bracket the model likes LESS than the market is a real observation."""
        from sibyl.execution.live_trader import _traded_side_quote

        _, _, edge = _traded_side_quote(45, bid=40, ask=44)
        assert edge == 1
        _, _, edge_no = _traded_side_quote(39, bid=40, ask=44)
        assert edge_no == 1
        # deep on the wrong side of the touch
        _, _, edge_bad = _traded_side_quote(43, bid=40, ask=44)
        assert edge_bad == -1, "must stay negative, not clamp to 0"

    def test_the_side_boundary_is_the_mid_not_50(self):
        from sibyl.execution.live_trader import _traded_side_quote

        # mid of (80, 84) is 82 — a model at 60 is BELOW it, so NO.
        side, _, _ = _traded_side_quote(60, bid=80, ask=84)
        assert side.value == "no", "boundary must be the mid, not a hardcoded 50"
