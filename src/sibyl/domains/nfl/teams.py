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

# The Odds API's full team names -> Kalshi team codes (JAC/WSH/LAR, matching
# KALSHI_TEAM_CODES in nfl_props/parser.py — NOT the JAX/WAS canonical form
# above). Feeds odds_props.enrich_lines' game_key construction, which must
# join nfl_prop_ladder_snapshots.game_key (Kalshi-code AWAYHOME blobs)
# directly, and team_for_db() (which expects Kalshi-form input).
FULL_NAME_TO_CODE: dict[str, str] = {
    "Arizona Cardinals": "ARI",
    "Atlanta Falcons": "ATL",
    "Baltimore Ravens": "BAL",
    "Buffalo Bills": "BUF",
    "Carolina Panthers": "CAR",
    "Chicago Bears": "CHI",
    "Cincinnati Bengals": "CIN",
    "Cleveland Browns": "CLE",
    "Dallas Cowboys": "DAL",
    "Denver Broncos": "DEN",
    "Detroit Lions": "DET",
    "Green Bay Packers": "GB",
    "Houston Texans": "HOU",
    "Indianapolis Colts": "IND",
    "Jacksonville Jaguars": "JAC",
    "Kansas City Chiefs": "KC",
    "Las Vegas Raiders": "LV",
    "Los Angeles Chargers": "LAC",
    "Los Angeles Rams": "LAR",
    "Miami Dolphins": "MIA",
    "Minnesota Vikings": "MIN",
    "New England Patriots": "NE",
    "New Orleans Saints": "NO",
    "New York Giants": "NYG",
    "New York Jets": "NYJ",
    "Philadelphia Eagles": "PHI",
    "Pittsburgh Steelers": "PIT",
    "San Francisco 49ers": "SF",
    "Seattle Seahawks": "SEA",
    "Tampa Bay Buccaneers": "TB",
    "Tennessee Titans": "TEN",
    "Washington Commanders": "WSH",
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
