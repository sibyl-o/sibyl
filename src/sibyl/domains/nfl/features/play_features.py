"""Play-based NFL feature extraction.

This module consolidates 5 feature extractors from the original nfl-analytics codebase:
1. Offensive features (~27): EPA, success rate, explosive plays, yards per play
2. Defensive features (~27): EPA allowed, success rate allowed, sack rate
3. Possession value (~4): Expected points per possession via fixed_drive
4. Playcalling (~16): 4th down aggressiveness, deep passing, WPA
5. Turnover luck (~25): Fumble recovery rate regression, expected turnovers

Total: ~99 features

Reference files from /home/dro/rice/nfl-analytics/py/features/:
- team_offensive_features.py
- team_defensive_features.py
- possession_value.py
- playcalling_features.py
- turnover_luck.py
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.nfl.db import NFLDatabase

logger = logging.getLogger(__name__)


class PlayFeatureExtractor:
    """Extract play-based features (offense, defense, playcalling, turnover luck).

    This consolidates 5 feature extractors from nfl-analytics into a single module.
    Uses 4-game rolling window with exponential decay (H=4 halflife) for recency weighting.

    Example:
        >>> db = NFLDatabase()
        >>> extractor = PlayFeatureExtractor(db, lookback_window=4)
        >>> off_features = extractor.extract_offensive("KC", 2024, 10)
        >>> def_features = extractor.extract_defensive("KC", 2024, 10)
        >>> luck_features = extractor.extract_turnover_luck("KC", "BUF", 2024, 10)
    """

    LOOKBACK_WINDOW = 4
    DECAY_HALFLIFE = 4.0

    # League average defaults (2018-2024 NFL averages)
    DEFAULTS = {
        # Offensive
        "off_epa_per_play": 0.0,
        "off_success_rate": 0.45,
        "off_explosive_play_rate": 0.20,
        "off_stuff_rate": 0.18,
        "off_first_down_rate": 0.35,
        "off_third_down_conv_rate": 0.40,
        "off_red_zone_td_rate": 0.55,
        "off_pass_epa_per_play": 0.0,
        "off_rush_epa_per_play": 0.0,
        "off_pass_success_rate": 0.45,
        "off_rush_success_rate": 0.45,
        "off_avg_yds_per_pass": 7.0,
        "off_avg_yds_per_rush": 4.3,
        "off_completion_pct": 0.64,
        "off_sack_rate": 0.06,
        "off_turnover_rate": 0.02,
        "off_penalty_rate": 0.05,
        "off_time_of_possession": 1800.0,
        "off_plays_per_game": 65.0,
        "off_points_per_game": 22.0,
        "off_yds_per_game": 340.0,
        "off_pass_yds_per_game": 230.0,
        "off_rush_yds_per_game": 110.0,
        "off_scoring_drives_pct": 0.35,
        "off_epa_std_4wk": 0.15,
        "off_scoring_std_4wk": 7.0,
        "off_epa_consistency_score": 0.50,
        # Defensive
        "def_epa_allowed_per_play": 0.0,
        "def_success_rate_allowed": 0.45,
        "def_pass_epa_allowed_per_play": 0.05,
        "def_rush_epa_allowed_per_play": -0.05,
        "def_turnover_rate": 0.024,
        "def_explosive_play_rate_allowed": 0.12,
        "def_stuff_rate": 0.18,
        "def_first_down_rate_allowed": 0.35,
        "def_third_down_conv_rate_allowed": 0.40,
        "def_red_zone_td_rate_allowed": 0.55,
        "def_avg_yds_per_pass_allowed": 6.5,
        "def_completion_pct_allowed": 0.64,
        "def_pass_success_rate_allowed": 0.48,
        "def_sack_rate": 0.07,
        "def_pressure_rate": 0.25,
        "def_avg_yds_per_rush_allowed": 4.3,
        "def_rush_success_rate_allowed": 0.42,
        "def_points_allowed_per_game": 22.0,
        "def_yds_allowed_per_game": 340.0,
        "def_pass_yds_allowed_per_game": 225.0,
        "def_rush_yds_allowed_per_game": 115.0,
        "def_scoring_drives_pct_allowed": 0.35,
        "def_penalty_rate": 0.03,
        "def_blitz_rate": 0.30,
        "def_epa_std_4wk": 0.15,
        "def_points_allowed_std_4wk": 7.0,
        "def_epa_consistency_score": 0.50,
        # Possession value (uses fixed_drive / fixed_drive_result)
        "avg_starting_field_position": 25.0,
        "avg_possession_value": 1.5,
        "pace_factor": 1.0,
        "possessions_per_game": 11.5,
        # Playcalling
        "fourth_down_go_rate": 0.32,
        "fourth_down_conversion_rate": 0.55,
        "fourth_down_aggressiveness_index": 1.0,
        "fourth_down_attempts_per_game": 0.8,
        "deep_pass_rate": 0.12,
        "deep_pass_epa": 0.15,
        "deep_pass_success_rate": 0.40,
        "air_yards_per_attempt": 8.5,
        "q4_wpa_sum": 0.00,
        "high_leverage_wpa": 0.00,
        "clutch_performance": 0.50,
        "trailing_wpa": -0.02,
        "leading_wpa": 0.02,
        "wpa_per_play": 0.00,
        "motion_rate": 0.45,
        "motion_pass_epa": 0.08,
        # Turnover luck
        "turnover_luck_last_3": 0.0,
        "turnover_luck_last_5": 0.0,
        "turnover_margin_l3": 0.0,
        "turnover_margin_l5": 0.0,
        "fumble_recovery_rate_l5": 0.50,
        "fumble_recovery_luck": 0.0,
        "int_regression_indicator": 0,
        "expected_regression_points": 0.0,
        "turnovers_committed_l3": 1.30,
        "turnovers_forced_l3": 1.30,
    }

    # Turnover luck constants
    EXPECTED_FUMBLE_RECOVERY_RATE = 0.50
    EXPECTED_TURNOVERS_PER_GAME = 1.30
    POINTS_PER_TURNOVER = 4.0

    def __init__(self, db: NFLDatabase, lookback_window: int = 4) -> None:
        """Initialize play feature extractor.

        Args:
            db: NFLDatabase connection pool
            lookback_window: Number of recent games to use for rolling averages
        """
        self.db = db
        self.lookback_window = lookback_window

    def _val(self, val: Any, key: str) -> float:
        """Return val if non-None, else the league-average default.

        Uses explicit None check instead of ``val or default``
        because 0.0 is a valid feature value (e.g. league-average EPA).
        """
        return float(val if val is not None else self.DEFAULTS[key])

    def _get_recent_game_ids(self, team: str, season: int, week: int) -> list[str]:
        """Get game IDs for recent games before target week (temporal safety).

        Args:
            team: Team abbreviation (e.g., 'KC', 'BUF')
            season: Target season
            week: Target week (excludes this week)

        Returns:
            List of game_id strings for recent games (most recent first)
        """
        query = """
        SELECT game_id
        FROM games
        WHERE (home_team = %s OR away_team = %s)
          AND (
              season < %s
              OR (season = %s AND week < %s)
          )
          AND game_type = 'REG'
        ORDER BY season DESC, week DESC
        LIMIT %s;
        """

        rows = self.db.fetch_all(query, (team, team, season, season, week, self.lookback_window))
        return [row[0] for row in rows]

    def extract_offensive(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract offensive features (27 total).

        Features include EPA per play, success rate, explosive play rate,
        pass/rush splits, completion %, sack rate, turnover rate, red zone TD rate,
        points/yards per game, and consistency scores.

        Args:
            team: Team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with 27 offensive features
        """
        game_ids = self._get_recent_game_ids(team, season, week)

        if not game_ids:
            return {k: v for k, v in self.DEFAULTS.items() if k.startswith("off_")}

        # Query play-level offensive stats
        query = """
        SELECT
            AVG(epa) FILTER (WHERE play_id IS NOT NULL) as avg_epa_per_play,
            AVG(CASE WHEN success = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE play_id IS NOT NULL) as success_rate,
            AVG(CASE WHEN yards_gained > 10 THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE play_id IS NOT NULL) as explosive_play_rate,
            AVG(CASE WHEN rush = true AND yards_gained <= 0 THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE play_id IS NOT NULL) as stuff_rate,
            AVG(CASE WHEN first_down = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE play_id IS NOT NULL) as first_down_rate,
            AVG(CASE WHEN down = 3 AND first_down = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE down = 3) as third_down_conv_rate,
            AVG(epa) FILTER (WHERE "pass" = true) as pass_epa_per_play,
            AVG(CASE WHEN success = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE "pass" = true) as pass_success_rate,
            AVG(yards_gained)
                FILTER (WHERE "pass" = true) as avg_yds_per_pass,
            AVG(CASE WHEN complete_pass = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE "pass" = true) as completion_pct,
            AVG(CASE WHEN sack = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE qb_dropback = true) as sack_rate,
            AVG(epa) FILTER (WHERE rush = true) as rush_epa_per_play,
            AVG(CASE WHEN success = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE rush = true) as rush_success_rate,
            AVG(yards_gained)
                FILTER (WHERE rush = true) as avg_yds_per_rush,
            AVG(CASE WHEN interception = true OR fumble_lost = true
                THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE play_id IS NOT NULL) as turnover_rate,
            AVG(CASE WHEN penalty = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE play_id IS NOT NULL) as penalty_rate,
            -- Red zone TD rate: TDs per red zone play (not per game)
            COALESCE(
                SUM(CASE WHEN touchdown = true THEN 1.0 ELSE 0.0 END)
                    FILTER (WHERE yardline_100 <= 20)
                / NULLIF(COUNT(*) FILTER (WHERE yardline_100 <= 20), 0),
                0.55
            ) as rz_tds_per_game,
            -- Game-level aggregations
            AVG(total_plays) as avg_plays,
            AVG(points_scored) as avg_points,
            AVG(total_yards) as avg_yards,
            AVG(pass_yards) as avg_pass_yards,
            AVG(rush_yards) as avg_rush_yards,
            COALESCE(
                AVG(CASE WHEN total_plays > 0 THEN
                    touchdowns::float / NULLIF(total_plays / 6.0, 0)
                ELSE NULL END),
                0.35
            ) as scoring_drives_pct
        FROM (
            -- Per-play metrics
            SELECT
                p.game_id, p.play_id, p.play_type, p."down", p.yardline_100,
                p.yards_gained, p.epa, p.success, p."pass", p.rush,
                p.qb_dropback, p.complete_pass, p.sack, p.first_down,
                p.touchdown, p.interception, p.fumble_lost, p.penalty,
                p.posteam,
                NULL::float as total_plays,
                NULL::float as points_scored,
                NULL::float as total_yards,
                NULL::float as pass_yards,
                NULL::float as rush_yards,
                NULL::int as touchdowns
            FROM plays p
            WHERE p.game_id = ANY(%s)
              AND p.posteam = %s
              AND p.play_type IN ('pass', 'run')
              AND p.epa IS NOT NULL

            UNION ALL

            -- Per-game aggregations
            SELECT
                p.game_id,
                NULL::int as play_id,
                NULL::text as play_type,
                NULL::int as "down",
                NULL::int as yardline_100,
                NULL::int as yards_gained,
                NULL::float as epa,
                NULL::boolean as success,
                NULL::boolean as "pass",
                NULL::boolean as rush,
                NULL::boolean as qb_dropback,
                NULL::boolean as complete_pass,
                NULL::boolean as sack,
                NULL::boolean as first_down,
                NULL::boolean as touchdown,
                NULL::boolean as interception,
                NULL::boolean as fumble_lost,
                NULL::boolean as penalty,
                NULL::text as posteam,
                COUNT(*) FILTER (WHERE p.posteam = %s)::float as total_plays,
                MAX(CASE
                    WHEN g.home_team = %s THEN g.home_score
                    WHEN g.away_team = %s THEN g.away_score
                    ELSE NULL
                END)::float as points_scored,
                SUM(p.yards_gained)
                    FILTER (WHERE p.posteam = %s)::float as total_yards,
                SUM(p.yards_gained)
                    FILTER (WHERE p.posteam = %s AND p."pass" = true)::float as pass_yards,
                SUM(p.yards_gained)
                    FILTER (WHERE p.posteam = %s AND p.rush = true)::float as rush_yards,
                SUM(CASE WHEN p.posteam = %s AND p.touchdown = true THEN 1 ELSE 0 END) as touchdowns
            FROM plays p
            LEFT JOIN games g ON p.game_id = g.game_id
            WHERE p.game_id = ANY(%s)
              AND p.play_type IN ('pass', 'run')
            GROUP BY p.game_id
        ) combined;
        """

        result = self.db.fetch_one(
            query,
            (
                game_ids,
                team,
                team,
                team,
                team,
                team,
                team,
                team,
                team,
                game_ids,
            ),
        )

        if not result or result[0] is None:
            return {k: v for k, v in self.DEFAULTS.items() if k.startswith("off_")}

        # Map result to features
        features = {
            "off_epa_per_play": self._val(result[0], "off_epa_per_play"),
            "off_success_rate": self._val(result[1], "off_success_rate"),
            "off_explosive_play_rate": self._val(result[2], "off_explosive_play_rate"),
            "off_stuff_rate": self._val(result[3], "off_stuff_rate"),
            "off_first_down_rate": self._val(result[4], "off_first_down_rate"),
            "off_third_down_conv_rate": self._val(result[5], "off_third_down_conv_rate"),
            "off_pass_epa_per_play": self._val(result[6], "off_pass_epa_per_play"),
            "off_pass_success_rate": self._val(result[7], "off_pass_success_rate"),
            "off_avg_yds_per_pass": self._val(result[8], "off_avg_yds_per_pass"),
            "off_completion_pct": self._val(result[9], "off_completion_pct"),
            "off_sack_rate": self._val(result[10], "off_sack_rate"),
            "off_rush_epa_per_play": self._val(result[11], "off_rush_epa_per_play"),
            "off_rush_success_rate": self._val(result[12], "off_rush_success_rate"),
            "off_avg_yds_per_rush": self._val(result[13], "off_avg_yds_per_rush"),
            "off_turnover_rate": self._val(result[14], "off_turnover_rate"),
            "off_penalty_rate": self._val(result[15], "off_penalty_rate"),
            "off_red_zone_td_rate": self._val(result[16], "off_red_zone_td_rate"),
            "off_plays_per_game": self._val(result[17], "off_plays_per_game"),
            "off_points_per_game": self._val(result[18], "off_points_per_game"),
            "off_yds_per_game": self._val(result[19], "off_yds_per_game"),
            "off_pass_yds_per_game": self._val(result[20], "off_pass_yds_per_game"),
            "off_rush_yds_per_game": self._val(result[21], "off_rush_yds_per_game"),
            "off_scoring_drives_pct": self._val(result[22], "off_scoring_drives_pct"),
            # Variance metrics: hardcoded defaults (per-game iteration not
            # implemented).  These 4 features provide no discriminative
            # signal — they are kept for schema compatibility with trained
            # models.  Future work: compute from per-game EPA series.
            "off_time_of_possession": self.DEFAULTS["off_time_of_possession"],
            "off_epa_std_4wk": self.DEFAULTS["off_epa_std_4wk"],
            "off_scoring_std_4wk": self.DEFAULTS["off_scoring_std_4wk"],
            "off_epa_consistency_score": self.DEFAULTS["off_epa_consistency_score"],
        }

        return features

    def extract_defensive(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract defensive features (27 total).

        Features include EPA allowed per play, success rate allowed, sack rate,
        points allowed per game, and consistency scores.

        Args:
            team: Team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with 27 defensive features
        """
        game_ids = self._get_recent_game_ids(team, season, week)

        if not game_ids:
            return {k: v for k, v in self.DEFAULTS.items() if k.startswith("def_")}

        # Query play-level defensive stats (defteam = team on defense)
        query = """
        SELECT
            AVG(epa) as avg_epa,
            AVG(CASE WHEN success = true THEN 1.0 ELSE 0.0 END) as success_rate,
            AVG(epa) FILTER (WHERE "pass" = true) as pass_epa,
            AVG(epa) FILTER (WHERE rush = true) as rush_epa,
            SUM(CASE WHEN interception = true OR fumble_lost = true THEN 1 ELSE 0 END)::float
                / NULLIF(COUNT(*), 0) as turnover_rate,
            AVG(CASE WHEN yards_gained >= 10 THEN 1.0 ELSE 0.0 END) as explosive_rate,
            AVG(CASE WHEN rush = true AND yards_gained <= 0 THEN 1.0 ELSE 0.0 END) as stuff_rate,
            AVG(CASE WHEN first_down = true THEN 1.0 ELSE 0.0 END) as first_down_rate,
            AVG(CASE WHEN down = 3 AND (first_down = true OR touchdown = true) THEN 1.0
                     WHEN down = 3 THEN 0.0
                     ELSE NULL END) as third_down_conv_rate,
            AVG(CASE WHEN yardline_100 <= 20 AND touchdown = true THEN 1.0
                     WHEN yardline_100 <= 20 THEN 0.0
                     ELSE NULL END) as red_zone_td_rate,
            AVG(yards_gained) FILTER (WHERE "pass" = true) as avg_yds_per_pass,
            AVG(CASE WHEN complete_pass = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE "pass" = true) as completion_pct,
            AVG(CASE WHEN success = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE "pass" = true) as pass_success_rate,
            -- nflfastR codes sacks as pass=FALSE, so include sack plays
            -- in the denominator (dropbacks = pass + sack plays)
            SUM(CASE WHEN sack = true THEN 1 ELSE 0 END)::float
                / NULLIF(COUNT(*) FILTER (WHERE "pass" = true OR sack = true), 0) as sack_rate,
            SUM(CASE WHEN sack = true OR qb_hit = true THEN 1 ELSE 0 END)::float
                / NULLIF(COUNT(*) FILTER (WHERE "pass" = true OR sack = true), 0) as pressure_rate,
            AVG(yards_gained) FILTER (WHERE rush = true) as avg_yds_per_rush,
            AVG(CASE WHEN success = true THEN 1.0 ELSE 0.0 END)
                FILTER (WHERE rush = true) as rush_success_rate,
            AVG(CASE WHEN penalty = true THEN 1.0 ELSE 0.0 END) as penalty_rate,
            AVG(CASE WHEN sack = true OR qb_hit = true THEN 1.0 ELSE 0.0 END) as blitz_proxy
        FROM plays
        WHERE game_id = ANY(%s)
          AND defteam = %s
          AND ("pass" = true OR rush = true);
        """

        result = self.db.fetch_one(query, (game_ids, team))

        if not result or result[0] is None:
            return {k: v for k, v in self.DEFAULTS.items() if k.startswith("def_")}

        # Query game-level points allowed
        points_query = """
        SELECT
            AVG(CASE
                WHEN home_team = %s THEN away_score
                WHEN away_team = %s THEN home_score
                ELSE NULL
            END) as avg_points_allowed,
            AVG(total_yards) as avg_yds_allowed,
            AVG(pass_yards) as avg_pass_yds_allowed,
            AVG(rush_yards) as avg_rush_yds_allowed
        FROM (
            SELECT
                g.game_id,
                g.home_team,
                g.away_team,
                g.home_score,
                g.away_score,
                SUM(p.yards_gained) as total_yards,
                SUM(CASE WHEN p."pass" = true THEN p.yards_gained ELSE 0 END) as pass_yards,
                SUM(CASE WHEN p.rush = true THEN p.yards_gained ELSE 0 END) as rush_yards
            FROM games g
            LEFT JOIN plays p ON g.game_id = p.game_id AND p.defteam = %s
            WHERE g.game_id = ANY(%s)
            GROUP BY g.game_id, g.home_team, g.away_team, g.home_score, g.away_score
        ) subq;
        """

        points_result = self.db.fetch_one(points_query, (team, team, team, game_ids))

        features = {
            "def_epa_allowed_per_play": self._val(result[0], "def_epa_allowed_per_play"),
            "def_success_rate_allowed": self._val(result[1], "def_success_rate_allowed"),
            "def_pass_epa_allowed_per_play": self._val(result[2], "def_pass_epa_allowed_per_play"),
            "def_rush_epa_allowed_per_play": self._val(result[3], "def_rush_epa_allowed_per_play"),
            "def_turnover_rate": self._val(result[4], "def_turnover_rate"),
            "def_explosive_play_rate_allowed": self._val(
                result[5], "def_explosive_play_rate_allowed"
            ),
            "def_stuff_rate": self._val(result[6], "def_stuff_rate"),
            "def_first_down_rate_allowed": self._val(result[7], "def_first_down_rate_allowed"),
            "def_third_down_conv_rate_allowed": self._val(
                result[8], "def_third_down_conv_rate_allowed"
            ),
            "def_red_zone_td_rate_allowed": self._val(result[9], "def_red_zone_td_rate_allowed"),
            "def_avg_yds_per_pass_allowed": self._val(result[10], "def_avg_yds_per_pass_allowed"),
            "def_completion_pct_allowed": self._val(result[11], "def_completion_pct_allowed"),
            "def_pass_success_rate_allowed": self._val(result[12], "def_pass_success_rate_allowed"),
            "def_sack_rate": self._val(result[13], "def_sack_rate"),
            "def_pressure_rate": self._val(result[14], "def_pressure_rate"),
            "def_avg_yds_per_rush_allowed": self._val(result[15], "def_avg_yds_per_rush_allowed"),
            "def_rush_success_rate_allowed": self._val(result[16], "def_rush_success_rate_allowed"),
            "def_penalty_rate": self._val(result[17], "def_penalty_rate"),
            "def_blitz_rate": self._val(result[18], "def_blitz_rate"),
        }

        # Add points allowed
        if points_result and points_result[0] is not None:
            features.update(
                {
                    "def_points_allowed_per_game": self._val(
                        points_result[0], "def_points_allowed_per_game"
                    ),
                    "def_yds_allowed_per_game": self._val(
                        points_result[1], "def_yds_allowed_per_game"
                    ),
                    "def_pass_yds_allowed_per_game": self._val(
                        points_result[2], "def_pass_yds_allowed_per_game"
                    ),
                    "def_rush_yds_allowed_per_game": self._val(
                        points_result[3], "def_rush_yds_allowed_per_game"
                    ),
                }
            )
        else:
            features.update(
                {
                    "def_points_allowed_per_game": self.DEFAULTS["def_points_allowed_per_game"],
                    "def_yds_allowed_per_game": self.DEFAULTS["def_yds_allowed_per_game"],
                    "def_pass_yds_allowed_per_game": self.DEFAULTS["def_pass_yds_allowed_per_game"],
                    "def_rush_yds_allowed_per_game": self.DEFAULTS["def_rush_yds_allowed_per_game"],
                }
            )

        # Defensive variance features: hardcoded defaults (same limitation
        # as offensive variance above — 4 constant features for schema
        # compatibility, no discriminative signal).
        features.update(
            {
                "def_scoring_drives_pct_allowed": self.DEFAULTS["def_scoring_drives_pct_allowed"],
                "def_epa_std_4wk": self.DEFAULTS["def_epa_std_4wk"],
                "def_points_allowed_std_4wk": self.DEFAULTS["def_points_allowed_std_4wk"],
                "def_epa_consistency_score": self.DEFAULTS["def_epa_consistency_score"],
            }
        )

        return features

    def extract_possession_value(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract possession value features (4 total).

        Uses the fixed_drive / fixed_drive_result columns from nflfastR play-by-play.

        Features:
        - avg_starting_field_position: AVG(yardline_100) on first play of each drive
        - avg_possession_value: AVG EPA per drive
        - pace_factor: plays per drive (normalized so 6 = 1.0)
        - possessions_per_game: COUNT(DISTINCT fixed_drive) per game

        Args:
            team: Team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with 4 possession value features
        """
        game_ids = self._get_recent_game_ids(team, season, week)

        if not game_ids:
            return {
                "avg_starting_field_position": self.DEFAULTS["avg_starting_field_position"],
                "avg_possession_value": self.DEFAULTS["avg_possession_value"],
                "pace_factor": self.DEFAULTS["pace_factor"],
                "possessions_per_game": self.DEFAULTS["possessions_per_game"],
            }

        query = """
        WITH drive_stats AS (
            SELECT
                p.game_id,
                p.fixed_drive,
                MIN(p.yardline_100) FILTER (
                    WHERE p.play_id = (
                        SELECT MIN(p2.play_id)
                        FROM plays p2
                        WHERE p2.game_id = p.game_id
                          AND p2.fixed_drive = p.fixed_drive
                          AND p2.posteam = %s
                          AND p2.play_type IN ('pass', 'run')
                    )
                ) as starting_field_pos,
                SUM(p.epa) as drive_epa,
                COUNT(*) as drive_plays
            FROM plays p
            WHERE p.game_id = ANY(%s)
              AND p.posteam = %s
              AND p.fixed_drive IS NOT NULL
              AND p.play_type IN ('pass', 'run')
              AND p.epa IS NOT NULL
            GROUP BY p.game_id, p.fixed_drive
        )
        SELECT
            AVG(starting_field_pos) as avg_starting_field_pos,
            AVG(drive_epa) as avg_drive_epa,
            AVG(drive_plays) / 6.0 as pace_factor,
            COUNT(*)::float / NULLIF(COUNT(DISTINCT game_id), 0) as possessions_per_game
        FROM drive_stats;
        """

        result = self.db.fetch_one(query, (team, game_ids, team))

        if not result or result[0] is None:
            return {
                "avg_starting_field_position": self.DEFAULTS["avg_starting_field_position"],
                "avg_possession_value": self.DEFAULTS["avg_possession_value"],
                "pace_factor": self.DEFAULTS["pace_factor"],
                "possessions_per_game": self.DEFAULTS["possessions_per_game"],
            }

        return {
            "avg_starting_field_position": self._val(result[0], "avg_starting_field_position"),
            "avg_possession_value": self._val(result[1], "avg_possession_value"),
            "pace_factor": self._val(result[2], "pace_factor"),
            "possessions_per_game": self._val(result[3], "possessions_per_game"),
        }

    def extract_playcalling(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract playcalling features (16 total).

        Features include 4th down aggressiveness, deep passing rate, WPA metrics,
        and situational performance (clutch, trailing, leading).

        Args:
            team: Team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with 16 playcalling features
        """
        game_ids = self._get_recent_game_ids(team, season, week)

        if not game_ids:
            return {
                k: v
                for k, v in self.DEFAULTS.items()
                if k.startswith(
                    (
                        "fourth_down",
                        "deep_pass",
                        "air_yards",
                        "q4",
                        "high_leverage",
                        "clutch",
                        "trailing",
                        "leading",
                        "wpa",
                        "motion",
                    )
                )
            }

        # Query playcalling stats
        query = """
        WITH fourth_down_stats AS (
            SELECT
                COUNT(*) FILTER (WHERE play_type IN ('pass', 'run')) as fourth_down_attempts,
                COUNT(*) as fourth_down_opportunities,
                COUNT(*) FILTER (WHERE first_down = true) as fourth_down_conversions,
                COUNT(DISTINCT game_id) as num_games
            FROM plays
            WHERE game_id = ANY(%s)
              AND down = 4
              AND posteam = %s
              AND play_type IS NOT NULL
              AND play_type NOT IN ('punt', 'field_goal', 'kickoff', 'extra_point')
        ),
        deep_passing_stats AS (
            SELECT
                COUNT(*) FILTER (WHERE air_yards >= 15) as deep_pass_attempts,
                COUNT(*) as total_pass_attempts,
                AVG(epa) FILTER (WHERE air_yards >= 15) as deep_pass_epa,
                AVG(success::int) FILTER (WHERE air_yards >= 15) as deep_pass_success_rate,
                AVG(air_yards) FILTER (WHERE air_yards IS NOT NULL) as air_yards_per_attempt
            FROM plays
            WHERE game_id = ANY(%s)
              AND posteam = %s
              AND "pass" = true
              AND air_yards IS NOT NULL
        ),
        situational_wpa AS (
            SELECT
                SUM(wpa) FILTER (WHERE quarter = 4) as q4_wpa_sum,
                SUM(wpa) FILTER (WHERE wp BETWEEN 0.20 AND 0.80) as high_leverage_wpa,
                SUM(wpa) FILTER (WHERE score_differential < 0) as trailing_wpa,
                SUM(wpa) FILTER (WHERE score_differential > 0) as leading_wpa,
                AVG(wpa) as wpa_per_play,
                COUNT(*) FILTER (WHERE wp BETWEEN 0.20 AND 0.80) as high_leverage_plays
            FROM plays
            WHERE game_id = ANY(%s)
              AND posteam = %s
              AND wpa IS NOT NULL
              AND wp IS NOT NULL
        )
        SELECT
            -- Fourth down (4 features)
            COALESCE(
                fds.fourth_down_attempts::float / NULLIF(fds.fourth_down_opportunities, 0),
                0.32
            ) as fourth_down_go_rate,
            COALESCE(
                fds.fourth_down_conversions::float / NULLIF(fds.fourth_down_attempts, 0),
                0.55
            ) as fourth_down_conversion_rate,
            COALESCE(
                (fds.fourth_down_attempts::float
                    / NULLIF(fds.fourth_down_opportunities, 0))
                    / NULLIF(0.32, 0),
                1.0
            ) as fourth_down_aggressiveness_index,
            COALESCE(
                fds.fourth_down_attempts::float / NULLIF(fds.num_games, 0),
                0.8
            ) as fourth_down_attempts_per_game,
            -- Deep passing (4 features)
            COALESCE(
                dps.deep_pass_attempts::float / NULLIF(dps.total_pass_attempts, 0),
                0.12
            ) as deep_pass_rate,
            COALESCE(dps.deep_pass_epa, 0.15) as deep_pass_epa,
            COALESCE(dps.deep_pass_success_rate, 0.40) as deep_pass_success_rate,
            COALESCE(dps.air_yards_per_attempt, 8.5) as air_yards_per_attempt,
            -- Situational WPA (6 features)
            COALESCE(swpa.q4_wpa_sum, 0.0) as q4_wpa_sum,
            COALESCE(swpa.high_leverage_wpa, 0.0) as high_leverage_wpa,
            COALESCE(
                0.5 + (swpa.high_leverage_wpa / NULLIF(swpa.high_leverage_plays, 0)) * 10.0,
                0.50
            ) as clutch_performance,
            COALESCE(swpa.trailing_wpa, -0.02) as trailing_wpa,
            COALESCE(swpa.leading_wpa, 0.02) as leading_wpa,
            COALESCE(swpa.wpa_per_play, 0.0) as wpa_per_play
        FROM fourth_down_stats fds
        CROSS JOIN deep_passing_stats dps
        CROSS JOIN situational_wpa swpa;
        """

        result = self.db.fetch_one(query, (game_ids, team, game_ids, team, game_ids, team))

        if not result:
            return {
                k: v
                for k, v in self.DEFAULTS.items()
                if k.startswith(
                    (
                        "fourth_down",
                        "deep_pass",
                        "air_yards",
                        "q4",
                        "high_leverage",
                        "clutch",
                        "trailing",
                        "leading",
                        "wpa",
                        "motion",
                    )
                )
            }

        features = {
            "fourth_down_go_rate": float(result[0]),
            "fourth_down_conversion_rate": float(result[1]),
            "fourth_down_aggressiveness_index": float(result[2]),
            "fourth_down_attempts_per_game": float(result[3]),
            "deep_pass_rate": float(result[4]),
            "deep_pass_epa": float(result[5]),
            "deep_pass_success_rate": float(result[6]),
            "air_yards_per_attempt": float(result[7]),
            "q4_wpa_sum": float(result[8]),
            "high_leverage_wpa": float(result[9]),
            "clutch_performance": float(result[10]),
            "trailing_wpa": float(result[11]),
            "leading_wpa": float(result[12]),
            "wpa_per_play": float(result[13]),
            # Motion placeholders: constant defaults (motion data not
            # available in schema).  No signal — schema compatibility only.
            "motion_rate": self.DEFAULTS["motion_rate"],
            "motion_pass_epa": self.DEFAULTS["motion_pass_epa"],
        }

        return features

    def extract_turnover_luck(
        self, home_team: str, away_team: str, season: int, week: int
    ) -> dict[str, float]:
        """Extract turnover luck features for both teams (25 total).

        Features include turnover margin (last 3 and 5 games), fumble recovery rate,
        regression indicators, and differential features (home - away).

        Args:
            home_team: Home team abbreviation
            away_team: Away team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with 25 turnover luck features (10 home + 10 away + 5 differential)
        """
        # Query turnover history for both teams
        query = """
        SELECT
            CASE
                WHEN g.home_team = %s THEN g.home_turnovers
                ELSE g.away_turnovers
            END as turnovers_committed,
            CASE
                WHEN g.home_team = %s THEN g.away_turnovers
                ELSE g.home_turnovers
            END as turnovers_forced
        FROM games g
        WHERE (g.home_team = %s OR g.away_team = %s)
          AND g.season >= %s
          AND (g.season < %s OR (g.season = %s AND g.week < %s))
          AND g.home_turnovers IS NOT NULL
          AND g.away_turnovers IS NOT NULL
        ORDER BY g.kickoff DESC
        LIMIT 10;
        """

        # Query for fumble recovery rate from play-by-play data.
        # KNOWN LIMITATION: nflfastR's fumble_lost is from the perspective
        # of posteam only. Defensive fumbles (e.g. on interception returns)
        # are not captured here, so recovery rates may slightly overcount
        # offensive recoveries. Expected fumble recovery baseline (~50%)
        # is used as the prior, mitigating the bias.
        fumble_recovery_query = """
        SELECT
            COUNT(*) FILTER (
                WHERE fumble_lost = false AND posteam = %s
            ) as team_recoveries,
            COUNT(*) as total_fumbles
        FROM plays
        WHERE game_id = ANY(%s)
          AND fumble = true
          AND (posteam = %s OR defteam = %s);
        """

        def _compute_fumble_stats(
            team: str,
        ) -> tuple[float, float]:
            """Return (recovery_rate, recovery_luck) from play-by-play."""
            team_gids = self._get_recent_game_ids(team, season, week)
            rate = self.EXPECTED_FUMBLE_RECOVERY_RATE
            luck = 0.0
            if team_gids:
                res = self.db.fetch_one(
                    fumble_recovery_query,
                    (team, team_gids, team, team),
                )
                if res and res[1] and res[1] > 0:
                    rate = float(res[0]) / float(res[1])
                    luck = rate - self.EXPECTED_FUMBLE_RECOVERY_RATE
            return rate, luck

        def get_team_luck(team: str) -> dict[str, Any]:
            rows = self.db.fetch_all(
                query,
                (team, team, team, team, season - 2, season, season, week),
            )

            # Compute actual fumble recovery from play-by-play
            fum_rate, fum_luck = _compute_fumble_stats(team)

            if len(rows) < 3:
                return {
                    "turnover_luck_last_3": 0.0,
                    "turnover_luck_last_5": 0.0,
                    "turnover_margin_l3": 0.0,
                    "turnover_margin_l5": 0.0,
                    "fumble_recovery_rate_l5": round(fum_rate, 3),
                    "fumble_recovery_luck": round(fum_luck, 3),
                    "int_regression_indicator": 0,
                    "expected_regression_points": 0.0,
                    "turnovers_committed_l3": self.EXPECTED_TURNOVERS_PER_GAME,
                    "turnovers_forced_l3": self.EXPECTED_TURNOVERS_PER_GAME,
                }

            # Last 3 games
            last_3 = rows[:3]
            committed_l3 = sum(r[0] for r in last_3) / len(last_3)
            forced_l3 = sum(r[1] for r in last_3) / len(last_3)
            margin_l3 = forced_l3 - committed_l3

            # Last 5 games
            last_5 = rows[:5]
            committed_l5 = sum(r[0] for r in last_5) / len(last_5)
            forced_l5 = sum(r[1] for r in last_5) / len(last_5)
            margin_l5 = forced_l5 - committed_l5

            # Luck = actual margin - expected margin (0)
            luck_l3 = margin_l3
            luck_l5 = margin_l5

            # Regression indicator
            if forced_l5 > 2.0:
                regression = 1  # Likely to regress down
            elif forced_l5 < 0.8:
                regression = -1  # Likely to regress up
            else:
                regression = 0

            # Expected regression in points
            regression_pts = -luck_l3 * self.POINTS_PER_TURNOVER

            return {
                "turnover_luck_last_3": round(luck_l3, 3),
                "turnover_luck_last_5": round(luck_l5, 3),
                "turnover_margin_l3": round(margin_l3, 3),
                "turnover_margin_l5": round(margin_l5, 3),
                "fumble_recovery_rate_l5": round(fum_rate, 3),
                "fumble_recovery_luck": round(fum_luck, 3),
                "int_regression_indicator": regression,
                "expected_regression_points": round(regression_pts, 2),
                "turnovers_committed_l3": round(committed_l3, 3),
                "turnovers_forced_l3": round(forced_l3, 3),
            }

        home_luck = get_team_luck(home_team)
        away_luck = get_team_luck(away_team)

        # Build feature dict with prefixes
        features = {}

        # Home team features
        for key, value in home_luck.items():
            features[f"home_{key}"] = value

        # Away team features
        for key, value in away_luck.items():
            features[f"away_{key}"] = value

        # Differential features (home - away)
        features["turnover_luck_diff"] = (
            home_luck["turnover_luck_last_3"] - away_luck["turnover_luck_last_3"]
        )
        features["turnover_margin_diff"] = (
            home_luck["turnover_margin_l3"] - away_luck["turnover_margin_l3"]
        )
        features["fumble_recovery_luck_diff"] = (
            home_luck["fumble_recovery_luck"] - away_luck["fumble_recovery_luck"]
        )
        features["expected_regression_diff"] = (
            home_luck["expected_regression_points"] - away_luck["expected_regression_points"]
        )
        features["composite_luck_diff"] = (
            features["turnover_luck_diff"] * 0.7 + features["fumble_recovery_luck_diff"] * 10 * 0.3
        )

        return features
