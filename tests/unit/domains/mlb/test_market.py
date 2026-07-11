"""Tests for the MLB opening-line market extractor (ADR-025 candidate).

Contract: opening-only features from the same-day 10:30Z snapshot
(PIT-safe by construction, train/serve parity); API-name → abbreviation
mapping complete; doubleheaders resolved by commence_time rank vs
game_number; honest NaN everywhere else.
"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.mlb.features.market import (
    ABBR_TO_API_NAMES,
    OPENING_MARKET_FEATURES,
    MarketFeatureExtractor,
    _american_to_prob,
    _devig_home_prob,
)

# The 30 abbreviations verified against mlb_games on gmk (2026-07-12).
_DB_ABBREVS = [
    "ARI",
    "ATL",
    "BAL",
    "BOS",
    "CHC",
    "CIN",
    "CLE",
    "COL",
    "CWS",
    "DET",
    "HOU",
    "KCR",
    "LAA",
    "LAD",
    "MIA",
    "MIL",
    "MIN",
    "NYM",
    "NYY",
    "OAK",
    "PHI",
    "PIT",
    "SDP",
    "SEA",
    "SFG",
    "STL",
    "TBR",
    "TEX",
    "TOR",
    "WSN",
]


def _odds_df(rows):
    return pd.DataFrame(rows)


def _h2h(
    date="2026-07-11",
    event="ev1",
    book="draftkings",
    home_ml=-145,
    away_ml=125,
    home="New York Yankees",
    away="Boston Red Sox",
    commence="2026-07-11T23:05:00Z",
):
    return {
        "captured_date": date,
        "event_id": event,
        "commence_time": commence,
        "home_team": home,
        "away_team": away,
        "market_type": "h2h",
        "home_ml": home_ml,
        "away_ml": away_ml,
        "over_under": None,
    }


def _total(
    date="2026-07-11",
    event="ev1",
    book="draftkings",
    total=8.5,
    home="New York Yankees",
    away="Boston Red Sox",
    commence="2026-07-11T23:05:00Z",
):
    return {
        "captured_date": date,
        "event_id": event,
        "commence_time": commence,
        "home_team": home,
        "away_team": away,
        "market_type": "totals",
        "home_ml": None,
        "away_ml": None,
        "over_under": total,
    }


def _game(home="NYY", away="BOS", date="2026-07-11", number=1):
    return {"home_team": home, "away_team": away, "game_date": date, "game_number": number}


class TestTeamMapping:
    def test_every_db_abbreviation_mapped(self):
        assert set(ABBR_TO_API_NAMES) == set(_DB_ABBREVS)

    def test_both_athletics_eras_map_to_oak(self):
        assert {"Athletics", "Oakland Athletics"} <= ABBR_TO_API_NAMES["OAK"]

    def test_api_names_unique_across_teams(self):
        seen: set[str] = set()
        for names in ABBR_TO_API_NAMES.values():
            assert not (names & seen)
            seen |= names


class TestDevig:
    def test_american_to_prob(self):
        assert _american_to_prob(-145) == pytest.approx(145 / 245)
        assert _american_to_prob(125) == pytest.approx(100 / 225)
        assert _american_to_prob(0) is None
        assert _american_to_prob(None) is None

    def test_pairwise_devig(self):
        ph, pa = 145 / 245, 100 / 225
        assert _devig_home_prob(-145, 125) == pytest.approx(ph / (ph + pa))
        assert _devig_home_prob(None, 125) is None


class TestExtract:
    def test_feature_names_are_opening_only(self):
        ext = MarketFeatureExtractor()
        assert tuple(ext._feature_names()) == OPENING_MARKET_FEATURES
        for legacy in (
            "opening_line",
            "current_line",
            "line_movement",
            "implied_home_prob",
            "total_movement",
        ):
            assert legacy not in ext._feature_names()

    def test_no_odds_all_nan(self):
        ext = MarketFeatureExtractor()
        features = ext.extract(_game(), None)
        assert all(math.isnan(v) for v in features.values())

    def test_consensus_across_books(self):
        df = _odds_df(
            [
                _h2h(book="draftkings", home_ml=-145, away_ml=125),
                {**_h2h(home_ml=-150, away_ml=130), "event_id": "ev1"},
                _total(total=8.5),
                {**_total(total=9.0), "event_id": "ev1"},
            ]
        )
        ext = MarketFeatureExtractor()
        f = ext.extract(_game(), df)
        p1 = _devig_home_prob(-145, 125)
        p2 = _devig_home_prob(-150, 130)
        assert f["opening_consensus"] == pytest.approx((p1 + p2) / 2)
        assert f["opening_books_count"] == 2.0
        assert f["opening_total_consensus"] == pytest.approx(8.75)
        assert f["opening_ml_dispersion"] > 0

    def test_only_same_day_snapshot_used(self):
        # PIT: a prior-day snapshot for the same matchup must not leak in.
        df = _odds_df([_h2h(date="2026-07-10", home_ml=-200, away_ml=170)])
        ext = MarketFeatureExtractor()
        f = ext.extract(_game(date="2026-07-11"), df)
        assert math.isnan(f["opening_consensus"])

    def test_unmapped_team_is_nan(self):
        ext = MarketFeatureExtractor()
        f = ext.extract(_game(home="XXX"), _odds_df([_h2h()]))
        assert math.isnan(f["opening_consensus"])

    def test_doubleheader_ranked_by_commence_time(self):
        df = _odds_df(
            [
                _h2h(event="late", commence="2026-07-11T23:05:00Z", home_ml=-160, away_ml=140),
                _h2h(event="early", commence="2026-07-11T17:05:00Z", home_ml=-120, away_ml=100),
            ]
        )
        ext = MarketFeatureExtractor()
        f1 = ext.extract(_game(number=1), df)
        f2 = ext.extract(_game(number=2), df)
        assert f1["opening_consensus"] == pytest.approx(_devig_home_prob(-120, 100))
        assert f2["opening_consensus"] == pytest.approx(_devig_home_prob(-160, 140))

    def test_doubleheader_out_of_range_game_number_is_nan(self):
        df = _odds_df(
            [
                _h2h(event="a", commence="2026-07-11T17:05:00Z"),
                _h2h(event="b", commence="2026-07-11T23:05:00Z"),
            ]
        )
        ext = MarketFeatureExtractor()
        f = ext.extract(_game(number=3), df)
        assert math.isnan(f["opening_consensus"])


class TestPitGuard:
    def test_underway_event_excluded(self):
        # Panel round (3-leg CRITICAL): international openers (Tokyo/Seoul)
        # start before 10:30Z — a snapshot at/after first pitch is closing/
        # live data. Such events must be honest NaN.
        df = _odds_df([_h2h(commence="2026-07-11T09:10:00Z")])  # pre-snapshot pitch
        ext = MarketFeatureExtractor()
        f = ext.extract(_game(), df)
        assert math.isnan(f["opening_consensus"])

    def test_post_snapshot_event_included(self):
        df = _odds_df([_h2h(commence="2026-07-11T17:05:00Z")])
        ext = MarketFeatureExtractor()
        f = ext.extract(_game(), df)
        assert not math.isnan(f["opening_consensus"])

    def test_doubleheader_identical_starts_is_nan(self):
        # Identical scheduled starts: commence-time rank cannot honestly
        # disambiguate the twin bill.
        df = _odds_df(
            [
                _h2h(event="a", commence="2026-07-11T17:05:00Z"),
                _h2h(event="b", commence="2026-07-11T17:05:00Z"),
            ]
        )
        ext = MarketFeatureExtractor()
        f = ext.extract(_game(number=1), df)
        assert math.isnan(f["opening_consensus"])
