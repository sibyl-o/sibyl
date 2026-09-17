"""MLB feature extractor orchestrator.

Calls all 12 sub-extractors and merges results into a single feature dict.
Exceptions in individual sub-extractors are caught and logged so a failure
in one group never prevents the remaining groups from running.

Feature groups (~151 features):
    - Pitching (20): starter ERA/WHIP/K9/BB9/FIP/IP, bullpen ERA, diffs, statcast
    - Batting (28):  team OPS/SLG/OBP/AVG/HR/BB/SO rates, ISO, diffs, xwOBA,
                     barrel%, hard-hit%, exit velo, xwOBA diff
    - Rolling (32):  point-in-time starter ERA/WHIP/K-BB (14g/30g), IP avg,
                     pitch trend, rest days, team OPS/HR/BB/SO/ISO rolling, diffs
    - Glicko-2 (7):  team ratings, rating diff, RD, win prob
    - Weather (7):   temperature, wind, humidity, precip, dome, interaction
    - Platoon (4):   starter throws, lineup LHB%, platoon advantage
    - Situational (15): home field, day/night, DH, interleague, win%, schedule
    - Momentum (12): win streaks, run diffs, Pythagorean win%, scoring trend
    - Injuries (5):  IL counts, starter health, IL diff
    - Market (8):    opening/current line, line movement, totals, implied prob
    - Rest (8):      days rest, back-to-back, games last 7d, fatigue flag
    - Park (5):      park factor runs/HR/hits, handedness L/R, altitude

Usage:
    extractor = MLBFeatureExtractor()
    features = extractor.extract(game, games_df=games_df, pitching_df=pitch_df, ...)
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from sibyl.domains.mlb.features.glicko import Glicko2FeatureExtractor
from sibyl.domains.mlb.features.injuries import InjuryFeatureExtractor
from sibyl.domains.mlb.features.market import MarketFeatureExtractor
from sibyl.domains.mlb.features.momentum import MomentumFeatureExtractor
from sibyl.domains.mlb.features.park import ParkExtractor
from sibyl.domains.mlb.features.platoon import PlatoonFeatureExtractor
from sibyl.domains.mlb.features.rest import RestExtractor
from sibyl.domains.mlb.features.rolling import RollingFeatureExtractor
from sibyl.domains.mlb.features.situational import SituationalFeatureExtractor
from sibyl.domains.mlb.features.weather import WeatherFeatureExtractor

logger = logging.getLogger(__name__)


class MLBFeatureExtractor:
    """Orchestrates all 12 MLB sub-extractors.

    Sub-extractor failures are caught and logged — the remaining groups
    still run and their features are included.  XGBoost handles NaN
    natively so a failed group results in NaN features rather than
    a hard crash.

    Args:
        db: Optional MLBDatabase instance. Reserved for future use when
            sub-extractors may need to query the DB directly.
    """

    def __init__(self, db: Any = None, *, park_bytes: bytes | None = None) -> None:
        self._db = db
        # pitching/batting season-cumulative extractors REMOVED (MLB campaign
        # P1, ADR-025): mlb_pitching_stats/mlb_batting_stats have no date
        # column, so every training row saw the game's own stats plus FUTURE
        # games (the trainer docstring admitted it; starter_era_diff was the
        # model's #1 feature). Their honest strict-before twins live in
        # rolling.py (starter_era_14g/30g, team_ops_14g/30g, ...) computed
        # from the per-game mlb_game_pitching/mlb_game_batting tables.
        self._rolling = RollingFeatureExtractor()
        self._glicko = Glicko2FeatureExtractor()
        self._weather = WeatherFeatureExtractor()
        self._platoon = PlatoonFeatureExtractor()
        self._situational = SituationalFeatureExtractor()
        self._momentum = MomentumFeatureExtractor()
        self._injuries = InjuryFeatureExtractor()
        self._market = MarketFeatureExtractor()
        self._rest = RestExtractor()
        self._park = ParkExtractor(resource_bytes=park_bytes)

    def extract(
        self,
        game: dict,
        *,
        games_df: pd.DataFrame | None = None,
        pitching_df: pd.DataFrame | None = None,
        batting_df: pd.DataFrame | None = None,
        statcast_df: pd.DataFrame | None = None,
        rosters_df: pd.DataFrame | None = None,
        standings_df: pd.DataFrame | None = None,
        odds_df: pd.DataFrame | None = None,
        game_pitching_df: pd.DataFrame | None = None,
        game_batting_df: pd.DataFrame | None = None,
        weather_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract all features for a single game.

        Args:
            game: Dict with game metadata (home_team, away_team, season,
                game_date, home_starter_id, away_starter_id, etc.).
            games_df: Historical game results for win% and momentum.
            pitching_df: Season pitching statistics.
            batting_df: Season batting statistics.
            statcast_df: Optional Statcast quality-of-contact data.
            rosters_df: Roster data with IL status.
            standings_df: Optional standings for games-back features.
            odds_df: Optional betting odds for market features.
            game_pitching_df: Per-game pitching boxscores for rolling stats.
            game_batting_df: Per-game batting boxscores for rolling stats.
            weather_df: Pre-fetched weather data for game locations.

        Returns:
            Dict mapping feature_name -> float | None. Missing features
            (due to extractor failure or absent data) are NaN.
        """
        if pitching_df is not None or batting_df is not None or statcast_df is not None:
            import warnings

            warnings.warn(
                "pitching_df/batting_df/statcast_df are ignored (ADR-025 "
                "leakage removal — the season-cumulative extractors were "
                "deleted). Remove them from the caller.",
                DeprecationWarning,
                stacklevel=2,
            )

        features: dict[str, float | None] = {}

        features.update(
            self._safe_merge(
                "rolling",
                self._rolling.extract,
                game,
                game_pitching_df,
                game_batting_df,
            )
        )
        features.update(
            self._safe_merge(
                "glicko",
                self._glicko.extract,
                game,
                games_df,
            )
        )
        features.update(
            self._safe_merge(
                "weather",
                self._weather.extract,
                game,
                weather_df,
            )
        )
        features.update(
            self._safe_merge(
                "platoon",
                self._platoon.extract,
                game,
                rosters_df,
                game_batting_df,
            )
        )
        features.update(
            self._safe_merge(
                "situational",
                self._situational.extract,
                game,
                games_df,
                standings_df,
            )
        )
        features.update(
            self._safe_merge(
                "momentum",
                self._momentum.extract,
                game,
                games_df,
            )
        )
        features.update(
            self._safe_merge(
                "injuries",
                self._injuries.extract,
                game,
                rosters_df,
            )
        )
        features.update(
            self._safe_merge(
                "market",
                self._market.extract,
                game,
                odds_df,
            )
        )
        features.update(
            self._safe_merge(
                "rest",
                self._rest.extract,
                game,
                games_df,
            )
        )
        features.update(
            self._safe_merge(
                "park",
                self._park.extract,
                game,
            )
        )

        return features

    def feature_names(self) -> list[str]:
        """Return sorted canonical list of all feature names."""
        return sorted(self._empty_features().keys())

    def core_feature_names(self) -> list[str]:
        """Return feature names that should be non-NaN for a complete game row.

        Supplementary features (market, statcast, standings, weather) require
        external data sources that may be unavailable.  Core features are
        derived from the game record + standard season stats + game-level
        boxscores.
        """
        supplementary = {
            # Market features (require odds API)
            "opening_line",
            "current_line",
            "line_movement",
            "line_movement_pct",
            "opening_total",
            "current_total",
            "total_movement",
            "implied_home_prob",
            # Statcast (optional)
            "home_starter_whiff_pct",
            "away_starter_whiff_pct",
            "home_team_xwoba",
            "away_team_xwoba",
            "home_barrel_pct",
            "away_barrel_pct",
            "home_hard_hit_pct",
            "away_hard_hit_pct",
            "home_avg_exit_velo",
            "away_avg_exit_velo",
            "home_xwoba_diff",
            "away_xwoba_diff",
            # Standings (optional)
            "home_games_back",
            "away_games_back",
            # Weather (require Open-Meteo API or pre-fetch)
            "temperature_f",
            "wind_speed_mph",
            "wind_hr_component",
            "humidity_pct",
            "precip_prob",
            "temp_wind_interaction",
        }
        return [n for n in self.feature_names() if n not in supplementary]

    def _safe_merge(
        self,
        name: str,
        fn: Any,
        *args: Any,
        **kwargs: Any,
    ) -> dict[str, float | None]:
        """Call fn(*args, **kwargs) and return the result dict.

        On any exception, logs a warning and returns an empty dict so the
        remaining extractors still run.
        """
        try:
            return fn(*args, **kwargs)  # type: ignore[no-any-return]
        except Exception as exc:
            logger.warning("MLB %s extractor failed: %s", name, exc)
            return {}

    def _empty_features(self) -> dict[str, None]:
        """Return all feature names mapped to None (canonical name source)."""
        all_names: list[str] = []
        all_names.extend(self._rolling._feature_names())
        all_names.extend(self._glicko._feature_names())
        all_names.extend(self._weather._feature_names())
        all_names.extend(self._platoon._feature_names())
        all_names.extend(self._situational._feature_names())
        all_names.extend(self._momentum._feature_names())
        all_names.extend(self._injuries._feature_names())
        all_names.extend(self._market._feature_names())
        all_names.extend(self._rest._feature_names())
        all_names.extend(self._park._feature_names())
        return {n: None for n in all_names}
