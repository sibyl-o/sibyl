"""Tests for the v5 situational extractor (implemented 2026-07-10).

The May-2026 stub pinned a 7-name contract; the implementation adjusted it
after two build-time discoveries (see the module docstring): primetime/bye
flags already exist in v4's situational extractor (dropped — no duplicate
features), and weather_extreme has no serving-safe source (stays NaN until
the forecast port; venue statics is_outdoor/is_turf ship instead).
"""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features import situational_v5 as sv5
from sibyl.domains.nfl.features.situational_v5 import (
    SITUATIONAL_V5_FEATURES,
    SituationalV5FeatureExtractor,
)


@pytest.fixture
def mock_db() -> MagicMock:
    return MagicMock()


@pytest.fixture
def extractor(mock_db: MagicMock) -> SituationalV5FeatureExtractor:
    return SituationalV5FeatureExtractor(mock_db)


def _wire(mock_db: MagicMock, venue=("outdoors", "grass"), records=((8, 16), (8, 16))) -> None:
    """fetch_one: 1st call = venue row; 2nd/3rd = home/away record rows."""
    mock_db.fetch_one.side_effect = [venue, *records]


class TestContract:
    def test_exact_feature_keys(self, extractor, mock_db) -> None:
        _wire(mock_db)
        f = extractor.extract("KC", "BUF", 2025, 10)
        assert set(f) == set(SITUATIONAL_V5_FEATURES)
        assert extractor.feature_names() == list(SITUATIONAL_V5_FEATURES)

    def test_week_in_season_passthrough(self, extractor, mock_db) -> None:
        _wire(mock_db)
        assert extractor.extract("KC", "BUF", 2025, 14)["week_in_season"] == 14.0


class TestDivisional:
    def test_same_division(self, extractor, mock_db) -> None:
        _wire(mock_db)
        assert extractor.extract("KC", "LV", 2025, 10)["is_divisional"] == 1.0

    def test_cross_division(self, extractor, mock_db) -> None:
        _wire(mock_db)
        assert extractor.extract("KC", "BUF", 2025, 10)["is_divisional"] == 0.0

    def test_historical_team_codes_resolve(self, extractor, mock_db) -> None:
        # OAK (pre-LV) and SD (pre-LAC) are both AFC West.
        _wire(mock_db)
        assert extractor.extract("OAK", "SD", 2016, 10)["is_divisional"] == 1.0

    def test_unknown_team_is_nan(self, extractor, mock_db) -> None:
        _wire(mock_db)
        assert math.isnan(extractor.extract("XX", "BUF", 2025, 10)["is_divisional"])


class TestVenue:
    def test_outdoor_grass(self, extractor, mock_db) -> None:
        _wire(mock_db, venue=("outdoors", "grass"))
        f = extractor.extract("GB", "CHI", 2025, 10)
        assert f["is_outdoor"] == 1.0
        assert f["is_turf"] == 0.0

    def test_dome_turf(self, extractor, mock_db) -> None:
        _wire(mock_db, venue=("dome", "fieldturf"))
        f = extractor.extract("MIN", "DET", 2025, 10)
        assert f["is_outdoor"] == 0.0
        assert f["is_turf"] == 1.0

    def test_retractable_open_is_not_outdoor(self, extractor, mock_db) -> None:
        # 'open' is the retractable game-day decision — realized at training,
        # unknown at serving (the #1248 skew class). Retractable venues are
        # NOT outdoor regardless of the realized roof state (panel catch).
        _wire(mock_db, venue=("open", "grass"))
        assert extractor.extract("ATL", "NO", 2025, 10)["is_outdoor"] == 0.0
        _wire(mock_db, venue=("closed", "grass"))
        assert extractor.extract("ATL", "NO", 2025, 11)["is_outdoor"] == 0.0

    def test_missing_venue_row_is_nan(self, extractor, mock_db) -> None:
        mock_db.fetch_one.side_effect = [None, (8, 16), (8, 16)]
        f = extractor.extract("KC", "BUF", 2025, 10)
        assert math.isnan(f["is_outdoor"])
        assert math.isnan(f["is_turf"])

    def test_null_columns_are_nan(self, extractor, mock_db) -> None:
        _wire(mock_db, venue=(None, None))
        f = extractor.extract("KC", "BUF", 2025, 10)
        assert math.isnan(f["is_outdoor"])
        assert math.isnan(f["is_turf"])


class TestPlayoffProxy:
    def test_late_season_bubble_teams_max_score(self, extractor, mock_db) -> None:
        # Week 18, both teams .500 (bubble = 1) → (18/18)^2 × 1 = 1.0.
        _wire(mock_db, records=((8, 16), (8, 16)))
        assert extractor.extract("KC", "BUF", 2025, 18)["playoff_implication_score"] == 1.0

    def test_decided_teams_score_zero(self, extractor, mock_db) -> None:
        # 14-2 (.875) and 2-14 (.125): both > 0.3 from .500 → bubbles 0.
        _wire(mock_db, records=((14, 16), (2, 16)))
        assert extractor.extract("KC", "BUF", 2025, 18)["playoff_implication_score"] == 0.0

    def test_early_season_is_near_zero(self, extractor, mock_db) -> None:
        # Week 1, no completed games: .500 prior but (1/18)^2 ≈ 0.003.
        _wire(mock_db, records=((0, 0), (0, 0)))
        score = extractor.extract("KC", "BUF", 2025, 1)["playoff_implication_score"]
        assert 0.0 < score < 0.01

    def test_record_query_is_strictly_before_week(self) -> None:
        # PIT guard: the current week's own result can never count.
        assert "week < %s" in sv5._TEAM_RECORD_QUERY


class TestHonesty:
    def test_weather_extreme_is_nan_until_forecast_port(self, extractor, mock_db) -> None:
        # plays.temp/wind are IN-GAME observations — training on them while
        # serving NaN would recreate the #1248 train/serve-skew class.
        _wire(mock_db)
        assert math.isnan(extractor.extract("GB", "CHI", 2025, 15)["weather_extreme"])

    def test_db_failure_degrades_to_nan_not_raise(self, extractor, mock_db) -> None:
        mock_db.fetch_one.side_effect = RuntimeError("db down")
        f = extractor.extract("KC", "BUF", 2025, 10)
        assert f["week_in_season"] == 10.0  # db-free features still real
        assert f["is_divisional"] == 0.0
        assert math.isnan(f["is_outdoor"])
        assert math.isnan(f["playoff_implication_score"])
