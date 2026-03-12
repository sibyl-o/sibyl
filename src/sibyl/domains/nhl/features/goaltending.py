"""Goaltending feature extractor for NHL game prediction.

Computes starter and backup goalie statistics for both home and away teams.
GSAA (Goals Saved Above Average) uses the league-average save percentage
of 0.906 as baseline.

Two data paths:
    1. **Point-in-time** (preferred): Computes rolling goalie stats from
       ``games_df`` using starter IDs and per-game shot/goal data.  Only
       uses games completed *before* the current game_date.  Eliminates
       data leakage from season-cumulative aggregates during training.
    2. **Season-cumulative** (fallback): Uses ``goalie_df`` directly.
       Appropriate for live inference where stats are naturally current.

Rolling features (6-game window) capture recent form changes that
season-to-date averages miss (e.g., goalie at .906 season but .920 last 6).
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# League-average save percentage used for GSAA calculation.
_LEAGUE_AVG_SV_PCT = 0.906

# Minimum games to compute meaningful rolling stats.
_MIN_GAMES_FOR_STATS = 3

# Rolling window size for recent-form features.
_ROLLING_WINDOW = 6


def _parse_game_date(game: dict) -> date | None:
    """Safely parse game_date from a game dict to a date object."""
    raw = game.get("game_date")
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw
    try:
        return pd.Timestamp(raw).date()  # type: ignore[no-any-return]
    except Exception:
        return None


class GoaltendingFeatureExtractor:
    """Extract goaltending features for an NHL game.

    When ``games_df`` is provided with ``game_date``, ``home_starter_id``,
    ``away_starter_id``, ``home_shots``, and ``away_shots`` columns, the
    extractor computes point-in-time stats from game-level data.  Otherwise
    it falls back to the season-cumulative ``goalie_df``.
    """

    def extract(
        self,
        game: dict,
        goalie_df: pd.DataFrame | None,
        games_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract goaltending features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season,
                home_starter_id (optional), away_starter_id (optional),
                game_date (optional, enables point-in-time path).
            goalie_df: Season-cumulative goalie stats (fallback).
            games_df: Historical games with per-game shots/scores and
                starter IDs (preferred, point-in-time correct).

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        season = game.get("season")
        home_team = game.get("home_team")
        away_team = game.get("away_team")
        home_sid = game.get("home_starter_id")
        away_sid = game.get("away_starter_id")
        game_date = _parse_game_date(game)

        # Try point-in-time path from games_df
        prior_games = self._filter_prior_games(games_df, season, game_date)

        if prior_games is not None:
            self._extract_from_game_log(
                features,
                prior_games,
                home_team,
                away_team,
                home_sid,
                away_sid,
                nan,
            )
        elif goalie_df is not None and not goalie_df.empty:
            self._extract_from_goalie_df(
                features,
                goalie_df,
                season,
                home_team,
                away_team,
                home_sid,
                away_sid,
                nan,
            )

        return features

    # ------------------------------------------------------------------
    # Point-in-time path (from games_df)
    # ------------------------------------------------------------------

    def _filter_prior_games(
        self,
        games_df: pd.DataFrame | None,
        season: int | None,
        game_date: date | None,
    ) -> pd.DataFrame | None:
        """Filter games_df to completed games before game_date in the same season.

        Returns None if games_df is unavailable or lacks required columns.
        """
        if games_df is None or games_df.empty or game_date is None:
            return None

        required = {
            "game_date",
            "home_starter_id",
            "away_starter_id",
            "home_shots",
            "away_shots",
            "home_score",
            "away_score",
        }
        if not required.issubset(games_df.columns):
            return None

        df = games_df.copy()
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]

        df["game_date"] = pd.to_datetime(df["game_date"]).dt.date
        df = df[df["game_date"] < game_date]

        if "game_state" in df.columns:
            df = df[df["game_state"].str.upper().isin(["FINAL", "OFF"])]

        if df.empty:
            return None

        return df.sort_values("game_date")

    def _goalie_game_log(
        self,
        prior_games: pd.DataFrame,
        goalie_id: int | None,
        team: str | None,
    ) -> pd.DataFrame:
        """Build a per-game log for a single goalie from games_df.

        Each row represents one game started by this goalie with:
        shots_against, goals_against, saves, shutout (bool), game_date.
        """
        if goalie_id is None and team is None:
            return pd.DataFrame()

        rows: list[dict] = []

        if goalie_id is not None:
            # Home starts
            home_mask = prior_games["home_starter_id"] == goalie_id
            for _, g in prior_games[home_mask].iterrows():
                sa = g.get("away_shots")
                ga = g.get("away_score")
                if pd.notna(sa) and pd.notna(ga) and float(sa) > 0:
                    sa_f, ga_f = float(sa), float(ga)
                    rows.append(
                        {
                            "game_date": g["game_date"],
                            "shots_against": sa_f,
                            "goals_against": ga_f,
                            "saves": sa_f - ga_f,
                            "shutout": 1.0 if ga_f == 0 else 0.0,
                        }
                    )
            # Away starts
            away_mask = prior_games["away_starter_id"] == goalie_id
            for _, g in prior_games[away_mask].iterrows():
                sa = g.get("home_shots")
                ga = g.get("home_score")
                if pd.notna(sa) and pd.notna(ga) and float(sa) > 0:
                    sa_f, ga_f = float(sa), float(ga)
                    rows.append(
                        {
                            "game_date": g["game_date"],
                            "shots_against": sa_f,
                            "goals_against": ga_f,
                            "saves": sa_f - ga_f,
                            "shutout": 1.0 if ga_f == 0 else 0.0,
                        }
                    )
        elif team is not None:
            # No goalie ID — use team's most-frequent starter
            goalie_id = self._most_frequent_starter(prior_games, team)
            if goalie_id is not None:
                return self._goalie_game_log(prior_games, goalie_id, None)

        if not rows:
            return pd.DataFrame()

        log = pd.DataFrame(rows).sort_values("game_date")
        return log

    @staticmethod
    def _most_frequent_starter(prior_games: pd.DataFrame, team: str) -> int | None:
        """Find the goalie with the most starts for a team in prior games."""
        home_starts = prior_games.loc[prior_games["home_team"] == team, "home_starter_id"].dropna()
        away_starts = prior_games.loc[prior_games["away_team"] == team, "away_starter_id"].dropna()
        all_starts = pd.concat([home_starts, away_starts])
        if all_starts.empty:
            return None
        return int(all_starts.mode().iloc[0])

    @staticmethod
    def _aggregate_goalie_log(
        log: pd.DataFrame,
    ) -> dict[str, float]:
        """Aggregate a goalie game log into season-to-date stats."""
        nan = float("nan")
        if log.empty:
            return {
                "sv_pct": nan,
                "gaa": nan,
                "gsaa": nan,
                "shutouts": nan,
                "games_started": nan,
            }
        n = len(log)
        total_sa = log["shots_against"].sum()
        total_ga = log["goals_against"].sum()
        total_saves = log["saves"].sum()
        total_shutouts = log["shutout"].sum()

        sv_pct = total_saves / total_sa if total_sa > 0 else nan
        gaa = total_ga / n
        gsaa = total_saves - (total_sa * _LEAGUE_AVG_SV_PCT) if total_sa > 0 else nan

        return {
            "sv_pct": sv_pct,
            "gaa": gaa,
            "gsaa": gsaa,
            "shutouts": float(total_shutouts),
            "games_started": float(n),
        }

    def _extract_from_game_log(
        self,
        features: dict[str, float | None],
        prior_games: pd.DataFrame,
        home_team: str | None,
        away_team: str | None,
        home_sid: int | None,
        away_sid: int | None,
        nan: float,
    ) -> None:
        """Populate features from point-in-time game log stats."""
        home_log = self._goalie_game_log(prior_games, home_sid, home_team)
        away_log = self._goalie_game_log(prior_games, away_sid, away_team)

        home_s = self._aggregate_goalie_log(home_log)
        away_s = self._aggregate_goalie_log(away_log)

        # Base features (same as goalie_df path)
        self._populate_base_features(features, home_s, away_s, nan)

        # Backup GAA from game log
        features["home_backup_gaa"] = self._backup_gaa_from_games(
            prior_games,
            home_team,
            home_sid,
            home_log,
        )
        features["away_backup_gaa"] = self._backup_gaa_from_games(
            prior_games,
            away_team,
            away_sid,
            away_log,
        )

        # Rolling 6-game features
        self._populate_rolling_features(
            features,
            home_log,
            away_log,
            nan,
        )

    def _backup_gaa_from_games(
        self,
        prior_games: pd.DataFrame,
        team: str | None,
        starter_id: int | None,
        starter_log: pd.DataFrame,
    ) -> float:
        """Find backup goalie's GAA from game-level data."""
        nan = float("nan")
        if not team:
            return nan

        # Find all goalies who started for this team
        home_starts = prior_games.loc[prior_games["home_team"] == team, "home_starter_id"].dropna()
        away_starts = prior_games.loc[prior_games["away_team"] == team, "away_starter_id"].dropna()
        all_starts = pd.concat([home_starts, away_starts])
        if all_starts.empty:
            return nan

        # Count starts per goalie, exclude current starter
        start_counts = all_starts.value_counts()
        if starter_id is not None:
            start_counts = start_counts.drop(starter_id, errors="ignore")
        elif not starter_log.empty:
            # Exclude the resolved starter (most frequent)
            most_freq = self._most_frequent_starter(prior_games, team)
            if most_freq is not None:
                start_counts = start_counts.drop(most_freq, errors="ignore")

        if start_counts.empty:
            return nan

        backup_id = int(start_counts.index[0])
        backup_log = self._goalie_game_log(prior_games, backup_id, None)
        if backup_log.empty:
            return nan
        backup_stats = self._aggregate_goalie_log(backup_log)
        return backup_stats["gaa"]

    # ------------------------------------------------------------------
    # Season-cumulative path (from goalie_df — legacy/inference)
    # ------------------------------------------------------------------

    def _extract_from_goalie_df(
        self,
        features: dict[str, float | None],
        goalie_df: pd.DataFrame,
        season: int | None,
        home_team: str | None,
        away_team: str | None,
        home_sid: int | None,
        away_sid: int | None,
        nan: float,
    ) -> None:
        """Populate features from season-cumulative goalie_df (legacy path)."""
        season_df = (
            goalie_df[goalie_df["season"] == season]
            if season is not None and "season" in goalie_df.columns
            else goalie_df
        )

        home_row = self._resolve_starter_from_df(season_df, home_sid, home_team)
        away_row = self._resolve_starter_from_df(season_df, away_sid, away_team)

        home_s = self._goalie_stats_from_row(home_row, nan)
        away_s = self._goalie_stats_from_row(away_row, nan)

        self._populate_base_features(features, home_s, away_s, nan)

        # Backup GAA from goalie_df
        home_resolved_id = self._resolve_id(home_row, home_sid)
        away_resolved_id = self._resolve_id(away_row, away_sid)
        features["home_backup_gaa"] = self._backup_gaa_from_df(
            season_df,
            home_team,
            home_resolved_id,
            nan,
        )
        features["away_backup_gaa"] = self._backup_gaa_from_df(
            season_df,
            away_team,
            away_resolved_id,
            nan,
        )

        # Rolling features are NaN when using goalie_df (no game-level data)
        # (already initialized to NaN)

    @staticmethod
    def _resolve_starter_from_df(
        season_df: pd.DataFrame,
        player_id: int | None,
        team: str | None,
    ) -> pd.Series | None:
        """Find the goalie row for the given starter, or fall back to the
        team's most-started goalie."""
        if player_id is not None:
            row = season_df[season_df["player_id"] == player_id]
            if not row.empty:
                return row.iloc[0]
        if not team:
            return None
        team_goalies = season_df[season_df["team"] == team]
        if team_goalies.empty:
            return None
        if "games_started" not in team_goalies.columns:
            return team_goalies.iloc[0]
        team_goalies = team_goalies.sort_values(
            "games_started",
            ascending=False,
            na_position="last",
        )
        return team_goalies.iloc[0]

    @staticmethod
    def _goalie_stats_from_row(
        row: pd.Series | None,
        nan: float,
    ) -> dict[str, float]:
        """Extract goalie stats dict from a goalie_df row."""
        if row is None:
            return {
                "sv_pct": nan,
                "gaa": nan,
                "gsaa": nan,
                "shutouts": nan,
                "games_started": nan,
            }

        def _safe_float(col: str) -> float:
            if col in row.index and not pd.isna(row.get(col)):
                return float(row[col])
            return nan

        sv_pct = _safe_float("save_pct")
        gaa = _safe_float("gaa")
        shutouts = _safe_float("shutouts")
        gs = _safe_float("games_started")

        saves_val = row.get("saves")
        sa_val = row.get("shots_against")
        if (
            saves_val is not None
            and sa_val is not None
            and not pd.isna(saves_val)
            and not pd.isna(sa_val)
        ):
            gsaa = float(saves_val) - (float(sa_val) * _LEAGUE_AVG_SV_PCT)
        else:
            gsaa = nan

        return {
            "sv_pct": sv_pct,
            "gaa": gaa,
            "gsaa": gsaa,
            "shutouts": shutouts,
            "games_started": gs,
        }

    @staticmethod
    def _resolve_id(row: pd.Series | None, fallback: int | None) -> int | None:
        if row is not None and "player_id" in row.index:
            return int(row["player_id"])
        return fallback

    @staticmethod
    def _backup_gaa_from_df(
        season_df: pd.DataFrame,
        team: str | None,
        starter_id: int | None,
        nan: float,
    ) -> float:
        """Find the backup goalie's GAA from goalie_df."""
        if not team:
            return nan
        team_goalies = season_df[season_df["team"] == team]
        if team_goalies.empty:
            return nan
        if "games_started" in team_goalies.columns:
            team_goalies = team_goalies.sort_values(
                "games_started",
                ascending=False,
                na_position="last",
            )
        if starter_id is not None:
            backups = team_goalies[team_goalies["player_id"] != starter_id]
        else:
            backups = team_goalies.iloc[1:] if len(team_goalies) > 1 else pd.DataFrame()
        if backups.empty:
            return nan
        gaa_val = backups.iloc[0].get("gaa")
        if gaa_val is not None and not pd.isna(gaa_val):
            return float(gaa_val)
        return nan

    # ------------------------------------------------------------------
    # Shared feature population
    # ------------------------------------------------------------------

    @staticmethod
    def _populate_base_features(
        features: dict[str, float | None],
        home_s: dict[str, float],
        away_s: dict[str, float],
        nan: float,
    ) -> None:
        """Set the 13 base goaltending features from stat dicts."""
        features["home_starter_sv_pct"] = home_s["sv_pct"]
        features["home_starter_gaa"] = home_s["gaa"]
        features["home_starter_gsaa"] = home_s["gsaa"]
        features["home_starter_shutouts"] = home_s["shutouts"]
        features["home_starter_games_started"] = home_s["games_started"]

        features["away_starter_sv_pct"] = away_s["sv_pct"]
        features["away_starter_gaa"] = away_s["gaa"]
        features["away_starter_gsaa"] = away_s["gsaa"]
        features["away_starter_shutouts"] = away_s["shutouts"]
        features["away_starter_games_started"] = away_s["games_started"]

        h_sv, a_sv = home_s["sv_pct"], away_s["sv_pct"]
        features["starter_sv_pct_diff"] = (
            (h_sv - a_sv) if not pd.isna(h_sv) and not pd.isna(a_sv) else nan
        )

        h_gaa, a_gaa = home_s["gaa"], away_s["gaa"]
        features["starter_gaa_diff"] = (
            (a_gaa - h_gaa) if not pd.isna(h_gaa) and not pd.isna(a_gaa) else nan
        )

        h_gsaa, a_gsaa = home_s["gsaa"], away_s["gsaa"]
        features["starter_gsaa_diff"] = (
            (h_gsaa - a_gsaa) if not pd.isna(h_gsaa) and not pd.isna(a_gsaa) else nan
        )

    # ------------------------------------------------------------------
    # Rolling features (6-game window)
    # ------------------------------------------------------------------

    def _populate_rolling_features(
        self,
        features: dict[str, float | None],
        home_log: pd.DataFrame,
        away_log: pd.DataFrame,
        nan: float,
    ) -> None:
        """Compute 6-game rolling SV%, GAA, and trend for each starter."""
        h_roll = self._rolling_stats(home_log)
        a_roll = self._rolling_stats(away_log)

        features["home_starter_sv_pct_6g"] = h_roll["sv_pct"]
        features["away_starter_sv_pct_6g"] = a_roll["sv_pct"]
        features["home_starter_gaa_6g"] = h_roll["gaa"]
        features["away_starter_gaa_6g"] = a_roll["gaa"]
        features["home_starter_trend"] = h_roll["trend"]
        features["away_starter_trend"] = a_roll["trend"]

    @staticmethod
    def _rolling_stats(log: pd.DataFrame) -> dict[str, float]:
        """Compute rolling window stats from a goalie game log.

        Returns sv_pct (last N games), gaa (last N), and trend
        (SV% slope: last 3 minus prior 3 within the window).
        """
        nan = float("nan")
        if log.empty or len(log) < _MIN_GAMES_FOR_STATS:
            return {"sv_pct": nan, "gaa": nan, "trend": nan}

        recent = log.tail(_ROLLING_WINDOW)
        n = len(recent)

        total_sa = recent["shots_against"].sum()
        total_ga = recent["goals_against"].sum()
        total_saves = recent["saves"].sum()

        sv_pct = total_saves / total_sa if total_sa > 0 else nan
        gaa = total_ga / n

        # Trend: compare SV% of recent half vs older half of the window.
        # Positive trend = improving. Need at least 4 games (2+2 split).
        if n >= 4:
            mid = n // 2
            older = recent.iloc[:mid]
            newer = recent.iloc[mid:]
            older_sa = older["shots_against"].sum()
            newer_sa = newer["shots_against"].sum()
            if older_sa > 0 and newer_sa > 0:
                older_sv = older["saves"].sum() / older_sa
                newer_sv = newer["saves"].sum() / newer_sa
                trend = newer_sv - older_sv
            else:
                trend = nan
        else:
            trend = nan

        return {"sv_pct": sv_pct, "gaa": gaa, "trend": trend}

    # ------------------------------------------------------------------
    # Feature name registry
    # ------------------------------------------------------------------

    def _feature_names(self) -> list[str]:
        return [
            # Base season-to-date features (15)
            "home_starter_sv_pct",
            "home_starter_gaa",
            "home_starter_gsaa",
            "home_starter_shutouts",
            "home_starter_games_started",
            "away_starter_sv_pct",
            "away_starter_gaa",
            "away_starter_gsaa",
            "away_starter_shutouts",
            "away_starter_games_started",
            "starter_sv_pct_diff",
            "starter_gaa_diff",
            "starter_gsaa_diff",
            "home_backup_gaa",
            "away_backup_gaa",
            # Rolling 6-game features (6)
            "home_starter_sv_pct_6g",
            "away_starter_sv_pct_6g",
            "home_starter_gaa_6g",
            "away_starter_gaa_6g",
            "home_starter_trend",
            "away_starter_trend",
        ]
