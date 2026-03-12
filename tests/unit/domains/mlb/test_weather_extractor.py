"""Tests for MLB WeatherFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date
from unittest.mock import patch

import httpx
import pandas as pd
import pytest

from sibyl.domains.mlb.features.weather import (
    WeatherFeatureExtractor,
    _DOME_STADIUMS,
    _DOME_TEMP_F,
    _DOME_WIND_MPH,
    _DOME_HUMIDITY,
    _STADIUMS,
    _wind_hr_component,
    _find_closest_hour,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def extractor() -> WeatherFeatureExtractor:
    return WeatherFeatureExtractor()


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "NYY",
        "game_date": date(2025, 7, 10),
    }


@pytest.fixture()
def weather_df() -> pd.DataFrame:
    """Weather data covering NYY on 2025-07-10."""
    return pd.DataFrame(
        [
            {
                "game_date": date(2025, 7, 10),
                "team": "NYY",
                "temperature_f": 85.0,
                "wind_speed_mph": 12.0,
                "wind_direction_deg": 200.0,
                "humidity_pct": 65.0,
                "precip_prob": 15.0,
            },
        ]
    )


@pytest.fixture()
def dome_game() -> dict:
    return {
        "home_team": "TB",
        "game_date": date(2025, 7, 10),
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestWeatherFeatureExtractor:
    def test_basic_extraction_returns_all_7_features(self, extractor, sample_game, weather_df):
        """Basic extraction returns all 7 expected features."""
        features = extractor.extract(sample_game, weather_df)
        expected = {
            "temperature_f",
            "wind_speed_mph",
            "wind_hr_component",
            "humidity_pct",
            "precip_prob",
            "is_dome",
            "temp_wind_interaction",
        }
        assert set(features.keys()) == expected

    def test_dome_stadium_returns_neutral_values(self, extractor, dome_game):
        """Dome stadiums return fixed neutral values regardless of weather_df."""
        features = extractor.extract(dome_game, weather_df=None)
        assert features["temperature_f"] == _DOME_TEMP_F
        assert features["wind_speed_mph"] == _DOME_WIND_MPH
        assert features["humidity_pct"] == _DOME_HUMIDITY
        assert features["wind_hr_component"] == 0.0
        assert features["precip_prob"] == 0.0
        assert features["is_dome"] == 1.0
        assert features["temp_wind_interaction"] == 0.0

    def test_all_dome_teams_classified(self, extractor):
        """All teams in _DOME_STADIUMS return is_dome=1.0."""
        for team in _DOME_STADIUMS:
            game = {"home_team": team, "game_date": date(2025, 7, 10)}
            features = extractor.extract(game)
            assert features["is_dome"] == 1.0, f"{team} should be dome"

    def test_open_air_with_weather_df(self, extractor, sample_game, weather_df):
        """Non-dome stadium with weather_df returns actual values."""
        features = extractor.extract(sample_game, weather_df)
        assert features["temperature_f"] == pytest.approx(85.0)
        assert features["wind_speed_mph"] == pytest.approx(12.0)
        assert features["humidity_pct"] == pytest.approx(65.0)
        assert features["precip_prob"] == pytest.approx(15.0)
        assert features["is_dome"] == 0.0

    def test_open_air_without_weather_df_returns_nan(self, extractor, sample_game):
        """Non-dome without weather_df returns NaN for weather features."""
        features = extractor.extract(sample_game, weather_df=None)
        assert features["is_dome"] == 0.0
        for name in ["temperature_f", "wind_speed_mph", "humidity_pct", "precip_prob"]:
            assert math.isnan(features[name]), f"{name} should be NaN"

    def test_is_dome_zero_for_open_air(self, extractor):
        """Open-air stadiums have is_dome=0.0."""
        open_air_teams = [t for t in _STADIUMS if t not in _DOME_STADIUMS]
        for team in open_air_teams:
            game = {"home_team": team, "game_date": date(2025, 7, 10)}
            features = extractor.extract(game)
            assert features["is_dome"] == 0.0, f"{team} should be open-air"

    def test_is_dome_one_for_dome(self, extractor):
        """Dome stadiums have is_dome=1.0."""
        for team in _DOME_STADIUMS:
            game = {"home_team": team, "game_date": date(2025, 7, 10)}
            features = extractor.extract(game)
            assert features["is_dome"] == 1.0, f"{team} should be dome"

    def test_temp_wind_interaction(self, extractor, sample_game, weather_df):
        """Interaction term = temperature_f * wind_hr_component / 100."""
        features = extractor.extract(sample_game, weather_df)
        temp = features["temperature_f"]
        hr_comp = features["wind_hr_component"]
        expected = temp * hr_comp / 100.0
        assert features["temp_wind_interaction"] == pytest.approx(expected)

    def test_all_30_teams_have_coordinates(self):
        """All 30 MLB teams have stadium coordinates."""
        expected_teams = {
            "ARI",
            "ATL",
            "BAL",
            "BOS",
            "CHC",
            "CHW",
            "CIN",
            "CLE",
            "COL",
            "DET",
            "HOU",
            "KC",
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
            "SD",
            "SEA",
            "SF",
            "STL",
            "TB",
            "TEX",
            "TOR",
            "WAS",
        }
        assert set(_STADIUMS.keys()) == expected_teams

    def test_unknown_team_returns_nan(self, extractor):
        """Unknown team abbreviation returns all NaN."""
        game = {"home_team": "ZZZ", "game_date": date(2025, 7, 10)}
        features = extractor.extract(game)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_wind_hr_component_from_direction(self):
        """wind_hr_component computed from speed and direction via cosine."""
        # Wind from 20° (NNE), blowing toward 200° (SSW) which matches
        # the outfield bearing exactly → full tailwind
        result = _wind_hr_component(10.0, 20.0)
        assert result == pytest.approx(10.0, abs=0.01)

        # Wind from 200° (SSW), blowing toward 20° (NNE) → full headwind
        result = _wind_hr_component(10.0, 200.0)
        assert result == pytest.approx(-10.0, abs=0.01)

        # Wind from 110° → toward 290°, angle from 200° = 90° → cos(90°) = 0
        result = _wind_hr_component(10.0, 110.0)
        assert result == pytest.approx(0.0, abs=0.01)

    def test_precip_prob_clamped(self, extractor):
        """precip_prob is clamped to [0, 100]."""
        df = pd.DataFrame(
            [
                {
                    "game_date": date(2025, 7, 10),
                    "team": "NYY",
                    "temperature_f": 80.0,
                    "wind_speed_mph": 5.0,
                    "wind_direction_deg": 180.0,
                    "humidity_pct": 50.0,
                    "precip_prob": 150.0,  # above 100
                }
            ]
        )
        game = {"home_team": "NYY", "game_date": date(2025, 7, 10)}
        features = extractor.extract(game, df)
        assert features["precip_prob"] == 100.0

        # Below 0
        df_neg = df.copy()
        df_neg["precip_prob"] = -10.0
        features2 = extractor.extract(game, df_neg)
        assert features2["precip_prob"] == 0.0

    def test_feature_names_returns_7_no_duplicates(self, extractor):
        """_feature_names() returns exactly 7 unique names."""
        names = extractor._feature_names()
        assert len(names) == 7
        assert len(set(names)) == 7

    def test_multiple_dome_stadiums_same_neutral_values(self, extractor):
        """All dome stadiums return identical neutral feature values."""
        dome_features = []
        for team in sorted(_DOME_STADIUMS):
            game = {"home_team": team, "game_date": date(2025, 7, 10)}
            features = extractor.extract(game)
            dome_features.append(features)

        first = dome_features[0]
        for features in dome_features[1:]:
            assert features == first

    def test_coordinates_in_reasonable_range(self):
        """All stadium coordinates are within US/Canada lat/lon bounds."""
        for team, (lat, lon) in _STADIUMS.items():
            assert 24.0 <= lat <= 50.0, f"{team} lat {lat} out of range"
            assert -125.0 <= lon <= -70.0, f"{team} lon {lon} out of range"

    def test_fetch_historical_weather_returns_correct_structure(self):
        """fetch_historical_weather returns dict with 5 expected keys."""
        mock_response = {
            "hourly": {
                "time": [
                    "2025-07-10T17:00",
                    "2025-07-10T18:00",
                    "2025-07-10T19:00",
                    "2025-07-10T20:00",
                ],
                "temperature_2m": [28.0, 29.0, 30.0, 29.5],
                "wind_speed_10m": [15.0, 16.0, 14.0, 13.0],
                "wind_direction_10m": [180.0, 185.0, 190.0, 195.0],
                "relative_humidity_2m": [55.0, 52.0, 50.0, 53.0],
                "precipitation_probability": [10.0, 15.0, 20.0, 25.0],
            }
        }

        class MockResponse:
            def raise_for_status(self):
                pass

            def json(self):
                return mock_response

        with patch("sibyl.domains.mlb.features.weather.httpx.get", return_value=MockResponse()):
            result = WeatherFeatureExtractor.fetch_historical_weather("NYY", date(2025, 7, 10))

        expected_keys = {
            "temperature_f",
            "wind_speed_mph",
            "wind_direction_deg",
            "humidity_pct",
            "precip_prob",
        }
        assert set(result.keys()) == expected_keys

        # Should pick hour 19 (index 2): temp 30°C → 86°F
        assert result["temperature_f"] == pytest.approx(86.0)
        # 14 km/h → ~8.7 mph
        assert result["wind_speed_mph"] == pytest.approx(14.0 * 0.621371)
        assert result["wind_direction_deg"] == pytest.approx(190.0)
        assert result["humidity_pct"] == pytest.approx(50.0)
        assert result["precip_prob"] == pytest.approx(20.0)

    def test_fetch_historical_weather_unknown_team(self):
        """fetch_historical_weather with unknown team returns all None."""
        result = WeatherFeatureExtractor.fetch_historical_weather("ZZZ", date(2025, 7, 10))
        for val in result.values():
            assert val is None

    def test_fetch_historical_weather_http_error(self):
        """fetch_historical_weather returns None values on HTTP failure."""
        with patch(
            "sibyl.domains.mlb.features.weather.httpx.get",
            side_effect=httpx.HTTPError("Connection failed"),
        ):
            result = WeatherFeatureExtractor.fetch_historical_weather("NYY", date(2025, 7, 10))
        for val in result.values():
            assert val is None

    def test_find_closest_hour(self):
        """_find_closest_hour picks the right index."""
        times = [
            "2025-07-10T12:00",
            "2025-07-10T15:00",
            "2025-07-10T18:00",
            "2025-07-10T21:00",
        ]
        assert _find_closest_hour(times, 13) == 0  # 12 is closest to 13
        assert _find_closest_hour(times, 19) == 2  # 18 is closest to 19
        assert _find_closest_hour(times, 21) == 3

    def test_missing_game_date_returns_nan(self, extractor, weather_df):
        """Game without game_date returns NaN for weather features."""
        game = {"home_team": "NYY"}
        features = extractor.extract(game, weather_df)
        assert features["is_dome"] == 0.0
        assert math.isnan(features["temperature_f"])

    def test_weather_df_date_mismatch_returns_nan(self, extractor):
        """Weather data for wrong date returns NaN."""
        game = {"home_team": "NYY", "game_date": date(2025, 7, 10)}
        df = pd.DataFrame(
            [
                {
                    "game_date": date(2025, 7, 11),  # wrong date
                    "team": "NYY",
                    "temperature_f": 80.0,
                    "wind_speed_mph": 5.0,
                    "wind_direction_deg": 180.0,
                    "humidity_pct": 50.0,
                    "precip_prob": 10.0,
                }
            ]
        )
        features = extractor.extract(game, df)
        assert features["is_dome"] == 0.0
        assert math.isnan(features["temperature_f"])


class TestFetchTodayWeather:
    """Tests for the live forecast weather fetch."""

    def test_fetch_today_weather_schema(self, extractor):
        """Returned DataFrame has the expected columns."""
        mock_response_data = {
            "hourly": {
                "time": ["2026-07-10T19:00"],
                "temperature_2m": [30.0],
                "wind_speed_10m": [16.0],
                "wind_direction_10m": [180.0],
                "relative_humidity_2m": [55.0],
                "precipitation_probability": [20.0],
            }
        }

        class MockResp:
            def raise_for_status(self):
                pass

            def json(self):
                return mock_response_data

        with patch("sibyl.domains.mlb.features.weather.httpx.get", return_value=MockResp()):
            df = extractor.fetch_today_weather(["NYY"])

        expected_cols = {
            "game_date",
            "team",
            "temperature_f",
            "wind_speed_mph",
            "wind_direction_deg",
            "humidity_pct",
            "precip_prob",
        }
        assert set(df.columns) == expected_cols
        assert len(df) == 1
        assert df.iloc[0]["team"] == "NYY"
        # 30°C = 86°F
        assert df.iloc[0]["temperature_f"] == pytest.approx(86.0)

    def test_fetch_today_weather_dome_teams(self, extractor):
        """Dome teams get neutral values without API call."""
        with patch("sibyl.domains.mlb.features.weather.httpx.get") as mock_get:
            df = extractor.fetch_today_weather(["TB", "ARI"])

        mock_get.assert_not_called()
        assert len(df) == 2
        for _, row in df.iterrows():
            assert row["temperature_f"] == _DOME_TEMP_F
            assert row["wind_speed_mph"] == _DOME_WIND_MPH
            assert row["humidity_pct"] == _DOME_HUMIDITY
            assert row["precip_prob"] == 0.0

    def test_fetch_today_weather_api_failure(self, extractor):
        """API failure returns empty DataFrame (graceful degradation)."""
        with patch(
            "sibyl.domains.mlb.features.weather.httpx.get",
            side_effect=httpx.HTTPError("Connection failed"),
        ):
            df = extractor.fetch_today_weather(["NYY", "BOS"])

        assert isinstance(df, pd.DataFrame)
        assert len(df) == 0
