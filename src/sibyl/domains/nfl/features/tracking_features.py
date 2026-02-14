"""NextGen Stats tracking feature extraction.

Extracts 23 NextGen tracking features from nextgen_passing, nextgen_rushing,
and nextgen_receiving tables.

Features:
- 10 offensive: passing (4), rushing (3), receiving (3)
- 10 defensive: opponent metrics
- 3 context: player count features
"""

from __future__ import annotations

import math
from typing import Any

from sibyl.domains.nfl.db import NFLDatabase


class TrackingFeatureExtractor:
    """Extract NextGen Stats tracking features for NFL teams.

    NextGen Stats are available from 2016 onwards. For earlier seasons,
    returns NaN for all features.

    Args:
        db: NFLDatabase connection
        lookback_window: Number of recent weeks to aggregate (default: 4)
    """

    # League average defaults (2020-2024 NFL NGS averages)
    DEFAULT_TIME_TO_THROW = 2.7  # seconds
    DEFAULT_CPOE = 0.0  # percentage points (0 = league average)
    DEFAULT_AGGRESSIVENESS = 9.5  # percentage (throws into tight coverage)
    DEFAULT_ADOT = 8.5  # yards (average depth of target)
    DEFAULT_RB_EFFICIENCY = 0.0  # normalized metric
    DEFAULT_RYOE = 0.0  # yards over expected per attempt
    DEFAULT_STACKED_BOX_RATE = 15.0  # percentage
    DEFAULT_SEPARATION = 2.8  # yards at catch point
    DEFAULT_YAC_ABOVE_EXP = 0.0  # yards above expectation
    DEFAULT_CUSHION = 5.0  # yards at snap
    DEFAULT_QB_COUNT = 1.0  # single starting QB
    DEFAULT_RB_COUNT = 2.0  # primary + backup RB
    DEFAULT_WR_COUNT = 5.0  # top 5 WRs/TEs in rotation

    def __init__(self, db: NFLDatabase, lookback_window: int = 4) -> None:
        """Initialize feature extractor.

        Args:
            db: NFLDatabase connection
            lookback_window: Number of recent weeks to aggregate
        """
        self.db = db
        self.lookback_window = lookback_window

    def extract(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract 23 NextGen tracking features.

        Args:
            team: Team abbreviation (e.g., 'KC', 'BUF')
            season: Season year
            week: Week number

        Returns:
            Dictionary with 23 NGS features (10 offensive + 10 defensive + 3 context)
        """
        # NextGen data only available from 2016+
        if season < 2016:
            return self._get_nan_features()

        # Get recent weeks (temporal safety: before target week)
        recent_weeks = self._get_recent_weeks(team, season, week)

        # Extract features by category
        passing_features = self._get_passing_features(team, recent_weeks)
        rushing_features = self._get_rushing_features(team, recent_weeks)
        receiving_features = self._get_receiving_features(team, recent_weeks)
        defensive_features = self._get_defensive_features(team, recent_weeks)

        # Merge all features
        return {
            **passing_features,
            **rushing_features,
            **receiving_features,
            **defensive_features,
        }

    def _get_nan_features(self) -> dict[str, float]:
        """Return NaN for all features (pre-2016 seasons)."""
        nan = float("nan")
        return {
            # Passing offensive (4)
            "ngs_time_to_throw": nan,
            "ngs_cpoe": nan,
            "ngs_aggressiveness": nan,
            "ngs_adot": nan,
            # Rushing offensive (3)
            "ngs_rb_efficiency": nan,
            "ngs_ryoe": nan,
            "ngs_stacked_box_rate": nan,
            # Receiving offensive (3)
            "ngs_separation": nan,
            "ngs_yac_above_exp": nan,
            "ngs_cushion": nan,
            # Defensive (10)
            "def_ngs_cpoe_allowed": nan,
            "def_ngs_time_to_throw_allowed": nan,
            "def_ngs_separation_allowed": nan,
            "def_ngs_yac_above_exp_allowed": nan,
            "def_ngs_cushion_allowed": nan,
            "def_ngs_ryoe_allowed": nan,
            "def_ngs_efficiency_allowed": nan,
            "def_ngs_stacked_box_rate_against": nan,
            "def_ngs_adot_allowed": nan,
            "def_ngs_aggressiveness_allowed": nan,
            # Context (3)
            "ngs_team_qb_count": nan,
            "ngs_team_rb_count": nan,
            "ngs_team_wr_count": nan,
        }

    def _get_recent_weeks(
        self, team: str, target_season: int, target_week: int
    ) -> list[tuple[int, int]]:
        """Get recent weeks before target week (temporal safety).

        Args:
            team: Team abbreviation
            target_season: Target season year
            target_week: Target week number

        Returns:
            List of (season, week) tuples, ordered by recency
        """
        query = """
        SELECT DISTINCT season, week
        FROM rosters
        WHERE team = %s
          AND (
              season < %s
              OR (season = %s AND week < %s)
          )
        ORDER BY season DESC, week DESC
        LIMIT %s
        """

        results = self.db.fetch_all(
            query,
            (team, target_season, target_season, target_week, self.lookback_window),
        )

        return [(row[0], row[1]) for row in results]

    def _get_passing_features(
        self, team: str, weeks: list[tuple[int, int]]
    ) -> dict[str, float]:
        """Extract passing NGS features (offensive).

        Args:
            team: Team abbreviation
            weeks: List of (season, week) tuples

        Returns:
            Dictionary with 5 passing features
        """
        if not weeks:
            return {
                "ngs_time_to_throw": self.DEFAULT_TIME_TO_THROW,
                "ngs_cpoe": self.DEFAULT_CPOE,
                "ngs_aggressiveness": self.DEFAULT_AGGRESSIVENESS,
                "ngs_adot": self.DEFAULT_ADOT,
                "ngs_team_qb_count": self.DEFAULT_QB_COUNT,
            }

        # Query passing NGS data for team's QBs
        query = """
        WITH team_qbs AS (
            SELECT
                r.season,
                r.week,
                ngp.player_id,
                ngp.attempts,
                ngp.avg_time_to_throw,
                ngp.completion_percentage_above_expectation as cpoe,
                ngp.aggressiveness,
                ngp.avg_intended_air_yards as adot
            FROM nextgen_passing ngp
            INNER JOIN rosters r
                ON ngp.player_id = r.player_id
                AND ngp.season = r.season
                AND ngp.week = r.week
            WHERE r.team = %s
              AND (r.season, r.week) = ANY(%s)
              AND ngp.attempts > 0
        )
        SELECT
            -- Weighted averages by attempts
            SUM(avg_time_to_throw * attempts) / NULLIF(SUM(attempts), 0) as time_to_throw,
            SUM(cpoe * attempts) / NULLIF(SUM(attempts), 0) as cpoe,
            SUM(aggressiveness * attempts) / NULLIF(SUM(attempts), 0) as aggressiveness,
            SUM(adot * attempts) / NULLIF(SUM(attempts), 0) as adot,
            COUNT(DISTINCT player_id) as qb_count
        FROM team_qbs
        """

        result = self.db.fetch_one(query, (team, weeks))

        if not result or result[0] is None:
            return {
                "ngs_time_to_throw": self.DEFAULT_TIME_TO_THROW,
                "ngs_cpoe": self.DEFAULT_CPOE,
                "ngs_aggressiveness": self.DEFAULT_AGGRESSIVENESS,
                "ngs_adot": self.DEFAULT_ADOT,
                "ngs_team_qb_count": self.DEFAULT_QB_COUNT,
            }

        time_to_throw, cpoe, aggressiveness, adot, qb_count = result

        return {
            "ngs_time_to_throw": float(time_to_throw or self.DEFAULT_TIME_TO_THROW),
            "ngs_cpoe": float(cpoe or self.DEFAULT_CPOE),
            "ngs_aggressiveness": float(aggressiveness or self.DEFAULT_AGGRESSIVENESS),
            "ngs_adot": float(adot or self.DEFAULT_ADOT),
            "ngs_team_qb_count": float(qb_count or self.DEFAULT_QB_COUNT),
        }

    def _get_rushing_features(
        self, team: str, weeks: list[tuple[int, int]]
    ) -> dict[str, float]:
        """Extract rushing NGS features (offensive).

        Args:
            team: Team abbreviation
            weeks: List of (season, week) tuples

        Returns:
            Dictionary with 4 rushing features
        """
        if not weeks:
            return {
                "ngs_rb_efficiency": self.DEFAULT_RB_EFFICIENCY,
                "ngs_ryoe": self.DEFAULT_RYOE,
                "ngs_stacked_box_rate": self.DEFAULT_STACKED_BOX_RATE,
                "ngs_team_rb_count": self.DEFAULT_RB_COUNT,
            }

        # Query rushing NGS data for team's RBs
        query = """
        WITH team_rbs AS (
            SELECT
                r.season,
                r.week,
                ngr.player_id,
                ngr.carries,
                ngr.efficiency,
                ngr.rush_yards_over_expected_per_att as ryoe,
                ngr.percent_attempts_gte_eight_defenders as stacked_box_rate
            FROM nextgen_rushing ngr
            INNER JOIN rosters r
                ON ngr.player_id = r.player_id
                AND ngr.season = r.season
                AND ngr.week = r.week
            WHERE r.team = %s
              AND (r.season, r.week) = ANY(%s)
              AND ngr.carries > 0
        )
        SELECT
            -- Weighted averages by carries
            SUM(efficiency * carries) / NULLIF(SUM(carries), 0) as efficiency,
            SUM(ryoe * carries) / NULLIF(SUM(carries), 0) as ryoe,
            SUM(stacked_box_rate * carries) / NULLIF(SUM(carries), 0) as stacked_box_rate,
            COUNT(DISTINCT player_id) as rb_count
        FROM team_rbs
        """

        result = self.db.fetch_one(query, (team, weeks))

        if not result or result[0] is None:
            return {
                "ngs_rb_efficiency": self.DEFAULT_RB_EFFICIENCY,
                "ngs_ryoe": self.DEFAULT_RYOE,
                "ngs_stacked_box_rate": self.DEFAULT_STACKED_BOX_RATE,
                "ngs_team_rb_count": self.DEFAULT_RB_COUNT,
            }

        efficiency, ryoe, stacked_box_rate, rb_count = result

        return {
            "ngs_rb_efficiency": float(efficiency or self.DEFAULT_RB_EFFICIENCY),
            "ngs_ryoe": float(ryoe or self.DEFAULT_RYOE),
            "ngs_stacked_box_rate": float(
                stacked_box_rate or self.DEFAULT_STACKED_BOX_RATE
            ),
            "ngs_team_rb_count": float(rb_count or self.DEFAULT_RB_COUNT),
        }

    def _get_receiving_features(
        self, team: str, weeks: list[tuple[int, int]]
    ) -> dict[str, float]:
        """Extract receiving NGS features (offensive).

        Args:
            team: Team abbreviation
            weeks: List of (season, week) tuples

        Returns:
            Dictionary with 4 receiving features
        """
        if not weeks:
            return {
                "ngs_separation": self.DEFAULT_SEPARATION,
                "ngs_yac_above_exp": self.DEFAULT_YAC_ABOVE_EXP,
                "ngs_cushion": self.DEFAULT_CUSHION,
                "ngs_team_wr_count": self.DEFAULT_WR_COUNT,
            }

        # Query receiving NGS data for team's WRs/TEs
        query = """
        WITH team_wrs AS (
            SELECT
                r.season,
                r.week,
                ngrc.player_id,
                ngrc.targets,
                ngrc.avg_separation,
                ngrc.avg_yac_above_expectation as yac_above_exp,
                ngrc.avg_cushion
            FROM nextgen_receiving ngrc
            INNER JOIN rosters r
                ON ngrc.player_id = r.player_id
                AND ngrc.season = r.season
                AND ngrc.week = r.week
            WHERE r.team = %s
              AND (r.season, r.week) = ANY(%s)
              AND ngrc.targets > 0
        )
        SELECT
            -- Weighted averages by targets
            SUM(avg_separation * targets) / NULLIF(SUM(targets), 0) as separation,
            SUM(yac_above_exp * targets) / NULLIF(SUM(targets), 0) as yac_above_exp,
            SUM(avg_cushion * targets) / NULLIF(SUM(targets), 0) as cushion,
            COUNT(DISTINCT player_id) as wr_count
        FROM team_wrs
        """

        result = self.db.fetch_one(query, (team, weeks))

        if not result or result[0] is None:
            return {
                "ngs_separation": self.DEFAULT_SEPARATION,
                "ngs_yac_above_exp": self.DEFAULT_YAC_ABOVE_EXP,
                "ngs_cushion": self.DEFAULT_CUSHION,
                "ngs_team_wr_count": self.DEFAULT_WR_COUNT,
            }

        separation, yac_above_exp, cushion, wr_count = result

        return {
            "ngs_separation": float(separation or self.DEFAULT_SEPARATION),
            "ngs_yac_above_exp": float(yac_above_exp or self.DEFAULT_YAC_ABOVE_EXP),
            "ngs_cushion": float(cushion or self.DEFAULT_CUSHION),
            "ngs_team_wr_count": float(wr_count or self.DEFAULT_WR_COUNT),
        }

    def _get_defensive_features(
        self, team: str, weeks: list[tuple[int, int]]
    ) -> dict[str, float]:
        """Extract defensive NGS features (opponent perspective).

        Computes NGS metrics ALLOWED to opponents (defense quality).

        Args:
            team: Team abbreviation (defense being evaluated)
            weeks: List of (season, week) tuples

        Returns:
            Dictionary with 10 defensive NGS features
        """
        if not weeks:
            return self._get_default_defensive_features()

        # Get opponent teams for each week
        opponent_query = """
        SELECT DISTINCT
            g.season,
            g.week,
            CASE
                WHEN g.home_team = %s THEN g.away_team
                WHEN g.away_team = %s THEN g.home_team
            END as opponent
        FROM games g
        WHERE (g.home_team = %s OR g.away_team = %s)
          AND (g.season, g.week) = ANY(%s)
          AND g.game_type = 'REG'
        """

        opponent_weeks = self.db.fetch_all(
            opponent_query, (team, team, team, team, weeks)
        )

        if not opponent_weeks:
            return self._get_default_defensive_features()

        # Aggregate defensive stats from opponents
        # Query 1: Passing stats allowed
        passing_allowed = self._get_passing_allowed(opponent_weeks)

        # Query 2: Rushing stats allowed
        rushing_allowed = self._get_rushing_allowed(opponent_weeks)

        # Query 3: Receiving stats allowed
        receiving_allowed = self._get_receiving_allowed(opponent_weeks)

        return {
            **passing_allowed,
            **rushing_allowed,
            **receiving_allowed,
        }

    def _get_passing_allowed(
        self, opponent_weeks: list[tuple[Any, ...]]
    ) -> dict[str, float]:
        """Get passing stats allowed to opponents."""
        totals = {
            "time_to_throw": 0.0,
            "cpoe": 0.0,
            "aggressiveness": 0.0,
            "adot": 0.0,
            "attempts": 0,
        }

        for row in opponent_weeks:
            season, week, opponent = row[0], row[1], row[2]

            query = """
            SELECT
                SUM(ngp.avg_time_to_throw * ngp.attempts) as weighted_ttt,
                SUM(ngp.completion_percentage_above_expectation * ngp.attempts) as weighted_cpoe,
                SUM(ngp.aggressiveness * ngp.attempts) as weighted_agg,
                SUM(ngp.avg_intended_air_yards * ngp.attempts) as weighted_adot,
                SUM(ngp.attempts) as total_attempts
            FROM nextgen_passing ngp
            INNER JOIN rosters r
                ON ngp.player_id = r.player_id
                AND ngp.season = r.season
                AND ngp.week = r.week
            WHERE r.team = %s
              AND r.season = %s
              AND r.week = %s
              AND ngp.attempts > 0
            """

            result = self.db.fetch_one(query, (opponent, season, week))

            if result and result[0] is not None:
                totals["time_to_throw"] += result[0] or 0.0
                totals["cpoe"] += result[1] or 0.0
                totals["aggressiveness"] += result[2] or 0.0
                totals["adot"] += result[3] or 0.0
                totals["attempts"] += result[4] or 0

        if totals["attempts"] == 0:
            return {
                "def_ngs_time_to_throw_allowed": self.DEFAULT_TIME_TO_THROW,
                "def_ngs_cpoe_allowed": self.DEFAULT_CPOE,
                "def_ngs_aggressiveness_allowed": self.DEFAULT_AGGRESSIVENESS,
                "def_ngs_adot_allowed": self.DEFAULT_ADOT,
            }

        return {
            "def_ngs_time_to_throw_allowed": totals["time_to_throw"]
            / totals["attempts"],
            "def_ngs_cpoe_allowed": totals["cpoe"] / totals["attempts"],
            "def_ngs_aggressiveness_allowed": totals["aggressiveness"]
            / totals["attempts"],
            "def_ngs_adot_allowed": totals["adot"] / totals["attempts"],
        }

    def _get_rushing_allowed(
        self, opponent_weeks: list[tuple[Any, ...]]
    ) -> dict[str, float]:
        """Get rushing stats allowed to opponents."""
        totals = {
            "efficiency": 0.0,
            "ryoe": 0.0,
            "stacked_box": 0.0,
            "carries": 0,
        }

        for row in opponent_weeks:
            season, week, opponent = row[0], row[1], row[2]

            query = """
            SELECT
                SUM(ngr.efficiency * ngr.carries) as weighted_eff,
                SUM(ngr.rush_yards_over_expected_per_att * ngr.carries) as weighted_ryoe,
                SUM(ngr.percent_attempts_gte_eight_defenders * ngr.carries) as weighted_stacked,
                SUM(ngr.carries) as total_carries
            FROM nextgen_rushing ngr
            INNER JOIN rosters r
                ON ngr.player_id = r.player_id
                AND ngr.season = r.season
                AND ngr.week = r.week
            WHERE r.team = %s
              AND r.season = %s
              AND r.week = %s
              AND ngr.carries > 0
            """

            result = self.db.fetch_one(query, (opponent, season, week))

            if result and result[0] is not None:
                totals["efficiency"] += result[0] or 0.0
                totals["ryoe"] += result[1] or 0.0
                totals["stacked_box"] += result[2] or 0.0
                totals["carries"] += result[3] or 0

        if totals["carries"] == 0:
            return {
                "def_ngs_efficiency_allowed": self.DEFAULT_RB_EFFICIENCY,
                "def_ngs_ryoe_allowed": self.DEFAULT_RYOE,
                "def_ngs_stacked_box_rate_against": self.DEFAULT_STACKED_BOX_RATE,
            }

        return {
            "def_ngs_efficiency_allowed": totals["efficiency"] / totals["carries"],
            "def_ngs_ryoe_allowed": totals["ryoe"] / totals["carries"],
            "def_ngs_stacked_box_rate_against": totals["stacked_box"]
            / totals["carries"],
        }

    def _get_receiving_allowed(
        self, opponent_weeks: list[tuple[Any, ...]]
    ) -> dict[str, float]:
        """Get receiving stats allowed to opponents."""
        totals = {
            "separation": 0.0,
            "yac_above_exp": 0.0,
            "cushion": 0.0,
            "targets": 0,
        }

        for row in opponent_weeks:
            season, week, opponent = row[0], row[1], row[2]

            query = """
            SELECT
                SUM(ngrc.avg_separation * ngrc.targets) as weighted_sep,
                SUM(ngrc.avg_yac_above_expectation * ngrc.targets) as weighted_yac,
                SUM(ngrc.avg_cushion * ngrc.targets) as weighted_cushion,
                SUM(ngrc.targets) as total_targets
            FROM nextgen_receiving ngrc
            INNER JOIN rosters r
                ON ngrc.player_id = r.player_id
                AND ngrc.season = r.season
                AND ngrc.week = r.week
            WHERE r.team = %s
              AND r.season = %s
              AND r.week = %s
              AND ngrc.targets > 0
            """

            result = self.db.fetch_one(query, (opponent, season, week))

            if result and result[0] is not None:
                totals["separation"] += result[0] or 0.0
                totals["yac_above_exp"] += result[1] or 0.0
                totals["cushion"] += result[2] or 0.0
                totals["targets"] += result[3] or 0

        if totals["targets"] == 0:
            return {
                "def_ngs_separation_allowed": self.DEFAULT_SEPARATION,
                "def_ngs_yac_above_exp_allowed": self.DEFAULT_YAC_ABOVE_EXP,
                "def_ngs_cushion_allowed": self.DEFAULT_CUSHION,
            }

        return {
            "def_ngs_separation_allowed": totals["separation"] / totals["targets"],
            "def_ngs_yac_above_exp_allowed": totals["yac_above_exp"]
            / totals["targets"],
            "def_ngs_cushion_allowed": totals["cushion"] / totals["targets"],
        }

    def _get_default_defensive_features(self) -> dict[str, float]:
        """Return default defensive features."""
        return {
            "def_ngs_cpoe_allowed": self.DEFAULT_CPOE,
            "def_ngs_time_to_throw_allowed": self.DEFAULT_TIME_TO_THROW,
            "def_ngs_separation_allowed": self.DEFAULT_SEPARATION,
            "def_ngs_yac_above_exp_allowed": self.DEFAULT_YAC_ABOVE_EXP,
            "def_ngs_cushion_allowed": self.DEFAULT_CUSHION,
            "def_ngs_ryoe_allowed": self.DEFAULT_RYOE,
            "def_ngs_efficiency_allowed": self.DEFAULT_RB_EFFICIENCY,
            "def_ngs_stacked_box_rate_against": self.DEFAULT_STACKED_BOX_RATE,
            "def_ngs_adot_allowed": self.DEFAULT_ADOT,
            "def_ngs_aggressiveness_allowed": self.DEFAULT_AGGRESSIVENESS,
        }
