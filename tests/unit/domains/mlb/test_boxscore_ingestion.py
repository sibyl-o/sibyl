"""Unit tests for MLBIngestion boxscore ingestion.

Tests for ``_parse_boxscore_response``, ``_ingest_boxscores``, and
the ``include_boxscores`` flag on ``ingest_season``.

All tests use mocked MLBDatabase, httpx, and time.sleep -- no real DB,
HTTP, or rate-limiting occurs.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import MagicMock, call, patch

import pandas as pd
import pytest

from sibyl.domains.mlb.data.ingestion import MLBIngestion
from sibyl.domains.mlb.db import MLBDatabase


# ---------------------------------------------------------------------------
# Helpers / sample boxscore API data
# ---------------------------------------------------------------------------


def _make_mock_db() -> MagicMock:
    """Return a MagicMock that quacks like MLBDatabase."""
    return MagicMock(spec=MLBDatabase)


def _make_mock_fetcher() -> MagicMock:
    """Return a MagicMock with all MLBFetcher methods stubbed to empty lists."""
    fetcher = MagicMock()
    fetcher.fetch_schedule.return_value = []
    fetcher.fetch_standings.return_value = []
    fetcher.fetch_roster.return_value = []
    return fetcher


def _sample_boxscore_response(
    *,
    home_team_id: int = 147,  # NYY
    away_team_id: int = 111,  # BOS
    home_pitcher_id: int = 592789,
    away_pitcher_id: int = 605400,
    home_batter_id: int = 660271,
    away_batter_id: int = 665742,
) -> dict[str, Any]:
    """Build a realistic boxscore API response dict.

    Contains one pitcher and one batter per side (home / away), with
    the pitchers list indicating the starter.
    """
    return {
        "teams": {
            "home": {
                "team": {"id": home_team_id},
                "pitchers": [home_pitcher_id],
                "players": {
                    f"ID{home_pitcher_id}": {
                        "person": {"id": home_pitcher_id},
                        "stats": {
                            "pitching": {
                                "inningsPitched": "6.0",
                                "hits": 5,
                                "runs": 2,
                                "earnedRuns": 2,
                                "baseOnBalls": 1,
                                "strikeOuts": 8,
                                "homeRuns": 1,
                                "pitchesThrown": 95,
                            },
                        },
                    },
                    f"ID{home_batter_id}": {
                        "person": {"id": home_batter_id},
                        "stats": {
                            "batting": {
                                "atBats": 4,
                                "hits": 2,
                                "homeRuns": 1,
                                "rbi": 3,
                                "baseOnBalls": 1,
                                "strikeOuts": 0,
                                "hitByPitch": 0,
                                "sacFlies": 0,
                                "sacBunts": 0,
                            },
                        },
                    },
                },
            },
            "away": {
                "team": {"id": away_team_id},
                "pitchers": [away_pitcher_id],
                "players": {
                    f"ID{away_pitcher_id}": {
                        "person": {"id": away_pitcher_id},
                        "stats": {
                            "pitching": {
                                "inningsPitched": "5.2",
                                "hits": 7,
                                "runs": 4,
                                "earnedRuns": 3,
                                "baseOnBalls": 3,
                                "strikeOuts": 6,
                                "homeRuns": 2,
                                "pitchesThrown": 88,
                            },
                        },
                    },
                    f"ID{away_batter_id}": {
                        "person": {"id": away_batter_id},
                        "stats": {
                            "batting": {
                                "atBats": 3,
                                "hits": 1,
                                "homeRuns": 0,
                                "rbi": 1,
                                "baseOnBalls": 1,
                                "strikeOuts": 1,
                                "hitByPitch": 1,
                                "sacFlies": 0,
                                "sacBunts": 0,
                            },
                        },
                    },
                },
            },
        }
    }


def _games_dataframe(n: int = 3, season: int = 2025) -> pd.DataFrame:
    """Return a small DataFrame mimicking the DB query in _ingest_boxscores."""
    from datetime import timedelta

    base = date(season, 4, 1)
    return pd.DataFrame(
        {
            "game_id": [700000 + i for i in range(n)],
            "game_date": [base + timedelta(days=i) for i in range(n)],
        }
    )


# ---------------------------------------------------------------------------
# _parse_boxscore_response — pitching extraction
# ---------------------------------------------------------------------------


class TestParseBoxscorePitching:
    def test_extracts_pitching_rows(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()

        pitching, _ = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        assert len(pitching) == 2  # one home pitcher + one away pitcher

    def test_ip_parsed_correctly(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()

        pitching, _ = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        home_pitcher = [r for r in pitching if r["is_home"]][0]
        assert home_pitcher["ip"] == 6.0

        away_pitcher = [r for r in pitching if not r["is_home"]][0]
        assert away_pitcher["ip"] == 5.2

    def test_first_pitcher_is_starter(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()

        pitching, _ = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        for row in pitching:
            assert row["is_starter"] is True  # both are sole pitchers (first in list)

    def test_pitching_stat_fields_populated(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()

        pitching, _ = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        home_p = [r for r in pitching if r["is_home"]][0]
        assert home_p["hits"] == 5
        assert home_p["earned_runs"] == 2
        assert home_p["strikeouts"] == 8
        assert home_p["pitches_thrown"] == 95


# ---------------------------------------------------------------------------
# _parse_boxscore_response — batting extraction
# ---------------------------------------------------------------------------


class TestParseBoxscoreBatting:
    def test_extracts_batting_rows(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()

        _, batting = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        assert len(batting) == 2  # one home batter + one away batter

    def test_pa_computed_from_components(self) -> None:
        """PA = AB + BB + HBP + SF + SH."""
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()

        _, batting = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        home_batter = [r for r in batting if r["is_home"]][0]
        # AB=4, BB=1, HBP=0, SF=0, SH=0 → PA=5
        assert home_batter["plate_appearances"] == 5

        away_batter = [r for r in batting if not r["is_home"]][0]
        # AB=3, BB=1, HBP=1, SF=0, SH=0 → PA=5
        assert away_batter["plate_appearances"] == 5

    def test_batting_stat_fields_populated(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()

        _, batting = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        home_b = [r for r in batting if r["is_home"]][0]
        assert home_b["at_bats"] == 4
        assert home_b["hits"] == 2
        assert home_b["home_runs"] == 1
        assert home_b["rbi"] == 3


# ---------------------------------------------------------------------------
# _parse_boxscore_response — edge cases
# ---------------------------------------------------------------------------


class TestParseBoxscoreEdgeCases:
    def test_empty_boxscore_returns_empty_lists(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())

        pitching, batting = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), {}
        )

        assert pitching == []
        assert batting == []

    def test_missing_stats_section_skips_player(self) -> None:
        """A player with no 'stats' key should be silently skipped."""
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())

        data = {
            "teams": {
                "home": {
                    "team": {"id": 147},
                    "pitchers": [],
                    "players": {
                        "ID12345": {
                            "person": {"id": 12345},
                            # No "stats" key at all.
                        },
                    },
                },
                "away": {
                    "team": {"id": 111},
                    "pitchers": [],
                    "players": {},
                },
            }
        }

        pitching, batting = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        assert pitching == []
        assert batting == []

    def test_game_date_and_season_populated_in_rows(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()
        gd = date(2025, 7, 4)

        pitching, batting = ingestion._parse_boxscore_response(
            700099, 2025, gd, data
        )

        for row in pitching + batting:
            assert row["season"] == 2025
            assert row["game_date"] == gd
            assert row["game_id"] == 700099

    def test_team_identification_home_vs_away(self) -> None:
        db = _make_mock_db()
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())
        data = _sample_boxscore_response()

        pitching, batting = ingestion._parse_boxscore_response(
            700001, 2025, date(2025, 6, 10), data
        )

        home_teams = {r["team"] for r in pitching + batting if r["is_home"]}
        away_teams = {r["team"] for r in pitching + batting if not r["is_home"]}

        assert home_teams == {"NYY"}
        assert away_teams == {"BOS"}


# ---------------------------------------------------------------------------
# _ingest_boxscores — orchestration
# ---------------------------------------------------------------------------


class TestIngestBoxscores:
    def test_deletes_then_inserts_idempotent(self) -> None:
        """DELETE must be called before execute_many_dicts for both tables."""
        db = _make_mock_db()
        db.fetch_dataframe.return_value = _games_dataframe(n=1)
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())

        call_order: list[str] = []

        def track_execute(query, params=None):
            if "DELETE" in query.upper():
                call_order.append("delete")

        def track_insert(query, rows):
            call_order.append("insert")

        db.execute.side_effect = track_execute
        db.execute_many_dicts.side_effect = track_insert

        mock_resp = MagicMock()
        mock_resp.json.return_value = _sample_boxscore_response()
        mock_resp.raise_for_status.return_value = None

        with patch("sibyl.domains.mlb.data.ingestion.httpx.Client") as MockClient, \
             patch("sibyl.domains.mlb.data.ingestion.time.sleep"):
            MockClient.return_value.__enter__ = MagicMock(return_value=MockClient.return_value)
            MockClient.return_value.__exit__ = MagicMock(return_value=False)
            MockClient.return_value.get.return_value = mock_resp
            MockClient.return_value.close.return_value = None

            ingestion._ingest_boxscores(2025)

        # Two deletes (pitching + batting tables) before any inserts.
        assert call_order[:2] == ["delete", "delete"]
        assert "insert" in call_order

    @patch("sibyl.domains.mlb.data.ingestion.time.sleep")
    def test_rate_limiting_sleep_called(self, mock_sleep: MagicMock) -> None:
        db = _make_mock_db()
        db.fetch_dataframe.return_value = _games_dataframe(n=3)
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())

        mock_resp = MagicMock()
        mock_resp.json.return_value = _sample_boxscore_response()
        mock_resp.raise_for_status.return_value = None

        with patch("sibyl.domains.mlb.data.ingestion.httpx.Client") as MockClient:
            MockClient.return_value.get.return_value = mock_resp
            MockClient.return_value.close.return_value = None

            ingestion._ingest_boxscores(2025)

        # sleep(0.33) called once per game.
        assert mock_sleep.call_count == 3
        mock_sleep.assert_called_with(0.33)

    @patch("sibyl.domains.mlb.data.ingestion.time.sleep")
    def test_api_error_for_single_game_does_not_abort(self, mock_sleep: MagicMock) -> None:
        """A failed API call for one game should not stop the rest."""
        db = _make_mock_db()
        db.fetch_dataframe.return_value = _games_dataframe(n=3)
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())

        good_resp = MagicMock()
        good_resp.json.return_value = _sample_boxscore_response()
        good_resp.raise_for_status.return_value = None

        bad_resp = MagicMock()
        bad_resp.raise_for_status.side_effect = Exception("503 Server Error")

        with patch("sibyl.domains.mlb.data.ingestion.httpx.Client") as MockClient:
            # First call fails, second and third succeed.
            MockClient.return_value.get.side_effect = [bad_resp, good_resp, good_resp]
            MockClient.return_value.close.return_value = None

            total = ingestion._ingest_boxscores(2025)

        # 2 successful games, each producing 2 pitching + 2 batting = 4 rows.
        assert total == 8

    @patch("sibyl.domains.mlb.data.ingestion.time.sleep")
    def test_both_tables_populated(self, mock_sleep: MagicMock) -> None:
        """Both mlb_game_pitching and mlb_game_batting should be inserted."""
        db = _make_mock_db()
        db.fetch_dataframe.return_value = _games_dataframe(n=1)
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())

        mock_resp = MagicMock()
        mock_resp.json.return_value = _sample_boxscore_response()
        mock_resp.raise_for_status.return_value = None

        with patch("sibyl.domains.mlb.data.ingestion.httpx.Client") as MockClient:
            MockClient.return_value.get.return_value = mock_resp
            MockClient.return_value.close.return_value = None

            total = ingestion._ingest_boxscores(2025)

        # 2 pitching + 2 batting per game.
        assert total == 4

        # execute_many_dicts called twice (once for pitching, once for batting).
        assert db.execute_many_dicts.call_count == 2
        insert_queries = [c.args[0] for c in db.execute_many_dicts.call_args_list]
        assert any("mlb_game_pitching" in q for q in insert_queries)
        assert any("mlb_game_batting" in q for q in insert_queries)

    @patch("sibyl.domains.mlb.data.ingestion.time.sleep")
    def test_progress_logging_every_100_games(self, mock_sleep: MagicMock) -> None:
        db = _make_mock_db()
        db.fetch_dataframe.return_value = _games_dataframe(n=150)
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())

        mock_resp = MagicMock()
        mock_resp.json.return_value = _sample_boxscore_response()
        mock_resp.raise_for_status.return_value = None

        with patch("sibyl.domains.mlb.data.ingestion.httpx.Client") as MockClient, \
             patch("sibyl.domains.mlb.data.ingestion.logger") as mock_logger:
            MockClient.return_value.get.return_value = mock_resp
            MockClient.return_value.close.return_value = None

            ingestion._ingest_boxscores(2025)

        # Check that progress was logged at game 100.
        info_calls = [c for c in mock_logger.info.call_args_list]
        progress_calls = [
            c for c in info_calls
            if len(c.args) > 0 and "progress" in str(c.args[0]).lower()
        ]
        assert len(progress_calls) >= 1

    def test_empty_games_df_returns_zero(self) -> None:
        db = _make_mock_db()
        db.fetch_dataframe.return_value = pd.DataFrame(columns=["game_id", "game_date"])
        ingestion = MLBIngestion(db=db, fetcher=_make_mock_fetcher())

        total = ingestion._ingest_boxscores(2025)

        assert total == 0
        # No deletes or inserts should happen.
        db.execute.assert_not_called()
        db.execute_many_dicts.assert_not_called()


# ---------------------------------------------------------------------------
# ingest_season — include_boxscores flag
# ---------------------------------------------------------------------------


class TestIngestSeasonBoxscoresFlag:
    def test_include_boxscores_calls_ingest_boxscores(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        with patch.object(ingestion, "_ingest_boxscores", return_value=500) as mock_box:
            counts = ingestion.ingest_season(2025, include_boxscores=True)

        mock_box.assert_called_once_with(2025)
        assert counts["mlb_boxscores"] == 500

    def test_no_boxscores_key_when_flag_false(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)
        counts = ingestion.ingest_season(2025, include_boxscores=False)

        assert "mlb_boxscores" not in counts

    def test_boxscores_not_called_when_flag_false(self) -> None:
        db = _make_mock_db()
        fetcher = _make_mock_fetcher()
        ingestion = MLBIngestion(db=db, fetcher=fetcher)

        with patch.object(ingestion, "_ingest_boxscores") as mock_box:
            ingestion.ingest_season(2025, include_boxscores=False)

        mock_box.assert_not_called()
