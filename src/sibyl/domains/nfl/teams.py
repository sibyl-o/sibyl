"""NFL team name normalization.

The nflverse database uses 'LA' for the Rams while models and Kalshi contracts
use 'LAR'. This module provides bidirectional mapping.
"""

from __future__ import annotations

CANONICAL_TEAMS: frozenset[str] = frozenset(
    {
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
    }
)

HISTORICAL_TEAMS: frozenset[str] = frozenset({"LA", "SD", "OAK", "STL"})

VALID_TEAMS: frozenset[str] = CANONICAL_TEAMS | HISTORICAL_TEAMS

_TO_CANONICAL: dict[str, str] = {
    "LA": "LAR",
    "SD": "LAC",
    "OAK": "LV",
    "STL": "LAR",
}

_TO_DB: dict[str, str] = {
    "LAR": "LA",
    "JAC": "JAX",
    "WSH": "WAS",
}


def normalize_team(team: str) -> str:
    """Normalize team abbreviation to canonical form (e.g., LA -> LAR)."""
    upper = team.upper()
    if upper in _TO_CANONICAL:
        return _TO_CANONICAL[upper]
    if upper in CANONICAL_TEAMS:
        return upper
    raise ValueError(f"Unknown team: {team!r}")


def team_for_db(team: str) -> str:
    """Convert canonical team name to database form (e.g., LAR -> LA)."""
    upper = team.upper()
    return _TO_DB.get(upper, upper)
