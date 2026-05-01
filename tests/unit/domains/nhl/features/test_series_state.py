"""Tests for NHL SeriesStateFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.series_state import SeriesStateFeatureExtractor


def _make_games_df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(
        rows,
        columns=[
            "season",
            "game_date",
            "home_team",
            "away_team",
            "home_score",
            "away_score",
            "game_type",
        ],
    )


@pytest.fixture()
def extractor() -> SeriesStateFeatureExtractor:
    return SeriesStateFeatureExtractor()


# ---------------------------------------------------------------------------
# Regular season — features should be NaN, is_playoff_game=0
# ---------------------------------------------------------------------------


class TestRegularSeason:
    def test_no_history(self, extractor: SeriesStateFeatureExtractor) -> None:
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2026,
            "game_date": date(2026, 1, 15),
            "game_type": "R",
        }
        f = extractor.extract(game, None)
        assert f["is_playoff_game"] == 0.0
        assert math.isnan(f["game_in_series"])
        assert math.isnan(f["series_wins_home"])
        assert math.isnan(f["prior_game_margin_home"])

    def test_with_regular_season_history(self, extractor: SeriesStateFeatureExtractor) -> None:
        df = _make_games_df(
            [
                {
                    "season": 2026,
                    "game_date": date(2025, 12, 1),
                    "home_team": "BOS",
                    "away_team": "TOR",
                    "home_score": 4,
                    "away_score": 2,
                    "game_type": "R",
                }
            ]
        )
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2026,
            "game_date": date(2026, 1, 15),
            "game_type": "R",
        }
        f = extractor.extract(game, df)
        assert f["is_playoff_game"] == 0.0
        assert math.isnan(f["game_in_series"])


# ---------------------------------------------------------------------------
# Playoffs — game 1 (no prior series games)
# ---------------------------------------------------------------------------


class TestPlayoffGame1:
    def test_explicit_game_type(self, extractor: SeriesStateFeatureExtractor) -> None:
        game = {
            "home_team": "CAR",
            "away_team": "PHI",
            "season": 2026,
            "game_date": date(2026, 5, 2),
            "game_type": "P",
        }
        f = extractor.extract(game, _make_games_df([]))
        assert f["is_playoff_game"] == 1.0
        assert f["game_in_series"] == 1.0
        assert f["series_wins_home"] == 0.0
        assert f["series_wins_away"] == 0.0
        assert f["series_lead_home"] == 0.0
        assert f["home_facing_elimination"] == 0.0
        assert f["away_facing_elimination"] == 0.0
        # No prior game → no margin
        assert math.isnan(f["prior_game_margin_home"])

    def test_may_month_heuristic_no_game_type(self, extractor: SeriesStateFeatureExtractor) -> None:
        """May games are unambiguously playoffs even without explicit flag."""
        game = {
            "home_team": "CAR",
            "away_team": "PHI",
            "season": 2026,
            "game_date": date(2026, 5, 2),
            # No game_type
        }
        f = extractor.extract(game, _make_games_df([]))
        assert f["is_playoff_game"] == 1.0


# ---------------------------------------------------------------------------
# Playoffs — series in progress
# ---------------------------------------------------------------------------


class TestPlayoffSeriesInProgress:
    def _series_2_2(self) -> pd.DataFrame:
        """A 2-2 series after 4 games (BOS home, BUF away in original)."""
        return _make_games_df(
            [
                # G1 at BUF (top seed), BUF wins 4-2
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 22),
                    "home_team": "BUF",
                    "away_team": "BOS",
                    "home_score": 4,
                    "away_score": 2,
                    "game_type": "P",
                },
                # G2 at BUF, BOS wins 3-2
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 24),
                    "home_team": "BUF",
                    "away_team": "BOS",
                    "home_score": 2,
                    "away_score": 3,
                    "game_type": "P",
                },
                # G3 at BOS, BUF wins 5-1
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 26),
                    "home_team": "BOS",
                    "away_team": "BUF",
                    "home_score": 1,
                    "away_score": 5,
                    "game_type": "P",
                },
                # G4 at BOS, BOS wins 3-2
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 28),
                    "home_team": "BOS",
                    "away_team": "BUF",
                    "home_score": 3,
                    "away_score": 2,
                    "game_type": "P",
                },
            ]
        )

    def test_game_5_after_2_2(self, extractor: SeriesStateFeatureExtractor) -> None:
        """Game 5 at BUF after 2-2 split."""
        game = {
            "home_team": "BUF",
            "away_team": "BOS",
            "season": 2026,
            "game_date": date(2026, 4, 30),
            "game_type": "P",
        }
        f = extractor.extract(game, self._series_2_2())
        assert f["is_playoff_game"] == 1.0
        assert f["game_in_series"] == 5.0
        assert f["series_wins_home"] == 2.0  # BUF won 2 (G1, G3)
        assert f["series_wins_away"] == 2.0  # BOS won 2 (G2, G4)
        assert f["series_lead_home"] == 0.0
        assert f["home_facing_elimination"] == 0.0
        assert f["away_facing_elimination"] == 0.0
        # G4 at BOS, score 3-2 BOS wins. Current home is BUF (BUF lost G4 by 1).
        # Margin from BUF perspective: BUF was away in G4, scored 2, allowed 3,
        # so margin = 2 - 3 = -1.
        assert f["prior_game_margin_home"] == -1.0

    def test_game_6_facing_elimination(self, extractor: SeriesStateFeatureExtractor) -> None:
        """Trailing team facing elimination."""
        # Build a 3-2 series state: BUF leads 3-2 (won G1, G3, G5; lost G2, G4)
        df = _make_games_df(
            [
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 22),
                    "home_team": "BUF",
                    "away_team": "BOS",
                    "home_score": 4,
                    "away_score": 2,
                    "game_type": "P",
                },
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 24),
                    "home_team": "BUF",
                    "away_team": "BOS",
                    "home_score": 2,
                    "away_score": 3,
                    "game_type": "P",
                },
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 26),
                    "home_team": "BOS",
                    "away_team": "BUF",
                    "home_score": 1,
                    "away_score": 5,
                    "game_type": "P",
                },
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 28),
                    "home_team": "BOS",
                    "away_team": "BUF",
                    "home_score": 3,
                    "away_score": 2,
                    "game_type": "P",
                },
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 30),
                    "home_team": "BUF",
                    "away_team": "BOS",
                    "home_score": 4,
                    "away_score": 1,
                    "game_type": "P",
                },
            ]
        )
        # G6 at BOS (lower seed hosts G6), BOS facing elimination at home.
        game = {
            "home_team": "BOS",
            "away_team": "BUF",
            "season": 2026,
            "game_date": date(2026, 5, 1),
            "game_type": "P",
        }
        f = extractor.extract(game, df)
        assert f["is_playoff_game"] == 1.0
        assert f["game_in_series"] == 6.0
        assert f["series_wins_home"] == 2.0  # BOS has 2 wins
        assert f["series_wins_away"] == 3.0  # BUF has 3 wins
        assert f["series_lead_home"] == -1.0
        assert f["home_facing_elimination"] == 1.0  # BOS trailing 2-3
        assert f["away_facing_elimination"] == 0.0
        # G5 was at BUF, BUF won 4-1. Current home is BOS (BOS was away,
        # scored 1, allowed 4, margin from BOS perspective = 1 - 4 = -3).
        assert f["prior_game_margin_home"] == -3.0


# ---------------------------------------------------------------------------
# Playoff detection edge cases
# ---------------------------------------------------------------------------


class TestPlayoffDetection:
    def test_april_with_prior_playoff_game_inferred(
        self, extractor: SeriesStateFeatureExtractor
    ) -> None:
        """April game following a P-typed game between same teams = playoff."""
        df = _make_games_df(
            [
                {
                    "season": 2026,
                    "game_date": date(2026, 4, 22),
                    "home_team": "BUF",
                    "away_team": "BOS",
                    "home_score": 4,
                    "away_score": 2,
                    "game_type": "P",
                }
            ]
        )
        game = {
            "home_team": "BOS",  # home/away flips between games
            "away_team": "BUF",
            "season": 2026,
            "game_date": date(2026, 4, 24),
            # Note: no explicit game_type — should infer from prior P game
        }
        f = extractor.extract(game, df)
        assert f["is_playoff_game"] == 1.0
        assert f["game_in_series"] == 2.0

    def test_april_with_no_prior_returns_regular_season(
        self, extractor: SeriesStateFeatureExtractor
    ) -> None:
        """Mid-April without explicit game_type or prior playoff game → regular."""
        game = {
            "home_team": "BUF",
            "away_team": "BOS",
            "season": 2026,
            "game_date": date(2026, 4, 10),  # late regular season
        }
        f = extractor.extract(game, _make_games_df([]))
        assert f["is_playoff_game"] == 0.0


# ---------------------------------------------------------------------------
# Defensive cases
# ---------------------------------------------------------------------------


class TestDefensive:
    def test_missing_teams(self, extractor: SeriesStateFeatureExtractor) -> None:
        game = {"home_team": "", "away_team": "", "game_date": date(2026, 5, 2)}
        f = extractor.extract(game, None)
        # Without teams we can't infer playoff state at all
        assert f["is_playoff_game"] == 0.0

    def test_invalid_game_date(self, extractor: SeriesStateFeatureExtractor) -> None:
        game = {"home_team": "CAR", "away_team": "PHI", "game_date": "not-a-date"}
        f = extractor.extract(game, None)
        assert f["is_playoff_game"] == 0.0
        assert math.isnan(f["game_in_series"])

    def test_string_game_date_parsed(self, extractor: SeriesStateFeatureExtractor) -> None:
        game = {
            "home_team": "CAR",
            "away_team": "PHI",
            "season": 2026,
            "game_date": "2026-05-02",
            "game_type": "P",
        }
        f = extractor.extract(game, _make_games_df([]))
        assert f["is_playoff_game"] == 1.0
        assert f["game_in_series"] == 1.0

    def test_other_season_games_ignored(self, extractor: SeriesStateFeatureExtractor) -> None:
        """Prior playoff games from a different season don't bleed into the count."""
        df = _make_games_df(
            [
                {
                    "season": 2025,  # last season's playoffs
                    "game_date": date(2025, 4, 22),
                    "home_team": "BUF",
                    "away_team": "BOS",
                    "home_score": 4,
                    "away_score": 2,
                    "game_type": "P",
                }
            ]
        )
        game = {
            "home_team": "BUF",
            "away_team": "BOS",
            "season": 2026,  # this season
            "game_date": date(2026, 5, 2),
            "game_type": "P",
        }
        f = extractor.extract(game, df)
        assert f["game_in_series"] == 1.0  # last season's games don't count
        assert f["series_wins_home"] == 0.0


# ---------------------------------------------------------------------------
# Feature schema
# ---------------------------------------------------------------------------


def test_feature_names_stable(extractor: SeriesStateFeatureExtractor) -> None:
    names = extractor._feature_names()
    assert "is_playoff_game" in names
    assert "game_in_series" in names
    assert "series_wins_home" in names
    assert "series_wins_away" in names
    assert "series_lead_home" in names
    assert "home_facing_elimination" in names
    assert "away_facing_elimination" in names
    assert "prior_game_margin_home" in names
    assert len(names) == 8


def test_extractor_returns_all_feature_names(
    extractor: SeriesStateFeatureExtractor,
) -> None:
    """Every feature in _feature_names() must be present in extract() output."""
    game = {
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2026,
        "game_date": date(2026, 1, 15),
        "game_type": "R",
    }
    f = extractor.extract(game, None)
    for name in extractor._feature_names():
        assert name in f, f"missing feature: {name}"
