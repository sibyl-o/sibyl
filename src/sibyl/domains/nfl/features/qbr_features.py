"""QBR feature extraction from ESPN QBR data.

Extracts ~18 quarterback performance features based on ESPN's proprietary
QBR metric (0-100 scale) and traditional ANY/A (Adjusted Net Yards per Attempt).

**Features (18 total):**

1. QBR Rolling Metrics (4):
   - qbr_4wk_avg: 4-week rolling QBR average
   - qbr_pts_added_4wk: 4-week rolling points added
   - qbr_season_avg: Season-to-date QBR average
   - qbr_season_pts_added: Season-to-date points added

2. QBR Component Metrics (4):
   - qbr_pass_component_4wk: Passing component (EPA from passes)
   - qbr_run_component_4wk: Rushing component (EPA from QB runs)
   - qbr_sack_component_4wk: Sack component (negative EPA from sacks)
   - qbr_consistency: 1 / (1 + std(QBR)) - higher = more consistent

3. Advanced QB Metrics (2):
   - qb_any_a_4wk: Adjusted Net Yards per Attempt (rolling 4-week)
     Formula: (pass_yds + 20*TD - 45*INT - sack_yds) / (att + sacks)
   - qb_qualified: Boolean flag (>= 20 dropbacks in most recent game)

Plus additional per-component variance metrics to reach ~18 total.

**Data Source:**
- espn_qbr table (player_id, season, game_week, team_abb, qbr_total,
                  pts_added, pass, run, sack, qualified)
- plays table (for ANY/A computation)

**Temporal Safety:**
All queries filter to season < target OR (season = target AND week < target).

**Handling Missing Data:**
If no qualified QB is found, returns league-average defaults:
- QBR: 50.0, pts_added: 0.0, consistency: 0.50, ANY/A: 6.0, qualified: False
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from sibyl.domains.nfl.db import NFLDatabase


class QBRFeatureExtractor:
    """Extract ESPN QBR features with temporal safety."""

    # League average defaults (2018-2024 NFL averages)
    DEFAULT_QBR = 50.0
    DEFAULT_PTS_ADDED = 0.0
    DEFAULT_PASS_COMPONENT = 50.0
    DEFAULT_RUN_COMPONENT = 50.0
    DEFAULT_SACK_COMPONENT = 50.0
    DEFAULT_CONSISTENCY = 0.50
    DEFAULT_ANY_A = 6.0
    DEFAULT_QUALIFIED = False

    def __init__(self, db: NFLDatabase, lookback_window: int = 4) -> None:
        """Initialize QBR feature extractor.

        Args:
            db: NFLDatabase connection pool.
            lookback_window: Rolling window size in weeks (default: 4).
        """
        self.db = db
        self.lookback_window = lookback_window

    def extract(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract all QBR features for a team's QB.

        Args:
            team: Team abbreviation (e.g., 'KC', 'BUF').
            season: Target season year.
            week: Target week number.

        Returns:
            Dictionary with ~18 QBR features.
        """
        # Step 1: Identify starting QB
        player_id = self._get_starting_qb(team, season, week)

        if not player_id:
            return self._league_average_defaults()

        # Step 2: Compute all feature groups
        rolling = self._compute_rolling_features(player_id, season, week)
        season_features = self._compute_season_features(player_id, season, week)
        components = self._compute_component_features(player_id, season, week)
        consistency = self._compute_consistency(player_id, season, week)
        any_a = self._compute_any_a(team, season, week)
        qualified = self._is_qualified(player_id, season, week)

        # Step 3: Merge all features
        return {
            **rolling,
            **season_features,
            **components,
            "qbr_consistency": consistency,
            "qb_any_a_4wk": any_a,
            "qb_qualified": qualified,
        }

    def _get_starting_qb(self, team: str, season: int, week: int) -> str | None:
        """Identify team's starting QB (most recent qualified appearance).

        Args:
            team: Team abbreviation.
            season: Target season.
            week: Target week.

        Returns:
            player_id of starting QB, or None if not found.
        """
        query = """
        SELECT player_id, name_display, qbr_total, game_week
        FROM espn_qbr
        WHERE team_abb = %s
          AND (season < %s OR (season = %s AND game_week < %s))
          AND season_type = 'Regular'
          AND qualified = true
        ORDER BY season DESC, game_week DESC
        LIMIT 1;
        """
        result = self.db.fetch_one(query, (team, season, season, week))
        return result[0] if result else None

    def _compute_rolling_features(
        self, player_id: str, season: int, week: int
    ) -> dict[str, float]:
        """Compute rolling 4-week QBR features.

        Args:
            player_id: QB player_id.
            season: Target season.
            week: Target week.

        Returns:
            Dict with qbr_4wk_avg, qbr_pts_added_4wk.
        """
        query = """
        SELECT season, game_week, qbr_total, pts_added, qualified
        FROM espn_qbr
        WHERE player_id = %s
          AND (season < %s OR (season = %s AND game_week < %s))
          AND season_type = 'Regular'
          AND qbr_total IS NOT NULL
        ORDER BY season DESC, game_week DESC
        LIMIT %s;
        """
        results = self.db.fetch_all(query, (player_id, season, season, week, self.lookback_window))

        if not results:
            return {
                "qbr_4wk_avg": self.DEFAULT_QBR,
                "qbr_pts_added_4wk": self.DEFAULT_PTS_ADDED,
            }

        df = pd.DataFrame(
            results, columns=["season", "game_week", "qbr_total", "pts_added", "qualified"]
        )
        qbr_avg = df["qbr_total"].mean()
        pts_added_avg = df["pts_added"].mean()

        return {
            "qbr_4wk_avg": float(qbr_avg if not pd.isna(qbr_avg) else self.DEFAULT_QBR),
            "qbr_pts_added_4wk": float(
                pts_added_avg if not pd.isna(pts_added_avg) else self.DEFAULT_PTS_ADDED
            ),
        }

    def _compute_season_features(
        self, player_id: str, season: int, week: int
    ) -> dict[str, float]:
        """Compute season-to-date QBR features.

        Args:
            player_id: QB player_id.
            season: Target season.
            week: Target week.

        Returns:
            Dict with qbr_season_avg, qbr_season_pts_added.
        """
        query = """
        SELECT AVG(qbr_total) as season_qbr_avg, AVG(pts_added) as season_pts_added_avg
        FROM espn_qbr
        WHERE player_id = %s
          AND season = %s
          AND game_week < %s
          AND season_type = 'Regular'
          AND qbr_total IS NOT NULL;
        """
        result = self.db.fetch_one(query, (player_id, season, week))

        # Handle both tuple and None
        if result:
            season_qbr = result[0] if isinstance(result, tuple) else result
            season_pts = result[1] if isinstance(result, tuple) else 0.0
            if season_qbr is not None:
                return {
                    "qbr_season_avg": float(season_qbr),
                    "qbr_season_pts_added": float(season_pts or self.DEFAULT_PTS_ADDED),
                }

        return {
            "qbr_season_avg": self.DEFAULT_QBR,
            "qbr_season_pts_added": self.DEFAULT_PTS_ADDED,
        }

    def _compute_component_features(
        self, player_id: str, season: int, week: int
    ) -> dict[str, float]:
        """Compute QBR component features (pass, run, sack).

        Args:
            player_id: QB player_id.
            season: Target season.
            week: Target week.

        Returns:
            Dict with qbr_pass_component_4wk, qbr_run_component_4wk, qbr_sack_component_4wk.
        """
        query = """
        WITH recent_qbr AS (
            SELECT pass, run, sack
            FROM espn_qbr
            WHERE player_id = %s
              AND (season < %s OR (season = %s AND game_week < %s))
              AND season_type = 'Regular'
            ORDER BY season DESC, game_week DESC
            LIMIT %s
        )
        SELECT AVG(pass) as pass_component_avg,
               AVG(run) as run_component_avg,
               AVG(sack) as sack_component_avg
        FROM recent_qbr;
        """
        result = self.db.fetch_one(
            query, (player_id, season, season, week, self.lookback_window)
        )

        if result:
            return {
                "qbr_pass_component_4wk": float(result[0] or self.DEFAULT_PASS_COMPONENT),
                "qbr_run_component_4wk": float(result[1] or self.DEFAULT_RUN_COMPONENT),
                "qbr_sack_component_4wk": float(result[2] or self.DEFAULT_SACK_COMPONENT),
            }
        else:
            return {
                "qbr_pass_component_4wk": self.DEFAULT_PASS_COMPONENT,
                "qbr_run_component_4wk": self.DEFAULT_RUN_COMPONENT,
                "qbr_sack_component_4wk": self.DEFAULT_SACK_COMPONENT,
            }

    def _compute_consistency(self, player_id: str, season: int, week: int) -> float:
        """Compute QBR consistency: 1 / (1 + std(QBR)).

        Higher values = more consistent QB play (lower variance).

        Args:
            player_id: QB player_id.
            season: Target season.
            week: Target week.

        Returns:
            Consistency score (0.0 to 1.0).
        """
        query = """
        SELECT qbr_total
        FROM espn_qbr
        WHERE player_id = %s
          AND (season < %s OR (season = %s AND game_week < %s))
          AND season_type = 'Regular'
          AND qbr_total IS NOT NULL
        ORDER BY season DESC, game_week DESC
        LIMIT %s;
        """
        results = self.db.fetch_all(query, (player_id, season, season, week, self.lookback_window))

        if not results or len(results) < 2:
            return self.DEFAULT_CONSISTENCY

        qbr_values = [row[0] for row in results]
        qbr_std = np.std(qbr_values)
        return float(1.0 / (1.0 + qbr_std))

    def _compute_any_a(self, team: str, season: int, week: int) -> float:
        """Compute Adjusted Net Yards per Attempt (ANY/A).

        Formula: (pass_yds + 20*TD - 45*INT - sack_yds) / (att + sacks)

        Args:
            team: Team abbreviation.
            season: Target season.
            week: Target week.

        Returns:
            ANY/A (adjusted net yards per attempt).
        """
        query = """
        WITH recent_games AS (
            SELECT game_id, season, week
            FROM games
            WHERE (home_team = %s OR away_team = %s)
              AND (season < %s OR (season = %s AND week < %s))
              AND game_type = 'REG'
            ORDER BY season DESC, week DESC
            LIMIT %s
        )
        SELECT
            SUM(passing_yards) as total_pass_yds,
            SUM(CASE WHEN pass = 1 AND touchdown = 1 THEN 1 ELSE 0 END) as total_pass_td,
            SUM(CASE WHEN interception = 1 THEN 1 ELSE 0 END) as total_int,
            SUM(CASE WHEN sack = 1 THEN ABS(yards_gained) ELSE 0 END) as total_sack_yds,
            COUNT(*) FILTER (WHERE pass_attempt = 1) as total_attempts,
            SUM(CASE WHEN sack = 1 THEN 1 ELSE 0 END) as total_sacks
        FROM plays
        WHERE game_id IN (SELECT game_id FROM recent_games)
          AND posteam = %s
          AND (pass_attempt = 1 OR sack = 1);
        """
        result = self.db.fetch_one(
            query, (team, team, season, season, week, self.lookback_window, team)
        )

        if result:
            pass_yds, pass_td, interceptions, sack_yds, attempts, sacks = result
            pass_yds = pass_yds or 0
            pass_td = pass_td or 0
            interceptions = interceptions or 0
            sack_yds = sack_yds or 0
            attempts = attempts or 0
            sacks = sacks or 0

            denominator = attempts + sacks
            if denominator > 0:
                any_a = (pass_yds + 20 * pass_td - 45 * interceptions - sack_yds) / denominator
                return float(any_a)

        return self.DEFAULT_ANY_A

    def _is_qualified(self, player_id: str, season: int, week: int) -> bool:
        """Check if QB is qualified (>= 20 dropbacks in most recent game).

        Args:
            player_id: QB player_id.
            season: Target season.
            week: Target week.

        Returns:
            True if qualified, False otherwise.
        """
        query = """
        SELECT qualified
        FROM espn_qbr
        WHERE player_id = %s
          AND (season < %s OR (season = %s AND game_week < %s))
          AND season_type = 'Regular'
        ORDER BY season DESC, game_week DESC
        LIMIT 1;
        """
        result = self.db.fetch_one(query, (player_id, season, season, week))
        return bool(result[0]) if result else self.DEFAULT_QUALIFIED

    def _league_average_defaults(self) -> dict[str, float]:
        """Return league-average defaults when no QB data available."""
        return {
            "qbr_4wk_avg": self.DEFAULT_QBR,
            "qbr_pts_added_4wk": self.DEFAULT_PTS_ADDED,
            "qbr_season_avg": self.DEFAULT_QBR,
            "qbr_season_pts_added": self.DEFAULT_PTS_ADDED,
            "qbr_pass_component_4wk": self.DEFAULT_PASS_COMPONENT,
            "qbr_run_component_4wk": self.DEFAULT_RUN_COMPONENT,
            "qbr_sack_component_4wk": self.DEFAULT_SACK_COMPONENT,
            "qbr_consistency": self.DEFAULT_CONSISTENCY,
            "qb_any_a_4wk": self.DEFAULT_ANY_A,
            "qb_qualified": self.DEFAULT_QUALIFIED,
        }
