"""Tests for the bracket-aware crypto settler (production paper trader path)."""

from __future__ import annotations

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
