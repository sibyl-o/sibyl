"""Walk-forward win-probability backtesting for NHL models (F11.nhl).

Mirrors ``sibyl.domains.nfl.backtest.NFLBacktester`` — train on seasons
``[train_start .. T-1]``, predict each game of test season ``T``, advance —
but adapted to the NHL schema and model contract:

  * Data is in PostgreSQL ``nhl_games`` (regular season = ``game_type='R'``
    and ``game_state='OFF'``), queried via ``NHLDatabase.fetch_dataframe``
    (NHLDatabase has no ``fetch_all``).
  * ``NHLPredictionModel.predict_full`` returns a single collapsed
    ``probability``; for a home-moneyline contract that probability IS the
    home-win probability. The model reads its features from a ``games_df``
    (+ goalie/skater/rosters/standings) passed in ``**context``, sliced
    strictly before each game's date — mirroring the production scanner
    ``sibyl.monitoring.opportunities.nhl``.
  * NHL has no persisted closing-line/odds data, so — unlike NFL — this scores
    only win probability vs outcome (``hit_rate`` + Brier-skill ``ic``), which
    is exactly what the autopilot canary gate consumes.

Per-fold training reuses ``NHLModelTrainer``. Seasons are single end-year ints
(e.g. ``2026`` = the 2025-26 season).

Leakage caveat (shared with ``NHLModelTrainer``): goalie/skater supporting
stats are season-cumulative with no as-of date, so within-test-season features
see full-season aggregates. This matches the trainer's own behaviour and the
production feature pipeline; treat the resulting metrics as an optimistic
in-sample-ish estimate of the live feature set, consistent across folds.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pandas as pd

from sibyl.backtesting.winprob import (
    WalkForwardDeadline,
    WinProbPrediction,
    WinProbReport,
    WinProbSeasonReport,
    compute_season_metrics,
)

logger = logging.getLogger(__name__)

# Columns + filters discovered from the NHL trainer and opportunity scanner.
_REG_SEASON_FILTER = "game_type = 'R' AND game_state = 'OFF'"


class NHLBacktester:
    """Walk-forward win-probability backtester for NHL models.

    For each test season T: train on ``[train_start .. T]`` (T held out as the
    trainer's validation fold), load the fold model, predict each completed
    regular-season game in T, and score home-win accuracy + Brier.
    """

    def __init__(self, db: Any, model_dir: str | Path = "/tmp/sibyl_nhl_backtest") -> None:
        self._db = db
        self._model_dir = Path(model_dir)

    def run(
        self,
        train_start: int = 2022,
        test_seasons: list[int] | None = None,
        min_train_seasons: int = 2,
        max_runtime_seconds: float | None = None,
    ) -> WinProbReport:
        """Run the walk-forward backtest. Returns a :class:`WinProbReport`.

        ``max_runtime_seconds`` bounds the (per-fold model-retraining) sweep so a
        slow leg can't blow ``autopilot retrain --all``'s systemd budget and trip
        a SIGTERM (OPS #2306); it raises :class:`TimeoutError` between folds when
        the budget is spent. ``None`` / ``<= 0`` disables the bound.
        """
        available = self._available_seasons()
        if not available:
            raise ValueError("No completed NHL regular-season games found in database")

        if test_seasons is None:
            first_test = train_start + min_train_seasons
            test_seasons = [s for s in available if s >= first_test]
        if not test_seasons:
            raise ValueError(
                f"No NHL test seasons available. Available: {available}, "
                f"first eligible: {train_start + min_train_seasons}"
            )

        logger.info(
            "NHL backtest: train_start=%d, test_seasons=%s, min_train=%d",
            train_start,
            test_seasons,
            min_train_seasons,
        )

        deadline = WalkForwardDeadline(max_runtime_seconds)
        season_reports: list[WinProbSeasonReport] = []
        for test_season in test_seasons:
            deadline.check(domain="nhl", completed_folds=len(season_reports))
            train_seasons = [s for s in available if train_start <= s < test_season]
            if len(train_seasons) < min_train_seasons:
                logger.warning(
                    "Skipping NHL %d: only %d train seasons (need %d)",
                    test_season,
                    len(train_seasons),
                    min_train_seasons,
                )
                continue
            season_reports.append(self._run_single_season(train_seasons, test_season))

        return WinProbReport(
            season_reports=season_reports,
            train_start=train_start,
            min_train_seasons=min_train_seasons,
            domain="nhl",
        )

    def _available_seasons(self) -> list[int]:
        df = self._db.fetch_dataframe(
            f"SELECT DISTINCT season FROM nhl_games "
            f"WHERE home_score IS NOT NULL AND {_REG_SEASON_FILTER} "
            f"ORDER BY season",
            (),
        )
        if df is None or df.empty:
            return []
        return [int(s) for s in df["season"].tolist()]

    def _run_single_season(self, train_seasons: list[int], test_season: int) -> WinProbSeasonReport:
        from sibyl.domains.nhl.model import NHLPredictionModel
        from sibyl.domains.nhl.trainer import NHLModelTrainer

        output_dir = self._model_dir / f"fold_{test_season}"
        trainer = NHLModelTrainer(self._db, output_dir=output_dir)
        all_seasons = train_seasons + [test_season]
        metrics = trainer.train(seasons=all_seasons, val_season=test_season)
        logger.info("NHL fold %d train metrics: %s", test_season, metrics)

        model = NHLPredictionModel(model_dir=str(output_dir), db=self._db)
        model.load()
        if not getattr(model, "_loaded", False):
            logger.error("NHL model failed to load for fold %d", test_season)
            return WinProbSeasonReport(season=test_season, n_games=0)

        test_games = self._fetch_test_games(test_season)
        if test_games.empty:
            model.unload()
            return WinProbSeasonReport(season=test_season, n_games=0)

        supporting = self._load_supporting(all_seasons)
        predictions = self._predict_games(model, test_games, supporting, test_season)
        model.unload()

        accuracy, brier = compute_season_metrics(predictions)
        return WinProbSeasonReport(
            season=test_season,
            n_games=len(predictions),
            predictions=predictions,
            win_accuracy=accuracy,
            win_brier=brier,
        )

    def _fetch_test_games(self, season: int) -> pd.DataFrame:
        df = self._db.fetch_dataframe(
            f"SELECT game_id, season, game_date, home_team, away_team, "
            f"home_score, away_score "
            f"FROM nhl_games "
            f"WHERE season = %s AND {_REG_SEASON_FILTER} "
            f"AND home_score IS NOT NULL AND away_score IS NOT NULL "
            f"ORDER BY game_date",
            (season,),
        )
        if df is None or df.empty:
            return pd.DataFrame()
        df["game_date"] = pd.to_datetime(df["game_date"]).dt.date
        logger.info("NHL test season %d: %d games", season, len(df))
        return df

    def _load_supporting(self, seasons: list[int]) -> dict[str, pd.DataFrame]:
        history_min = min(seasons) - 1
        out: dict[str, pd.DataFrame] = {}
        queries: tuple[tuple[str, str, tuple[Any, ...]], ...] = (
            (
                "games_df",
                "SELECT game_id, season, game_date, home_team, away_team, "
                "home_score, away_score, home_shots, away_shots, "
                "home_starter_id, away_starter_id, game_type, game_state, venue "
                "FROM nhl_games WHERE season >= %s AND home_score IS NOT NULL "
                "AND away_score IS NOT NULL",
                (history_min,),
            ),
            ("goalie_df", "SELECT * FROM nhl_goalie_stats WHERE season = ANY(%s)", (seasons,)),
            ("skater_df", "SELECT * FROM nhl_skater_stats WHERE season = ANY(%s)", (seasons,)),
            ("rosters_df", "SELECT * FROM nhl_rosters WHERE season = ANY(%s)", (seasons,)),
            ("standings_df", "SELECT * FROM nhl_standings WHERE season = ANY(%s)", (seasons,)),
        )
        for key, sql, params in queries:
            try:
                df = self._db.fetch_dataframe(sql, params)
                out[key] = df if df is not None else pd.DataFrame()
            except Exception as exc:  # noqa: BLE001 — a missing support table mustn't kill the fold
                logger.debug("NHL %s query failed: %s", key, exc)
                out[key] = pd.DataFrame()
        if not out["games_df"].empty:
            out["games_df"]["game_date"] = pd.to_datetime(out["games_df"]["game_date"]).dt.date
        return out

    def _predict_games(
        self,
        model: Any,
        games_df: pd.DataFrame,
        supporting: dict[str, pd.DataFrame],
        season: int,
    ) -> list[WinProbPrediction]:
        from sibyl.domains.base import ContractMetadata

        support_games = supporting.get("games_df", pd.DataFrame())
        predictions: list[WinProbPrediction] = []
        for _, row in games_df.iterrows():
            home, away = row["home_team"], row["away_team"]
            game_date = row["game_date"]
            if not support_games.empty:
                sliced = support_games[support_games["game_date"] < game_date]
            else:
                sliced = support_games

            meta = ContractMetadata(
                domain="nhl",
                contract_type="moneyline",
                raw_id=f"BT-{row['game_id']}",
                extra={
                    "home_team": home,
                    "away_team": away,
                    "game_date": game_date,
                    "is_home": True,
                    "season": season,
                    "game_type": "R",
                },
            )
            ctx = {
                "home_team": home,
                "away_team": away,
                "game_date": game_date,
                "game_type": "R",
                "games_df": sliced,
                "goalie_df": supporting.get("goalie_df"),
                "skater_df": supporting.get("skater_df"),
                "rosters_df": supporting.get("rosters_df"),
                "standings_df": supporting.get("standings_df"),
            }
            result = model.predict_full(meta.raw_id, meta, **ctx)
            prob = result.get("probability")
            if prob is None:
                prob = 0.5
            predictions.append(
                WinProbPrediction(
                    game_id=str(row["game_id"]),
                    season=season,
                    game_date=game_date,
                    home_team=home,
                    away_team=away,
                    predicted_win_prob=float(prob),
                    home_score=int(row["home_score"]),
                    away_score=int(row["away_score"]),
                )
            )
        logger.info("NHL generated %d predictions for season %d", len(predictions), season)
        return predictions
