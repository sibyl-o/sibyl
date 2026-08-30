"""Tests for NFL team name normalization."""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.teams import (
    CANONICAL_TEAMS,
    HISTORICAL_TEAMS,
    VALID_TEAMS,
    normalize_team,
    team_for_db,
)


class TestNormalizeTeam:
    """Tests for normalize_team()."""

    def test_canonical_passthrough(self) -> None:
        """Canonical teams pass through unchanged."""
        for team in [
            "ARI",
            "ATL",
            "BAL",
            "BUF",
            "CAR",
            "CHI",
            "CIN",
            "CLE",
            "DAL",
            "DEN",
            "DET",
            "GB",
            "HOU",
            "IND",
            "JAX",
            "KC",
            "LAC",
            "LAR",
            "LV",
            "MIA",
            "MIN",
            "NE",
            "NO",
            "NYG",
            "NYJ",
            "PHI",
            "PIT",
            "SEA",
            "SF",
            "TB",
            "TEN",
            "WAS",
        ]:
            assert normalize_team(team) == team

    def test_la_to_lar(self) -> None:
        """LA (nflverse database) normalizes to LAR."""
        assert normalize_team("LA") == "LAR"

    def test_sd_to_lac(self) -> None:
        """SD (historical Chargers) normalizes to LAC."""
        assert normalize_team("SD") == "LAC"

    def test_oak_to_lv(self) -> None:
        """OAK (historical Raiders) normalizes to LV."""
        assert normalize_team("OAK") == "LV"

    def test_stl_to_lar(self) -> None:
        """STL (historical Rams) normalizes to LAR."""
        assert normalize_team("STL") == "LAR"

    def test_case_insensitive(self) -> None:
        """Team names are case-insensitive."""
        assert normalize_team("la") == "LAR"
        assert normalize_team("La") == "LAR"
        assert normalize_team("lAr") == "LAR"
        assert normalize_team("lar") == "LAR"

    def test_invalid_team_raises_error(self) -> None:
        """Unknown team abbreviations raise ValueError."""
        with pytest.raises(ValueError, match="Unknown team: 'XYZ'"):
            normalize_team("XYZ")
        with pytest.raises(ValueError, match="Unknown team: 'NFL'"):
            normalize_team("NFL")


class TestTeamForDb:
    """Tests for team_for_db()."""

    def test_lar_to_la(self) -> None:
        """LAR converts to LA for database queries."""
        assert team_for_db("LAR") == "LA"

    def test_canonical_passthrough(self) -> None:
        """Most canonical teams pass through unchanged."""
        for team in [
            "ARI",
            "ATL",
            "BAL",
            "BUF",
            "CAR",
            "CHI",
            "CIN",
            "CLE",
            "DAL",
            "DEN",
            "DET",
            "GB",
            "HOU",
            "IND",
            "JAX",
            "KC",
            "LAC",
            "LV",
            "MIA",
            "MIN",
            "NE",
            "NO",
            "NYG",
            "NYJ",
            "PHI",
            "PIT",
            "SEA",
            "SF",
            "TB",
            "TEN",
            "WAS",
        ]:
            assert team_for_db(team) == team

    def test_historical_passthrough(self) -> None:
        """Historical teams pass through unchanged (for old data)."""
        assert team_for_db("SD") == "SD"
        assert team_for_db("OAK") == "OAK"
        assert team_for_db("STL") == "STL"

    def test_case_sensitivity(self) -> None:
        """team_for_db() handles case properly."""
        assert team_for_db("lar") == "LA"
        assert team_for_db("LAR") == "LA"


class TestConstants:
    """Tests for team constant sets."""

    def test_canonical_teams_count(self) -> None:
        """CANONICAL_TEAMS contains exactly 32 teams."""
        assert len(CANONICAL_TEAMS) == 32

    def test_historical_teams_count(self) -> None:
        """HISTORICAL_TEAMS contains 4 relocated teams."""
        assert len(HISTORICAL_TEAMS) == 4
        assert HISTORICAL_TEAMS == {"LA", "SD", "OAK", "STL"}

    def test_valid_teams_is_union(self) -> None:
        """VALID_TEAMS is the union of canonical and historical."""
        assert VALID_TEAMS == CANONICAL_TEAMS | HISTORICAL_TEAMS
        assert len(VALID_TEAMS) == 36

    def test_no_overlap_between_historical_and_canonical(self) -> None:
        """Historical team abbreviations don't overlap with canonical."""
        # LA is historical but LAR is canonical
        assert "LA" in HISTORICAL_TEAMS
        assert "LAR" in CANONICAL_TEAMS
        assert "LA" not in CANONICAL_TEAMS

        # SD is historical but LAC is canonical
        assert "SD" in HISTORICAL_TEAMS
        assert "LAC" in CANONICAL_TEAMS
        assert "SD" not in CANONICAL_TEAMS

        # OAK is historical but LV is canonical
        assert "OAK" in HISTORICAL_TEAMS
        assert "LV" in CANONICAL_TEAMS
        assert "OAK" not in CANONICAL_TEAMS

        # STL is historical but LAR is canonical
        assert "STL" in HISTORICAL_TEAMS
        assert "STL" not in CANONICAL_TEAMS


@pytest.mark.parametrize("kalshi,db", [("LAR", "LA"), ("JAC", "JAX"), ("WSH", "WAS"), ("SF", "SF")])
def test_team_for_db_maps_kalshi_codes(kalshi: str, db: str) -> None:
    from sibyl.domains.nfl.teams import team_for_db

    assert team_for_db(kalshi) == db


class TestFullNameToCode:
    """Tests for FULL_NAME_TO_CODE (The Odds API full names -> Kalshi codes)."""

    def test_has_32_entries(self) -> None:
        from sibyl.domains.nfl.teams import FULL_NAME_TO_CODE

        assert len(FULL_NAME_TO_CODE) == 32

    @pytest.mark.parametrize(
        "full_name,code",
        [
            ("San Francisco 49ers", "SF"),
            ("Los Angeles Rams", "LAR"),
            ("Jacksonville Jaguars", "JAC"),
            ("Washington Commanders", "WSH"),
        ],
    )
    def test_spot_values(self, full_name: str, code: str) -> None:
        from sibyl.domains.nfl.teams import FULL_NAME_TO_CODE

        assert FULL_NAME_TO_CODE[full_name] == code
