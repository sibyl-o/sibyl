"""Situational-v5 features for NFL — the v5 structural additions.

Implements the surviving Tier-1 features from
``docs/plans/2026-05-02-nfl-v5-retrain.md``, ADJUSTED for two discoveries
made at build time (2026-07-10):

1. **v4 overlap** — the May plan's audit table claimed v4 lacked
   primetime/bye features; it does NOT. ``situational_features.py`` already
   ships 9 primetime features and ``home_is_post_bye``/``away_is_post_bye``.
   Duplicating them here would add multiple-testing pressure on the
   promotion gate for zero new information, so ``is_primetime`` and the two
   bye flags are DROPPED from this module (v4's remain canonical).
2. **Serving-safe honesty** — the plan's ``weather_extreme`` (temp < 20°F or
   wind > 20 mph) has no pre-kick data source: ``games`` carries no
   temp/wind, and ``plays.temp/wind`` are IN-GAME observations. Training on
   realized weather while serving NaN would recreate the exact
   train/serve-skew defect class the v5 leakage fix (#1248) just eliminated.
   ``weather_extreme`` therefore stays NaN until a forecast port (weather
   domain's Open-Meteo fetcher + stadium lat/lon) is wired; the serving-safe
   venue statics ``is_outdoor``/``is_turf`` ship instead (roof/surface were
   ingested-but-unread).

Features (6):
| Feature | Definition | Serving source |
|---|---|---|
| week_in_season | float(week), 19+ = playoffs | the as-of key itself |
| is_divisional | same-division opponent | static 2002-realignment map |
| is_outdoor | roof in {outdoors, open} | games.roof (venue static) |
| is_turf | surface is artificial | games.surface (venue static) |
| playoff_implication_score | proxy v1 (below) | completed games BEFORE week |
| weather_extreme | NaN until forecast port | (none yet — honest NaN) |

playoff_implication_score proxy v1: ``(week/18)^2 x mean(bubble_home,
bubble_away)`` where ``bubble(team) = 1 - min(|win_pct - 0.5| / 0.3, 1)``
over the team's completed games strictly BEFORE this week (PIT-safe).
Late-season games between .500-ish "bubble" teams score highest; locked-in
or eliminated teams (win_pct far from .500) decay toward 0. This is a
documented PROXY for the plan's "shift in projected playoff probability" —
a full MC playoff simulation is deliberately out of v5 scope; CV pruning
judges whether the proxy carries signal.

Missing data is NaN, never a fabricated value (matches #1248's convention).
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.domains.nfl.db import NFLDatabase

logger = logging.getLogger(__name__)

#: The exact feature names this extractor emits.
SITUATIONAL_V5_FEATURES = (
    "week_in_season",
    "is_divisional",
    "is_outdoor",
    "is_turf",
    "playoff_implication_score",
    "weather_extreme",
)

# Post-2002-realignment divisions (stable since; LA/LV moves keep divisions).
# Includes both current and recent-historical team codes (OAK/SD/STL) so
# training rows from any ingested season resolve.
NFL_DIVISIONS: dict[str, str] = {
    # AFC East
    "BUF": "AFC_E",
    "MIA": "AFC_E",
    "NE": "AFC_E",
    "NYJ": "AFC_E",
    # AFC North
    "BAL": "AFC_N",
    "CIN": "AFC_N",
    "CLE": "AFC_N",
    "PIT": "AFC_N",
    # AFC South
    "HOU": "AFC_S",
    "IND": "AFC_S",
    "JAX": "AFC_S",
    "TEN": "AFC_S",
    # AFC West
    "DEN": "AFC_W",
    "KC": "AFC_W",
    "LV": "AFC_W",
    "LAC": "AFC_W",
    "OAK": "AFC_W",
    "SD": "AFC_W",
    # NFC East
    "DAL": "NFC_E",
    "NYG": "NFC_E",
    "PHI": "NFC_E",
    "WAS": "NFC_E",
    "WSH": "NFC_E",
    # NFC North
    "CHI": "NFC_N",
    "DET": "NFC_N",
    "GB": "NFC_N",
    "MIN": "NFC_N",
    # NFC South
    "ATL": "NFC_S",
    "CAR": "NFC_S",
    "NO": "NFC_S",
    "TB": "NFC_S",
    # NFC West
    "ARI": "NFC_W",
    "LA": "NFC_W",
    "LAR": "NFC_W",
    "SEA": "NFC_W",
    "SF": "NFC_W",
    "STL": "NFC_W",
}

# nflfastR roof values: 'outdoors' is a STADIUM-STATIC property (fixed
# open-air venue) and therefore serving-safe. 'open'/'closed' are the
# RETRACTABLE-roof game-day decision (~90 min pre-kick) — realized at
# training time but unknown at decision time, i.e. the #1248 train/serve
# skew class (panel catch) — so retractable venues classify as NOT outdoor
# regardless of how the roof ended up.
_OUTDOOR_ROOFS = frozenset({"outdoors"})

# Weeks in the regular season (2021+ format); the proxy's late-season ramp.
_REGULAR_SEASON_WEEKS = 18.0

# Bubble half-width: a win_pct 0.3 away from .500 (e.g. 0.2 or 0.8) is
# treated as fully decided (bubble = 0).
_BUBBLE_HALF_WIDTH = 0.3

# PIT-safe: only games with final scores STRICTLY BEFORE this week count
# toward the win-pct used by the playoff proxy.
_TEAM_RECORD_QUERY = """
SELECT
    COUNT(*) FILTER (
        WHERE (home_team = %s AND home_score > away_score)
           OR (away_team = %s AND away_score > home_score)
    ) AS wins,
    COUNT(*) AS played
FROM games
WHERE season = %s
  AND week < %s
  AND (home_team = %s OR away_team = %s)
  AND home_score IS NOT NULL
  AND away_score IS NOT NULL
"""


class SituationalV5FeatureExtractor:
    """v5 structural features (orchestrator convention: db + h/a/s/w)."""

    def __init__(self, db: NFLDatabase) -> None:
        self.db = db

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract the 6 v5 situational features for one game.

        Every failure path degrades to per-feature NaN — this extractor must
        never break the orchestrator (which also guards with _safe_merge).
        """
        nan = float("nan")
        features: dict[str, float] = dict.fromkeys(SITUATIONAL_V5_FEATURES, nan)

        features["week_in_season"] = float(week)

        home_div = NFL_DIVISIONS.get(home_team)
        away_div = NFL_DIVISIONS.get(away_team)
        if home_div is not None and away_div is not None:
            features["is_divisional"] = float(home_div == away_div)

        try:
            row = self.db.fetch_one(
                """
                SELECT roof, surface FROM games
                WHERE home_team = %s AND away_team = %s AND season = %s AND week = %s
                LIMIT 1
                """,
                (home_team, away_team, season, week),
            )
            if row:
                roof, surface = row
                if roof:
                    features["is_outdoor"] = float(str(roof).lower() in _OUTDOOR_ROOFS)
                if surface:
                    features["is_turf"] = float("grass" not in str(surface).lower())
        except Exception:
            logger.debug("situational_v5: venue lookup failed for %s/%s", home_team, away_team)

        try:
            features["playoff_implication_score"] = self._playoff_proxy(
                home_team, away_team, season, week
            )
        except Exception:
            logger.debug("situational_v5: playoff proxy failed for %s/%s", home_team, away_team)

        # weather_extreme: honest NaN until a pre-kick forecast source is
        # wired (see module docstring) — plays.temp/wind are in-game
        # observations and would recreate the #1248 train/serve-skew class.
        return features

    def _playoff_proxy(self, home_team: str, away_team: str, season: int, week: int) -> float:
        """Proxy v1 — late-season bubble-team motivation differential."""
        week_factor = (min(float(week), _REGULAR_SEASON_WEEKS) / _REGULAR_SEASON_WEEKS) ** 2
        bubbles = []
        for team in (home_team, away_team):
            row = self.db.fetch_one(_TEAM_RECORD_QUERY, (team, team, season, week, team, team))
            wins, played = row or (0, 0)
            # No completed games yet: a .500 prior — maximal bubble, but the
            # week factor keeps early-season scores near zero anyway.
            win_pct = (wins / played) if played else 0.5
            bubbles.append(1.0 - min(abs(win_pct - 0.5) / _BUBBLE_HALF_WIDTH, 1.0))
        score = week_factor * (bubbles[0] + bubbles[1]) / 2.0
        return score if math.isfinite(score) else float("nan")

    def feature_names(self) -> list[str]:
        return list(SITUATIONAL_V5_FEATURES)
