"""Opponent-adjusted feature extraction (DVOA, Strength of Victory/Schedule).

Consolidates two nfl-analytics modules:
- opponent_adjusted_features.py (DVOA-style EPA adjustment)
- opponent_strength.py (Strength of Victory/Schedule)

~69 features total:
- 7 DVOA features (opponent-adjusted EPA + approximations)
- 24 SoV/SoS features (12 per team: home/away)
- 38 opponent-adjusted splits (pass/rush/situational)
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


class OpponentFeatureExtractor:
    """Extract opponent-adjusted features with DVOA and Strength of Schedule.

    Combines DVOA-style opponent adjustments with Strength of Victory/Schedule
    metrics to provide context-aware team performance features.

    Key formulas:
    1. DVOA adjustment: adjusted_epa = raw_epa - (league_avg + opp_def_allowed)
    2. DVOA approx: (adjusted_epa - league_avg) / league_std * 100
    3. SoV: avg EPA of opponents in wins
    4. SoS: avg EPA of all opponents
    """

    LOOKBACK_WINDOW = 8
    DECAY_HALFLIFE = 4.0

    # League average EPA defaults (2018-2024 NFL averages)
    DEFAULT_LEAGUE_AVG_EPA = 0.00
    DEFAULT_LEAGUE_AVG_PASS_EPA = 0.05
    DEFAULT_LEAGUE_AVG_RUSH_EPA = -0.05
    DEFAULT_LEAGUE_STD_EPA = 0.10

    # Default opponent defensive EPA allowed (neutral/average defense)
    DEFAULT_OPP_DEF_EPA = 0.00
    DEFAULT_OPP_DEF_PASS_EPA = 0.05
    DEFAULT_OPP_DEF_RUSH_EPA = -0.05

    def __init__(self, db: Any, lookback_window: int = 8):
        """Initialize opponent feature extractor.

        Args:
            db: NFLDatabase instance
            lookback_window: Number of games for rolling averages (default: 8).
                Some internal queries use fixed windows (e.g., scoring
                efficiency uses full season-to-date) while exponential
                decay uses DECAY_HALFLIFE=4.  The lookback_window controls
                the maximum number of games fetched for weighted averages.
        """
        self.db = db
        self.lookback_window = lookback_window
        logger.info(
            f"Initialized OpponentFeatureExtractor "
            f"(lookback={self.lookback_window} games, halflife={self.DECAY_HALFLIFE})"
        )

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract all ~69 opponent-adjusted features for a game.

        Args:
            home_team: Home team abbreviation
            away_team: Away team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with ~69 features:
            - 7 DVOA features (off/pass/rush adjusted EPA + DVOA approx)
            - 24 SoV/SoS features (12 per team)
            - 38 opponent-adjusted splits (pass/rush/situational)
        """
        features = {}

        # Get league statistics (temporal safety: uses only prior data)
        league_stats = self._get_league_epa_stats(season, week)

        # Home team features
        home_dvoa = self._compute_dvoa_adjustments(home_team, away_team, season, week, league_stats)
        home_sov = self._compute_strength_of_victory(home_team, season, week)

        # NFL C3: Away DVOA was computed but discarded. Now captured for feature use.
        away_dvoa = self._compute_dvoa_adjustments(away_team, home_team, season, week, league_stats)
        away_sov = self._compute_strength_of_victory(away_team, season, week)

        # DVOA features (7) - using home team as primary
        features.update(
            {
                "off_epa_opponent_adjusted": home_dvoa["off_epa_opponent_adjusted"],
                "pass_epa_opponent_adjusted": home_dvoa["pass_epa_opponent_adjusted"],
                "rush_epa_opponent_adjusted": home_dvoa["rush_epa_opponent_adjusted"],
                "dvoa_off_approx": home_dvoa["dvoa_off_approx"],
                "dvoa_pass_approx": home_dvoa["dvoa_pass_approx"],
                "dvoa_rush_approx": home_dvoa["dvoa_rush_approx"],
                "dvoa_def_approx": home_dvoa["dvoa_def_approx"],
            }
        )

        # Away team DVOA features (7) — symmetric to home team
        features.update(
            {
                "away_off_epa_opponent_adj": away_dvoa["off_epa_opponent_adjusted"],
                "away_pass_epa_opponent_adj": away_dvoa["pass_epa_opponent_adjusted"],
                "away_rush_epa_opponent_adj": away_dvoa["rush_epa_opponent_adjusted"],
                "away_dvoa_off_approx": away_dvoa["dvoa_off_approx"],
                "away_dvoa_pass_approx": away_dvoa["dvoa_pass_approx"],
                "away_dvoa_rush_approx": away_dvoa["dvoa_rush_approx"],
                "away_dvoa_def_approx": away_dvoa["dvoa_def_approx"],
            }
        )

        # SoV/SoS features (24 = 12 per team + 3 differentials)
        # Home team (6 base features)
        features["sov_home"] = home_sov["strength_of_victory"]
        features["sos_home"] = home_sov["strength_of_schedule"]
        features["win_rate_l6_home"] = home_sov["win_rate_l6"]
        features["avg_margin_l6_home"] = home_sov["avg_margin_l6"]
        features["sov_indicator_home"] = home_sov["sov_indicator"]
        features["games_played_home"] = home_sov["games_played"]

        # Away team (6 base features)
        features["sov_away"] = away_sov["strength_of_victory"]
        features["sos_away"] = away_sov["strength_of_schedule"]
        features["win_rate_l6_away"] = away_sov["win_rate_l6"]
        features["avg_margin_l6_away"] = away_sov["avg_margin_l6"]
        features["sov_indicator_away"] = away_sov["sov_indicator"]
        features["games_played_away"] = away_sov["games_played"]

        # Differentials (3)
        features["sov_diff"] = home_sov["strength_of_victory"] - away_sov["strength_of_victory"]
        features["sos_diff"] = home_sov["strength_of_schedule"] - away_sov["strength_of_schedule"]
        features["win_rate_diff"] = home_sov["win_rate_l6"] - away_sov["win_rate_l6"]

        # Opponent-adjusted splits (38 features)
        home_splits = self._compute_opponent_adjusted_splits(home_team, away_team, season, week)
        features.update(home_splits)

        return features

    def _compute_dvoa_adjustments(
        self,
        team: str,
        opponent: str,
        season: int,
        week: int,
        league_stats: dict[str, float],
    ) -> dict[str, float]:
        """Compute DVOA-style opponent quality adjustments (~7 features).

        Args:
            team: Team abbreviation
            opponent: Opponent team abbreviation
            season: Season year
            week: Week number
            league_stats: League-wide EPA statistics

        Returns:
            Dictionary with 7 DVOA features
        """
        # Get team's raw offensive EPA
        team_raw = self._compute_team_raw_epa(team, season, week)

        # Get opponent's defensive EPA allowed
        opp_def = self._compute_opponent_defensive_epa(opponent, season, week)

        # Compute opponent-adjusted EPA
        # Formula: adjusted = raw - (league_avg + opp_def_allowed)
        off_epa_adjusted = team_raw["raw_off_epa"] - (
            league_stats["league_avg_epa"] + opp_def["opp_def_epa_allowed"]
        )

        pass_epa_adjusted = team_raw["raw_pass_epa"] - (
            league_stats["league_avg_pass_epa"] + opp_def["opp_def_pass_epa_allowed"]
        )

        rush_epa_adjusted = team_raw["raw_rush_epa"] - (
            league_stats["league_avg_rush_epa"] + opp_def["opp_def_rush_epa_allowed"]
        )

        # Compute DVOA approximations (percentage above/below league average)
        dvoa_off = self._compute_dvoa_approximation(
            off_epa_adjusted, league_stats["league_avg_epa"], league_stats["league_std_epa"]
        )

        dvoa_pass = self._compute_dvoa_approximation(
            pass_epa_adjusted,
            league_stats["league_avg_pass_epa"],
            league_stats["league_std_pass_epa"],
        )

        dvoa_rush = self._compute_dvoa_approximation(
            rush_epa_adjusted,
            league_stats["league_avg_rush_epa"],
            league_stats["league_std_rush_epa"],
        )

        # Defensive DVOA (opponent perspective, flip sign so positive = good defense)
        opp_def_epa_adjusted = -opp_def["opp_def_epa_allowed"]
        dvoa_def = self._compute_dvoa_approximation(
            opp_def_epa_adjusted, league_stats["league_avg_epa"], league_stats["league_std_epa"]
        )

        return {
            "off_epa_opponent_adjusted": float(off_epa_adjusted),
            "pass_epa_opponent_adjusted": float(pass_epa_adjusted),
            "rush_epa_opponent_adjusted": float(rush_epa_adjusted),
            "dvoa_off_approx": float(dvoa_off),
            "dvoa_pass_approx": float(dvoa_pass),
            "dvoa_rush_approx": float(dvoa_rush),
            "dvoa_def_approx": float(dvoa_def),
        }

    def _compute_strength_of_victory(self, team: str, season: int, week: int) -> dict[str, float]:
        """Compute Strength of Victory/Schedule features (~6 features per team).

        Args:
            team: Team abbreviation
            season: Season year
            week: Week number (features use only prior games)

        Returns:
            Dictionary with SoV features
        """
        query = """
        WITH team_games AS (
            SELECT
                g.game_id,
                g.season,
                g.week,
                g.kickoff,
                g.home_team,
                g.away_team,
                g.home_score,
                g.away_score,
                CASE
                    WHEN g.home_team = %s THEN 'home'
                    ELSE 'away'
                END as team_side,
                CASE
                    WHEN g.home_team = %s THEN g.away_team
                    ELSE g.home_team
                END as opponent,
                CASE
                    WHEN g.home_team = %s THEN g.home_score
                    ELSE g.away_score
                END as team_score,
                CASE
                    WHEN g.home_team = %s THEN g.away_score
                    ELSE g.home_score
                END as opponent_score,
                CASE
                    WHEN g.home_team = %s AND g.home_score > g.away_score THEN 1
                    WHEN g.away_team = %s AND g.away_score > g.home_score THEN 1
                    ELSE 0
                END as is_win
            FROM games g
            WHERE (g.home_team = %s OR g.away_team = %s)
              AND (g.season < %s OR (g.season = %s AND g.week < %s))
              AND g.home_score IS NOT NULL
              AND g.away_score IS NOT NULL
              AND g.game_type = 'REG'
            ORDER BY g.kickoff DESC
            LIMIT %s
        ),
        opponent_ratings AS (
            SELECT
                tg.game_id,
                tg.opponent,
                tg.is_win,
                tg.team_score - tg.opponent_score as margin,
                COALESCE(
                    (SELECT AVG(p.epa)
                     FROM plays p
                     WHERE p.game_id = tg.game_id
                       AND p.posteam = tg.opponent
                       AND p.epa IS NOT NULL),
                    0.0
                ) as opponent_off_epa
            FROM team_games tg
        )
        SELECT
            COUNT(*) as games_played,
            SUM(is_win) as wins,
            AVG(margin) as avg_margin,
            AVG(CASE WHEN is_win = 1 THEN margin ELSE NULL END) as avg_win_margin,
            AVG(CASE WHEN is_win = 1 THEN opponent_off_epa ELSE NULL END) as strength_of_victory,
            AVG(opponent_off_epa) as strength_of_schedule
        FROM opponent_ratings;
        """

        try:
            result = self.db.fetch_one(
                query,
                (team, team, team, team, team, team, team, team, season, season, week, 6),
            )

            if result is None or result[0] == 0:
                return self._neutral_sov_features()

            games_played = int(result[0]) if result[0] is not None else 0
            wins = int(result[1]) if result[1] is not None else 0
            avg_margin = float(result[2]) if result[2] is not None else 0.0
            sov = float(result[4]) if result[4] is not None else 0.0
            sos = float(result[5]) if result[5] is not None else 0.0

            win_rate = wins / games_played if games_played > 0 else 0.5

            # SoV indicator: positive = quality wins, negative = weak opponent wins
            sov_indicator = 1 if sov > 0.05 else (-1 if sov < -0.05 else 0)

            return {
                "strength_of_victory": round(sov, 4),
                "strength_of_schedule": round(sos, 4),
                "win_rate_l6": round(win_rate, 3),
                "avg_margin_l6": round(avg_margin, 2),
                "sov_indicator": sov_indicator,
                "games_played": games_played,
            }

        except Exception as e:
            logger.warning(f"SoV query failed for {team}: {e}")
            return self._neutral_sov_features()

    def _compute_opponent_adjusted_splits(
        self, team: str, opponent: str, season: int, week: int
    ) -> dict[str, float]:
        """Compute opponent-adjusted pass/rush/situational splits (38 features).

        Groups:
        - EPA by down: 8 features (pass/rush × 4 downs)
        - Red zone: 4 features (td_rate, epa, pass_rate, rush_rate)
        - Third down: 4 features (conv_rate, epa, pass_rate, rush_rate)
        - Early/late down splits: 6 features (early/late × off/pass/rush EPA)
        - Scoring efficiency: 4 features (pts_per_drive, td_rate, fg_rate, turnover_rate)
        - Pass/rush ratio adjustments: 4 features
          (pass_rate, neutral_pass, pass_over_expected, rush_eff)
        - Home/away differentials: 8 features (key splits × home-away delta)

        All adjusted by opponent defensive performance with exponential decay.

        Args:
            team: Team abbreviation
            opponent: Opponent team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with 38 opponent-adjusted split features
        """
        features = self._default_split_features()

        # Get team's recent games and opponent's defensive profile
        team_games = self._get_recent_games(team, season, week)
        opp_games = self._get_recent_games(opponent, season, week)

        if not team_games:
            return features

        team_game_ids = [g[0] for g in team_games]
        opp_game_ids = [g[0] for g in opp_games] if opp_games else []

        # --- Block 1: EPA by down (8 features) ---
        team_by_down = self._query_epa_by_down(team_game_ids, team, is_offense=True)
        opp_def_by_down = (
            self._query_epa_by_down(opp_game_ids, opponent, is_offense=False)
            if opp_game_ids
            else {}
        )

        for down in [1, 2, 3, 4]:
            down_label = f"{down}d"
            for play_type in ["pass", "rush"]:
                key = f"opp_adj_{play_type}_epa_{down_label}"
                team_val = team_by_down.get((down, play_type), 0.0)
                opp_val = opp_def_by_down.get((down, play_type), 0.0)
                features[key] = round(team_val - opp_val, 4)

        # --- Block 2: Red zone features (4 features) ---
        team_rz = self._query_red_zone_stats(team_game_ids, team, is_offense=True)
        opp_rz = (
            self._query_red_zone_stats(opp_game_ids, opponent, is_offense=False)
            if opp_game_ids
            else self._default_rz_stats()
        )

        features["opp_adj_rz_td_rate"] = round(team_rz["td_rate"] - opp_rz["td_rate"], 4)
        features["opp_adj_rz_epa"] = round(team_rz["epa"] - opp_rz["epa"], 4)
        features["opp_adj_rz_pass_rate"] = round(team_rz["pass_rate"], 4)
        features["opp_adj_rz_rush_rate"] = round(team_rz["rush_rate"], 4)

        # --- Block 3: Third down features (4 features) ---
        team_3d = self._query_third_down_stats(team_game_ids, team, is_offense=True)
        opp_3d = (
            self._query_third_down_stats(opp_game_ids, opponent, is_offense=False)
            if opp_game_ids
            else self._default_3d_stats()
        )

        features["opp_adj_3d_conv_rate"] = round(team_3d["conv_rate"] - opp_3d["conv_rate"], 4)
        features["opp_adj_3d_epa"] = round(team_3d["epa"] - opp_3d["epa"], 4)
        features["opp_adj_3d_pass_rate"] = round(team_3d["pass_rate"], 4)
        features["opp_adj_3d_rush_rate"] = round(team_3d["rush_rate"], 4)

        # --- Block 4: Early/late down splits (6 features) ---
        team_early = self._query_down_group_epa(team_game_ids, team, downs=[1, 2], is_offense=True)
        team_late = self._query_down_group_epa(team_game_ids, team, downs=[3, 4], is_offense=True)
        opp_early = (
            self._query_down_group_epa(opp_game_ids, opponent, downs=[1, 2], is_offense=False)
            if opp_game_ids
            else {"off_epa": 0.0, "pass_epa": 0.0, "rush_epa": 0.0}
        )
        opp_late = (
            self._query_down_group_epa(opp_game_ids, opponent, downs=[3, 4], is_offense=False)
            if opp_game_ids
            else {"off_epa": 0.0, "pass_epa": 0.0, "rush_epa": 0.0}
        )

        features["opp_adj_early_down_epa"] = round(team_early["off_epa"] - opp_early["off_epa"], 4)
        features["opp_adj_early_down_pass_epa"] = round(
            team_early["pass_epa"] - opp_early["pass_epa"], 4
        )
        features["opp_adj_early_down_rush_epa"] = round(
            team_early["rush_epa"] - opp_early["rush_epa"], 4
        )
        features["opp_adj_late_down_epa"] = round(team_late["off_epa"] - opp_late["off_epa"], 4)
        features["opp_adj_late_down_pass_epa"] = round(
            team_late["pass_epa"] - opp_late["pass_epa"], 4
        )
        features["opp_adj_late_down_rush_epa"] = round(
            team_late["rush_epa"] - opp_late["rush_epa"], 4
        )

        # --- Block 5: Scoring efficiency (4 features) ---
        team_scoring = self._query_scoring_efficiency(team_game_ids, team)
        opp_scoring = (
            self._query_scoring_efficiency_defense(opp_game_ids, opponent)
            if opp_game_ids
            else {"pts_per_drive": 2.0, "td_rate": 0.22, "fg_rate": 0.15, "turnover_rate": 0.10}
        )

        features["opp_adj_pts_per_drive"] = round(
            team_scoring["pts_per_drive"] - opp_scoring["pts_per_drive"], 4
        )
        features["opp_adj_td_rate"] = round(team_scoring["td_rate"] - opp_scoring["td_rate"], 4)
        features["opp_adj_fg_rate"] = round(team_scoring["fg_rate"] - opp_scoring["fg_rate"], 4)
        features["opp_adj_turnover_rate"] = round(
            team_scoring["turnover_rate"] - opp_scoring["turnover_rate"], 4
        )

        # --- Block 6: Pass/rush ratio adjustments (4 features) ---
        ratio_stats = self._query_pass_rush_ratios(team_game_ids, team)
        features["opp_adj_pass_rate"] = round(ratio_stats["pass_rate"], 4)
        features["opp_adj_neutral_pass_rate"] = round(ratio_stats["neutral_pass_rate"], 4)
        features["opp_adj_pass_over_expected"] = round(
            ratio_stats["pass_rate"] - ratio_stats["neutral_pass_rate"], 4
        )
        features["opp_adj_rush_efficiency"] = round(ratio_stats["rush_efficiency"], 4)

        # --- Block 7: Home/away differentials (8 features) ---
        home_splits = self._query_home_away_epa(team_game_ids, team, is_home=True)
        away_splits = self._query_home_away_epa(team_game_ids, team, is_home=False)

        features["opp_adj_home_away_off_epa_diff"] = round(
            home_splits["off_epa"] - away_splits["off_epa"], 4
        )
        features["opp_adj_home_away_pass_epa_diff"] = round(
            home_splits["pass_epa"] - away_splits["pass_epa"], 4
        )
        features["opp_adj_home_away_rush_epa_diff"] = round(
            home_splits["rush_epa"] - away_splits["rush_epa"], 4
        )
        features["opp_adj_home_away_success_rate_diff"] = round(
            home_splits["success_rate"] - away_splits["success_rate"], 4
        )
        features["opp_adj_home_rz_td_rate"] = round(home_splits.get("rz_td_rate", 0.0), 4)
        features["opp_adj_away_rz_td_rate"] = round(away_splits.get("rz_td_rate", 0.0), 4)
        features["opp_adj_home_3d_conv_rate"] = round(home_splits.get("third_down_conv", 0.0), 4)
        features["opp_adj_away_3d_conv_rate"] = round(away_splits.get("third_down_conv", 0.0), 4)

        return features

    # ------------------------------------------------------------------
    # Query helpers for opponent-adjusted splits
    # ------------------------------------------------------------------

    def _query_epa_by_down(
        self, game_ids: list[str], team: str, *, is_offense: bool
    ) -> dict[tuple[int, str], float]:
        """Query EPA split by down and play type.

        Returns:
            Dict mapping (down, play_type) -> average EPA
        """
        if not game_ids:
            return {}

        team_col = "posteam" if is_offense else "defteam"
        query = f"""
        SELECT
            "down",
            CASE WHEN "pass" = true THEN 'pass' ELSE 'rush' END as play_type,
            AVG(epa) as avg_epa
        FROM plays
        WHERE game_id = ANY(%s)
          AND {team_col} = %s
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL
          AND "down" BETWEEN 1 AND 4
        GROUP BY "down", 2;
        """

        try:
            rows = self.db.fetch_all(query, (game_ids, team))
            if not rows:
                return {}
            return {(int(r[0]), r[1]): float(r[2]) for r in rows}
        except Exception as e:
            logger.warning(f"EPA by down query failed for {team}: {e}")
            return {}

    def _query_red_zone_stats(
        self, game_ids: list[str], team: str, *, is_offense: bool
    ) -> dict[str, float]:
        """Query red zone (yardline_100 <= 20) statistics."""
        if not game_ids:
            return self._default_rz_stats()

        team_col = "posteam" if is_offense else "defteam"
        query = f"""
        SELECT
            AVG(CASE WHEN touchdown = true THEN 1.0 ELSE 0.0 END) as td_rate,
            AVG(epa) as avg_epa,
            AVG(CASE WHEN "pass" = true THEN 1.0 ELSE 0.0 END) as pass_rate,
            AVG(CASE WHEN rush = true THEN 1.0 ELSE 0.0 END) as rush_rate
        FROM plays
        WHERE game_id = ANY(%s)
          AND {team_col} = %s
          AND yardline_100 <= 20
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL;
        """

        try:
            result = self.db.fetch_one(query, (game_ids, team))
            if result and result[0] is not None:
                return {
                    "td_rate": float(result[0]),
                    "epa": float(result[1] or 0.0),
                    "pass_rate": float(result[2] or 0.5),
                    "rush_rate": float(result[3] or 0.5),
                }
        except Exception as e:
            logger.warning(f"Red zone query failed for {team}: {e}")

        return self._default_rz_stats()

    def _query_third_down_stats(
        self, game_ids: list[str], team: str, *, is_offense: bool
    ) -> dict[str, float]:
        """Query third down statistics."""
        if not game_ids:
            return self._default_3d_stats()

        team_col = "posteam" if is_offense else "defteam"
        query = f"""
        SELECT
            AVG(CASE WHEN third_down_converted = true THEN 1.0 ELSE 0.0 END) as conv_rate,
            AVG(epa) as avg_epa,
            AVG(CASE WHEN "pass" = true THEN 1.0 ELSE 0.0 END) as pass_rate,
            AVG(CASE WHEN rush = true THEN 1.0 ELSE 0.0 END) as rush_rate
        FROM plays
        WHERE game_id = ANY(%s)
          AND {team_col} = %s
          AND "down" = 3
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL;
        """

        try:
            result = self.db.fetch_one(query, (game_ids, team))
            if result and result[0] is not None:
                return {
                    "conv_rate": float(result[0]),
                    "epa": float(result[1] or 0.0),
                    "pass_rate": float(result[2] or 0.5),
                    "rush_rate": float(result[3] or 0.5),
                }
        except Exception as e:
            logger.warning(f"Third down query failed for {team}: {e}")

        return self._default_3d_stats()

    def _query_down_group_epa(
        self,
        game_ids: list[str],
        team: str,
        downs: list[int],
        *,
        is_offense: bool,
    ) -> dict[str, float]:
        """Query EPA for a group of downs (early=[1,2] or late=[3,4])."""
        if not game_ids:
            return {"off_epa": 0.0, "pass_epa": 0.0, "rush_epa": 0.0}

        team_col = "posteam" if is_offense else "defteam"
        query = f"""
        SELECT
            AVG(epa) as off_epa,
            AVG(CASE WHEN "pass" = true THEN epa ELSE NULL END) as pass_epa,
            AVG(CASE WHEN rush = true THEN epa ELSE NULL END) as rush_epa
        FROM plays
        WHERE game_id = ANY(%s)
          AND {team_col} = %s
          AND "down" = ANY(%s)
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL;
        """

        try:
            result = self.db.fetch_one(query, (game_ids, team, downs))
            if result and result[0] is not None:
                return {
                    "off_epa": float(result[0]),
                    "pass_epa": float(result[1] or 0.0),
                    "rush_epa": float(result[2] or 0.0),
                }
        except Exception as e:
            logger.warning(f"Down group EPA query failed for {team}: {e}")

        return {"off_epa": 0.0, "pass_epa": 0.0, "rush_epa": 0.0}

    def _query_scoring_efficiency(self, game_ids: list[str], team: str) -> dict[str, float]:
        """Query offensive scoring efficiency stats."""
        if not game_ids:
            return {"pts_per_drive": 2.0, "td_rate": 0.22, "fg_rate": 0.15, "turnover_rate": 0.10}

        query = """
        SELECT
            AVG(CASE WHEN touchdown = true THEN 1.0 ELSE 0.0 END) as td_rate,
            AVG(CASE WHEN field_goal_result = 'made' THEN 1.0 ELSE 0.0 END) as fg_rate,
            AVG(CASE WHEN interception = true OR fumble_lost = true
                THEN 1.0 ELSE 0.0 END) as to_rate
        FROM plays
        WHERE game_id = ANY(%s)
          AND posteam = %s
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL;
        """

        try:
            result = self.db.fetch_one(query, (game_ids, team))
            if result and result[0] is not None:
                td_rate = float(result[0])
                fg_rate = float(result[1] or 0.0)
                to_rate = float(result[2] or 0.0)
                # Approximate pts_per_drive: ~7*TD + 3*FG, scaled per play → per ~6 plays per drive.
                # This is an estimate — actual pts/drive requires drive-level data
                # (not available in the current schema).  The 6 plays/drive
                # multiplier is the NFL average; real values range 5-8.
                pts_per_drive = (7.0 * td_rate + 3.0 * fg_rate) * 6.0
                return {
                    "pts_per_drive": round(pts_per_drive, 4),
                    "td_rate": round(td_rate, 4),
                    "fg_rate": round(fg_rate, 4),
                    "turnover_rate": round(to_rate, 4),
                }
        except Exception as e:
            logger.warning(f"Scoring efficiency query failed for {team}: {e}")

        return {"pts_per_drive": 2.0, "td_rate": 0.22, "fg_rate": 0.15, "turnover_rate": 0.10}

    def _query_scoring_efficiency_defense(self, game_ids: list[str], team: str) -> dict[str, float]:
        """Query defensive scoring efficiency (what the defense allows)."""
        if not game_ids:
            return {"pts_per_drive": 2.0, "td_rate": 0.22, "fg_rate": 0.15, "turnover_rate": 0.10}

        query = """
        SELECT
            AVG(CASE WHEN touchdown = true THEN 1.0 ELSE 0.0 END) as td_rate,
            AVG(CASE WHEN field_goal_result = 'made' THEN 1.0 ELSE 0.0 END) as fg_rate,
            AVG(CASE WHEN interception = true OR fumble_lost = true
                THEN 1.0 ELSE 0.0 END) as to_rate
        FROM plays
        WHERE game_id = ANY(%s)
          AND defteam = %s
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL;
        """

        try:
            result = self.db.fetch_one(query, (game_ids, team))
            if result and result[0] is not None:
                td_rate = float(result[0])
                fg_rate = float(result[1] or 0.0)
                to_rate = float(result[2] or 0.0)
                pts_per_drive = (7.0 * td_rate + 3.0 * fg_rate) * 6.0
                return {
                    "pts_per_drive": round(pts_per_drive, 4),
                    "td_rate": round(td_rate, 4),
                    "fg_rate": round(fg_rate, 4),
                    "turnover_rate": round(to_rate, 4),
                }
        except Exception as e:
            logger.warning(f"Defensive scoring query failed for {team}: {e}")

        return {"pts_per_drive": 2.0, "td_rate": 0.22, "fg_rate": 0.15, "turnover_rate": 0.10}

    def _query_pass_rush_ratios(self, game_ids: list[str], team: str) -> dict[str, float]:
        """Query pass/rush ratio stats."""
        if not game_ids:
            return {
                "pass_rate": 0.58,
                "neutral_pass_rate": 0.55,
                "rush_efficiency": 0.0,
            }

        query = """
        SELECT
            AVG(CASE WHEN "pass" = true THEN 1.0 ELSE 0.0 END) as pass_rate,
            AVG(CASE WHEN "pass" = true AND score_differential BETWEEN -7 AND 7
                      AND half_seconds_remaining > 300
                 THEN 1.0
                 WHEN rush = true AND score_differential BETWEEN -7 AND 7
                      AND half_seconds_remaining > 300
                 THEN 0.0
                 ELSE NULL END) as neutral_pass_rate,
            AVG(CASE WHEN rush = true THEN epa ELSE NULL END) as rush_epa
        FROM plays
        WHERE game_id = ANY(%s)
          AND posteam = %s
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL;
        """

        try:
            result = self.db.fetch_one(query, (game_ids, team))
            if result and result[0] is not None:
                return {
                    "pass_rate": float(result[0]),
                    "neutral_pass_rate": float(result[1] or result[0]),
                    "rush_efficiency": float(result[2] or 0.0),
                }
        except Exception as e:
            logger.warning(f"Pass/rush ratio query failed for {team}: {e}")

        return {
            "pass_rate": 0.58,
            "neutral_pass_rate": 0.55,
            "rush_efficiency": 0.0,
        }

    def _query_home_away_epa(
        self, game_ids: list[str], team: str, *, is_home: bool
    ) -> dict[str, float]:
        """Query EPA splits for home vs away games only."""
        defaults = {
            "off_epa": 0.0,
            "pass_epa": 0.0,
            "rush_epa": 0.0,
            "success_rate": 0.45,
            "rz_td_rate": 0.0,
            "third_down_conv": 0.0,
        }
        if not game_ids:
            return defaults

        # Filter game_ids to only home or away games
        loc_col = "home_team" if is_home else "away_team"
        query = f"""
        SELECT
            AVG(p.epa) as off_epa,
            AVG(CASE WHEN p."pass" = true THEN p.epa ELSE NULL END) as pass_epa,
            AVG(CASE WHEN p.rush = true THEN p.epa ELSE NULL END) as rush_epa,
            AVG(CASE WHEN p.epa > 0 THEN 1.0 ELSE 0.0 END) as success_rate,
            AVG(CASE WHEN p.yardline_100 <= 20 AND p.touchdown = true THEN 1.0
                      WHEN p.yardline_100 <= 20 THEN 0.0
                      ELSE NULL END) as rz_td_rate,
            AVG(CASE WHEN p."down" = 3 AND p.third_down_converted = true THEN 1.0
                      WHEN p."down" = 3 THEN 0.0
                      ELSE NULL END) as third_down_conv
        FROM plays p
        INNER JOIN games g ON p.game_id = g.game_id
        WHERE p.game_id = ANY(%s)
          AND g.{loc_col} = %s
          AND p.posteam = %s
          AND (p."pass" = true OR p.rush = true)
          AND p.epa IS NOT NULL;
        """

        try:
            result = self.db.fetch_one(query, (game_ids, team, team))
            if result and result[0] is not None:
                return {
                    "off_epa": float(result[0]),
                    "pass_epa": float(result[1] or 0.0),
                    "rush_epa": float(result[2] or 0.0),
                    "success_rate": float(result[3] or 0.45),
                    "rz_td_rate": float(result[4] or 0.0),
                    "third_down_conv": float(result[5] or 0.0),
                }
        except Exception as e:
            logger.warning(f"Home/away EPA query failed for {team}: {e}")

        return defaults

    # ------------------------------------------------------------------
    # Default value helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _default_split_features() -> dict[str, float]:
        """Return defaults for all 38 split features."""
        return {
            # EPA by down (8)
            "opp_adj_pass_epa_1d": 0.0,
            "opp_adj_rush_epa_1d": 0.0,
            "opp_adj_pass_epa_2d": 0.0,
            "opp_adj_rush_epa_2d": 0.0,
            "opp_adj_pass_epa_3d": 0.0,
            "opp_adj_rush_epa_3d": 0.0,
            "opp_adj_pass_epa_4d": 0.0,
            "opp_adj_rush_epa_4d": 0.0,
            # Red zone (4)
            "opp_adj_rz_td_rate": 0.0,
            "opp_adj_rz_epa": 0.0,
            "opp_adj_rz_pass_rate": 0.0,
            "opp_adj_rz_rush_rate": 0.0,
            # Third down (4)
            "opp_adj_3d_conv_rate": 0.0,
            "opp_adj_3d_epa": 0.0,
            "opp_adj_3d_pass_rate": 0.0,
            "opp_adj_3d_rush_rate": 0.0,
            # Early/late down (6)
            "opp_adj_early_down_epa": 0.0,
            "opp_adj_early_down_pass_epa": 0.0,
            "opp_adj_early_down_rush_epa": 0.0,
            "opp_adj_late_down_epa": 0.0,
            "opp_adj_late_down_pass_epa": 0.0,
            "opp_adj_late_down_rush_epa": 0.0,
            # Scoring efficiency (4)
            "opp_adj_pts_per_drive": 0.0,
            "opp_adj_td_rate": 0.0,
            "opp_adj_fg_rate": 0.0,
            "opp_adj_turnover_rate": 0.0,
            # Pass/rush ratios (4)
            "opp_adj_pass_rate": 0.58,
            "opp_adj_neutral_pass_rate": 0.55,
            "opp_adj_pass_over_expected": 0.0,
            "opp_adj_rush_efficiency": 0.0,
            # Home/away differentials (8)
            "opp_adj_home_away_off_epa_diff": 0.0,
            "opp_adj_home_away_pass_epa_diff": 0.0,
            "opp_adj_home_away_rush_epa_diff": 0.0,
            "opp_adj_home_away_success_rate_diff": 0.0,
            "opp_adj_home_rz_td_rate": 0.0,
            "opp_adj_away_rz_td_rate": 0.0,
            "opp_adj_home_3d_conv_rate": 0.0,
            "opp_adj_away_3d_conv_rate": 0.0,
        }

    @staticmethod
    def _default_rz_stats() -> dict[str, float]:
        """Return default red zone stats."""
        return {"td_rate": 0.55, "epa": 0.0, "pass_rate": 0.55, "rush_rate": 0.45}

    @staticmethod
    def _default_3d_stats() -> dict[str, float]:
        """Return default third down stats."""
        return {"conv_rate": 0.40, "epa": 0.0, "pass_rate": 0.65, "rush_rate": 0.35}

    def _neutral_sov_features(self) -> dict[str, float]:
        """Return neutral SoV features when data unavailable."""
        return {
            "strength_of_victory": 0.0,
            "strength_of_schedule": 0.0,
            "win_rate_l6": 0.5,
            "avg_margin_l6": 0.0,
            "sov_indicator": 0,
            "games_played": 0,
        }

    def _get_league_epa_stats(self, season: int, week: int) -> dict[str, float]:
        """Get league-wide EPA statistics for DVOA normalization.

        Uses ONLY games from weeks < target_week to prevent temporal leakage.

        Args:
            season: NFL season year
            week: Target week number (uses data before this week)

        Returns:
            Dictionary with league EPA statistics
        """
        query = """
        SELECT
            AVG(p.epa) as league_avg_epa,
            STDDEV(p.epa) as league_std_epa,
            AVG(CASE WHEN p."pass" = true THEN p.epa ELSE NULL END) as league_avg_pass_epa,
            STDDEV(CASE WHEN p."pass" = true THEN p.epa ELSE NULL END) as league_std_pass_epa,
            AVG(CASE WHEN p.rush = true THEN p.epa ELSE NULL END) as league_avg_rush_epa,
            STDDEV(CASE WHEN p.rush = true THEN p.epa ELSE NULL END) as league_std_rush_epa
        FROM plays p
        INNER JOIN games g ON p.game_id = g.game_id
        WHERE (
                g.season < %s
                OR (g.season = %s AND g.week < %s)
              )
          AND g.game_type = 'REG'
          AND (p."pass" = true OR p.rush = true)
          AND p.epa IS NOT NULL;
        """

        try:
            result = self.db.fetch_one(query, (season, season, week))

            if result and result[0] is not None:
                return {
                    "league_avg_epa": float(result[0]),
                    "league_std_epa": float(result[1] or self.DEFAULT_LEAGUE_STD_EPA),
                    "league_avg_pass_epa": float(result[2] or self.DEFAULT_LEAGUE_AVG_PASS_EPA),
                    "league_std_pass_epa": float(result[3] or 0.15),
                    "league_avg_rush_epa": float(result[4] or self.DEFAULT_LEAGUE_AVG_RUSH_EPA),
                    "league_std_rush_epa": float(result[5] or 0.15),
                }
            else:
                logger.warning(
                    f"No league data available before {season} Week {week}. Using defaults."
                )
                return self._default_league_stats()

        except Exception as e:
            logger.warning(f"League stats query failed: {e}. Using defaults.")
            return self._default_league_stats()

    def _default_league_stats(self) -> dict[str, float]:
        """Return default league statistics."""
        return {
            "league_avg_epa": self.DEFAULT_LEAGUE_AVG_EPA,
            "league_std_epa": self.DEFAULT_LEAGUE_STD_EPA,
            "league_avg_pass_epa": self.DEFAULT_LEAGUE_AVG_PASS_EPA,
            "league_std_pass_epa": 0.15,
            "league_avg_rush_epa": self.DEFAULT_LEAGUE_AVG_RUSH_EPA,
            "league_std_rush_epa": 0.15,
        }

    def _compute_team_raw_epa(self, team: str, season: int, week: int) -> dict[str, float]:
        """Calculate team's raw offensive EPA (rolling average).

        Args:
            team: Team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with raw offensive EPA metrics
        """
        recent_games = self._get_recent_games(team, season, week)

        if not recent_games:
            logger.warning(
                f"No games available for {team} before {season} Week {week}. Using league average."
            )
            return {
                "raw_off_epa": self.DEFAULT_LEAGUE_AVG_EPA,
                "raw_pass_epa": self.DEFAULT_LEAGUE_AVG_PASS_EPA,
                "raw_rush_epa": self.DEFAULT_LEAGUE_AVG_RUSH_EPA,
            }

        game_ids = [g[0] for g in recent_games]

        query = """
        SELECT
            game_id,
            AVG(epa) as avg_off_epa,
            AVG(CASE WHEN "pass" = true THEN epa ELSE NULL END) as avg_pass_epa,
            AVG(CASE WHEN rush = true THEN epa ELSE NULL END) as avg_rush_epa
        FROM plays
        WHERE game_id = ANY(%s)
          AND posteam = %s
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL
        GROUP BY game_id;
        """

        try:
            df = self.db.fetch_dataframe(query, (game_ids, team))

            if df is None or len(df) == 0:
                return {
                    "raw_off_epa": self.DEFAULT_LEAGUE_AVG_EPA,
                    "raw_pass_epa": self.DEFAULT_LEAGUE_AVG_PASS_EPA,
                    "raw_rush_epa": self.DEFAULT_LEAGUE_AVG_RUSH_EPA,
                }

            # Order by game recency and apply exponential weights
            game_id_to_idx = {gid: idx for idx, (gid, _, _) in enumerate(recent_games)}
            df["game_order"] = df["game_id"].map(game_id_to_idx)
            df = df.sort_values("game_order")

            weights = self._compute_exponential_weights(len(df))

            raw_off_epa = np.average(
                df["avg_off_epa"].fillna(self.DEFAULT_LEAGUE_AVG_EPA).astype(float),
                weights=weights,
            )
            raw_pass_epa = np.average(
                df["avg_pass_epa"].fillna(self.DEFAULT_LEAGUE_AVG_PASS_EPA).astype(float),
                weights=weights,
            )
            raw_rush_epa = np.average(
                df["avg_rush_epa"].fillna(self.DEFAULT_LEAGUE_AVG_RUSH_EPA).astype(float),
                weights=weights,
            )

            return {
                "raw_off_epa": float(raw_off_epa),
                "raw_pass_epa": float(raw_pass_epa),
                "raw_rush_epa": float(raw_rush_epa),
            }

        except Exception as e:
            logger.warning(f"Raw EPA query failed for {team}: {e}")
            return {
                "raw_off_epa": self.DEFAULT_LEAGUE_AVG_EPA,
                "raw_pass_epa": self.DEFAULT_LEAGUE_AVG_PASS_EPA,
                "raw_rush_epa": self.DEFAULT_LEAGUE_AVG_RUSH_EPA,
            }

    def _compute_opponent_defensive_epa(
        self, opponent_team: str, season: int, week: int
    ) -> dict[str, float]:
        """Calculate opponent's defensive EPA allowed (rolling average).

        Args:
            opponent_team: Opponent team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with opponent defensive metrics
        """
        recent_games = self._get_recent_games(opponent_team, season, week)

        if not recent_games:
            logger.warning(
                f"No games available for opponent {opponent_team} before "
                f"{season} Week {week}. Using league average."
            )
            return {
                "opp_def_epa_allowed": self.DEFAULT_OPP_DEF_EPA,
                "opp_def_pass_epa_allowed": self.DEFAULT_OPP_DEF_PASS_EPA,
                "opp_def_rush_epa_allowed": self.DEFAULT_OPP_DEF_RUSH_EPA,
            }

        game_ids = [g[0] for g in recent_games]

        query = """
        SELECT
            game_id,
            AVG(epa) as avg_epa_allowed,
            AVG(CASE WHEN "pass" = true THEN epa ELSE NULL END) as avg_pass_epa_allowed,
            AVG(CASE WHEN rush = true THEN epa ELSE NULL END) as avg_rush_epa_allowed
        FROM plays
        WHERE game_id = ANY(%s)
          AND defteam = %s
          AND ("pass" = true OR rush = true)
          AND epa IS NOT NULL
        GROUP BY game_id;
        """

        try:
            df = self.db.fetch_dataframe(query, (game_ids, opponent_team))

            if df is None or len(df) == 0:
                return {
                    "opp_def_epa_allowed": self.DEFAULT_OPP_DEF_EPA,
                    "opp_def_pass_epa_allowed": self.DEFAULT_OPP_DEF_PASS_EPA,
                    "opp_def_rush_epa_allowed": self.DEFAULT_OPP_DEF_RUSH_EPA,
                }

            # Order by game recency and apply exponential weights
            game_id_to_idx = {gid: idx for idx, (gid, _, _) in enumerate(recent_games)}
            df["game_order"] = df["game_id"].map(game_id_to_idx)
            df = df.sort_values("game_order")

            weights = self._compute_exponential_weights(len(df))

            opp_def_epa = np.average(
                df["avg_epa_allowed"].fillna(self.DEFAULT_OPP_DEF_EPA).astype(float),
                weights=weights,
            )
            opp_def_pass_epa = np.average(
                df["avg_pass_epa_allowed"].fillna(self.DEFAULT_OPP_DEF_PASS_EPA).astype(float),
                weights=weights,
            )
            opp_def_rush_epa = np.average(
                df["avg_rush_epa_allowed"].fillna(self.DEFAULT_OPP_DEF_RUSH_EPA).astype(float),
                weights=weights,
            )

            return {
                "opp_def_epa_allowed": float(opp_def_epa),
                "opp_def_pass_epa_allowed": float(opp_def_pass_epa),
                "opp_def_rush_epa_allowed": float(opp_def_rush_epa),
            }

        except Exception as e:
            logger.warning(f"Opponent defensive EPA query failed for {opponent_team}: {e}")
            return {
                "opp_def_epa_allowed": self.DEFAULT_OPP_DEF_EPA,
                "opp_def_pass_epa_allowed": self.DEFAULT_OPP_DEF_PASS_EPA,
                "opp_def_rush_epa_allowed": self.DEFAULT_OPP_DEF_RUSH_EPA,
            }

    def _get_recent_games(self, team: str, season: int, week: int) -> list[tuple[str, int, int]]:
        """Get last N games before target week (TEMPORAL SAFETY).

        Args:
            team: Team abbreviation
            season: Season year
            week: Week number

        Returns:
            List of (game_id, season, week) tuples for recent games
        """
        query = """
        SELECT game_id, season, week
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

        try:
            result = self.db.fetch_all(
                query, (team, team, season, season, week, self.lookback_window)
            )
            return result if result else []
        except Exception as e:
            logger.warning(f"Recent games query failed for {team}: {e}")
            return []

    def _compute_exponential_weights(self, n_games: int) -> np.ndarray:
        """Compute exponential decay weights for rolling average.

        More recent games get higher weight: weight[i] = exp(-i / H)
        where i=0 is most recent game, H=4 is half-life parameter.

        Args:
            n_games: Number of games

        Returns:
            Array of weights (sum to 1.0), most recent game has highest weight
        """
        if n_games == 0:
            return np.array([])

        # Game indices: 0 (most recent) to n_games-1 (oldest)
        game_indices = np.arange(n_games)

        # Half-life decay: weight = 2^(-game_num / H)
        # At game_num == DECAY_HALFLIFE, weight is exactly 0.5.
        weights = np.power(2.0, -game_indices / self.DECAY_HALFLIFE)

        # Normalize to sum to 1.0
        weights = weights / weights.sum()

        return np.asarray(weights)

    def _compute_dvoa_approximation(
        self, team_epa_adj: float, league_avg_epa: float, league_std_epa: float
    ) -> float:
        """Convert opponent-adjusted EPA to DVOA-like percentage.

        DVOA (Defense-adjusted Value Over Average) expresses team performance as
        percentage above/below league average.

        Formula:
            # NFL C2: team_epa_adj already has league_avg subtracted upstream.
        dvoa_approx = team_epa_adj / league_std_epa * 100

        Args:
            team_epa_adj: Team's opponent-adjusted EPA
            league_avg_epa: League average EPA for normalization baseline
            league_std_epa: League standard deviation EPA for scaling

        Returns:
            DVOA approximation as percentage (e.g., +10.0 = 10% above average)
        """
        if league_std_epa == 0:
            logger.warning("League std EPA is 0.0, cannot compute DVOA. Returning 0.0.")
            return 0.0

        # NFL C2: team_epa_adj already has league_avg subtracted upstream.
        dvoa_approx = team_epa_adj / league_std_epa * 100
        return round(dvoa_approx, 1)
