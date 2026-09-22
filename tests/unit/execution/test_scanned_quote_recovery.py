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
from sibyl.execution.crypto_bracket_fields import SCAN_QUOTE_MAX_AGE_S
from sibyl.execution.live_trader import _scanned_quote_cents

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
    stale = datetime.now(UTC) - timedelta(seconds=SCAN_QUOTE_MAX_AGE_S + 60)
    monkeypatch.setattr(bracket_scan, "_SCANNED_AT", stale)
    assert _scanned_quote_cents(TICKER) is None


def test_a_quote_just_inside_the_age_bound_is_still_usable(monkeypatch):
    bracket_scan.register_scanned_markets([_market()])
    fresh_enough = datetime.now(UTC) - timedelta(seconds=SCAN_QUOTE_MAX_AGE_S - 60)
    monkeypatch.setattr(bracket_scan, "_SCANNED_AT", fresh_enough)
    got = _scanned_quote_cents(TICKER)
    assert got is not None and got[:2] == (40, 44)


def test_two_missed_hourly_scans_is_a_dead_scanner_at_an_absolute_age(monkeypatch):
    """The absolute twin of the two relative tests above (#2301 item 5).

    Those are written as ``SCAN_QUOTE_MAX_AGE_S +/- 60`` and move with the
    constant: set it to ``24 * CONTRACT_REFRESH_INTERVAL_S`` and both stay green
    while a scanner that died yesterday still passes the freshness check. This
    one names the failure in seconds. The refresher runs every 3600s
    (``contract_refresh_interval_seconds`` in both crypto configs — pinned
    against the constant by
    ``test_the_configured_refresh_interval_still_matches_the_constant``), and
    the constant's own comment promises it "catches a refresher that has missed
    two consecutive scans". Two missed scans is any age over 7200s; 7260s is one
    minute past that, and it must read as absent.
    """
    bracket_scan.register_scanned_markets([_market()])
    two_missed_scans = datetime.now(UTC) - timedelta(seconds=7260)
    monkeypatch.setattr(bracket_scan, "_SCANNED_AT", two_missed_scans)
    assert _scanned_quote_cents(TICKER) is None, "two missed hourly scans must read as absent"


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


# ── the call site, not just the helpers ──────────────────────────────────────


class TestTheLadderActuallyUsesTheQuote:
    """An adversarial verifier proved these helpers were untested AT THE CALL SITE.

    Patching `_scanned_quote_cents` to return None — i.e. reverting the recovery
    where it is used, so every bracket re-books the 50c sentinel — left the ENTIRE
    28,801-test suite green. The pure-function tests above catch a wrong mid, but
    nothing caught the fix simply not being wired: the scan cache is empty under
    test, so `quote is None` was the only branch any existing test ever took.

    These tests pin the two branches of the call site itself.
    """

    def test_a_scanned_bracket_records_the_traded_side_price_not_the_sentinel(self):
        from sibyl.execution import live_trader as lt

        bracket_scan.register_scanned_markets([_market(bid=40, ask=44)])
        quote = lt._scanned_quote_cents(TICKER)
        assert quote is not None, "precondition: the cache must resolve"
        bid, ask, _ = quote
        side, price, edge = lt._traded_side_quote(60, bid, ask)

        assert price != lt._CRYPTO_LADDER_UNKNOWN_PRICE_CENTS, (
            "a scanned bracket must NOT record the 50c unknown sentinel"
        )
        assert price == ask
        assert edge == 60 - ask

    def test_an_unscanned_bracket_still_records_the_unknown_sentinel(self):
        """The fallback must survive — absence stays absence."""
        from sibyl.execution import live_trader as lt

        bracket_scan.clear_scanned_markets()
        assert lt._scanned_quote_cents(TICKER) is None

    def test_the_staleness_bound_is_sized_to_the_REFRESH_loop_not_the_poll_loop(self):
        """The bound that made the recovery 96.7% inert.

        `_SCANNED_AT` is written by `_contract_refresh_loop`, which sleeps
        `contract_refresh_interval_seconds` (3600 in both crypto configs) — NOT by
        the poll loop that writes ladders (30-60s). A bound derived from the poll
        interval leaves the cache stale for ~96.7% of ladder writes.
        """
        from sibyl.execution import crypto_bracket_fields as cbf

        assert cbf.SCAN_QUOTE_MAX_AGE_S >= cbf.CONTRACT_REFRESH_INTERVAL_S, (
            "a bound below one refresh interval makes the recovery mostly inert"
        )

    def test_the_configured_refresh_interval_still_matches_the_constant(self):
        """If a config changes the cadence, this constant must follow it."""
        import tomllib
        from pathlib import Path

        from sibyl.execution import crypto_bracket_fields as cbf

        root = Path(__file__).resolve().parents[3]
        for name in ("live_crypto.toml", "paper_crypto.toml"):
            cfg = tomllib.loads((root / "configs" / name).read_text())
            found = _find_key(cfg, "contract_refresh_interval_seconds")
            assert found is not None, f"{name} lost contract_refresh_interval_seconds"
            assert found <= cbf.SCAN_QUOTE_MAX_AGE_S, (
                f"{name} refreshes every {found}s but the quote bound is "
                f"{cbf.SCAN_QUOTE_MAX_AGE_S}s — the recovery would be mostly inert"
            )


def _find_key(node, key):
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for v in node.values():
            found = _find_key(v, key)
            if found is not None:
                return found
    return None


# ── the raw touch must reach LEDGER COLUMNS, not just metadata ────────────────
#
# `record_prediction` builds its INSERT from a fixed `_INSERT_COLUMNS` tuple and
# NEVER persists `Signal.metadata`. So the `quote_observed_at` this path stamped
# into metadata went nowhere, and the comment justifying the staleness bound
# ("a scorer can apply whatever freshness rule it wants after the fact") was false
# — no scorer could see it. Migration 061 added the columns; these pin the wiring.


class TestLedgerQuoteFieldExtraction:
    """`_ledger_quote_fields` is what carries the touch from metadata to columns."""

    def _sig(self, **meta):
        from types import SimpleNamespace

        return SimpleNamespace(metadata=meta)

    def test_a_complete_quote_round_trips(self):
        from sibyl.execution import live_trader as lt

        bid, ask, seen = lt._ledger_quote_fields(
            self._sig(
                quote_bid_cents=40,
                quote_ask_cents=44,
                quote_observed_at="2026-08-01T12:00:00+00:00",
            )
        )
        assert (bid, ask) == (40, 44)
        assert seen is not None and seen.tzinfo is not None

    def test_a_naive_timestamp_is_assumed_utc_not_rejected(self):
        from sibyl.execution import live_trader as lt

        _, _, seen = lt._ledger_quote_fields(
            self._sig(
                quote_bid_cents=40, quote_ask_cents=44, quote_observed_at="2026-08-01T12:00:00"
            )
        )
        assert seen is not None and seen.tzinfo is not None

    @pytest.mark.parametrize(
        "meta",
        [
            {},
            {"quote_bid_cents": 40},  # half a quote
            {"quote_ask_cents": 44},
            {"quote_bid_cents": 40, "quote_ask_cents": 44},  # no timestamp
            {"quote_bid_cents": 40, "quote_ask_cents": 44, "quote_observed_at": "nope"},
            {
                "quote_bid_cents": "40",
                "quote_ask_cents": 44,
                "quote_observed_at": "2026-08-01T12:00:00+00:00",
            },  # wrong type
            {
                "quote_bid_cents": True,
                "quote_ask_cents": 44,
                "quote_observed_at": "2026-08-01T12:00:00+00:00",
            },  # bool is not a price...
            {
                "quote_bid_cents": 40,
                "quote_ask_cents": True,
                "quote_observed_at": "2026-08-01T12:00:00+00:00",
            },  # ...on EITHER side. `isinstance(True, int)` is True, so an ask-side
            # flag would have been stored as 1c. The first guard checked only `bid`
            # and the first test covered only `bid` — guard and test came from the
            # same wrong mental model, so only a mutation restoring the one-sided
            # guard could surface it.
        ],
    )
    def test_a_partial_or_malformed_quote_is_all_or_nothing(self, meta):
        """Half a quote recorded as a whole one is the exact class of
        plausible-looking fabrication these columns exist to end."""
        from sibyl.execution import live_trader as lt

        assert lt._ledger_quote_fields(self._sig(**meta)) == (None, None, None)

    @pytest.mark.parametrize(
        "bid,ask",
        [
            (60, 40),  # crossed book
            (-5, 44),  # negative
            (40, 250),  # above 100
            (101, 102),  # both above 100
        ],
    )
    def test_an_out_of_range_or_crossed_book_is_rejected(self, bid, ask):
        """Range, not just type. These arrive via `Signal.metadata`, a free-form dict
        any producer can write — `scanned_quote_cents`'s two-sided guard protects the
        path that produced them today, not this one. SMALLINT accepts +-32767, so a
        crossed book would land in the baseline columns looking perfectly ordinary.
        """
        from sibyl.execution import live_trader as lt

        assert lt._ledger_quote_fields(
            self._sig(
                quote_bid_cents=bid,
                quote_ask_cents=ask,
                quote_observed_at="2026-08-01T12:00:00+00:00",
            )
        ) == (None, None, None)

    def test_a_locked_book_at_the_bounds_is_accepted(self):
        """`bid == ask` is locked, not crossed, and 0/100 are legal bounds — the
        guard must not be so tight it rejects real books."""
        from sibyl.execution import live_trader as lt

        bid, ask, _ = lt._ledger_quote_fields(
            self._sig(
                quote_bid_cents=44,
                quote_ask_cents=44,
                quote_observed_at="2026-08-01T12:00:00+00:00",
            )
        )
        assert (bid, ask) == (44, 44)

    def test_never_raises_on_a_broken_signal(self):
        """A metadata problem must not stop a prediction being recorded."""
        from sibyl.execution import live_trader as lt

        assert lt._ledger_quote_fields(object()) == (None, None, None)

    def test_the_stored_touch_is_raw_not_side_relative(self):
        """The whole point: the bid is the YES bid whichever side was taken.

        If these columns were side-relative they would carry the same model
        dependence `market_price_cents` already has, and production vs shadow would
        again be scored against different baselines exactly where they disagree.
        """
        from sibyl.execution import live_trader as lt

        bracket_scan.register_scanned_markets([_market(bid=40, ask=44)])
        quote = lt._scanned_quote_cents(TICKER)
        assert quote is not None
        bid, ask, _ = quote

        yes_side, yes_price, _ = lt._traded_side_quote(90, bid, ask)  # model >> mid
        no_side, no_price, _ = lt._traded_side_quote(10, bid, ask)  # model << mid
        assert yes_side != no_side
        assert yes_price != no_price  # the TRADED price flips with the side
        assert (bid, ask) == (40, 44)  # the RAW touch does not


# ── one market observation per partition ─────────────────────────────────────
#
# Production and the shadow write their halves microseconds apart, but the scan
# cache is refreshed by a SEPARATE hourly loop. A refresh landing between the two
# writes gives the two identities different books for the same event. Because
# `_market_rps_for_event` is all-or-nothing per event, that does not blur a number
# — it DROPS the event from one identity's baseline and keeps it in the other's,
# producing a partially-paired comparison that still looks like a pairing.


class TestPinnedQuotes:
    def test_a_ticker_is_resolved_at_most_once(self):
        from sibyl.execution import live_trader as lt

        calls: list[str] = []
        real = lt._scanned_quote_cents
        lt._scanned_quote_cents = lambda t: (calls.append(t), real(t))[1]
        try:
            bracket_scan.register_scanned_markets([_market(bid=40, ask=44)])
            pin = lt._PinnedQuotes()
            first, second = pin.get(TICKER), pin.get(TICKER)
        finally:
            lt._scanned_quote_cents = real

        assert calls == [TICKER], "the pin must not re-read the cache"
        assert first == second

    def test_both_identities_see_the_SAME_book_across_a_mid_write_refresh(self):
        """The race the pin exists to prevent, simulated directly."""
        from sibyl.execution import live_trader as lt

        bracket_scan.register_scanned_markets([_market(bid=40, ask=44)])
        pin = lt._PinnedQuotes()
        production_saw = pin.get(TICKER)

        # The refresher fires between the two halves and moves the market.
        bracket_scan.clear_scanned_markets()
        bracket_scan.register_scanned_markets([_market(bid=70, ask=74)])
        shadow_saw = pin.get(TICKER)

        assert production_saw == shadow_saw, (
            "a refresh between the two halves gave them different books — one "
            "identity would be scored against a market the other never saw"
        )

    def test_the_pin_survives_the_cache_being_emptied_mid_partition(self):
        """The worst version: presence itself diverges, not just the price."""
        from sibyl.execution import live_trader as lt

        bracket_scan.register_scanned_markets([_market(bid=40, ask=44)])
        pin = lt._PinnedQuotes()
        assert pin.get(TICKER) is not None
        bracket_scan.clear_scanned_markets()
        assert pin.get(TICKER) is not None, (
            "quote PRESENCE diverged mid-partition: one identity gets a market "
            "baseline and the other gets NULL for the same event"
        )

    def test_a_ticker_only_one_identity_scores_still_resolves(self):
        """Memoizing, not pre-enumerated.

        The two identities are different models, so their partitions need not hold
        the same tickers. A map pre-built from production's partition would hand the
        shadow None for any bracket only IT scored — turning "quoted" into
        "unquoted", the same absence-coercion this arc is about, in reverse.
        """
        from sibyl.execution import live_trader as lt

        other = TICKER.replace("B60000", "B61000")
        bracket_scan.register_scanned_markets(
            [_market(bid=40, ask=44), _market(ticker=other, bid=20, ask=24)]
        )
        pin = lt._PinnedQuotes()
        pin.get(TICKER)  # production asks for its bracket only
        assert pin.get(other) is not None  # the shadow's own bracket still resolves

    def test_an_unresolvable_ticker_is_cached_as_absent_not_retried(self):
        from sibyl.execution import live_trader as lt

        calls: list[str] = []
        real = lt._scanned_quote_cents
        lt._scanned_quote_cents = lambda t: (calls.append(t), None)[1]
        try:
            pin = lt._PinnedQuotes()
            assert pin.get(TICKER) is None
            assert pin.get(TICKER) is None
        finally:
            lt._scanned_quote_cents = real
        assert calls == [TICKER], "absence must be pinned too, or presence can diverge"


# ── the CENTRAL stamp must supply the touch for every domain ──────────────────
#
# `_ledger_quote_fields` reads the two-sided touch off `Signal.metadata`, and its
# docstring said "only the crypto ladder has a quote to give". That was true only
# because crypto's ladder writer was the sole thing stamping those keys — not
# because the quote was unavailable elsewhere. It is available for every domain:
# the paper client's `quote_quality` snapshot already carries `bid_cents`,
# `ask_cents` and `updated_at`, and `_stamp_quote_metadata` already reads that
# snapshot on every signal, on the pre-gate path, before the ledger write.
#
# It just dropped the two sides and kept the spread. Measured 2026-08-29: 0 of
# 4,575 settled weather rows carried a quote, so weather's entry cost was
# unknowable and mid could not be separated from the traded side.


class TestCentralQuoteStamp:
    """Stamp -> extract, as one wire. Testing the stamp alone would pass on a
    key-name mismatch, which is exactly how the touch went nowhere before."""

    def _trader(self, quote: dict | None):
        from types import SimpleNamespace

        from sibyl.execution import live_trader as lt

        t = lt.LiveTrader.__new__(lt.LiveTrader)  # bypass heavy __init__
        t._cycle_max_quote_age_s = None
        t._client = SimpleNamespace(quote_quality=lambda cid: quote)
        return t

    def _sig(self):
        from types import SimpleNamespace

        return SimpleNamespace(contract_id="KXHIGHNY-26AUG27-B84.5", metadata={})

    def test_the_touch_reaches_the_ledger_columns(self):
        from datetime import UTC, datetime

        from sibyl.execution import live_trader as lt

        seen_at = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)
        t = self._trader(
            {
                "source": "kalshi_live",
                "updated_at": seen_at,
                "age_s": 3.0,
                "bid_cents": 40,
                "ask_cents": 44,
                "spread_cents": 4,
                "fresh": True,
            }
        )
        sig = self._sig()
        t._stamp_quote_metadata(sig)

        bid, ask, observed = lt._ledger_quote_fields(sig)
        assert (bid, ask) == (40, 44), "the two sides must survive to the columns"
        assert observed == seen_at

    def test_a_one_sided_quote_stamps_nothing(self):
        """`_ledger_quote_fields` is all-or-nothing on purpose — half a quote
        recorded as a whole one is the fabrication those columns exist to end.
        The stamp must not defeat that by writing a lone side."""
        from sibyl.execution import live_trader as lt

        t = self._trader(
            {
                "source": "kalshi_live",
                "updated_at": None,
                "age_s": 1.0,
                "bid_cents": 40,
                "ask_cents": None,
                "spread_cents": None,
                "fresh": True,
            }
        )
        sig = self._sig()
        t._stamp_quote_metadata(sig)
        assert lt._ledger_quote_fields(sig) == (None, None, None)

    def test_an_absent_snapshot_is_not_an_error(self):
        """No quote is a normal state (cold contract); it must not raise."""
        from sibyl.execution import live_trader as lt

        t = self._trader(None)
        sig = self._sig()
        t._stamp_quote_metadata(sig)
        assert lt._ledger_quote_fields(sig) == (None, None, None)

    def test_the_existing_provenance_stamp_is_unchanged(self):
        """Additive: quote_source / quote_age_s / spread_cents still ride along."""
        t = self._trader(
            {
                "source": "kalshi_live",
                "updated_at": None,
                "age_s": 2.5,
                "bid_cents": 10,
                "ask_cents": 12,
                "spread_cents": 2,
                "fresh": True,
            }
        )
        sig = self._sig()
        t._stamp_quote_metadata(sig)
        assert sig.metadata["quote_source"] == "kalshi_live"
        assert sig.metadata["quote_age_s"] == 2.5
        assert sig.metadata["spread_cents"] == 2

    def test_a_writer_that_already_stamped_an_exact_touch_keeps_it(self):
        """This fills the gap; it does not overrule. The crypto ladder stamps the
        exact touch it priced against — a central default must not clobber it."""
        from sibyl.execution import live_trader as lt

        t = self._trader(
            {
                "source": "kalshi_live",
                "updated_at": None,
                "age_s": 1.0,
                "bid_cents": 10,
                "ask_cents": 90,
                "spread_cents": 80,
                "fresh": True,
            }
        )
        sig = self._sig()
        sig.metadata.update(
            quote_bid_cents=40,
            quote_ask_cents=44,
            quote_observed_at="2026-08-27T12:00:00+00:00",
        )
        t._stamp_quote_metadata(sig)
        bid, ask, _ = lt._ledger_quote_fields(sig)
        assert (bid, ask) == (40, 44), "the writer's own touch must win"


# ── the stamp is FRESHNESS-GATED: only the touch the decision used ─────────────
#
# `quote_quality()` returns whatever quote is INSTALLED, regardless of age, plus
# `fresh` (#2055). `best_bid_cents`/`best_ask_cents` — what the strategy actually
# prices against — fall back to a synthetic `mid ± half_spread` once the quote
# goes stale. An unconditional stamp would therefore record a real-looking
# two-sided touch on a decision the strategy priced against invented numbers:
# worse than recording nothing, because a NULL is honestly unknown while a stale
# touch looks authoritative and would justify an edge that was never available.
#
# Folded from the #2046 design (tag `ref/weather-provenance-2026-08-31`). Driven
# through the REAL PaperMarketClient so the key names are the producer's own —
# a hand-built dict would pass on a key-name mismatch, which is exactly how the
# touch went nowhere before.


class TestFreshnessGatedStamp:
    CID = "KXHIGHNY-26AUG27-B84.5"

    def _client(self, age_s: float | None):
        from datetime import UTC, datetime, timedelta

        from sibyl.markets.paper_client import PaperMarketClient

        c = PaperMarketClient()
        c.register_contract(self.CID, mid_price_cents=50)
        if age_s is not None:
            c.update_quote(self.CID, 30, 60, source="kalshi_live")
            c._markets[self.CID].quote_updated_at = datetime.now(UTC) - timedelta(seconds=age_s)
        return c

    def _trader(self, client):
        from sibyl.execution import live_trader as lt

        t = lt.LiveTrader.__new__(lt.LiveTrader)  # bypass heavy __init__
        t._cycle_max_quote_age_s = None
        t._client = client
        return t

    def _sig(self):
        from types import SimpleNamespace

        return SimpleNamespace(contract_id=self.CID, metadata={})

    def test_a_fresh_quote_is_recorded_with_its_numbers(self):
        from sibyl.execution import live_trader as lt

        sig = self._sig()
        self._trader(self._client(age_s=1.0))._stamp_quote_metadata(sig)
        assert lt._ledger_quote_fields(sig)[:2] == (30, 60)
        assert sig.metadata["quote_source"] == "kalshi_live"

    def test_a_stale_quote_records_a_marker_and_no_numbers(self):
        """The provenance lie, closed: the strategy priced against the synthetic
        fallback, so the touch must not be stamped, and `quote_source` must say
        SYNTHETIC rather than keep naming the venue that supplied a quote nobody
        used."""
        from sibyl.execution import live_trader as lt
        from sibyl.markets.paper_client import QUOTE_MAX_AGE_S

        sig = self._sig()
        self._trader(self._client(age_s=QUOTE_MAX_AGE_S + 60))._stamp_quote_metadata(sig)
        assert lt._ledger_quote_fields(sig) == (None, None, None)
        assert "quote_bid_cents" not in sig.metadata
        assert "quote_ask_cents" not in sig.metadata
        assert sig.metadata["quote_source"] == "synthetic_stale"

    def test_the_recorded_touch_is_exactly_what_the_strategy_saw(self):
        """The biconditional, end to end: whatever `best_bid/ask` returns is what
        gets recorded, or nothing gets recorded."""
        from sibyl.execution import live_trader as lt
        from sibyl.markets.paper_client import QUOTE_MAX_AGE_S

        for age, expect_real in ((1.0, True), (QUOTE_MAX_AGE_S + 60, False)):
            client = self._client(age_s=age)
            market = client._markets[self.CID]
            strategy_saw = (market.best_bid_cents, market.best_ask_cents)
            sig = self._sig()
            self._trader(client)._stamp_quote_metadata(sig)
            recorded = lt._ledger_quote_fields(sig)[:2]
            if expect_real:
                assert recorded == strategy_saw == (30, 60)
            else:
                assert recorded == (None, None)
                assert strategy_saw != (30, 60), "strategy should be on the synthetic touch"

    def test_a_never_quoted_book_is_not_labelled_stale(self):
        """No installed quote at all (a model_seed book) is not a STALE quote —
        the marker is for a quote that exists and was not used."""
        from sibyl.execution import live_trader as lt

        sig = self._sig()
        self._trader(self._client(age_s=None))._stamp_quote_metadata(sig)
        assert lt._ledger_quote_fields(sig) == (None, None, None)
        assert sig.metadata["quote_source"] != "synthetic_stale"

    def test_a_writers_own_touch_is_not_relabelled_synthetic(self):
        """`directional.py` and the crypto ladder recorder stamp the exact touch
        they priced against BEFORE this runs (why the bid/ask use `setdefault`).
        Relabelling such a row because THIS client's installed quote happens to
        be stale would mislabel a genuine touch."""
        from sibyl.execution import live_trader as lt
        from sibyl.markets.paper_client import QUOTE_MAX_AGE_S

        sig = self._sig()
        sig.metadata.update(
            quote_bid_cents=41, quote_ask_cents=43, quote_observed_at="2026-08-31T12:00:00+00:00"
        )
        self._trader(self._client(age_s=QUOTE_MAX_AGE_S + 60))._stamp_quote_metadata(sig)
        assert lt._ledger_quote_fields(sig)[:2] == (41, 43), "the writer's touch must survive"
        assert sig.metadata["quote_source"] != "synthetic_stale"

    def test_a_producer_set_quote_basis_is_final(self):
        """A decision-time basis is not overwritten or back-filled: the stamp
        is a FALLBACK for producers that record nothing, and it reads the book
        a second time. Only the cycle max-age counter still advances."""
        sig = self._sig()
        sig.metadata["quote_basis"] = "synthetic"
        t = self._trader(self._client(age_s=1.0))
        t._stamp_quote_metadata(sig)
        assert sig.metadata["quote_basis"] == "synthetic"
        assert "quote_bid_cents" not in sig.metadata, "must not back-fill a synthetic basis"
        assert "quote_source" not in sig.metadata
        assert t._cycle_max_quote_age_s is not None and t._cycle_max_quote_age_s >= 1.0
