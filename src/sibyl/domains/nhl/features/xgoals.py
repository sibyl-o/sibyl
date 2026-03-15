"""Expected Goals (xG) momentum features for NHL game prediction.

Computes shot-quality metrics: xG differentials over rolling windows,
shot quality trends, danger zone percentages, and goal overperformance.
Since shot-level data is unavailable, xG is approximated from game-level
shots and goals using a simplified logistic model.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# League-average shooting percentage (~9%).
_LEAGUE_AVG_SH_PCT = 0.09


@dataclass(frozen=True)
class XGoalsConfig:
    """Configuration for xG feature extraction."""

    windows: tuple[int, ...] = (5, 10, 20)
    danger_zone_weight: float = 2.0
    rebound_weight: float = 1.5


def _parse_game_date(game: dict) -> date | None:
    """Safely parse game_date from a game dict."""
    raw = game.get("game_date")
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw
    try:
        return pd.Timestamp(raw).date()
    except Exception:
        return None


def _linear_slope(values: list[float]) -> float | None:
    """Return OLS slope of values on [0..n-1]. None if < 2 values."""
    n = len(values)
    if n < 2:
        return None
    x_mean = (n - 1) / 2.0
    y_mean = sum(values) / n
    num = sum((i - x_mean) * (v - y_mean) for i, v in enumerate(values))
    den = sum((i - x_mean) ** 2 for i in range(n))
    return num / den if den != 0 else 0.0


class XGoalsCalculator:
    """Compute expected-goals features from game-level NHL data."""

    def __init__(self, config: XGoalsConfig | None = None) -> None:
        self._config = config or XGoalsConfig()

    def compute_xg(
        self,
        shot_distance: float,
        shot_angle: float,
        shot_type: str = "wrist",
        *,
        is_rebound: bool = False,
        is_rush: bool = False,
    ) -> float:
        """Estimate xG for a single shot using a logistic model.

        Higher distance lowers xG; wider angle lowers xG. Modifiers for
        shot type, rebounds, and rushes. Uses ``math.exp``.

        Returns a probability in [0, 1].
        """
        # Logistic intercept + distance/angle coefficients.
        z = 0.6 - 0.05 * shot_distance - 0.02 * abs(shot_angle)

        # Shot-type modifier.
        type_mod = {
            "wrist": 0.0,
            "slap": -0.1,
            "snap": 0.05,
            "backhand": -0.15,
            "tip": 0.2,
            "deflection": 0.15,
            "wrap": -0.3,
        }
        z += type_mod.get(shot_type, 0.0)

        if is_rebound:
            z += math.log(self._config.rebound_weight)
        if is_rush:
            z += 0.15

        try:
            prob = 1.0 / (1.0 + math.exp(-z))
        except OverflowError:
            prob = 0.0 if z < 0 else 1.0
        return prob

    def rolling_xg_differential(
        self,
        team_xg_per_game: list[float],
        opp_xg_per_game: list[float],
        window: int,
    ) -> float | None:
        """Rolling xG differential over last *window* games.

        Returns ``mean(team_xg - opp_xg)`` or ``None`` if fewer games
        than *window*.
        """
        if len(team_xg_per_game) < window or len(opp_xg_per_game) < window:
            return None
        diffs = [
            t - o
            for t, o in zip(
                team_xg_per_game[-window:],
                opp_xg_per_game[-window:],
            )
        ]
        return sum(diffs) / len(diffs)

    # ------------------------------------------------------------------
    # Feature extraction from game-level DataFrame
    # ------------------------------------------------------------------

    def extract_features(
        self,
        games_df: pd.DataFrame,
        team: str,
        *,
        target_date: date | None = None,
    ) -> dict[str, float | None]:
        """Extract xG features for *team* up to *target_date*.

        Expects *games_df* columns: ``game_date``, ``home_team``,
        ``away_team``, ``home_shots``, ``away_shots``, ``home_score``,
        ``away_score``.

        Returns a dict with keys:
        - ``xg_diff_{w}`` for each window *w* in ``config.windows``
        - ``shot_quality_trend`` — slope of xG differential over the
          largest window
        - ``danger_zone_pct`` — goals/shots ratio vs league average
        - ``xg_overperformance`` — actual goals minus expected goals,
          rolling over the largest window
        """
        keys = self._feature_names()
        empty: dict[str, float | None] = {k: None for k in keys}

        if games_df is None or games_df.empty:
            return empty

        df = games_df.copy()
        df["game_date"] = pd.to_datetime(df["game_date"]).dt.date

        if target_date is not None:
            df = df[df["game_date"] < target_date]

        # Identify team games and compute per-game xG proxies.
        home_mask = df["home_team"] == team
        away_mask = df["away_team"] == team
        team_df = df[home_mask | away_mask].sort_values("game_date")

        if team_df.empty:
            return empty

        team_xg: list[float] = []
        opp_xg: list[float] = []
        team_goals: list[float] = []
        team_shots: list[float] = []

        for _, row in team_df.iterrows():
            is_home = row["home_team"] == team
            t_shots = float(row["home_shots"] if is_home else row["away_shots"])
            o_shots = float(row["away_shots"] if is_home else row["home_shots"])
            t_goals = float(row["home_score"] if is_home else row["away_score"])

            # Approximate xG = shots * league average shooting pct.
            team_xg.append(t_shots * _LEAGUE_AVG_SH_PCT)
            opp_xg.append(o_shots * _LEAGUE_AVG_SH_PCT)
            team_goals.append(t_goals)
            team_shots.append(t_shots)

        features: dict[str, float | None] = {}

        # Rolling xG differentials per window.
        for w in self._config.windows:
            features[f"xg_diff_{w}"] = self.rolling_xg_differential(
                team_xg, opp_xg, w
            )

        # Shot quality trend — slope of per-game xG diff over largest window.
        largest_w = max(self._config.windows)
        if len(team_xg) >= largest_w:
            diffs = [
                t - o
                for t, o in zip(team_xg[-largest_w:], opp_xg[-largest_w:])
            ]
            features["shot_quality_trend"] = _linear_slope(diffs)
        else:
            features["shot_quality_trend"] = None

        # Danger zone pct — ratio of team shooting pct to league avg.
        total_shots = sum(team_shots)
        total_goals = sum(team_goals)
        if total_shots > 0:
            features["danger_zone_pct"] = (
                total_goals / total_shots
            ) / _LEAGUE_AVG_SH_PCT
        else:
            features["danger_zone_pct"] = None

        # xG overperformance — actual goals minus xG over largest window.
        if len(team_goals) >= largest_w:
            recent_goals = team_goals[-largest_w:]
            recent_xg = team_xg[-largest_w:]
            features["xg_overperformance"] = (
                sum(recent_goals) - sum(recent_xg)
            ) / largest_w
        else:
            features["xg_overperformance"] = None

        return features

    def _feature_names(self) -> list[str]:
        names: list[str] = []
        for w in self._config.windows:
            names.append(f"xg_diff_{w}")
        names.extend([
            "shot_quality_trend",
            "danger_zone_pct",
            "xg_overperformance",
        ])
        return names
