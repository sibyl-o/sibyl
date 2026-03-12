"""Tests for MLB ParkExtractor."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.mlb.features.park import ParkExtractor, _load_park_factors


class TestParkExtractor:
    def test_feature_names_complete(self):
        ext = ParkExtractor()
        features = ext.extract({"home_team": "NYY"})
        expected = {
            "park_factor_runs",
            "park_factor_hr",
            "park_factor_hits",
            "park_handedness_lr",
            "park_altitude",
        }
        assert set(features.keys()) == expected

    def test_known_team_lookup(self):
        ext = ParkExtractor()
        features = ext.extract({"home_team": "NYY"})
        assert features["park_factor_runs"] == pytest.approx(1.09)
        assert features["park_factor_hr"] == pytest.approx(1.15)
        assert features["park_factor_hits"] == pytest.approx(1.02)

    def test_coors_field_extreme(self):
        """Coors Field should have the highest altitude and run factor."""
        ext = ParkExtractor()
        features = ext.extract({"home_team": "COL"})
        assert features["park_factor_runs"] == pytest.approx(1.28)
        assert features["park_altitude"] == pytest.approx(1.0)  # 5280/5280

    def test_oracle_park_pitcher_friendly(self):
        ext = ParkExtractor()
        features = ext.extract({"home_team": "SFG"})
        assert features["park_factor_runs"] < 1.0
        assert features["park_factor_hr"] < 1.0

    def test_venue_name_lookup(self):
        """Venue name takes precedence over team abbreviation."""
        ext = ParkExtractor()
        features = ext.extract({"home_team": "XXX", "venue": "Fenway Park"})
        assert features["park_factor_runs"] == pytest.approx(1.12)

    def test_unknown_team_returns_nan(self):
        ext = ParkExtractor()
        features = ext.extract({"home_team": "ZZZ"})
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_empty_game_returns_nan(self):
        ext = ParkExtractor()
        features = ext.extract({})
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_all_30_teams_covered(self):
        """All 30 MLB teams should have park factors."""
        factors = _load_park_factors()
        teams = {
            "NYY",
            "BOS",
            "BAL",
            "TOR",
            "TBR",
            "CWS",
            "CLE",
            "DET",
            "KCR",
            "MIN",
            "HOU",
            "LAA",
            "OAK",
            "SEA",
            "TEX",
            "CHC",
            "CIN",
            "MIL",
            "PIT",
            "STL",
            "ARI",
            "COL",
            "LAD",
            "SDP",
            "SFG",
            "ATL",
            "MIA",
            "NYM",
            "PHI",
            "WSN",
        }
        for team in teams:
            assert team in factors, f"Missing park factors for {team}"

    def test_altitude_normalized(self):
        """All altitudes should be normalized 0-1 range (relative to Coors)."""
        ext = ParkExtractor()
        factors = _load_park_factors()
        for key, entry in factors.items():
            if isinstance(entry, dict) and "altitude_ft" in entry:
                norm = entry["altitude_ft"] / 5280.0
                assert 0.0 <= norm <= 1.1, f"Altitude out of range for {key}: {norm}"

    def test_park_cache_reuse(self):
        """Second call should reuse cached data (no re-read)."""
        f1 = _load_park_factors()
        f2 = _load_park_factors()
        assert f1 is f2  # Same object, not a copy
