"""Walk-forward win-probability backtesting for MLB models (F11.mlb).

Mirrors ``sibyl.domains.nfl.backtest.NFLBacktester`` — train on seasons
``[train_start .. T-1]``, predict each game of test season ``T``, advance —
but adapted to the MLB schema and model contract:

  * Data is in PostgreSQL ``mlb_games`` (completed = ``status='Final'``; there is
    no ``game_type`` column), queried via ``MLBDatabase.fetch_dataframe``
    (MLBDatabase has no ``fetch_all``).
  * ``MLBPredictionModel.predict_full`` returns a single collapsed
    ``probability``; for a ``contract_type='win'`` home contract that IS the
    home-win probability. The model reads features from a ``games_df``
    (+ pitching/batting/rosters/standings) passed in ``**context``, sliced
    strictly before each game's date — mirroring the production scanner
    ``sibyl.monitoring.opportunities.mlb``. The model has no ``set_week`` (MLB is
    date-driven, not week-driven).
  * MLB has no persisted closing-line/odds data, so — unlike NFL — this scores
    only win probability vs outcome (``hit_rate`` + Brier-skill ``ic``), which
    is exactly what the autopilot canary gate consumes.

Per-fold training reuses ``MLBModelTrainer``. Seasons are calendar-year ints.

Leakage caveat (shared with ``MLBModelTrainer``): pitching/batting supporting
stats are season-cumulative, so within-test-season features see full-season
aggregates. This matches the trainer's own behaviour and the production feature
pipeline; treat the metrics as an optimistic estimate, consistent across folds.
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


class MLBBacktester:
    """Walk-forward win-probability backtester for MLB models.

    For each test season T: train on ``[train_start .. T]`` (T held out as the
    trainer's validation fold), load the fold model, predict each completed game
    in T, and score home-win accuracy + Brier.
    """

    def __init__(self, db: Any, model_dir: str | Path = "/tmp/sibyl_mlb_backtest") -> None:
        self._db = db
        self._model_dir = Path(model_dir)

    def run(
        self,
        train_start: int = 2021,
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
            raise ValueError("No completed MLB games found in database")

        if test_seasons is None:
            first_test = train_start + min_train_seasons
            test_seasons = [s for s in available if s >= first_test]
        if not test_seasons:
            raise ValueError(
                f"No MLB test seasons available. Available: {available}, "
                f"first eligible: {train_start + min_train_seasons}"
            )

        logger.info(
            "MLB backtest: train_start=%d, test_seasons=%s, min_train=%d",
            train_start,
            test_seasons,
            min_train_seasons,
        )

        deadline = WalkForwardDeadline(max_runtime_seconds)
        season_reports: list[WinProbSeasonReport] = []
        for test_season in test_seasons:
            deadline.check(domain="mlb", completed_folds=len(season_reports))
            train_seasons = [s for s in available if train_start <= s < test_season]
            if len(train_seasons) < min_train_seasons:
                logger.warning(
                    "Skipping MLB %d: only %d train seasons (need %d)",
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
            domain="mlb",
        )

    def _available_seasons(self) -> list[int]:
        df = self._db.fetch_dataframe(
            "SELECT DISTINCT season FROM mlb_games "
            "WHERE home_score IS NOT NULL AND away_score IS NOT NULL "
            "AND status = 'Final' ORDER BY season",
            (),
        )
        if df is None or df.empty:
            return []
        return [int(s) for s in df["season"].tolist()]

    def _run_single_season(self, train_seasons: list[int], test_season: int) -> WinProbSeasonReport:
        from sibyl.domains.mlb.model import MLBPredictionModel
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        output_dir = self._model_dir / f"fold_{test_season}"
        trainer = MLBModelTrainer(self._db, output_dir=output_dir)
        all_seasons = train_seasons + [test_season]
        metrics = trainer.train(seasons=all_seasons, val_season=test_season)
        logger.info("MLB fold %d train metrics: %s", test_season, metrics)

        model = MLBPredictionModel(model_dir=str(output_dir), db=self._db)
        model.load()
        if not getattr(model, "_loaded", False):
            logger.error("MLB model failed to load for fold %d", test_season)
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
            "SELECT game_id, season, game_date, home_team, away_team, "
            "home_score, away_score "
            "FROM mlb_games "
            "WHERE season = %s AND status = 'Final' "
            "AND home_score IS NOT NULL AND away_score IS NOT NULL "
            "ORDER BY game_date",
            (season,),
        )
        if df is None or df.empty:
            return pd.DataFrame()
        df["game_date"] = pd.to_datetime(df["game_date"]).dt.date
        logger.info("MLB test season %d: %d games", season, len(df))
        return df

    def _load_supporting(self, seasons: list[int]) -> dict[str, pd.DataFrame]:
        history_min = min(seasons) - 1
        out: dict[str, pd.DataFrame] = {}
        queries: tuple[tuple[str, str, tuple[Any, ...]], ...] = (
            (
                "games_df",
                "SELECT game_id, season, game_date, home_team, away_team, "
                "home_score, away_score, home_starter_id, away_starter_id "
                "FROM mlb_games WHERE season >= %s AND home_score IS NOT NULL "
                "AND away_score IS NOT NULL",
                (history_min,),
            ),
            ("pitching_df", "SELECT * FROM mlb_pitching_stats WHERE season = ANY(%s)", (seasons,)),
            ("batting_df", "SELECT * FROM mlb_batting_stats WHERE season = ANY(%s)", (seasons,)),
            ("rosters_df", "SELECT * FROM mlb_rosters WHERE season = ANY(%s)", (seasons,)),
            ("standings_df", "SELECT * FROM mlb_standings WHERE season = ANY(%s)", (seasons,)),
        )
        for key, sql, params in queries:
            try:
                df = self._db.fetch_dataframe(sql, params)
                out[key] = df if df is not None else pd.DataFrame()
            except Exception as exc:  # noqa: BLE001 — a missing support table mustn't kill the fold
                logger.debug("MLB %s query failed: %s", key, exc)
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
                domain="mlb",
                contract_type="win",
                raw_id=f"BT-{row['game_id']}",
                extra={
                    "home_team": home,
                    "away_team": away,
                    "game_date": game_date,
                    "is_home": True,
                    "season": season,
                },
            )
            ctx = {
                "home_team": home,
                "away_team": away,
                "game_date": game_date,
                "games_df": sliced,
                "pitching_df": supporting.get("pitching_df"),
                "batting_df": supporting.get("batting_df"),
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
        logger.info("MLB generated %d predictions for season %d", len(predictions), season)
        return predictions
