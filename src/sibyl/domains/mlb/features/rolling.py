"""Rolling stats feature extractor for MLB game prediction.

Computes point-in-time rolling statistics from per-game boxscore tables.
This is the CRITICAL data-leakage fix: all lookbacks use strict
``game_date < this_game_date`` filtering so no future information leaks
into feature vectors.

Features (30 total):
    - Starter rolling (16): ERA/WHIP/K-BB over 14g and 30g windows,
      average IP over 5 starts, pitch-count trend, rest days.
    - Team batting rolling (14): OPS/HR-rate/BB-rate/SO-rate/ISO over
      14g and 30g windows, plus home-away diffs.
"""

from __future__ import annotations

import logging
from datetime import date

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def _parse_game_date(game: dict) -> date | None:
    """Safely parse game_date from a game dict to a date object."""
    raw = game.get("game_date")
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw
    try:
        return pd.Timestamp(raw).date()  # type: ignore[no-any-return]
    except (ValueError, TypeError) as exc:
        logger.debug("rolling._parse_game_date failed for %r: %s", raw, exc)
        return None


class RollingFeatureExtractor:
    """Extract point-in-time rolling statistics for an MLB game.

    All features use strict ``game_date < this_game_date`` filtering so
    there is zero data leakage from future games.

    Args:
        game: Dict with home_team, away_team, season, game_date,
            home_starter_id, away_starter_id.
        game_pitching_df: Per-game pitching boxscores with columns:
            game_id, season, game_date, player_id, team, is_starter,
            ip, hits_allowed, runs_allowed, earned_runs, walks,
            strikeouts, hr_allowed, pitches_thrown.
        game_batting_df: Per-game batting boxscores with columns:
            game_id, season, game_date, player_id, team, ab, hits,
            hr, rbi, bb, so, pa.
    """

    def __init__(self) -> None:
        # HEADROOM HARDENING, not the OPS #2845 root cause (the 2026-08-16
        # retrain timeout was transient host contention — see
        # deploy/systemd/sibyl-retrain-mlb.service).  The hardening itself is
        # real: the trainer passes the SAME game_pitching_df / game_batting_df
        # object for every game in a thread (thread_local.extractor, one
        # instance per thread), and copying + date-converting the full
        # ~150k-row DF on every call is O(n_games × n_df_rows) total.  Cache
        # the derived copy per source object so copy+to_datetime runs once
        # per thread.
        #
        # The cache stores the SOURCE DataFrame reference — (src, derived) —
        # and serves only on `df is cached_src`.  Keying on a bare id()
        # without holding a reference is a use-after-free hazard in a
        # long-lived caller: the source DF can be GC'd and CPython recycles
        # its id for a new DataFrame, silently serving a stale derived copy.
        # Holding the strong ref also guarantees the id can never be recycled
        # while the entry is alive.
        self._pitch_cache: tuple[pd.DataFrame, pd.DataFrame] | None = None
        self._bat_cache: tuple[pd.DataFrame, pd.DataFrame] | None = None

    def _get_pdf(self, game_pitching_df: pd.DataFrame) -> pd.DataFrame:
        """Return a pre-processed (date-converted) copy, cached by source identity."""
        if self._pitch_cache is None or self._pitch_cache[0] is not game_pitching_df:
            pdf = game_pitching_df.copy()
            pdf["game_date"] = pd.to_datetime(pdf["game_date"]).dt.date
            self._pitch_cache = (game_pitching_df, pdf)
        return self._pitch_cache[1]

    def _get_bdf(self, game_batting_df: pd.DataFrame) -> pd.DataFrame:
        """Return a pre-processed (date-converted) copy, cached by source identity."""
        if self._bat_cache is None or self._bat_cache[0] is not game_batting_df:
            bdf = game_batting_df.copy()
            bdf["game_date"] = pd.to_datetime(bdf["game_date"]).dt.date
            self._bat_cache = (game_batting_df, bdf)
        return self._bat_cache[1]

    def extract(
        self,
        game: dict,
        game_pitching_df: pd.DataFrame | None,
        game_batting_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract rolling features for a game.

        Returns:
            Dict of feature_name -> float | None.  Missing features are
            ``float("nan")`` (XGBoost handles NaN natively).
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        game_date = _parse_game_date(game)
        if game_date is None:
            return features

        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")
        home_sid = game.get("home_starter_id")
        away_sid = game.get("away_starter_id")

        # --- Starter rolling features ---
        if game_pitching_df is not None and not game_pitching_df.empty:
            pdf = self._get_pdf(game_pitching_df)

            for prefix, sid in [("home", home_sid), ("away", away_sid)]:
                era_14 = self._starter_rolling_era(sid, game_date, pdf, 14)
                era_30 = self._starter_rolling_era(sid, game_date, pdf, 30)
                whip_14 = self._starter_rolling_whip(sid, game_date, pdf, 14)
                whip_30 = self._starter_rolling_whip(sid, game_date, pdf, 30)
                kbb_14 = self._starter_rolling_kbb(sid, game_date, pdf, 14)
                kbb_30 = self._starter_rolling_kbb(sid, game_date, pdf, 30)
                ip_avg = self._starter_ip_avg(sid, game_date, pdf, 5)
                pitch_trend = self._starter_pitch_trend(sid, game_date, pdf, 5)
                rest = self._starter_rest_days(sid, game_date, pdf)

                features[f"{prefix}_starter_era_14g"] = era_14
                features[f"{prefix}_starter_era_30g"] = era_30
                features[f"{prefix}_starter_whip_14g"] = whip_14
                features[f"{prefix}_starter_whip_30g"] = whip_30
                features[f"{prefix}_starter_kbb_14g"] = kbb_14
                features[f"{prefix}_starter_kbb_30g"] = kbb_30
                features[f"{prefix}_starter_ip_avg_5"] = ip_avg
                features[f"{prefix}_starter_pitch_trend_5"] = pitch_trend
                features[f"{prefix}_starter_rest_days"] = rest

        # --- Team batting rolling features ---
        if game_batting_df is not None and not game_batting_df.empty:
            bdf = self._get_bdf(game_batting_df)

            for prefix, team in [("home", home_team), ("away", away_team)]:
                ops_14 = self._team_batting_rolling_ops(team, game_date, bdf, 14)
                ops_30 = self._team_batting_rolling_ops(team, game_date, bdf, 30)
                hr_14 = self._team_batting_rolling_rate(team, game_date, bdf, 14, "hr", "pa")
                bb_14 = self._team_batting_rolling_rate(team, game_date, bdf, 14, "bb", "pa")
                so_14 = self._team_batting_rolling_rate(team, game_date, bdf, 14, "so", "pa")
                iso_14 = self._team_batting_rolling_iso(team, game_date, bdf, 14)

                features[f"{prefix}_team_ops_14g"] = ops_14
                features[f"{prefix}_team_ops_30g"] = ops_30
                features[f"{prefix}_team_hr_rate_14g"] = hr_14
                features[f"{prefix}_team_bb_rate_14g"] = bb_14
                features[f"{prefix}_team_so_rate_14g"] = so_14
                features[f"{prefix}_team_iso_14g"] = iso_14

        # --- Diff features ---
        h_ops = features.get("home_team_ops_14g", nan)
        a_ops = features.get("away_team_ops_14g", nan)
        features["ops_rolling_diff"] = (
            (h_ops - a_ops)
            if (
                h_ops is not None
                and a_ops is not None
                and not pd.isna(h_ops)
                and not pd.isna(a_ops)
            )
            else nan
        )

        h_hr = features.get("home_team_hr_rate_14g", nan)
        a_hr = features.get("away_team_hr_rate_14g", nan)
        features["hr_rate_rolling_diff"] = (
            (h_hr - a_hr)
            if (h_hr is not None and a_hr is not None and not pd.isna(h_hr) and not pd.isna(a_hr))
            else nan
        )

        return features

    # ------------------------------------------------------------------
    # Starter helpers
    # ------------------------------------------------------------------

    def _starter_history(
        self,
        starter_id: int | None,
        game_date: date,
        pdf: pd.DataFrame,
        n_games: int,
    ) -> pd.DataFrame:
        """Return the last *n_games* starts for *starter_id* before *game_date*.

        Filters to ``is_starter == True`` rows strictly before *game_date*,
        sorted by date ascending, then takes the tail.
        """
        if starter_id is None:
            return pd.DataFrame()
        mask = (
            (pdf["player_id"] == starter_id)
            & (pdf["is_starter"] == True)  # noqa: E712
            & (pdf["game_date"] < game_date)
        )
        hist = pdf.loc[mask].sort_values("game_date")
        return hist.tail(n_games)

    def _starter_rolling_era(
        self,
        starter_id: int | None,
        game_date: date,
        pdf: pd.DataFrame,
        n_games: int,
    ) -> float:
        """ERA = earned_runs * 9 / ip over last *n_games* starts."""
        nan = float("nan")
        hist = self._starter_history(starter_id, game_date, pdf, n_games)
        if hist.empty:
            return nan
        total_ip = float(hist["ip"].sum())
        if total_ip <= 0:
            return nan
        total_er = float(hist["earned_runs"].sum())
        return total_er * 9.0 / total_ip

    def _starter_rolling_whip(
        self,
        starter_id: int | None,
        game_date: date,
        pdf: pd.DataFrame,
        n_games: int,
    ) -> float:
        """WHIP = (walks + hits_allowed) / ip over last *n_games* starts."""
        nan = float("nan")
        hist = self._starter_history(starter_id, game_date, pdf, n_games)
        if hist.empty:
            return nan
        total_ip = float(hist["ip"].sum())
        if total_ip <= 0:
            return nan
        total_walks = float(hist["walks"].sum())
        total_hits = float(hist["hits_allowed"].sum())
        return (total_walks + total_hits) / total_ip

    def _starter_rolling_kbb(
        self,
        starter_id: int | None,
        game_date: date,
        pdf: pd.DataFrame,
        n_games: int,
    ) -> float:
        """K-BB rate = (strikeouts - walks) / ip * 9 over last *n_games* starts."""
        nan = float("nan")
        hist = self._starter_history(starter_id, game_date, pdf, n_games)
        if hist.empty:
            return nan
        total_ip = float(hist["ip"].sum())
        if total_ip <= 0:
            return nan
        total_k = float(hist["strikeouts"].sum())
        total_bb = float(hist["walks"].sum())
        return (total_k - total_bb) / total_ip * 9.0

    def _starter_ip_avg(
        self,
        starter_id: int | None,
        game_date: date,
        pdf: pd.DataFrame,
        n_games: int,
    ) -> float:
        """Average IP over last *n_games* starts."""
        nan = float("nan")
        hist = self._starter_history(starter_id, game_date, pdf, n_games)
        if hist.empty:
            return nan
        return float(hist["ip"].mean())

    def _starter_pitch_trend(
        self,
        starter_id: int | None,
        game_date: date,
        pdf: pd.DataFrame,
        n_games: int,
    ) -> float:
        """Slope of pitches_thrown over last *n_games* starts (np.polyfit deg 1)."""
        nan = float("nan")
        hist = self._starter_history(starter_id, game_date, pdf, n_games)
        if len(hist) < 2:
            return nan
        pitches = hist["pitches_thrown"].values.astype(float)
        if np.any(np.isnan(pitches)):
            return nan
        x = np.arange(len(pitches), dtype=float)
        coeffs = np.polyfit(x, pitches, 1)
        return float(coeffs[0])

    def _starter_rest_days(
        self,
        starter_id: int | None,
        game_date: date,
        pdf: pd.DataFrame,
    ) -> float:
        """Days since this starter's last start before *game_date*."""
        nan = float("nan")
        if starter_id is None:
            return nan
        mask = (
            (pdf["player_id"] == starter_id)
            & (pdf["is_starter"] == True)  # noqa: E712
            & (pdf["game_date"] < game_date)
        )
        hist = pdf.loc[mask].sort_values("game_date")
        if hist.empty:
            return nan
        last_date = hist.iloc[-1]["game_date"]
        return float((game_date - last_date).days)

    # ------------------------------------------------------------------
    # Team batting helpers
    # ------------------------------------------------------------------

    def _team_game_dates(
        self,
        team: str,
        game_date: date,
        bdf: pd.DataFrame,
        n_games: int,
    ) -> list[tuple]:
        """Return the last *n_games* unique (game_id, game_date) for *team*
        strictly before *game_date*, sorted by date ascending."""
        if not team:
            return []
        mask = (bdf["team"] == team) & (bdf["game_date"] < game_date)
        team_rows = bdf.loc[mask]
        if team_rows.empty:
            return []
        # Get unique game dates (use game_id if available, else game_date)
        if "game_id" in team_rows.columns:
            unique_games = (
                team_rows[["game_id", "game_date"]]
                .drop_duplicates(subset=["game_id"])
                .sort_values("game_date")
            )
        else:
            unique_games = team_rows[["game_date"]].drop_duplicates().sort_values("game_date")
        return list(unique_games.tail(n_games).itertuples(index=False, name=None))

    def _team_batting_agg(
        self,
        team: str,
        game_date: date,
        bdf: pd.DataFrame,
        n_games: int,
    ) -> pd.DataFrame:
        """Aggregate individual batting rows into team-per-game totals,
        then return the last *n_games* team-game rows before *game_date*."""
        nan_df = pd.DataFrame()
        if not team:
            return nan_df
        mask = (bdf["team"] == team) & (bdf["game_date"] < game_date)
        team_rows = bdf.loc[mask]
        if team_rows.empty:
            return nan_df

        # Group by game (game_id if available, else game_date)
        group_col = "game_id" if "game_id" in team_rows.columns else "game_date"
        agg_cols = {
            "ab": "sum",
            "hits": "sum",
            "hr": "sum",
            "bb": "sum",
            "so": "sum",
            "pa": "sum",
            "game_date": "first",
        }
        # Only aggregate columns that exist
        agg_cols = {k: v for k, v in agg_cols.items() if k in team_rows.columns}
        if not agg_cols:
            return nan_df

        team_games = team_rows.groupby(group_col, sort=False).agg(agg_cols).reset_index()
        team_games = team_games.sort_values("game_date")
        return team_games.tail(n_games)

    def _team_batting_rolling_ops(
        self,
        team: str,
        game_date: date,
        bdf: pd.DataFrame,
        n_games: int,
    ) -> float:
        """Crude team OPS over last *n_games*: OBP + SLG.

        OBP = (hits + bb) / pa, SLG = (hits + hr) / ab.
        """
        nan = float("nan")
        agg = self._team_batting_agg(team, game_date, bdf, n_games)
        if agg.empty:
            return nan
        total_pa = float(agg["pa"].sum())
        total_ab = float(agg["ab"].sum())
        if total_pa <= 0 or total_ab <= 0:
            return nan
        total_hits = float(agg["hits"].sum())
        total_bb = float(agg["bb"].sum())
        total_hr = float(agg["hr"].sum())
        obp = (total_hits + total_bb) / total_pa
        slg = (total_hits + total_hr) / total_ab
        return obp + slg

    def _team_batting_rolling_rate(
        self,
        team: str,
        game_date: date,
        bdf: pd.DataFrame,
        n_games: int,
        numerator_col: str,
        denominator_col: str,
    ) -> float:
        """Generic rate stat: sum(numerator_col) / sum(denominator_col)."""
        nan = float("nan")
        agg = self._team_batting_agg(team, game_date, bdf, n_games)
        if agg.empty:
            return nan
        denom = float(agg[denominator_col].sum())
        if denom <= 0:
            return nan
        numer = float(agg[numerator_col].sum())
        return numer / denom

    def _team_batting_rolling_iso(
        self,
        team: str,
        game_date: date,
        bdf: pd.DataFrame,
        n_games: int,
    ) -> float:
        """Isolated power proxy: hr / ab over last *n_games*."""
        nan = float("nan")
        agg = self._team_batting_agg(team, game_date, bdf, n_games)
        if agg.empty:
            return nan
        total_ab = float(agg["ab"].sum())
        if total_ab <= 0:
            return nan
        total_hr = float(agg["hr"].sum())
        return total_hr / total_ab

    # ------------------------------------------------------------------
    # Feature name registry
    # ------------------------------------------------------------------

    def _feature_names(self) -> list[str]:
        return [
            "home_starter_era_14g",
            "away_starter_era_14g",
            "home_starter_era_30g",
            "away_starter_era_30g",
            "home_starter_whip_14g",
            "away_starter_whip_14g",
            "home_starter_whip_30g",
            "away_starter_whip_30g",
            "home_starter_kbb_14g",
            "away_starter_kbb_14g",
            "home_starter_kbb_30g",
            "away_starter_kbb_30g",
            "home_starter_ip_avg_5",
            "away_starter_ip_avg_5",
            "home_starter_pitch_trend_5",
            "away_starter_pitch_trend_5",
            "home_starter_rest_days",
            "away_starter_rest_days",
            "home_team_ops_14g",
            "away_team_ops_14g",
            "home_team_ops_30g",
            "away_team_ops_30g",
            "home_team_hr_rate_14g",
            "away_team_hr_rate_14g",
            "home_team_bb_rate_14g",
            "away_team_bb_rate_14g",
            "home_team_so_rate_14g",
            "away_team_so_rate_14g",
            "home_team_iso_14g",
            "away_team_iso_14g",
            "ops_rolling_diff",
            "hr_rate_rolling_diff",
        ]
