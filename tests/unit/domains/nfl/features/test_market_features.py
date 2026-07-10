"""Tests for opening-line market feature extraction (NFL v5 leakage fix).

Contract under test: the extractor reads OPENING lines only (the previous
version read the same game's CLOSING lines — target-adjacent leakage on v4's
top features and total live starvation, since pre-close prediction found no
closing rows and defaulted everything). Missing data is NaN, never a
fabricated 0.0 ("pick'em" is a statement, not an absence).
"""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features import market_features as mf
from sibyl.domains.nfl.features.market_features import (
    OPENING_MARKET_FEATURES,
    MarketFeatureExtractor,
)


@pytest.fixture
def mock_db() -> MagicMock:
    return MagicMock()


@pytest.fixture
def extractor(mock_db: MagicMock) -> MarketFeatureExtractor:
    return MarketFeatureExtractor(mock_db)


def _game_then_lines(mock_db: MagicMock, lines_row) -> None:
    """First fetch_one → game_id row; second → the opening-lines aggregate."""
    mock_db.fetch_one.side_effect = [("2025_10_BUF_KC",), lines_row]


class TestOpeningOnlyExtraction:
    def test_extract_returns_exactly_the_opening_feature_keys(
        self, extractor: MarketFeatureExtractor, mock_db: MagicMock
    ) -> None:
        _game_then_lines(mock_db, (-2.5, 0.4, 47.5, 0.8, 5))
        features = extractor.extract(home_team="KC", away_team="BUF", season=2025, week=10)
        assert set(features) == set(OPENING_MARKET_FEATURES)

    def test_happy_path_values(self, extractor: MarketFeatureExtractor, mock_db: MagicMock) -> None:
        _game_then_lines(mock_db, (-2.5, 0.4, 47.5, 0.8, 5))
        f = extractor.extract(home_team="KC", away_team="BUF", season=2025, week=10)
        assert f["opening_consensus"] == -2.5
        assert f["opening_spread_dispersion"] == 0.4
        assert f["opening_total_consensus"] == 47.5
        assert f["opening_total_dispersion"] == 0.8
        assert f["opening_books_count"] == 5.0

    def test_single_book_stddev_null_is_nan_not_zero_agreement(
        self, extractor: MarketFeatureExtractor, mock_db: MagicMock
    ) -> None:
        # One book: consensus real, STDDEV NULL → dispersion NaN (unknown
        # disagreement), never 0.0 (which would assert perfect agreement).
        _game_then_lines(mock_db, (-3.0, None, 44.0, None, 1))
        f = extractor.extract(home_team="KC", away_team="BUF", season=2025, week=10)
        assert f["opening_consensus"] == -3.0
        assert math.isnan(f["opening_spread_dispersion"])
        assert math.isnan(f["opening_total_dispersion"])
        assert f["opening_books_count"] == 1.0

    def test_missing_game_defaults_all_nan(
        self, extractor: MarketFeatureExtractor, mock_db: MagicMock
    ) -> None:
        mock_db.fetch_one.return_value = None
        f = extractor.extract(home_team="KC", away_team="BUF", season=2025, week=10)
        assert set(f) == set(OPENING_MARKET_FEATURES)
        assert all(math.isnan(v) for v in f.values())

    def test_missing_opening_lines_defaults_all_nan(
        self, extractor: MarketFeatureExtractor, mock_db: MagicMock
    ) -> None:
        # Game exists, zero opening rows → aggregate row has NULL consensus.
        _game_then_lines(mock_db, (None, None, None, None, 0))
        f = extractor.extract(home_team="KC", away_team="BUF", season=2025, week=10)
        assert all(math.isnan(v) for v in f.values())

    def test_totals_only_books_keep_the_total_consensus(
        self, extractor: MarketFeatureExtractor, mock_db: MagicMock
    ) -> None:
        # Books posting a total but no spread: the spread side is honest NaN,
        # the totals side stays REAL — one absent market must never discard
        # the other (panel: the old row-level spread filter biased totals).
        _game_then_lines(mock_db, (None, None, 44.5, 0.5, 3))
        f = extractor.extract(home_team="KC", away_team="BUF", season=2025, week=10)
        assert math.isnan(f["opening_consensus"])
        assert f["opening_total_consensus"] == 44.5
        assert f["opening_books_count"] == 3.0

    def test_defaults_are_never_zero(self, extractor: MarketFeatureExtractor) -> None:
        # 0.0 spread = "pick'em", a market statement the data never made.
        f = extractor._get_default_features()
        assert all(math.isnan(v) for v in f.values())
        assert not any(v == 0.0 for v in f.values())


class TestLeakageAudit:
    """Structural guards: closing-line data can never creep back in."""

    def test_query_touches_opening_rows_only(self) -> None:
        q = mf._OPENING_LINES_QUERY.lower()
        assert "market_type = 'opening'" in q
        assert "closing" not in q
        assert "close" not in q
        assert "join" not in q  # the leak rode in on an open×close JOIN

    def test_module_source_has_no_closing_line_query(self) -> None:
        # The docstring may narrate the removed defect; SQL may not. Pin the
        # only query constant in the module.
        import inspect

        source = inspect.getsource(mf)
        assert "market_type = 'closing'" not in source

    def test_runtime_executed_sql_is_opening_only(
        self, extractor: MarketFeatureExtractor, mock_db: MagicMock
    ) -> None:
        # Panel: string checks on the module CONSTANT are bypassable if
        # extract() stops using it. Assert the SQL actually EXECUTED — the
        # second fetch_one call's query string — is opening-only.
        _game_then_lines(mock_db, (-2.5, 0.4, 47.5, 0.8, 5))
        extractor.extract(home_team="KC", away_team="BUF", season=2025, week=10)
        executed = mock_db.fetch_one.call_args_list[1].args[0].lower()
        assert "market_type = 'opening'" in executed
        assert "closing" not in executed
        assert "join" not in executed

    def test_no_closing_derived_feature_names_emitted(
        self, extractor: MarketFeatureExtractor, mock_db: MagicMock
    ) -> None:
        _game_then_lines(mock_db, (-2.5, 0.4, 47.5, 0.8, 5))
        f = extractor.extract(home_team="KC", away_team="BUF", season=2025, week=10)
        removed = {
            "spread_movement",
            "total_movement",
            "spread_movement_pct",
            "movement_direction",
            "sharp_indicator",
            "reverse_line_move",
            "consensus_spread",
            "spread_dispersion",
            "total_dispersion",
            "closing_vs_opening_consensus",
            "books_count",
        }
        assert not removed & set(f)
