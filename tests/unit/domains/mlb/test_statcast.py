"""Unit tests for StatcastFetcher.

pybaseball is mocked throughout — no network calls are made.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from sibyl.domains.mlb.data.statcast import (
    StatcastFetcher,
    _import_pybaseball,
)

# ---------------------------------------------------------------------------
# _import_pybaseball helper
# ---------------------------------------------------------------------------


class TestImportPybaseball:
    def test_raises_import_error_when_missing(self) -> None:
        with patch.dict("sys.modules", {"pybaseball": None}):
            with pytest.raises(ImportError, match="pybaseball is required"):
                _import_pybaseball()

    def test_returns_module_when_present(self) -> None:
        mock_pb = MagicMock()
        with patch.dict("sys.modules", {"pybaseball": mock_pb}):
            result = _import_pybaseball()
        assert result is mock_pb


# ---------------------------------------------------------------------------
# StatcastFetcher.fetch_batting_advanced
# ---------------------------------------------------------------------------


class TestFetchBattingAdvanced:
    def test_returns_dataframe(self) -> None:
        mock_pb = MagicMock()
        expected_df = pd.DataFrame(
            {
                "Name": ["Aaron Judge", "Shohei Ohtani"],
                "HR": [54, 44],
                "AVG": [0.322, 0.310],
            }
        )
        mock_pb.batting_stats.return_value = expected_df

        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", return_value=mock_pb):
            with patch("sibyl.domains.mlb.data.statcast._rate_limit"):
                fetcher = StatcastFetcher()
                result = fetcher.fetch_batting_advanced(2025)

        assert isinstance(result, pd.DataFrame)
        assert list(result.columns) == ["Name", "HR", "AVG"]
        mock_pb.batting_stats.assert_called_once_with(2025, qual=50)

    def test_custom_qual_passed_through(self) -> None:
        mock_pb = MagicMock()
        mock_pb.batting_stats.return_value = pd.DataFrame()

        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", return_value=mock_pb):
            with patch("sibyl.domains.mlb.data.statcast._rate_limit"):
                fetcher = StatcastFetcher()
                fetcher.fetch_batting_advanced(2024, qual=100)

        mock_pb.batting_stats.assert_called_once_with(2024, qual=100)

    def test_missing_pybaseball_raises(self) -> None:
        with patch(
            "sibyl.domains.mlb.data.statcast._import_pybaseball",
            side_effect=ImportError("pybaseball is required for Statcast data."),
        ):
            fetcher = StatcastFetcher()
            with pytest.raises(ImportError, match="pybaseball is required"):
                fetcher.fetch_batting_advanced(2025)


# ---------------------------------------------------------------------------
# StatcastFetcher.fetch_pitching_advanced
# ---------------------------------------------------------------------------


class TestFetchPitchingAdvanced:
    def test_returns_dataframe(self) -> None:
        mock_pb = MagicMock()
        expected_df = pd.DataFrame(
            {
                "Name": ["Gerrit Cole", "Spencer Strider"],
                "ERA": [2.63, 3.01],
                "IP": [200.1, 180.3],
            }
        )
        mock_pb.pitching_stats.return_value = expected_df

        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", return_value=mock_pb):
            with patch("sibyl.domains.mlb.data.statcast._rate_limit"):
                fetcher = StatcastFetcher()
                result = fetcher.fetch_pitching_advanced(2025)

        assert isinstance(result, pd.DataFrame)
        assert "ERA" in result.columns
        mock_pb.pitching_stats.assert_called_once_with(2025, qual=20)

    def test_custom_qual_passed_through(self) -> None:
        mock_pb = MagicMock()
        mock_pb.pitching_stats.return_value = pd.DataFrame()

        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", return_value=mock_pb):
            with patch("sibyl.domains.mlb.data.statcast._rate_limit"):
                fetcher = StatcastFetcher()
                fetcher.fetch_pitching_advanced(2024, qual=50)

        mock_pb.pitching_stats.assert_called_once_with(2024, qual=50)

    def test_missing_pybaseball_raises(self) -> None:
        with patch(
            "sibyl.domains.mlb.data.statcast._import_pybaseball",
            side_effect=ImportError("pybaseball is required for Statcast data."),
        ):
            fetcher = StatcastFetcher()
            with pytest.raises(ImportError, match="pybaseball is required"):
                fetcher.fetch_pitching_advanced(2025)


# ---------------------------------------------------------------------------
# StatcastFetcher.fetch_statcast_batter
# ---------------------------------------------------------------------------


class TestFetchStatcastBatter:
    def test_returns_dataframe(self) -> None:
        mock_pb = MagicMock()
        expected_df = pd.DataFrame(
            {
                "player_name": ["Aaron Judge"] * 3,
                "launch_speed": [105.2, 99.4, 112.1],
                "launch_angle": [28, 12, 35],
            }
        )
        mock_pb.statcast_batter.return_value = expected_df

        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", return_value=mock_pb):
            with patch("sibyl.domains.mlb.data.statcast._rate_limit"):
                fetcher = StatcastFetcher()
                result = fetcher.fetch_statcast_batter(592450, 2025)

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 3
        mock_pb.statcast_batter.assert_called_once_with(
            "2025-03-01", "2025-11-30", player_id=592450
        )

    def test_date_range_matches_season(self) -> None:
        mock_pb = MagicMock()
        mock_pb.statcast_batter.return_value = pd.DataFrame()

        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", return_value=mock_pb):
            with patch("sibyl.domains.mlb.data.statcast._rate_limit"):
                fetcher = StatcastFetcher()
                fetcher.fetch_statcast_batter(592450, 2024)

        call_args = mock_pb.statcast_batter.call_args
        assert call_args.args[0] == "2024-03-01"
        assert call_args.args[1] == "2024-11-30"
        assert call_args.kwargs["player_id"] == 592450


# ---------------------------------------------------------------------------
# StatcastFetcher.fetch_statcast_pitcher
# ---------------------------------------------------------------------------


class TestFetchStatcastPitcher:
    def test_returns_dataframe(self) -> None:
        mock_pb = MagicMock()
        expected_df = pd.DataFrame(
            {
                "player_name": ["Gerrit Cole"] * 2,
                "release_speed": [97.1, 96.8],
            }
        )
        mock_pb.statcast_pitcher.return_value = expected_df

        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", return_value=mock_pb):
            with patch("sibyl.domains.mlb.data.statcast._rate_limit"):
                fetcher = StatcastFetcher()
                result = fetcher.fetch_statcast_pitcher(543037, 2025)

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 2
        mock_pb.statcast_pitcher.assert_called_once_with(
            "2025-03-01", "2025-11-30", player_id=543037
        )

    def test_date_range_uses_correct_season(self) -> None:
        mock_pb = MagicMock()
        mock_pb.statcast_pitcher.return_value = pd.DataFrame()

        with patch("sibyl.domains.mlb.data.statcast._import_pybaseball", return_value=mock_pb):
            with patch("sibyl.domains.mlb.data.statcast._rate_limit"):
                fetcher = StatcastFetcher()
                fetcher.fetch_statcast_pitcher(543037, 2023)

        call_args = mock_pb.statcast_pitcher.call_args
        assert call_args.args[0] == "2023-03-01"
        assert call_args.args[1] == "2023-11-30"

    def test_missing_pybaseball_raises(self) -> None:
        with patch(
            "sibyl.domains.mlb.data.statcast._import_pybaseball",
            side_effect=ImportError("pybaseball is required for Statcast data."),
        ):
            fetcher = StatcastFetcher()
            with pytest.raises(ImportError, match="pybaseball is required"):
                fetcher.fetch_statcast_pitcher(543037, 2025)
