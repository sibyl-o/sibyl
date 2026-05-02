"""NHL EDGE puck/skater tracking feature extractor.

Derives ~40 game-level features from the three EDGE tables created in
migration 012:

* ``nhl_edge_puck_tracking`` (per-game team-level puck movement)
* ``nhl_edge_skater_tracking`` (per-game per-skater positioning)
* ``nhl_edge_skater_season`` (season-level skater speed/shot aggregates)

The extractor follows the existing NHL sub-extractor contract:

* :meth:`extract` takes a ``game`` dict + DataFrames and returns
  ``{feature_name: value}`` with NaN fallbacks.
* :meth:`feature_names` enumerates every key it can produce so trainers
  can build feature matrices with stable column order.
* No DB access — the orchestrator hydrates DataFrames once and passes
  them through, matching the rest of ``NHLFeatureExtractor``.

All features use only data available *before* the game, computed via
rolling windows over past EDGE puck_tracking rows for that team.

Feature families:

* **Per-team puck tracking (rolling 5 games)**: avg shot distance/speed,
  shot-zone rates (high-danger / midrange / long-range), off/def zone
  time pct, pre-shot movement, rush shot rate, shots/game.
  10 features × 2 sides = 20.
* **Per-team skater season aggregates**: top skating speed, top shot
  speed, season skating distance per game. 4 features × 2 sides = 8.
* **Diffs (home minus away)**: shot distance, high-danger rate, off-zone
  time, pre-shot movement, rush rate, top skating speed. 6 features.
* **Composite scores**: offensive_pressure (off_zone × shots × danger),
  chaos (pre_shot + rush). 3 features × 2 sides + diffs = 6.

Total: 40 features. All NaN-tolerant — partial EDGE backfills are
expected.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)


_PUCK_ROLL_GAMES = 5  # rolling-window size for puck-tracking aggregates


class EdgeFeatureExtractor:
    """Extract NHL EDGE-derived features for a single game.

    Args:
        roll_games: How many past EDGE puck-tracking rows to roll over.
            Defaults to 5; tunable mostly for tests.
    """

    def __init__(self, *, roll_games: int = _PUCK_ROLL_GAMES) -> None:
        self._roll = roll_games

    def extract(
        self,
        game: dict,
        *,
        edge_puck_df: pd.DataFrame | None = None,
        edge_skater_season_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Compute all EDGE features for one game.

        Args:
            game: Must include ``home_team``, ``away_team``, ``season``,
                ``game_date`` (or ``game_id``).
            edge_puck_df: Past EDGE per-game puck rows. Expected columns:
                ``game_id, team, game_date, shots_on_goal, high_danger_shots,
                midrange_shots, long_range_shots, avg_shot_distance_ft,
                avg_shot_speed_mph, off_zone_time_pct, def_zone_time_pct,
                pre_shot_movement_pct, rush_shot_pct``.
                ``game_date`` is sourced via JOIN with ``nhl_games`` upstream.
            edge_skater_season_df: Season-level skater rows. Expected
                columns: ``season, team, top_skating_speed,
                top_shot_speed, skating_distance_miles, games_played``.

        Returns:
            Dict of feature_name -> value, NaN where unavailable.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self.feature_names()}

        home = game.get("home_team")
        away = game.get("away_team")
        season = game.get("season")
        game_date = game.get("game_date")

        if not home or not away:
            return features

        # ------------------------------------------------------------------
        # Per-team rolling puck tracking
        # ------------------------------------------------------------------
        if edge_puck_df is not None and not edge_puck_df.empty:
            puck_df = self._filter_puck_df(edge_puck_df, game_date)
            home_puck = self._team_rolling_puck(puck_df, home)
            away_puck = self._team_rolling_puck(puck_df, away)
            for k, v in home_puck.items():
                features[f"home_{k}"] = v
            for k, v in away_puck.items():
                features[f"away_{k}"] = v

        # ------------------------------------------------------------------
        # Per-team season skater aggregates
        # ------------------------------------------------------------------
        if edge_skater_season_df is not None and not edge_skater_season_df.empty:
            df = edge_skater_season_df
            if season is not None and "season" in df.columns:
                df = df[df["season"] == season]
            home_skater = self._team_skater_aggregate(df, home)
            away_skater = self._team_skater_aggregate(df, away)
            for k, v in home_skater.items():
                features[f"home_{k}"] = v
            for k, v in away_skater.items():
                features[f"away_{k}"] = v

        # ------------------------------------------------------------------
        # Diffs + composites
        # ------------------------------------------------------------------
        self._fill_diffs(features)
        self._fill_composites(features)

        return features

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _filter_puck_df(
        df: pd.DataFrame,
        game_date: object,
    ) -> pd.DataFrame:
        out = df.copy()
        if game_date is not None and "game_date" in out.columns:
            out["game_date"] = pd.to_datetime(out["game_date"]).dt.date
            gd = pd.Timestamp(game_date).date()
            out = out[out["game_date"] < gd]
        return out

    def _team_rolling_puck(
        self,
        df: pd.DataFrame,
        team: str,
    ) -> dict[str, float | None]:
        """Compute rolling-N puck-tracking aggregates for one team."""
        nan = float("nan")
        keys = [
            "avg_shot_distance_ft",
            "avg_shot_speed_mph",
            "high_danger_shot_rate",
            "midrange_shot_rate",
            "long_range_shot_rate",
            "off_zone_time_pct",
            "def_zone_time_pct",
            "pre_shot_movement_pct",
            "rush_shot_pct",
            "shots_per_game",
        ]
        out: dict[str, float | None] = {k: nan for k in keys}
        if df.empty or "team" not in df.columns:
            return out
        team_df = df[df["team"] == team]
        if team_df.empty:
            return out
        # Newest first → take the last N games
        if "game_date" in team_df.columns:
            team_df = team_df.sort_values("game_date", ascending=False)
        team_df = team_df.head(self._roll)
        if team_df.empty:
            return out

        # Direct mean for distance / speed / zone-time / movement / rush.
        for col in (
            "avg_shot_distance_ft",
            "avg_shot_speed_mph",
            "off_zone_time_pct",
            "def_zone_time_pct",
            "pre_shot_movement_pct",
            "rush_shot_pct",
        ):
            if col in team_df.columns:
                m = team_df[col].dropna().mean()
                if pd.notna(m):
                    out[col] = float(m)

        # Shot-zone rates: per-game high_danger/midrange/long_range over
        # shots_on_goal, then averaged.
        if {"shots_on_goal", "high_danger_shots"}.issubset(team_df.columns):
            sog = team_df["shots_on_goal"].fillna(0).astype(float)
            hd = team_df["high_danger_shots"].fillna(0).astype(float)
            mid = (
                team_df.get("midrange_shots", pd.Series(0, index=team_df.index))
                .fillna(0)
                .astype(float)
            )
            lng = (
                team_df.get("long_range_shots", pd.Series(0, index=team_df.index))
                .fillna(0)
                .astype(float)
            )
            denom = sog.where(sog > 0)
            hd_rate = (hd / denom).dropna()
            mid_rate = (mid / denom).dropna()
            lng_rate = (lng / denom).dropna()
            if not hd_rate.empty:
                out["high_danger_shot_rate"] = float(hd_rate.mean())
            if not mid_rate.empty:
                out["midrange_shot_rate"] = float(mid_rate.mean())
            if not lng_rate.empty:
                out["long_range_shot_rate"] = float(lng_rate.mean())
            out["shots_per_game"] = float(sog.mean())

        return out

    @staticmethod
    def _team_skater_aggregate(
        df: pd.DataFrame,
        team: str,
    ) -> dict[str, float | None]:
        """Per-team season aggregates from ``edge_skater_season_df``.

        Aggregates by team + roster-weighted means. We *don't* weight by
        TOI here (TOI lives in skater_tracking, not season aggregates); a
        simple mean across rostered skaters gives a stable team profile.
        """
        nan = float("nan")
        out: dict[str, float | None] = {
            "edge_top_skating_speed": nan,
            "edge_top_shot_speed": nan,
            "edge_skating_distance_pg": nan,
            "edge_high_danger_shot_pct": nan,
        }
        if df.empty or "team" not in df.columns:
            return out
        team_df = df[df["team"] == team]
        if team_df.empty:
            return out

        if "top_skating_speed" in team_df.columns:
            m = team_df["top_skating_speed"].dropna().mean()
            if pd.notna(m):
                out["edge_top_skating_speed"] = float(m)
        if "top_shot_speed" in team_df.columns:
            m = team_df["top_shot_speed"].dropna().mean()
            if pd.notna(m):
                out["edge_top_shot_speed"] = float(m)

        if {"skating_distance_miles", "games_played"}.issubset(team_df.columns):
            gp = team_df["games_played"].fillna(0).astype(float)
            dist = team_df["skating_distance_miles"].fillna(0).astype(float)
            denom = gp.where(gp > 0)
            per_game = (dist / denom).dropna()
            if not per_game.empty:
                out["edge_skating_distance_pg"] = float(per_game.mean())

        if "high_danger_shot_pct" in team_df.columns:
            m = team_df["high_danger_shot_pct"].dropna().mean()
            if pd.notna(m):
                out["edge_high_danger_shot_pct"] = float(m)

        return out

    @staticmethod
    def _fill_diffs(features: dict[str, float | None]) -> None:
        """Fill home-minus-away diffs where both sides are present."""
        diff_pairs = (
            ("avg_shot_distance_ft", "shot_distance_diff"),
            ("high_danger_shot_rate", "high_danger_rate_diff"),
            ("off_zone_time_pct", "off_zone_time_diff"),
            ("pre_shot_movement_pct", "pre_shot_movement_diff"),
            ("rush_shot_pct", "rush_shot_diff"),
            ("avg_shot_speed_mph", "shot_speed_diff"),
            ("edge_top_skating_speed", "top_skating_speed_diff"),
            ("edge_top_shot_speed", "top_shot_speed_diff"),
        )
        for col, diff_name in diff_pairs:
            h = features.get(f"home_{col}")
            a = features.get(f"away_{col}")
            if h is not None and a is not None and not pd.isna(h) and not pd.isna(a):
                features[diff_name] = float(h) - float(a)

    @staticmethod
    def _fill_composites(features: dict[str, float | None]) -> None:
        """Compute offensive_pressure + chaos composites."""
        for side in ("home", "away"):
            ozp = features.get(f"{side}_off_zone_time_pct")
            spg = features.get(f"{side}_shots_per_game")
            hdr = features.get(f"{side}_high_danger_shot_rate")
            if all(v is not None and not pd.isna(v) for v in (ozp, spg, hdr)):
                # mypy: the `all(... v is not None ...)` guard above narrows
                # the values, but mypy doesn't track tuple-element narrowing.
                # `cast(float, ...)` is precise; `or 0.0` would silently change
                # semantics if a value were 0. Use type-ignore on the literal
                # call since the runtime guard is correct.
                features[f"{side}_offensive_pressure_score"] = (
                    float(ozp)  # type: ignore[arg-type]
                    * float(spg)  # type: ignore[arg-type]
                    * float(hdr)  # type: ignore[arg-type]
                )

            psm = features.get(f"{side}_pre_shot_movement_pct")
            rsh = features.get(f"{side}_rush_shot_pct")
            if all(v is not None and not pd.isna(v) for v in (psm, rsh)):
                features[f"{side}_chaos_score"] = (
                    float(psm) + float(rsh)  # type: ignore[arg-type]
                )

        h_press = features.get("home_offensive_pressure_score")
        a_press = features.get("away_offensive_pressure_score")
        if (
            h_press is not None
            and a_press is not None
            and not pd.isna(h_press)
            and not pd.isna(a_press)
        ):
            features["offensive_pressure_diff"] = float(h_press) - float(a_press)

        h_chaos = features.get("home_chaos_score")
        a_chaos = features.get("away_chaos_score")
        if (
            h_chaos is not None
            and a_chaos is not None
            and not pd.isna(h_chaos)
            and not pd.isna(a_chaos)
        ):
            features["chaos_diff"] = float(h_chaos) - float(a_chaos)

    @staticmethod
    def feature_names() -> list[str]:
        """Stable ordered list of every feature this extractor produces."""
        puck_keys = [
            "avg_shot_distance_ft",
            "avg_shot_speed_mph",
            "high_danger_shot_rate",
            "midrange_shot_rate",
            "long_range_shot_rate",
            "off_zone_time_pct",
            "def_zone_time_pct",
            "pre_shot_movement_pct",
            "rush_shot_pct",
            "shots_per_game",
        ]
        skater_keys = [
            "edge_top_skating_speed",
            "edge_top_shot_speed",
            "edge_skating_distance_pg",
            "edge_high_danger_shot_pct",
        ]
        names: list[str] = []
        for side in ("home", "away"):
            for k in puck_keys:
                names.append(f"{side}_{k}")
            for k in skater_keys:
                names.append(f"{side}_{k}")
        # Diffs
        names.extend(
            [
                "shot_distance_diff",
                "high_danger_rate_diff",
                "off_zone_time_diff",
                "pre_shot_movement_diff",
                "rush_shot_diff",
                "shot_speed_diff",
                "top_skating_speed_diff",
                "top_shot_speed_diff",
            ]
        )
        # Composites
        names.extend(
            [
                "home_offensive_pressure_score",
                "away_offensive_pressure_score",
                "offensive_pressure_diff",
                "home_chaos_score",
                "away_chaos_score",
                "chaos_diff",
            ]
        )
        return names
