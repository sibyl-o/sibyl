"""Tests for the NHL settler — futures (Stanley Cup/conference/division) path.

Futures settle on Kalshi's authoritative finalized ``result``; without this they
sat on the paper book forever, re-emitting an un-fillable exit every cycle and
leaving a books-don't-balance residual.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.cli import factory

CUP = "KXNHL-26-BOS"  # stanley_cup
CONF = "KXNHL-26-CONF-E-BOS"  # conference
DIV = "KXNHL-26-DIV-ATL-BOS"  # division
MONEYLINE = "KXNHLGAME-26JAN15BOSTOR-TOR"


def test_cup_future_settles_yes_from_kalshi(monkeypatch):
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, "yes"))
    settle = factory._make_nhl_settler(db=MagicMock())
    assert settle({CUP}) == [(CUP, True)]


def test_cup_future_settles_no_from_kalshi(monkeypatch):
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, "no"))
    settle = factory._make_nhl_settler(db=MagicMock())
    assert settle({CUP}) == [(CUP, False)]


def test_unfinalized_future_left_on_book(monkeypatch):
    # None = not finalized / Kalshi unreachable → leave on the book, never guess.
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, None))
    settle = factory._make_nhl_settler(db=MagicMock())
    assert settle({CUP}) == []


def test_conference_and_division_futures_settle(monkeypatch):
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, "no"))
    settle = factory._make_nhl_settler(db=MagicMock())
    assert dict(settle({CONF, DIV})) == {CONF: False, DIV: False}


def test_futures_do_not_query_the_db(monkeypatch):
    # The futures path resolves via Kalshi only — it must never hit nhl_games.
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, "yes"))
    db = MagicMock()
    factory._make_nhl_settler(db=db)({CUP})
    db.fetch_one.assert_not_called()


def test_moneyline_still_settles_via_db(monkeypatch):
    # Regression: the moneyline path (DB scores) is unchanged by the futures add.
    called = {"kalshi": 0}
    monkeypatch.setattr(
        factory,
        "_kalshi_results_sync",
        lambda cids: called.__setitem__("kalshi", called["kalshi"] + 1) or {},
    )
    db = MagicMock()
    db.fetch_one.return_value = (3, 1, "FINAL")  # home_score, away_score, state
    settle = factory._make_nhl_settler(db=db)
    out = settle({MONEYLINE})
    assert len(out) == 1 and out[0][0] == MONEYLINE
    db.fetch_one.assert_called_once()
    # No futures present → the Kalshi batch fetch is never invoked.
    assert called["kalshi"] == 0
