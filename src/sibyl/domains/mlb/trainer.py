"""MLB model training pipeline.

Orchestrates: query completed games -> extract features -> create targets
-> temporal split -> train 3 XGBoost models -> evaluate -> save artifacts.

Usage:
    from sibyl.domains.mlb.trainer import MLBModelTrainer
    from sibyl.domains.mlb.db import MLBDatabase

    db = MLBDatabase()
    trainer = MLBModelTrainer(db, output_dir="./models")
    metrics = trainer.train(seasons=[2022, 2023, 2024], val_season=2025)
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.shared.sports_native_provenance import NativeProfile, capture_native_profile

logger = logging.getLogger(__name__)


class MLBModelTrainer:
    """Train XGBoost models for MLB game outcome prediction.

    Produces 6 artifacts:
    - win_prob_model.json: XGBClassifier for home win probability
    - spread_model.json: XGBRegressor for home spread prediction
    - total_model.json: XGBRegressor for game total prediction
    - feature_names.json: Ordered feature names used in training
    - feature_importance.json: Sorted feature importance from win_prob model
    - metadata.json: Hyperparams, metrics, uncertainty estimates
    """

    DEFAULT_HYPERPARAMS = {
        "max_depth": 6,
        "learning_rate": 0.1,
        "n_estimators": 500,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "reg_alpha": 0.1,
        "reg_lambda": 1.0,
    }

    _PARAM_GRID: dict[str, list[int | float]] = {
        "max_depth": [5, 6, 7],
        "gamma": [0, 0.1, 0.5],
        "min_child_weight": [3, 5, 10],
    }

    MAX_WORKERS = 8

    def __init__(self, db: Any, output_dir: str | Path = "./models") -> None:
        """Initialize trainer.

        Args:
            db: MLBDatabase instance
            output_dir: Directory to save model artifacts
        """
        self.db = db
        self.output_dir = Path(output_dir)
        self._native_profile: NativeProfile | None = None

    def _query_completed_games(self, seasons: list[int]) -> pd.DataFrame:
        """Query mlb_games for completed games with final scores.

        Args:
            seasons: List of seasons to include

        Returns:
            DataFrame with game_id, season, game_date, home_team, away_team,
            home_score, away_score, and additional metadata columns.
        """
        query = """
        SELECT game_id, season, game_date, home_team, away_team,
               home_score, away_score, home_starter_id, away_starter_id,
               day_night, doubleheader, game_number,
               series_game_number, series_length
        FROM mlb_games
        WHERE season = ANY(%s)
          AND status = 'Final'
          AND home_score IS NOT NULL
          AND away_score IS NOT NULL
        ORDER BY season, game_date;
        """

        df = self.db.fetch_dataframe(query, (seasons,))
        if df is None or len(df) == 0:
            logger.warning("No completed games found for seasons %s", seasons)
            return pd.DataFrame()

        logger.info("Queried %d completed games across %s", len(df), seasons)
        return df

    def _query_supporting_data(
        self,
        seasons: list[int],
    ) -> dict[str, pd.DataFrame]:
        """Query all supporting DataFrames needed for feature extraction.

        Returns a dict of DataFrames keyed by name (rosters_df,
        standings_df).  These are passed to each
        MLBFeatureExtractor.extract() call.

        ADR-025: the season-cumulative frames (mlb_pitching_stats,
        mlb_batting_stats, mlb_statcast — no date column, look-ahead by
        construction) are no longer queried; their extractors were removed.
        The rolling extractor computes the honest strict-before family from
        game-level boxscore data via _query_game_level_data().
        """
        result: dict[str, pd.DataFrame] = {}

        queries = {
            "rosters_df": "SELECT * FROM mlb_rosters WHERE season = ANY(%s)",
            "standings_df": "SELECT * FROM mlb_standings WHERE season = ANY(%s)",
            # Opening-line snapshots (mlb_odds_history, 10:30Z daily). Same
            # frame shape the serve path queries — train/serve parity by
            # construction (ADR-025 market candidate).
            "odds_df": (
                "SELECT captured_at::date AS captured_date, event_id, commence_time, "
                "home_team, away_team, market_type, home_ml, away_ml, over_under "
                "FROM mlb_odds_history WHERE EXTRACT(year FROM captured_at) = ANY(%s)"
            ),
        }

        for key, sql in queries.items():
            try:
                df = self.db.fetch_dataframe(sql, (seasons,))
                result[key] = df if df is not None else pd.DataFrame()
            except Exception:
                logger.warning("Failed to query %s, using empty DataFrame", key)
                result[key] = pd.DataFrame()

        for key, df in result.items():
            logger.info("Supporting data %s: %d rows", key, len(df))

        return result

    def _query_game_level_data(
        self,
        seasons: list[int],
    ) -> dict[str, pd.DataFrame]:
        """Query per-game boxscore tables for rolling feature computation.

        Returns a dict with game_pitching_df and game_batting_df from the
        mlb_game_pitching and mlb_game_batting tables. These provide
        point-in-time data that avoids the leakage problem with
        season-cumulative stats.
        """
        result: dict[str, pd.DataFrame] = {}

        queries = {
            "game_pitching_df": "SELECT * FROM mlb_game_pitching WHERE season = ANY(%s)",
            "game_batting_df": "SELECT * FROM mlb_game_batting WHERE season = ANY(%s)",
        }

        for key, sql in queries.items():
            try:
                df = self.db.fetch_dataframe(sql, (seasons,))
                result[key] = df if df is not None else pd.DataFrame()
            except Exception:
                logger.warning("Failed to query %s, using empty DataFrame", key)
                result[key] = pd.DataFrame()

        for key, df in result.items():
            logger.info("Game-level data %s: %d rows", key, len(df))

        return result

    def _extract_features_batch(
        self,
        games_df: pd.DataFrame,
        supporting: dict[str, pd.DataFrame],
        *,
        progress_cb: Any = None,
    ) -> pd.DataFrame:
        """Extract features for all games in the DataFrame (parallel).

        Uses ThreadPoolExecutor with thread-local MLBFeatureExtractor instances
        to parallelise feature extraction across games.

        Args:
            games_df: DataFrame with game metadata rows.
            supporting: Dict of shared DataFrames (pitching_df, batting_df, etc.).
            progress_cb: Optional callback(current, total) for progress reporting.

        Returns:
            DataFrame with game_id as index and feature columns.
        """
        self._native_profile = capture_native_profile("mlb")
        profile = self._native_profile
        all_features: list[dict[str, Any]] = []
        total = len(games_df)
        lock = threading.Lock()
        thread_local = threading.local()
        # Journal heartbeat: the rich Progress bar (progress_cb) renders
        # nothing under systemd's non-TTY journal, so a slow extraction over
        # ~10k games looks like a silent hang and a TimeoutStartSec kill is
        # undiagnosable from journalctl (OPS #1790). Emit ~10 logger lines
        # across the run so progress -- and where a timeout struck -- stays
        # visible to journalctl and the service-failure digest.
        processed = 0
        log_interval = max(1, total // 10)

        def _extract_one(row: pd.Series) -> dict[str, Any] | None:
            # One extractor per thread -- avoid cross-thread cache issues
            if not hasattr(thread_local, "extractor"):
                thread_local.extractor = profile.new_extractor(self.db)
            try:
                game = row.to_dict()
                # MLB C1: Filter games_df to only games BEFORE this game's date
                game_date = game.get("game_date")
                if game_date is not None:
                    _filtered = games_df[games_df["game_date"] < game_date]
                else:
                    _filtered = games_df
                features = thread_local.extractor.extract(
                    game,
                    games_df=_filtered,
                    odds_df=supporting.get("odds_df"),
                    rosters_df=supporting.get("rosters_df"),
                    standings_df=supporting.get("standings_df"),
                    game_pitching_df=supporting.get("game_pitching_df"),
                    game_batting_df=supporting.get("game_batting_df"),
                )
                features["game_id"] = row["game_id"]
                return dict(features)
            except Exception:
                logger.warning(
                    "Feature extraction failed for %s, skipping",
                    row["game_id"],
                    exc_info=True,
                )
                return None

        with ThreadPoolExecutor(max_workers=self.MAX_WORKERS) as executor:
            futures = {
                executor.submit(_extract_one, row): row["game_id"] for _, row in games_df.iterrows()
            }

            for future in as_completed(futures):
                result = future.result()
                with lock:
                    processed += 1
                    if result is not None:
                        all_features.append(result)
                    if progress_cb:
                        progress_cb(len(all_features), total)
                    if processed % log_interval == 0 or processed == total:
                        logger.info(
                            "Feature extraction progress: %d/%d games",
                            processed,
                            total,
                        )

        profile.assert_current()
        skipped = total - len(all_features)
        if skipped > 0:
            skip_pct = (skipped / total) * 100 if total > 0 else 0
            logger.warning(
                "Skipped %d/%d games (%.1f%%) during feature extraction",
                skipped,
                total,
                skip_pct,
            )
            if skip_pct > 25:
                logger.warning(
                    "High skip rate (%.1f%%) -- check data quality for missing stats",
                    skip_pct,
                )

        if not all_features:
            return pd.DataFrame()

        result_df = pd.DataFrame(all_features).set_index("game_id")

        from sibyl.domains.shared.sports_artifacts import inject_sports_features

        result_df, self._adopted_features = inject_sports_features(result_df, domain="mlb")

        logger.info(
            "Extracted features for %d/%d games (%d features per game)",
            len(result_df),
            total,
            len(result_df.columns),
        )
        return result_df

    def _create_targets(self, games_df: pd.DataFrame) -> pd.DataFrame:
        """Compute training targets from game scores.

        Returns:
            DataFrame with game_id index and columns:
            - home_win: 1 if home team won, 0 otherwise
            - spread: home_score - away_score (positive = home won by N)
            - total: home_score + away_score
        """
        targets = pd.DataFrame(index=games_df["game_id"])
        home = games_df["home_score"].astype(float)
        away = games_df["away_score"].astype(float)

        targets["home_win"] = (home.values > away.values).astype(int)
        targets["spread"] = (home.values - away.values).astype(float)
        targets["total"] = (home.values + away.values).astype(float)

        return targets

    def _temporal_split(
        self,
        features_df: pd.DataFrame,
        targets_df: pd.DataFrame,
        games_df: pd.DataFrame,
        val_season: int,
    ) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        """Split data temporally: train on seasons < val_season.

        Args:
            features_df: Feature matrix (game_id index)
            targets_df: Target matrix (game_id index)
            games_df: Games metadata (for season lookup)
            val_season: Season to hold out for validation

        Returns:
            (X_train, X_val, y_train, y_val) DataFrames
        """
        game_seasons = games_df.set_index("game_id")["season"]

        # Align indices
        common_ids = features_df.index.intersection(targets_df.index)
        features_df = features_df.loc[common_ids]
        targets_df = targets_df.loc[common_ids]

        train_mask = game_seasons.loc[common_ids] < val_season
        val_mask = game_seasons.loc[common_ids] >= val_season

        X_train = features_df.loc[train_mask]
        X_val = features_df.loc[val_mask]
        y_train = targets_df.loc[train_mask]
        y_val = targets_df.loc[val_mask]

        logger.info(
            "Temporal split: train=%d (<%d), val=%d (>=%d)",
            len(X_train),
            val_season,
            len(X_val),
            val_season,
        )

        if len(X_val) == 0:
            raise ValueError(
                f"Validation set is empty -- no games found for season >= {val_season}. "
                f"Check that val_season={val_season} is included in the seasons list "
                f"and has completed games with extracted features."
            )

        if len(X_train) == 0:
            raise ValueError(f"Training set is empty -- no games found for seasons < {val_season}.")

        return X_train, X_val, y_train, y_val

    def _compute_sample_weights(
        self,
        games_df: pd.DataFrame,
        X_train: pd.DataFrame,
        val_season: int,
        *,
        halflife: float = 1.5,
    ) -> np.ndarray:
        """Compute exponential-decay sample weights so recent seasons matter more.

        NOTE: Weights are at season granularity — all games within a season
        get the same weight.  For finer granularity, use game dates instead
        of seasons (requires date column in games_df).

        Args:
            games_df: Games metadata (for season lookup)
            X_train: Training feature matrix (game_id index)
            val_season: Validation season (anchor for decay)
            halflife: Decay half-life in seasons

        Returns:
            1-D array of sample weights aligned with X_train rows
        """
        game_seasons = games_df.set_index("game_id")["season"]
        seasons = game_seasons.loc[X_train.index]
        weights = 2.0 ** (-(val_season - seasons) / halflife)
        logger.info(
            "Sample weights: min=%.3f (season %d), max=%.3f (season %d)",
            weights.min(),
            seasons[weights.idxmin()],
            weights.max(),
            seasons[weights.idxmax()],
        )
        return np.asarray(weights.values)

    def train(
        self,
        seasons: list[int],
        val_season: int,
        *,
        hyperparams: dict[str, Any] | None = None,
        progress_cb: Any = None,
        tracker: Any = None,
        min_feature_importance: float = 0.0,
        tune: bool = False,
        use_boruta: bool = False,
        use_multi_target: bool = False,
    ) -> dict[str, Any]:
        """Run the full training pipeline.

        Args:
            seasons: Seasons to include (both train and val)
            val_season: Season to hold out for validation
            hyperparams: Optional XGBoost hyperparameters (overrides defaults)
            progress_cb: Optional callback(current, total) for progress
            tracker: Optional MLflow tracker for experiment logging
            min_feature_importance: Prune features below this threshold (0 = no pruning).
            tune: Run hyperparameter grid search with temporal CV.
            use_boruta: Use Boruta-SHAP feature selection instead of simple
                importance pruning. Produces more robust feature subsets.
            use_multi_target: Use XGBoost 3.2+ multi-target vector leaf trees
                to train a single joint model for win/spread/total instead of
                3 separate models. Default False for backward compatibility.

        Returns:
            Dictionary with evaluation metrics
        """
        import xgboost as xgb

        from sibyl.domains.shared.sports_artifacts import require_new_artifact_directory

        require_new_artifact_directory(self.output_dir)
        self._native_profile = None

        params = {**self.DEFAULT_HYPERPARAMS, **(hyperparams or {})}
        start_time = time.time()

        # Step 1: Query completed games
        logger.info("Step 1/6: Querying completed games...")
        games_df = self._query_completed_games(seasons)
        if games_df.empty:
            raise ValueError(f"No games found for seasons {seasons}")

        # Step 2: Query supporting data
        logger.info("Step 2/7: Querying supporting data...")
        supporting = self._query_supporting_data(seasons)

        # Step 2b: Query game-level boxscore data (for rolling features)
        logger.info("Step 2b/7: Querying game-level boxscore data...")
        game_level = self._query_game_level_data(seasons)
        supporting.update(game_level)

        # Step 3: Extract features
        logger.info("Step 3/6: Extracting features (this may take a while)...")
        features_df = self._extract_features_batch(
            games_df,
            supporting,
            progress_cb=progress_cb,
        )
        if features_df.empty:
            raise ValueError("Feature extraction returned no data")
        if self._native_profile is None:
            raise ValueError("native extraction receipt missing; cannot verify training features")
        self._native_profile.assert_current()

        # Step 4: Create targets
        logger.info("Step 4/6: Creating targets...")
        targets_df = self._create_targets(games_df)

        # Step 5: Temporal split
        logger.info("Step 5/6: Splitting train/val...")
        X_train, X_val, y_train, y_val = self._temporal_split(
            features_df,
            targets_df,
            games_df,
            val_season,
        )

        # Replace inf with NaN — XGBoost handles NaN natively via
        # learned split directions (better than filling with 0.0).
        X_train = X_train.replace([np.inf, -np.inf], np.nan)
        X_val = X_val.replace([np.inf, -np.inf], np.nan)

        # Keep whole game dates in chronological ES, calibration and evaluation groups.
        from sibyl.domains.shared.sports_validation import validation_partitions

        partitions = validation_partitions(games_df, X_val.index, domain="mlb")
        val_es_ids = partitions["early_stopping"]
        val_cal_ids, val_eval_ids = partitions["calibration"], partitions["evaluation"]
        X_val_es, y_val_es = X_val.loc[val_es_ids], y_val.loc[val_es_ids]
        X_val_cal, y_val_cal = X_val.loc[val_cal_ids], y_val.loc[val_cal_ids]
        X_val_eval, y_val_eval = X_val.loc[val_eval_ids], y_val.loc[val_eval_ids]
        n_val_es, n_val_cal = len(X_val_es), len(X_val_cal)

        feature_names = list(X_train.columns)
        sample_weights = self._compute_sample_weights(games_df, X_train, val_season)

        # Hyperparameter tuning
        if tune:
            logger.info("Running hyperparameter grid search...")
            best_params = self._tune_hyperparams(
                X_train,
                y_train,
                games_df,
                val_season,
                sample_weights,
            )
            params = {**params, **best_params}
            logger.info("Best params from tuning: %s", best_params)

        # Step 6: Train models (early stopping on val_es)
        logger.info("Step 6/6: Training models...")
        metrics: dict[str, Any] = {}
        multi_target_result = None

        if use_multi_target:
            from sibyl.learning.multi_target import MultiTargetConfig, MultiTargetTrainer

            mt_trainer = MultiTargetTrainer(MultiTargetConfig(compare_strategies=True))
            multi_target_result = mt_trainer.train(
                X_train,
                y_train[["home_win", "spread", "total"]],
                X_val_es,
                y_val_es[["home_win", "spread", "total"]],
                xgb_params=params,
                sample_weights=sample_weights,
                target_types={"home_win": "classification"},
            )
            # Evaluate on rows held out from early stopping and calibration.
            mt_eval = mt_trainer.evaluate(
                multi_target_result.model,
                X_val_eval,
                y_val_eval[["home_win", "spread", "total"]],
                target_types={"home_win": "classification"},
            )
            for target_name, target_metrics in mt_eval.items():
                for metric_name, metric_val in target_metrics.items():
                    metrics[f"multi_target_{target_name}_{metric_name}"] = metric_val
            metrics["multi_target_strategy"] = multi_target_result.strategy_used
            feature_importance = multi_target_result.feature_importances
            # Still need individual model refs for saving
            spread_model = total_model = win_prob_model = None
        else:
            spread_model, total_model, win_prob_model = self._train_three_models(
                xgb,
                params,
                X_train,
                X_val_es,
                y_train,
                y_val_es,
                sample_weights,
            )

            # Evaluate on rows held out from early stopping and calibration.
            self._evaluate_models(
                spread_model,
                total_model,
                win_prob_model,
                X_val_eval,
                y_val_eval,
                metrics,
            )

            # Collect feature importance from win_prob model (primary)
            feature_importance = {
                f: float(v) for f, v in zip(feature_names, win_prob_model.feature_importances_)
            }

        # Feature selection: Boruta-SHAP (preferred) or simple importance pruning
        pruned_features = feature_names
        n_pruned = 0
        boruta_result = None

        if use_boruta:
            try:
                from sibyl.learning.boruta_shap import BorutaSHAPSelector

                logger.info("Running Boruta-SHAP feature selection...")
                selector = BorutaSHAPSelector(
                    n_iterations=20,
                    confirmation_threshold=0.6,
                    mode="classification",
                )
                boruta_result = selector.run(
                    X_train,
                    y_train["home_win"],
                    feature_names,
                )
                selected = boruta_result.selected_with_tentative
                if len(selected) >= 10:
                    pruned_features = selected
                    n_pruned = len(feature_names) - len(pruned_features)
                    logger.info(
                        "Boruta-SHAP: %d confirmed, %d tentative, %d rejected "
                        "(keeping %d features)",
                        len(boruta_result.confirmed),
                        len(boruta_result.tentative),
                        len(boruta_result.rejected),
                        len(pruned_features),
                    )
                else:
                    logger.warning(
                        "Boruta-SHAP selected only %d features, keeping all %d",
                        len(selected),
                        len(feature_names),
                    )
            except ImportError:
                logger.warning(
                    "shap not installed — falling back to importance pruning. "
                    "Install with: pip install shap"
                )
            except Exception:
                logger.warning("Boruta-SHAP failed, falling back", exc_info=True)

        if not use_boruta and min_feature_importance > 0:
            pruned_features = [
                f for f in feature_names if feature_importance.get(f, 0) >= min_feature_importance
            ]
            n_pruned = len(feature_names) - len(pruned_features)

            if n_pruned > 0 and len(pruned_features) >= 5:
                logger.info(
                    "Pruning %d/%d features below %.4f importance, retraining...",
                    n_pruned,
                    len(feature_names),
                    min_feature_importance,
                )

                X_train_p = X_train[pruned_features]
                X_val_es_p = X_val_es[pruned_features]

                spread_model, total_model, win_prob_model = self._train_three_models(
                    xgb,
                    params,
                    X_train_p,
                    X_val_es_p,
                    y_train,
                    y_val_es,
                    sample_weights,
                )

                # Re-evaluate on val_cal with pruned features
                metrics = {}
                self._evaluate_models(
                    spread_model,
                    total_model,
                    win_prob_model,
                    X_val_eval[pruned_features],
                    y_val_eval,
                    metrics,
                )

                # Update importance for pruned model
                feature_importance = {
                    f: float(v)
                    for f, v in zip(pruned_features, win_prob_model.feature_importances_)
                }

                logger.info(
                    "Retrained with %d features (pruned %d)",
                    len(pruned_features),
                    n_pruned,
                )

        # Retrain with selected features (Boruta or simple pruning)
        if n_pruned > 0 and len(pruned_features) >= 5 and use_boruta:
            logger.info("Retraining with %d Boruta-selected features...", len(pruned_features))
            X_train_p = X_train[pruned_features]
            X_val_es_p = X_val_es[pruned_features]

            spread_model, total_model, win_prob_model = self._train_three_models(
                xgb,
                params,
                X_train_p,
                X_val_es_p,
                y_train,
                y_val_es,
                sample_weights,
            )

            metrics = {}
            self._evaluate_models(
                spread_model,
                total_model,
                win_prob_model,
                X_val_eval[pruned_features],
                y_val_eval,
                metrics,
            )

            if win_prob_model is not None:
                feature_importance = {
                    f: float(v)
                    for f, v in zip(pruned_features, win_prob_model.feature_importances_)
                }

        # Fit Venn-ABERS on val_cal predictions (never seen during ES)
        pruning_retrained = n_pruned > 0 and len(pruned_features) >= 5
        if not pruning_retrained:
            # A rejected pruning proposal must not shrink the saved feature
            # order while the heads still use the original full matrix.
            pruned_features = feature_names
            n_pruned = 0
        X_val_cal_final = X_val_cal[pruned_features] if pruning_retrained else X_val_cal
        if multi_target_result is not None:
            from sibyl.learning.multi_target import MultiTargetTrainer

            mt_preds = MultiTargetTrainer().predict(
                multi_target_result.model,
                X_val_cal_final,
                target_types={"home_win": "classification"},
                target_names=["home_win", "spread", "total"],
            )
            win_probs_va = mt_preds["home_win"]
        else:
            assert win_prob_model is not None
            win_probs_va = win_prob_model.predict_proba(X_val_cal_final)[:, 1]
        venn_abers = self._fit_venn_abers(win_probs_va, y_val_cal["home_win"].values)

        # Fit beta calibration (3-param) on val_cal predictions
        beta_cal = self._fit_beta_calibration(win_probs_va, y_val_cal["home_win"].values)

        evidence = None
        if multi_target_result is None:
            from sibyl.domains.shared.sports_validation import (
                validation_evidence,
                validation_metrics,
            )

            evidence = validation_evidence(
                domain="mlb",
                native_profile=self._native_profile,
                features=X_val_eval[pruned_features],
                labels=y_val_eval["home_win"],
                models=[win_prob_model],
                beta_cal=beta_cal,
                excluded_ids=[*X_train.index, *X_val_es.index, *X_val_cal.index],
            )
            for key in ("win_accuracy", "win_auc", "win_brier"):
                metrics[f"raw_primary_{key}"] = metrics[key]
            metrics.update(validation_metrics(evidence))
        metrics["n_val_eval"] = len(X_val_eval)

        if tune:
            metrics["tuned_params"] = best_params

        metrics["n_features"] = len(pruned_features)
        metrics["n_features_original"] = len(feature_names)
        metrics["n_pruned"] = n_pruned
        metrics["n_val_es"] = n_val_es
        metrics["n_val_cal"] = n_val_cal

        # Log to MLflow tracker if provided
        if tracker is not None:
            try:
                tracker.log_params(params)
                tracker.log_metrics(metrics)
                tracker.log_feature_importance(feature_importance)
            except Exception:
                logger.warning("MLflow logging failed", exc_info=True)

        # Save artifacts
        self._native_profile.assert_current()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        if multi_target_result is not None:
            multi_target_result.model.save_model(str(self.output_dir / "multi_target_model.json"))
        else:
            assert spread_model is not None
            assert total_model is not None
            assert win_prob_model is not None
            spread_model.save_model(str(self.output_dir / "spread_model.json"))
            total_model.save_model(str(self.output_dir / "total_model.json"))
            win_prob_model.save_model(str(self.output_dir / "win_prob_model.json"))

        with open(self.output_dir / "feature_names.json", "w") as f:
            json.dump(pruned_features, f, indent=2)

        # roadmap B2: save the feature-drift reference (PSI) over the pruned
        # training features, so the model's predict_full can de-lever Kelly
        # under drift. Fail-soft; the next model load picks it up.
        from sibyl.monitoring.psi_monitor import save_psi_reference

        save_psi_reference(self.output_dir, X_train, pruned_features)

        # Save feature importance
        sorted_importance = dict(
            sorted(feature_importance.items(), key=lambda x: x[1], reverse=True)
        )
        with open(self.output_dir / "feature_importance.json", "w") as f:
            json.dump(sorted_importance, f, indent=2)

        # Save Venn-ABERS calibrator
        if venn_abers is not None:
            venn_abers.save(self.output_dir / "venn_abers.json")

        # Save beta calibrator
        if beta_cal is not None:
            beta_cal.save(self.output_dir / "beta_cal.json")

        spread_rmse = metrics["spread_rmse"]
        total_rmse = metrics["total_rmse"]
        metadata = {
            "train_seasons": seasons,
            "val_season": val_season,
            "n_train": len(X_train),
            "n_val": len(X_val_eval),
            "n_val_total": len(X_val),
            "n_features": len(pruned_features),
            "n_features_original": len(feature_names),
            "n_pruned": n_pruned,
            "hyperparams": params,
            "metrics": metrics,
            "spread_uncertainty": spread_rmse,
            "total_uncertainty": total_rmse,
            "training_time_seconds": round(time.time() - start_time, 1),
        }
        if boruta_result is not None:
            metadata["boruta"] = {
                "n_confirmed": len(boruta_result.confirmed),
                "n_tentative": len(boruta_result.tentative),
                "n_rejected": len(boruta_result.rejected),
                "shadow_threshold": boruta_result.shadow_threshold,
                "n_iterations": boruta_result.n_iterations,
                "confirmed_features": boruta_result.confirmed,
                "tentative_features": boruta_result.tentative,
            }
        with open(self.output_dir / "metadata.json", "w") as f:
            json.dump(metadata, f, indent=2, default=str)

        if evidence is not None:
            from sibyl.domains.shared.sports_validation import VALIDATION_FILE

            (self.output_dir / VALIDATION_FILE).write_text(
                json.dumps(evidence, indent=2, allow_nan=False)
            )
        if multi_target_result is None:
            from sibyl.domains.shared.sports_artifacts import write_sports_artifact

            write_sports_artifact(
                self.output_dir,
                domain="mlb",
                native_profile=self._native_profile,
                feature_names=pruned_features,
                adopted_features=getattr(self, "_adopted_features", []),
                win_members=["win_prob_model.json"],
            )

        # feature_schema.json — predict-time drift guard (Phase B #22, audit F3).
        # MLB extractors emit None for sparse signals (rookie pitcher Glicko,
        # missing Statcast data) so nullable=True.
        from sibyl.models.feature_schema import (
            FeatureSchema,
            FeatureSpec,
            write_feature_schema,
        )

        write_feature_schema(
            self.output_dir,
            FeatureSchema(
                model_id=self.output_dir.name,
                model_version="1",
                features=[
                    FeatureSpec(name=n, dtype="float", nullable=True) for n in pruned_features
                ],
            ),
        )

        logger.info(
            "Training complete: spread_mae=%.2f, total_mae=%.2f, win_acc=%.1f%%, saved to %s",
            metrics["spread_mae"],
            metrics["total_mae"],
            metrics["win_accuracy"] * 100,
            self.output_dir,
        )

        # Log artifacts to MLflow
        if tracker is not None:
            try:
                tracker.log_artifacts_dir(str(self.output_dir))
            except Exception:
                logger.warning("MLflow artifact logging failed", exc_info=True)

        return metrics

    def _fit_venn_abers(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit Venn-ABERS conformal calibrator on validation predictions.

        Returns a VennAbersCalibrator, or None if fitting fails.
        """
        try:
            from sibyl.learning.venn_abers import VennAbersCalibrator

            cal = VennAbersCalibrator()
            cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
            logger.info("Venn-ABERS calibrator fitted on %d samples", len(y_val))
            return cal
        except Exception:
            logger.warning("Venn-ABERS calibration failed, skipping", exc_info=True)
            return None

    def _fit_beta_calibration(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit 3-param beta calibration on validation predictions.

        Returns a BetaCalibrator, or None if fitting fails.
        """
        try:
            from sibyl.learning.beta_calibration import BetaCalibrator

            cal = BetaCalibrator()
            cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
            logger.info("Beta calibrator fitted on %d samples", len(y_val))
            return cal
        except Exception:
            logger.warning("Beta calibration failed, skipping", exc_info=True)
            return None

    def _train_three_models(
        self,
        xgb: Any,
        params: dict[str, Any],
        X_train: pd.DataFrame,
        X_val: pd.DataFrame,
        y_train: pd.DataFrame,
        y_val: pd.DataFrame,
        sample_weights: np.ndarray,
    ) -> tuple[Any, Any, Any]:
        """Train spread, total, and win_prob models."""
        spread_model = xgb.XGBRegressor(
            **params,
            early_stopping_rounds=50,
            random_state=42,
        )
        self._fit_with_early_stopping(
            spread_model,
            X_train,
            y_train["spread"],
            X_val,
            y_val["spread"],
            "spread",
            sample_weight=sample_weights,
        )

        total_model = xgb.XGBRegressor(
            **params,
            early_stopping_rounds=50,
            random_state=42,
        )
        self._fit_with_early_stopping(
            total_model,
            X_train,
            y_train["total"],
            X_val,
            y_val["total"],
            "total",
            sample_weight=sample_weights,
        )

        win_prob_model = xgb.XGBClassifier(
            **params,
            early_stopping_rounds=50,
            random_state=42,
            eval_metric="logloss",
        )
        self._fit_with_early_stopping(
            win_prob_model,
            X_train,
            y_train["home_win"],
            X_val,
            y_val["home_win"],
            "win_prob",
            sample_weight=sample_weights,
        )

        return spread_model, total_model, win_prob_model

    @staticmethod
    def _fit_with_early_stopping(
        model: Any,
        X_tr: pd.DataFrame,
        y_tr: pd.Series,
        X_v: pd.DataFrame,
        y_v: pd.Series,
        label: str,
        *,
        sample_weight: np.ndarray | None = None,
    ) -> None:
        """Try fitting with early stopping; fall back to plain fit on failure."""
        try:
            model.fit(
                X_tr,
                y_tr,
                eval_set=[(X_v, y_v)],
                sample_weight=sample_weight,
                verbose=False,
            )
        except Exception as e:
            logger.warning(
                "%s: early stopping failed (%s), retraining without eval_set",
                label,
                e,
            )
            model.set_params(early_stopping_rounds=None)
            model.fit(X_tr, y_tr, sample_weight=sample_weight, verbose=False)

    @staticmethod
    def _evaluate_models(
        spread_model: Any,
        total_model: Any,
        win_prob_model: Any,
        X_val: pd.DataFrame,
        y_val: pd.DataFrame,
        metrics: dict[str, Any],
    ) -> None:
        """Evaluate all 3 models and populate metrics dict."""
        from sklearn.metrics import accuracy_score, brier_score_loss, roc_auc_score

        spread_pred = spread_model.predict(X_val)
        spread_mae = float(np.mean(np.abs(spread_pred - y_val["spread"])))
        spread_rmse = float(np.sqrt(np.mean((spread_pred - y_val["spread"]) ** 2)))
        metrics["spread_mae"] = round(spread_mae, 2)
        metrics["spread_rmse"] = round(spread_rmse, 2)

        total_pred = total_model.predict(X_val)
        total_mae = float(np.mean(np.abs(total_pred - y_val["total"])))
        total_rmse = float(np.sqrt(np.mean((total_pred - y_val["total"]) ** 2)))
        metrics["total_mae"] = round(total_mae, 2)
        metrics["total_rmse"] = round(total_rmse, 2)

        win_probs = win_prob_model.predict_proba(X_val)[:, 1]
        win_preds = (win_probs >= 0.5).astype(int)
        metrics["win_accuracy"] = round(float(accuracy_score(y_val["home_win"], win_preds)), 4)
        metrics["win_auc"] = round(float(roc_auc_score(y_val["home_win"], win_probs)), 4)
        metrics["win_brier"] = round(float(brier_score_loss(y_val["home_win"], win_probs)), 4)

    def _tune_hyperparams(
        self,
        X_train: pd.DataFrame,
        y_train: pd.DataFrame,
        games_df: pd.DataFrame,
        val_season: int,
        sample_weights: np.ndarray,
    ) -> dict[str, Any]:
        """Run temporal CV grid search over _PARAM_GRID.

        Uses expanding-window cross-validation by season:
            Fold 1: train on seasons < val_season-1, val on val_season-1
            Fold 2: train on seasons < val_season, val on val_season

        Returns best hyperparameters by mean Brier score (lower is better).
        """
        import xgboost as xgb
        from sklearn.metrics import brier_score_loss

        game_seasons = games_df.set_index("game_id")["season"]
        # Both folds must lie within X_train (which excludes val_season).
        # Using val_season as a fold always produces an empty validation set.
        fold_val_seasons = [val_season - 2, val_season - 1]
        keys = list(self._PARAM_GRID.keys())
        grid_values: list[list[int | float]] = [self._PARAM_GRID[k] for k in keys]
        combos = list(itertools.product(*grid_values))

        best_brier = float("inf")
        best_params: dict[str, Any] = {}

        for combo in combos:
            override = dict(zip(keys, combo))
            fold_briers: list[float] = []
            fold_brier_errors = 0

            for fold_val in fold_val_seasons:
                # Get game IDs for this fold
                fold_train_ids = game_seasons[game_seasons < fold_val].index
                fold_val_ids = game_seasons[game_seasons == fold_val].index

                fold_train_ids = fold_train_ids.intersection(X_train.index)
                fold_val_ids = fold_val_ids.intersection(X_train.index)

                if len(fold_train_ids) == 0 or len(fold_val_ids) == 0:
                    logger.debug(
                        "Tuning fold %d empty (train=%d, val=%d), skipping",
                        fold_val,
                        len(fold_train_ids),
                        len(fold_val_ids),
                    )
                    continue

                X_tr = X_train.loc[fold_train_ids]
                y_tr = y_train.loc[fold_train_ids]
                X_v = X_train.loc[fold_val_ids]
                y_v = y_train.loc[fold_val_ids]

                w = self._compute_sample_weights(games_df, X_tr, fold_val)

                model = xgb.XGBClassifier(
                    **{**self.DEFAULT_HYPERPARAMS, **override},
                    early_stopping_rounds=50,
                    eval_metric="logloss",
                    random_state=42,
                )
                self._fit_with_early_stopping(
                    model,
                    X_tr,
                    y_tr["home_win"],
                    X_v,
                    y_v["home_win"],
                    "tune",
                    sample_weight=w,
                )

                proba = model.predict_proba(X_v)[:, 1]
                try:
                    brier = brier_score_loss(y_v["home_win"], proba)
                    fold_briers.append(brier)
                except ValueError as e:
                    fold_brier_errors += 1
                    logger.warning(
                        "Brier score failed for fold %d combo %s: %s",
                        fold_val,
                        override,
                        e,
                    )

            if not fold_briers:
                if fold_brier_errors > 0:
                    raise RuntimeError(
                        f"All {fold_brier_errors} tuning folds raised ValueError "
                        f"computing Brier score for combo {override}; refusing to "
                        "fall back to default params silently"
                    )
                logger.warning(
                    "All tuning folds empty for combo %s — skipping",
                    override,
                )
            if fold_briers:
                mean_brier = float(np.mean(fold_briers))
                if mean_brier < best_brier:
                    best_brier = mean_brier
                    best_params = override

        logger.info(
            "Grid search best Brier=%.4f with params=%s",
            best_brier,
            best_params,
        )
        return best_params
