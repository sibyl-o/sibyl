"""Tests for wiring the (previously orphaned) NHL xG extractor into the orchestrator."""

from __future__ import annotations

from datetime import date

import pandas as pd

from sibyl.domains.nhl.features.extractor import NHLFeatureExtractor, _coerce_date


def _games_df() -> pd.DataFrame:
    """A short head-to-head history for TOR/MTL with shots + scores."""
    rows = []
    for i in range(12):
        home, away = ("TOR", "MTL") if i % 2 == 0 else ("MTL", "TOR")
        rows.append(
            {
                "game_date": date(2026, 1, 1 + i),
                "home_team": home,
                "away_team": away,
                "home_score": 3 + (i % 3),
                "away_score": 2 + (i % 2),
                "home_shots": 30 + i,
                "away_shots": 28 + (i % 4),
            }
        )
    return pd.DataFrame(rows)


def _target_game() -> dict:
    return {
        "home_team": "TOR",
        "away_team": "MTL",
        "game_date": date(2026, 2, 1),  # after all history
        "season": 2026,
    }


def test_xgoals_features_present_and_prefixed() -> None:
    extractor = NHLFeatureExtractor()
    feats = extractor.extract(_target_game(), games_df=_games_df())

    xg_names = extractor._xgoals._feature_names()
    for name in xg_names:
        assert f"home_{name}" in feats, f"missing home_{name}"
        assert f"away_{name}" in feats, f"missing away_{name}"

    # With a real head-to-head history, at least one xG differential is computed.
    assert any(feats.get(f"home_{n}") is not None for n in xg_names), (
        "expected at least one non-None xG feature with history present"
    )


def test_xgoals_names_registered_and_supplementary() -> None:
    extractor = NHLFeatureExtractor()
    names = set(extractor.feature_names())
    core = set(extractor.core_feature_names())
    for name in extractor._xgoals._feature_names():
        for side in ("home", "away"):
            key = f"{side}_{name}"
            assert key in names  # part of the canonical feature set
            assert key not in core  # but supplementary (NaN until retrain / older games)


def test_no_games_df_emits_no_xgoals() -> None:
    extractor = NHLFeatureExtractor()
    # extract() with no games_df must not crash and must contribute no xG keys.
    feats = extractor.extract(_target_game(), games_df=None)
    xg_keys = {f"{s}_{n}" for s in ("home", "away") for n in extractor._xgoals._feature_names()}
    assert not (set(feats) & xg_keys)
    # And the merge helper itself returns empty for a None games_df.
    assert extractor._xgoals_merge(_target_game(), None) == {}


def test_missing_game_date_does_not_leak() -> None:
    extractor = NHLFeatureExtractor()
    game = {"home_team": "TOR", "away_team": "MTL"}  # no game_date → no PIT anchor
    assert extractor._xgoals_merge(game, _games_df()) == {}


def test_coerce_date() -> None:
    import datetime as _dt

    assert _coerce_date(date(2026, 1, 5)) == date(2026, 1, 5)
    assert _coerce_date(_dt.datetime(2026, 1, 5, 12, 0)) == date(2026, 1, 5)
    assert _coerce_date("2026-01-05") == date(2026, 1, 5)
    assert _coerce_date(pd.Timestamp("2026-01-05")) == date(2026, 1, 5)
    assert _coerce_date(None) is None
    assert _coerce_date("not-a-date") is None
