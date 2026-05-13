"""Odds API client — pure parsing tests (no network)."""

from __future__ import annotations

import pytest

from sibyl.monitoring.opportunities.odds_client import (
    OddsClient,
    SportKey,
    _devig,
    _parse_event,
    american_to_prob,
)


class TestAmericanToProb:
    def test_positive_odds(self):
        # +200 → 1/3
        assert american_to_prob(200) == pytest.approx(1 / 3, abs=1e-9)

    def test_negative_odds(self):
        # -150 → 60%
        assert american_to_prob(-150) == pytest.approx(0.60, abs=1e-9)

    def test_pickem_zero(self):
        assert american_to_prob(0) is None

    def test_invalid_returns_none(self):
        assert american_to_prob("xyz") is None  # type: ignore[arg-type]
        assert american_to_prob(None) is None  # type: ignore[arg-type]


class TestDevig:
    def test_balanced_market(self):
        h, a = _devig(0.55, 0.50)  # 5% overround
        assert h + a == pytest.approx(1.0)
        assert h > a  # home was favored

    def test_zero_inputs_split_evenly(self):
        h, a = _devig(0.0, 0.0)
        assert h == 0.5 and a == 0.5


class TestParseEvent:
    @staticmethod
    def _make_event():
        """Stylized Odds API event with two books, both quoting CAR -120 / NJ +110."""
        return {
            "id": "evt1",
            "home_team": "Carolina Hurricanes",
            "away_team": "New Jersey Devils",
            "commence_time": "2026-05-10T23:00:00Z",
            "bookmakers": [
                {
                    "key": "draftkings",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Carolina Hurricanes", "price": -120},
                                {"name": "New Jersey Devils", "price": 110},
                            ],
                        }
                    ],
                },
                {
                    "key": "fanduel",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Carolina Hurricanes", "price": -130},
                                {"name": "New Jersey Devils", "price": 115},
                            ],
                        }
                    ],
                },
            ],
        }

    def test_parse_consensus(self):
        event = self._make_event()
        g = _parse_event(event, "icehockey_nhl", None)
        assert g is not None
        assert g.event_id == "evt1"
        assert g.home_team == "Carolina Hurricanes"
        assert g.away_team == "New Jersey Devils"
        # CAR is favorite in both books → home_implied > 0.5
        assert g.home_implied_prob > 0.5
        assert g.home_implied_prob + g.away_implied_prob == pytest.approx(1.0)
        assert g.n_books == 2
        assert "draftkings" in g.books
        assert "fanduel" in g.books

    def test_bookmaker_filter_excludes(self):
        event = self._make_event()
        g = _parse_event(event, "icehockey_nhl", {"pinnacle"})
        # No pinnacle in event → returns None
        assert g is None

    def test_missing_outcome_skips_book(self):
        event = self._make_event()
        # Drop one outcome from DK
        event["bookmakers"][0]["markets"][0]["outcomes"] = [
            {"name": "Carolina Hurricanes", "price": -120}
        ]
        g = _parse_event(event, "icehockey_nhl", None)
        # FanDuel still good → 1 book
        assert g is not None
        assert g.n_books == 1


class TestOddsClient:
    def test_unconfigured_when_no_key(self, monkeypatch):
        monkeypatch.delenv("ODDS_API_KEY", raising=False)
        client = OddsClient.from_env()
        assert client.is_configured is False

    def test_sport_keys_complete(self):
        # Sanity: the three sports we care about all have Odds API keys.
        assert SportKey.NHL.value == "icehockey_nhl"
        assert SportKey.MLB.value == "baseball_mlb"
        assert SportKey.NFL.value == "americanfootball_nfl"
