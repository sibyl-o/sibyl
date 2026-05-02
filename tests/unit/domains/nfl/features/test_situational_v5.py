"""Tests for the v5 situational extractor stub.

These tests pin the contract for the August retrain — feature names,
return shape, NaN behaviour. When the August implementation lands,
these tests are extended (not rewritten) with real value assertions
once the bodies are filled in.
"""

from __future__ import annotations

import math
from datetime import date

from sibyl.domains.nfl.features.situational_v5 import (
    _PLANNED_FEATURE_NAMES,
    SituationalV5FeatureExtractor,
)


class TestStubContract:
    def test_feature_names_finalized(self) -> None:
        ext = SituationalV5FeatureExtractor()
        assert ext.feature_names() == list(_PLANNED_FEATURE_NAMES)
        assert len(ext.feature_names()) == 7

    def test_extract_returns_all_planned_keys(self) -> None:
        ext = SituationalV5FeatureExtractor()
        game = {
            "home_team": "BUF",
            "away_team": "MIA",
            "season": 2026,
            "game_date": date(2026, 9, 8),
            "week": 1,
        }
        f = ext.extract(game)
        for name in _PLANNED_FEATURE_NAMES:
            assert name in f

    def test_stub_returns_nan_for_all(self) -> None:
        """Until August retrain, every feature should be NaN."""
        ext = SituationalV5FeatureExtractor()
        f = ext.extract({"home_team": "BUF", "away_team": "MIA"})
        for name, val in f.items():
            assert isinstance(val, float)
            assert math.isnan(val), f"{name} should be NaN in stub but was {val}"

    def test_extract_accepts_optional_args(self) -> None:
        """Signature must be stable — optional games_df/injury_df/weather."""
        ext = SituationalV5FeatureExtractor()
        # Pass all optional args; must not crash
        f = ext.extract(
            {"home_team": "BUF", "away_team": "MIA", "week": 8},
            games_df=None,
            injury_df=None,
            weather={"temp_f": 18.0, "wind_mph": 12.0, "precip": 0.0},
        )
        assert len(f) == 7
