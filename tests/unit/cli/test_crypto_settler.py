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
    # A genuine threshold tail (T → price_above) CAN fall back to spot-vs-strike.
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))
    price_service = MagicMock()
    price_service.get_prices = MagicMock(return_value=_price_df(95000.0))  # > 90000 strike
    settle = factory._make_crypto_settler(price_service)
    assert settle({TAIL}) == [(TAIL, True)]


def test_tail_prefers_kalshi_result_over_spot(monkeypatch):
    # Even for a tail, the authoritative result wins over spot-vs-strike.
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
