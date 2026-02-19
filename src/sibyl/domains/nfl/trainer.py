"""NFL model training pipeline.

Orchestrates: query completed games → extract features → create targets
→ temporal split → train 3 XGBoost models → evaluate → save artifacts.

Usage:
    from sibyl.domains.nfl.trainer import NFLModelTrainer
    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    trainer = NFLModelTrainer(db, output_dir="./models")
    metrics = trainer.train(seasons=[2022, 2023, 2024], val_season=2025)
"""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor

logger = logging.getLogger(__name__)


class NFLModelTrainer:
    """Train XGBoost models for NFL game outcome prediction.

    Produces 5 artifacts:
    - spread_model.json: XGBRegressor for home spread prediction
    - total_model.json: XGBRegressor for game total prediction
    - win_prob_model.json: XGBClassifier for home win probability
    - feature_names.json: Ordered feature names used in training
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

    MAX_WORKERS = 8

    def __init__(self, db: Any, output_dir: str | Path = "./models") -> None:
        """Initialize trainer.

        Args:
            db: NFLDatabase instance
            output_dir: Directory to save model artifacts
        """
        self.db = db
        self.output_dir = Path(output_dir)

    def _query_completed_games(self, seasons: list[int]) -> pd.DataFrame:
        """Query games table for completed regular season games.

        Args:
            seasons: List of seasons to include

        Returns:
            DataFrame with game_id, season, week, home_team, away_team,
            home_score, away_score
        """
        query = """
        SELECT game_id, season, week, home_team, away_team,
               home_score, away_score
        FROM games
        WHERE season = ANY(%s)
          AND game_type = 'REG'
          AND home_score IS NOT NULL
          AND away_score IS NOT NULL
        ORDER BY season, week;
        """

        df = self.db.fetch_dataframe(query, (seasons,))
        if df is None or len(df) == 0:
            logger.warning("No completed games found for seasons %s", seasons)
            return pd.DataFrame()

        logger.info("Queried %d completed games across %s", len(df), seasons)
        return df

    def _extract_features_batch(
        self, games_df: pd.DataFrame, *, progress_cb: Any = None
    ) -> pd.DataFrame:
        """Extract features for all games in the DataFrame (parallel).

        Uses ThreadPoolExecutor with thread-local NFLFeatureExtractor instances
        to parallelise feature extraction across games.

        Args:
            games_df: DataFrame with game_id, season, week, home_team, away_team
            progress_cb: Optional callback(current, total) for progress reporting

        Returns:
            DataFrame with game_id as index and feature columns
        """
        all_features: list[dict[str, Any]] = []
        total = len(games_df)
        lock = threading.Lock()
        thread_local = threading.local()

        def _extract_one(row: pd.Series) -> dict[str, Any] | None:
            # One extractor per thread — avoid cross-thread cache issues
            if not hasattr(thread_local, "extractor"):
                thread_local.extractor = NFLFeatureExtractor(self.db)
            try:
                features = thread_local.extractor.extract(
                    row["home_team"], row["away_team"],
                    int(row["season"]), int(row["week"]),
                )
                features["game_id"] = row["game_id"]
                return dict(features)
            except Exception:
                logger.warning(
                    "Feature extraction failed for %s, skipping",
                    row["game_id"], exc_info=True,
                )
                return None

        with ThreadPoolExecutor(max_workers=self.MAX_WORKERS) as executor:
            futures = {
                executor.submit(_extract_one, row): row["game_id"]
                for _, row in games_df.iterrows()
            }

            for future in as_completed(futures):
                result = future.result()
                with lock:
                    if result is not None:
                        all_features.append(result)
                    if progress_cb:
                        progress_cb(len(all_features), total)

        skipped = total - len(all_features)
        if skipped > 0:
            skip_pct = (skipped / total) * 100 if total > 0 else 0
            logger.warning(
                "Skipped %d/%d games (%.1f%%) during feature extraction",
                skipped, total, skip_pct,
            )
            if skip_pct > 25:
                logger.warning(
                    "High skip rate (%.1f%%) — check data quality for missing stats",
                    skip_pct,
                )

        if not all_features:
            return pd.DataFrame()

        result = pd.DataFrame(all_features).set_index("game_id")
        logger.info(
            "Extracted features for %d/%d games (%d features per game)",
            len(result), total, len(result.columns),
        )
        return result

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
        self, features_df: pd.DataFrame, targets_df: pd.DataFrame,
        games_df: pd.DataFrame, val_season: int,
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
            len(X_train), val_season, len(X_val), val_season,
        )

        if len(X_val) == 0:
            raise ValueError(
                f"Validation set is empty — no games found for season >= {val_season}. "
                f"Check that val_season={val_season} is included in the seasons list "
                f"and has completed games with extracted features."
            )

        if len(X_train) == 0:
            raise ValueError(
                f"Training set is empty — no games found for seasons < {val_season}."
            )

        return X_train, X_val, y_train, y_val

    def _compute_sample_weights(
        self, games_df: pd.DataFrame, X_train: pd.DataFrame, val_season: int,
        *, halflife: float = 1.5,
    ) -> np.ndarray:
        """Compute exponential-decay sample weights so recent seasons matter more.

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
            weights.min(), seasons[weights.idxmin()],
            weights.max(), seasons[weights.idxmax()],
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
    ) -> dict[str, Any]:
        """Run the full training pipeline.

        Args:
            seasons: Seasons to include (both train and val)
            val_season: Season to hold out for validation
            hyperparams: Optional XGBoost hyperparameters (overrides defaults)
            progress_cb: Optional callback(current, total) for progress
            tracker: Optional MLflow tracker for experiment logging

        Returns:
            Dictionary with evaluation metrics
        """
        import xgboost as xgb

        params = {**self.DEFAULT_HYPERPARAMS, **(hyperparams or {})}
        start_time = time.time()

        # Step 1: Query completed games
        logger.info("Step 1/5: Querying completed games...")
        games_df = self._query_completed_games(seasons)
        if games_df.empty:
            raise ValueError(f"No games found for seasons {seasons}")

        # Step 2: Extract features
        logger.info("Step 2/5: Extracting features (this may take a while)...")
        features_df = self._extract_features_batch(games_df, progress_cb=progress_cb)
        if features_df.empty:
            raise ValueError("Feature extraction returned no data")

        # Step 3: Create targets
        logger.info("Step 3/5: Creating targets...")
        targets_df = self._create_targets(games_df)

        # Step 4: Temporal split
        logger.info("Step 4/5: Splitting train/val...")
        X_train, X_val, y_train, y_val = self._temporal_split(
            features_df, targets_df, games_df, val_season
        )

        # Replace NaN/inf with 0 for XGBoost
        X_train = X_train.replace([np.inf, -np.inf], np.nan).fillna(0.0)
        X_val = X_val.replace([np.inf, -np.inf], np.nan).fillna(0.0)

        feature_names = list(X_train.columns)
        sample_weights = self._compute_sample_weights(games_df, X_train, val_season)

        # Step 5: Train 3 models
        logger.info("Step 5/5: Training models...")
        metrics: dict[str, Any] = {}

        def _fit_with_early_stopping(
            model, X_tr, y_tr, X_v, y_v, label: str,
            *, sample_weight: np.ndarray | None = None,
        ):
            """Try fitting with early stopping; fall back to plain fit on failure."""
            try:
                model.fit(
                    X_tr, y_tr,
                    eval_set=[(X_v, y_v)],
                    sample_weight=sample_weight,
                    verbose=False,
                )
            except Exception as e:
                logger.warning(
                    "%s: early stopping failed (%s), retraining without eval_set",
                    label, e,
                )
                # Remove early_stopping_rounds and refit
                model.set_params(early_stopping_rounds=None)
                model.fit(X_tr, y_tr, sample_weight=sample_weight, verbose=False)

        # --- Spread model (regression) ---
        spread_model = xgb.XGBRegressor(
            **params, early_stopping_rounds=50, random_state=42,
        )
        _fit_with_early_stopping(
            spread_model, X_train, y_train["spread"], X_val, y_val["spread"], "spread",
            sample_weight=sample_weights,
        )
        spread_pred = spread_model.predict(X_val)
        spread_mae = float(np.mean(np.abs(spread_pred - y_val["spread"])))
        spread_rmse = float(np.sqrt(np.mean((spread_pred - y_val["spread"]) ** 2)))
        metrics["spread_mae"] = round(spread_mae, 2)
        metrics["spread_rmse"] = round(spread_rmse, 2)

        # --- Total model (regression) ---
        total_model = xgb.XGBRegressor(
            **params, early_stopping_rounds=50, random_state=42,
        )
        _fit_with_early_stopping(
            total_model, X_train, y_train["total"], X_val, y_val["total"], "total",
            sample_weight=sample_weights,
        )
        total_pred = total_model.predict(X_val)
        total_mae = float(np.mean(np.abs(total_pred - y_val["total"])))
        total_rmse = float(np.sqrt(np.mean((total_pred - y_val["total"]) ** 2)))
        metrics["total_mae"] = round(total_mae, 2)
        metrics["total_rmse"] = round(total_rmse, 2)

        # --- Win probability model (classification) ---
        win_prob_model = xgb.XGBClassifier(
            **params,
            early_stopping_rounds=50,
            random_state=42,
            eval_metric="logloss",
        )
        _fit_with_early_stopping(
            win_prob_model, X_train, y_train["home_win"], X_val, y_val["home_win"], "win_prob",
            sample_weight=sample_weights,
        )
        win_probs = win_prob_model.predict_proba(X_val)[:, 1]
        win_preds = (win_probs >= 0.5).astype(int)

        from sklearn.metrics import accuracy_score, brier_score_loss, roc_auc_score

        metrics["win_accuracy"] = round(float(accuracy_score(y_val["home_win"], win_preds)), 4)
        metrics["win_auc"] = round(float(roc_auc_score(y_val["home_win"], win_probs)), 4)
        metrics["win_brier"] = round(float(brier_score_loss(y_val["home_win"], win_probs)), 4)

        # Collect feature importance from win_prob model (primary)
        feature_importance = {
            f: float(v)
            for f, v in zip(feature_names, win_prob_model.feature_importances_)
        }

        # Log to MLflow tracker if provided
        if tracker is not None:
            try:
                tracker.log_params(params)
                tracker.log_metrics(metrics)
                tracker.log_feature_importance(feature_importance)
            except Exception:
                logger.warning("MLflow logging failed", exc_info=True)

        # Save artifacts
        self.output_dir.mkdir(parents=True, exist_ok=True)

        spread_model.save_model(str(self.output_dir / "spread_model.json"))
        total_model.save_model(str(self.output_dir / "total_model.json"))
        win_prob_model.save_model(str(self.output_dir / "win_prob_model.json"))

        with open(self.output_dir / "feature_names.json", "w") as f:
            json.dump(feature_names, f, indent=2)

        # Save feature importance
        sorted_importance = dict(
            sorted(feature_importance.items(), key=lambda x: x[1], reverse=True)
        )
        with open(self.output_dir / "feature_importance.json", "w") as f:
            json.dump(sorted_importance, f, indent=2)

        metadata = {
            "train_seasons": seasons,
            "val_season": val_season,
            "n_train": len(X_train),
            "n_val": len(X_val),
            "n_features": len(feature_names),
            "hyperparams": params,
            "metrics": metrics,
            "spread_uncertainty": spread_rmse,
            "total_uncertainty": total_rmse,
            "training_time_seconds": round(time.time() - start_time, 1),
        }
        with open(self.output_dir / "metadata.json", "w") as f:
            json.dump(metadata, f, indent=2)

        logger.info(
            "Training complete: spread_mae=%.2f, total_mae=%.2f, "
            "win_acc=%.1f%%, saved to %s",
            spread_mae, total_mae, metrics["win_accuracy"] * 100, self.output_dir,
        )

        # Log artifacts to MLflow
        if tracker is not None:
            try:
                tracker.log_artifacts_dir(str(self.output_dir))
            except Exception:
                logger.warning("MLflow artifact logging failed", exc_info=True)

        return metrics
