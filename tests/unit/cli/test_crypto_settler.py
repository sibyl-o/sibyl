"""Tests for the bracket-aware crypto settler (production paper trader path)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.cli import factory
from sibyl.domains.crypto.bracket_scan import clear_scanned_markets, register_scanned_markets

# Expired contracts (settle 2026-05-20 17:00 ET — well before the real "now").
BETWEEN = "KXBTC-26MAY2017-B73500"
TAIL = "KXBTC-26MAY2017-T90000"

# A `less` tail whose ticker LABEL and venue bound deliberately DISAGREE.
#
# Every other fixture here prints the bound it is registered with (TAIL is
# `T90000` at `floor_strike=90000`), so the suite could not tell whether the
# settler reads the venue's geometry or re-reads the ticker string — both give
# the same number. This one prints 69750 and settles on a cap of 69799.99,
# mirroring the real `KXBTC-26AUG2909-B69750` / `cap 69799.99` pair.
LESS_TAIL = "KXBTC-26MAY2017-B69750"
LESS_TAIL_CAP = 69799.99
# The spot that discriminates: strictly between the printed label and the venue
# cap, so a label-reader and a venue-reader give OPPOSITE answers.
LESS_TAIL_DISCRIMINATING_SPOT = 69775.0


def test_the_less_tail_fixture_can_actually_discriminate():
    """Guards the fixture whose whole job is to separate two readings.

    ``test_the_tail_settles_on_the_venue_bound_not_the_ticker_label`` only works
    because the label (69750) and the cap (69799.99) differ AND the probe spot
    sits strictly between them. Move the spot to 69700 — below both — and that
    test still passes while discriminating nothing: a label-reader and a
    venue-reader now agree. Nothing would go red, and the fixture would quietly
    stop being evidence.
    """
    label = float(LESS_TAIL.rsplit("-", 1)[1][1:])
    assert label != LESS_TAIL_CAP, "label and venue cap must differ or nothing is being tested"
    assert label < LESS_TAIL_DISCRIMINATING_SPOT < LESS_TAIL_CAP, (
        f"spot {LESS_TAIL_DISCRIMINATING_SPOT} must lie strictly between label {label} "
        f"and cap {LESS_TAIL_CAP}, or the two readings agree and the test proves nothing"
    )


@pytest.fixture(autouse=True)
def _clear_cache():
    clear_scanned_markets()
    yield
    clear_scanned_markets()


def _price_df(close: float) -> pd.DataFrame:
    return pd.DataFrame({"timestamp": [pd.Timestamp("2026-05-21", tz="UTC")], "close": [close]})


def test_between_settles_from_kalshi_result(monkeypatch):
    register_scanned_markets(
        [
            {
                "ticker": BETWEEN,
                "strike_type": "between",
                "floor_strike": 73000,
                "cap_strike": 73999.99,
            }
        ]
    )
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, "yes"))
    settle = factory._make_crypto_settler(MagicMock())
    assert settle({BETWEEN}) == [(BETWEEN, True)]


def test_between_skipped_when_kalshi_unavailable(monkeypatch):
    # A between bracket cannot be self-settled by spot-vs-strike — skip, never
    # record a wrong outcome.
    register_scanned_markets(
        [
            {
                "ticker": BETWEEN,
                "strike_type": "between",
                "floor_strike": 73000,
                "cap_strike": 73999.99,
            }
        ]
    )
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))
    price_service = MagicMock()
    price_service.get_prices = MagicMock(return_value=_price_df(73500.0))
    settle = factory._make_crypto_settler(price_service)
    assert settle({BETWEEN}) == []


def test_tail_falls_back_to_spot_when_kalshi_unavailable(monkeypatch):
    # A tail the VENUE called `greater` CAN fall back to spot-vs-bound.
    register_scanned_markets([{"ticker": TAIL, "strike_type": "greater", "floor_strike": 90000}])
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))
    price_service = MagicMock()
    price_service.get_prices = MagicMock(return_value=_price_df(95000.0))  # > 90000 strike
    settle = factory._make_crypto_settler(price_service)
    assert settle({TAIL}) == [(TAIL, True)]


def test_a_less_tail_settles_on_the_less_inequality(monkeypatch):
    # The `greater` test above is not enough. Deleting the `less` half of
    #
    #     market_yes = spot > strike if direction == "above" else spot < strike
    #
    # so that EVERY tail is compared as `greater` left all six of this file's
    # original tests green: the only spot-path test was itself a `greater`.
    # That is #2283's defect class through a narrower door — a venue-VERIFIED
    # `less` tail, settled inverted, whenever Kalshi happens to be unreachable.
    register_scanned_markets(
        [{"ticker": LESS_TAIL, "strike_type": "less", "cap_strike": LESS_TAIL_CAP}]
    )
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))
    price_service = MagicMock()
    # Spot BELOW the cap: a `less` contract settles YES. Under the mutation the
    # same spot reads as `spot > strike` → False, and the outcome flips.
    price_service.get_prices = MagicMock(return_value=_price_df(60000.0))
    assert factory._make_crypto_settler(price_service)({LESS_TAIL}) == [(LESS_TAIL, True)]


def test_a_less_tail_settles_no_above_its_cap(monkeypatch):
    # The other side of the same inequality, so the test above cannot be passed
    # by a constant.
    register_scanned_markets(
        [{"ticker": LESS_TAIL, "strike_type": "less", "cap_strike": LESS_TAIL_CAP}]
    )
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))
    price_service = MagicMock()
    price_service.get_prices = MagicMock(return_value=_price_df(80000.0))  # above the cap
    assert factory._make_crypto_settler(price_service)({LESS_TAIL}) == [(LESS_TAIL, False)]


def test_the_tail_settles_on_the_venue_bound_not_the_ticker_label(monkeypatch):
    # `LESS_TAIL` prints 69750 and is capped at 69799.99. A spot BETWEEN the two
    # separates "read the venue" from "re-read the string": it is above the
    # label (so a label-reader says NO) and below the cap (so the venue says
    # YES). Without a fixture where the two disagree, the suite cannot tell
    # which one the settler believes.
    register_scanned_markets(
        [{"ticker": LESS_TAIL, "strike_type": "less", "cap_strike": LESS_TAIL_CAP}]
    )
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))
    price_service = MagicMock()
    price_service.get_prices = MagicMock(return_value=_price_df(LESS_TAIL_DISCRIMINATING_SPOT))
    assert factory._make_crypto_settler(price_service)({LESS_TAIL}) == [(LESS_TAIL, True)]


def test_unscanned_tail_is_not_self_settled(monkeypatch):
    # #2283: the `T` letter does not say which side settles YES — the same
    # prefix is `greater` on one live rung and `less` on another. With Kalshi
    # unreadable and no venue geometry there is nothing to settle against, so
    # the position stays open instead of booking a guessed outcome.
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))
    price_service = MagicMock()
    price_service.get_prices = MagicMock(return_value=_price_df(95000.0))
    settle = factory._make_crypto_settler(price_service)
    assert settle({TAIL}) == []


class TestTheExpiryGateDoesNotOpenEarly:
    """The gate is 22:00 UTC on the expiry day, and that hour is load-bearing.

    Kalshi crypto settles 17:00 ET = 22:00 UTC (EST) / 21:00 UTC (EDT), so 22:00
    is deliberately conservative. Open it early and the contract is still LIVE:
    ``_kalshi_results_sync`` returns no result for an unfinalized market, which
    drops straight through to the spot branch, and the paper book closes a live
    position on that moment's spot.

    Every other test in this file settles fixtures months past expiry, and the
    only negative case is a year-2099 ticker — so the gate could move by up to
    22 hours in either direction and nothing here would notice. Three
    independent reviewers proposed exactly that mutation.

    ``now`` is injected because the settler reads the wall clock otherwise; this
    tree deliberately carries no ``freezegun``/``time_machine``
    (see ``tests/unit/test_host_clock_basis.py``).
    """

    # KXBTC-26MAY2017-T90000: 2026-05-20 17:00 ET -> the parser resolves this to
    # expiry_day 2026-05-20, expiry_hour_utc 21 (EDT). The gate uses 22:00 on
    # that resolved day regardless of the hour.
    GATE = datetime(2026, 5, 20, 22, 0, tzinfo=UTC)

    @pytest.fixture(autouse=True)
    def _scanned_tail(self, monkeypatch):
        register_scanned_markets(
            [{"ticker": TAIL, "strike_type": "greater", "floor_strike": 90000}]
        )
        # Kalshi unreachable, so anything the gate lets through self-settles
        # from spot — which is what makes an early gate visible here.
        monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))

    def _settle_at(self, when):
        price_service = MagicMock()
        price_service.get_prices = MagicMock(return_value=_price_df(95000.0))
        return factory._make_crypto_settler(price_service)({TAIL}, now=when)

    def test_one_second_before_the_gate_nothing_settles(self):
        from datetime import timedelta

        assert self._settle_at(self.GATE - timedelta(seconds=1)) == []

    def test_at_the_gate_it_settles(self):
        assert self._settle_at(self.GATE) == [(TAIL, True)]

    def test_midnight_on_the_expiry_day_is_too_early(self):
        # The mutation three reviewers proposed: treat the contract as expired
        # once its UTC day has begun. That is 22 hours before Kalshi settles it.
        assert self._settle_at(datetime(2026, 5, 20, 0, 0, tzinfo=UTC)) == []

    def test_the_whole_day_before_the_gate_is_too_early(self):
        for hour in (1, 6, 12, 18, 21):
            when = datetime(2026, 5, 20, hour, 0, tzinfo=UTC)
            assert self._settle_at(when) == [], f"settled at {hour:02d}:00 UTC, before the gate"


def test_tail_prefers_kalshi_result_over_spot(monkeypatch):
    # The authoritative result wins over spot-vs-strike — and needs no geometry
    # of ours: the expiry gate reads the ticker, Kalshi answers the rest.
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, "no"))
    price_service = MagicMock()
    price_service.get_prices = MagicMock(return_value=_price_df(95000.0))  # spot says YES...
    settle = factory._make_crypto_settler(price_service)
    assert settle({TAIL}) == [(TAIL, False)]  # ...but Kalshi says NO


def test_unexpired_contract_not_settled(monkeypatch):
    # A far-future contract (2099) is not yet expired → not settled.
    future = "KXBTC-99DEC3117-T90000"
    called = {"n": 0}

    def _fake(cids):
        called["n"] += 1
        return dict.fromkeys(cids, "yes")

    monkeypatch.setattr(factory, "_kalshi_results_sync", _fake)
    settle = factory._make_crypto_settler(MagicMock())
    assert settle({future}) == []
    assert called["n"] == 0  # never even batched a fetch
