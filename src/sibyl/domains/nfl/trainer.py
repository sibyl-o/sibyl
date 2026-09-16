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

import itertools
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor

logger = logging.getLogger(__name__)

# Test-mode: lightweight params for fast CI (SIBYL_TEST_MODE=1)
_TESTING = os.environ.get("SIBYL_TEST_MODE", "").lower() in ("1", "true")
_TEST_PARAMS = {
    "max_depth": 3,
    "learning_rate": 0.3,
    "n_estimators": 10,
    "subsample": 0.8,
    "colsample_bytree": 0.8,
    "reg_alpha": 0.1,
    "reg_lambda": 1.0,
}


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

    # Hyperparameter grid for tuning (same as crypto trainer)
    _PARAM_GRID: dict[str, list[int | float]] = {
        "max_depth": [5, 6, 7],
        "gamma": [0, 0.1, 0.5],
        "min_child_weight": [3, 5, 10],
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
                    row["home_team"],
                    row["away_team"],
                    int(row["season"]),
                    int(row["week"]),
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
                    if result is not None:
                        all_features.append(result)
                    if progress_cb:
                        progress_cb(len(all_features), total)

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
                    "High skip rate (%.1f%%) — check data quality for missing stats",
                    skip_pct,
                )

        if not all_features:
            return pd.DataFrame()

        result = pd.DataFrame(all_features).set_index("game_id")
        # `all_features` is appended in as_completed() (thread-completion) order,
        # which is nondeterministic. Restore the original games_df submission
        # order so the downstream temporal split + early-stopping carve-out slice
        # are deterministic — otherwise X_train can land a single class and the
        # trainer raises "y_train has 1 unique classes" (a recurring CI flake).
        result = result.reindex([gid for gid in games_df["game_id"] if gid in result.index])

        from sibyl.domains.shared.sports_artifacts import inject_sports_features

        result, self._adopted_features = inject_sports_features(result, domain="nfl")

        logger.info(
            "Extracted features for %d/%d games (%d features per game)",
            len(result),
            total,
            len(result.columns),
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
                f"Validation set is empty — no games found for season >= {val_season}. "
                f"Check that val_season={val_season} is included in the seasons list "
                f"and has completed games with extracted features."
            )

        if len(X_train) == 0:
            raise ValueError(f"Training set is empty — no games found for seasons < {val_season}.")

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
        require_calibration: bool = True,
        feature_allowlist: list[str] | None = None,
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
            require_calibration: FAIL-CLOSED (v5 default) — abort the run when
                either calibrator fails to fit, instead of shipping a model
                that paper-trades raw uncalibrated probabilities (v4 did, for
                months, unnoticed). Pass False only for offline experiments.
            feature_allowlist: Restrict the training universe to these feature
                names BEFORE pruning (ADR-024 LF-v4 rebaseline: retrain a
                predecessor's exact feature set under the current leakage-free
                extractor). Names the extractor no longer emits are dropped
                with a warning; an allowlist matching nothing is an error.

        Returns:
            Dictionary with evaluation metrics
        """
        import xgboost as xgb

        from sibyl.domains.shared.sports_artifacts import require_new_artifact_directory

        require_new_artifact_directory(self.output_dir)

        base = _TEST_PARAMS if _TESTING else self.DEFAULT_HYPERPARAMS
        params = {**base, **(hyperparams or {})}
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

        # Replace inf with NaN — XGBoost handles NaN natively via
        # learned split directions, which is better than filling with 0.0
        # (filling missing ERA with 0.0 would mean "best pitcher ever").
        X_train = X_train.replace([np.inf, -np.inf], np.nan)
        X_val = X_val.replace([np.inf, -np.inf], np.nan)

        # Optional pinned feature universe, applied before the 3-way split so
        # val_cal inherits it and before pruning so the CV pruner only sees
        # allowed columns. Extraction-order is preserved (deterministic).
        if feature_allowlist is not None:
            allowed_set = set(feature_allowlist)
            allowed = [c for c in X_train.columns if c in allowed_set]
            if not allowed:
                raise ValueError(
                    "feature_allowlist matched no extracted features — wrong file or stale names"
                )
            missing = sorted(allowed_set - set(X_train.columns))
            if missing:
                logger.warning(
                    "feature_allowlist: %d name(s) not emitted by the current "
                    "extractor, dropped: %s",
                    len(missing),
                    missing,
                )
            n_excluded = len(X_train.columns) - len(allowed)
            X_train = X_train[allowed]
            X_val = X_val[allowed]
            logger.info(
                "feature_allowlist: kept %d of %d unique requested features "
                "(%d not emitted; %d extractor features excluded by the pin)",
                len(allowed),
                len(allowed_set),
                len(missing),
                n_excluded,
            )

        # 3-way split: val → val_eval (60%) for metrics, val_cal (40%) for calibration
        # Prevents calibration data leakage (calibrator must not see eval data).
        # NFL games_df uses season+week for ordering (no game_date column).
        games_indexed = games_df.set_index("game_id")
        if "game_date" in games_indexed.columns:
            val_sort_key = games_indexed["game_date"].reindex(X_val.index).sort_values()
        else:
            # Create a sortable key from season*100+week
            val_sort_key = (
                (games_indexed["season"] * 100 + games_indexed["week"])
                .reindex(X_val.index)
                .sort_values()
            )
        val_eval_cutoff = int(len(val_sort_key) * 0.6)

        if val_eval_cutoff == 0 or val_eval_cutoff >= len(val_sort_key):
            raise ValueError("NFL validation must contain separate evaluation and calibration rows")
        else:
            val_eval_ids = val_sort_key.iloc[:val_eval_cutoff].index
            X_val_eval, y_val_eval = X_val.loc[val_eval_ids], y_val.loc[val_eval_ids]
            val_cal_ids = val_sort_key.iloc[val_eval_cutoff:].index
            X_val_cal = X_val.loc[val_cal_ids]
            y_val_cal = y_val.loc[val_cal_ids]
            logger.info(
                "3-way split: %d train, %d val_eval, %d val_cal",
                len(X_train),
                val_eval_cutoff,
                len(X_val_cal),
            )

        feature_names = list(X_train.columns)
        sample_weights = self._compute_sample_weights(games_df, X_train, val_season)

        # Hyperparameter tuning
        best_params: dict[str, Any] = {}
        if tune and not _TESTING:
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
        elif tune and _TESTING:
            logger.info("SIBYL_TEST_MODE: skipping grid search, using test params")

        # Feature pruning inside CV folds (val never touched)
        pruned_features = feature_names
        n_pruned = 0

        if min_feature_importance > 0:
            pruned_features = self._prune_features_cv(
                X_train,
                y_train,
                games_df,
                val_season,
                sample_weights,
                params,
                min_feature_importance,
            )
            n_pruned = len(feature_names) - len(pruned_features)
            if n_pruned > 0:
                logger.info(
                    "CV pruning: %d/%d features survive (pruned %d)",
                    len(pruned_features),
                    len(feature_names),
                    n_pruned,
                )
                X_train = X_train[pruned_features]
                X_val = X_val[pruned_features]
                # X_val_cal is carved out of X_val *before* pruning (3-way
                # split above), so it still holds the full feature set. The
                # calibrators below predict on it with the pruned model —
                # reduce it here too or XGBoost raises "feature_names mismatch"
                # and the whole retrain dies at Step 5 (OPS #1891).
                X_val_cal = X_val_cal[pruned_features]
                X_val_eval = X_val_eval[pruned_features]
                sample_weights = self._compute_sample_weights(
                    games_df,
                    X_train,
                    val_season,
                )

        # Carve early-stopping subset from training data (val never used for ES)
        game_seasons = games_df.set_index("game_id")["season"]
        train_seasons_series = game_seasons.loc[X_train.index]
        penultimate_season = val_season - 1

        es_mask = train_seasons_series == penultimate_season
        core_count = (~es_mask).sum()
        if es_mask.sum() >= 10 and core_count >= 10:
            # Penultimate season as ES data
            X_train_es = X_train.loc[es_mask]
            y_train_es = y_train.loc[es_mask]
            X_train_core = X_train.loc[~es_mask]
            y_train_core = y_train.loc[~es_mask]
            w_core = sample_weights[~es_mask.values]
            logger.info(
                "ES carve-out: core=%d (train), es=%d (season %d)",
                len(X_train_core),
                len(X_train_es),
                penultimate_season,
            )
        else:
            # Fallback: last 20% of training data
            n_es = max(10, int(len(X_train) * 0.2))
            X_train_core = X_train.iloc[:-n_es]
            y_train_core = y_train.iloc[:-n_es]
            X_train_es = X_train.iloc[-n_es:]
            y_train_es = y_train.iloc[-n_es:]
            w_core = sample_weights[:-n_es]
            logger.info(
                "ES carve-out (fallback): core=%d, es=%d (last 20%%)",
                len(X_train_core),
                len(X_train_es),
            )

        # Step 5: Train 3 models (ES from training data, val untouched)
        logger.info("Step 5/5: Training models...")
        metrics: dict[str, Any] = {}

        spread_model, total_model, win_prob_model = self._train_three_models(
            xgb,
            params,
            X_train_core,
            X_train_es,
            y_train_core,
            y_train_es,
            w_core,
        )

        # Evaluate the primary heads on rows excluded from calibration and ES.
        self._evaluate_models(
            spread_model,
            total_model,
            win_prob_model,
            X_val_eval,
            y_val_eval,
            metrics,
        )

        # Train ensemble: 4 additional win_prob classifiers with different seeds
        ensemble_seeds = [43, 44, 45, 46]
        ensemble_win_prob_models: list[tuple[int, Any]] = []
        for seed in ensemble_seeds:
            ens_model = xgb.XGBClassifier(
                **params,
                early_stopping_rounds=50,
                random_state=seed,
                eval_metric="logloss",
            )
            self._fit_with_early_stopping(
                ens_model,
                X_train_core,
                y_train_core["home_win"],
                X_train_es,
                y_train_es["home_win"],
                f"win_prob_seed{seed}",
                sample_weight=w_core,
            )
            ensemble_win_prob_models.append((seed, ens_model))

        logger.info(
            "Ensemble: trained %d additional win_prob models",
            len(ensemble_win_prob_models),
        )

        # Collect feature importance from win_prob model (primary)
        feature_importance = {
            f: float(v) for f, v in zip(pruned_features, win_prob_model.feature_importances_)
        }

        # Fit calibrators on the held-out val_cal split (not used for eval or ES)
        from sibyl.domains.shared.sports_artifacts import mean_win_score

        win_probs_va = mean_win_score(
            [win_prob_model, *[model for _, model in ensemble_win_prob_models]], X_val_cal
        )
        venn_abers = self._fit_venn_abers(win_probs_va, y_val_cal["home_win"].values)

        # Fit beta calibration (3-param) on val_cal predictions
        beta_cal = self._fit_beta_calibration(win_probs_va, y_val_cal["home_win"].values)

        if require_calibration and (beta_cal is None or venn_abers is None):
            raise RuntimeError(
                "Calibrator fitting failed "
                f"(beta_cal={'ok' if beta_cal is not None else 'FAILED'}, "
                f"venn_abers={'ok' if venn_abers is not None else 'FAILED'}) — "
                "aborting: an uncalibrated model must never ship silently "
                "(v5 fail-closed; pass require_calibration=False for offline "
                "experiments)."
            )

        from sibyl.domains.shared.sports_validation import validation_evidence, validation_metrics

        evidence = validation_evidence(
            domain="nfl",
            features=X_val_eval,
            labels=y_val_eval["home_win"],
            models=[win_prob_model, *[model for _, model in ensemble_win_prob_models]],
            beta_cal=beta_cal,
            excluded_ids=[*X_train.index, *X_val_cal.index],
        )
        for key in ("win_accuracy", "win_auc", "win_brier"):
            metrics[f"raw_primary_{key}"] = metrics[key]
        metrics.update(validation_metrics(evidence))
        metrics["n_val_eval"] = len(X_val_eval)
        metrics["n_val_cal"] = len(X_val_cal)

        if tune:
            metrics["tuned_params"] = best_params

        metrics["n_features"] = len(pruned_features)
        metrics["n_features_original"] = len(feature_names)
        metrics["n_pruned"] = n_pruned
        metrics["n_train_core"] = len(X_train_core)
        metrics["n_train_es"] = len(X_train_es)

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

        # The score contract names the primary once, plus these four members.
        for seed, ens_model in ensemble_win_prob_models:
            ens_model.save_model(str(self.output_dir / f"win_prob_seed_{seed}.json"))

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
            # v5: calibration-artifact presence is metadata-visible so an
            # uncalibrated model can never ship unnoticed again (v4 shipped
            # with neither and paper-traded raw XGB probabilities for months).
            "calibration_artifacts": {
                "beta_cal": beta_cal is not None,
                "venn_abers": venn_abers is not None,
            },
        }
        with open(self.output_dir / "metadata.json", "w") as f:
            json.dump(metadata, f, indent=2, default=str)

        from sibyl.domains.shared.sports_artifacts import write_sports_artifact
        from sibyl.domains.shared.sports_validation import VALIDATION_FILE

        (self.output_dir / VALIDATION_FILE).write_text(
            json.dumps(evidence, indent=2, allow_nan=False)
        )
        write_sports_artifact(
            self.output_dir,
            domain="nfl",
            feature_names=pruned_features,
            adopted_features=getattr(self, "_adopted_features", []),
            win_members=[
                "win_prob_model.json",
                *[f"win_prob_seed_{s}.json" for s in ensemble_seeds],
            ],
        )

        # feature_schema.json — predict-time drift guard (Phase B #22, audit F3).
        # NFL extractors can produce None for sparse signals (rookie QB EPA,
        # week 1 ELO, missing tracking data) — nullable=True catches structural
        # drift (missing feature NAMES) rather than value-level sparsity.
        from sibyl.models.feature_schema import (
            FeatureSchema,
            FeatureSpec,
            write_feature_schema,
        )

        write_feature_schema(
            self.output_dir,
            FeatureSchema(
                model_id=self.output_dir.name,
                model_version="3",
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
            # ERROR, not warning (v5): a silently-skipped calibrator is how a
            # model ships trading raw uncalibrated probabilities with nobody
            # noticing — the absence is also recorded in metadata.json.
            logger.error("Venn-ABERS calibration FAILED — no artifact ships", exc_info=True)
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
            # ERROR, not warning (v5): see _fit_venn_abers — absence must be
            # loud AND metadata-visible, never a silent degrade.
            logger.error("Beta calibration FAILED — no artifact ships", exc_info=True)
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
        """Try fitting with early stopping; fall back to plain fit on failure.

        Pre-fit guard for classifier models (audit B2 / PR 3): XGBoost
        raises an opaque ``Invalid classes inferred from unique values
        of y. Expected: [0], got [1]`` when y_tr or y_v has only one
        class — the message points at no upstream cause and the same
        error fires from inside ``model.fit`` deep in the C++ tree
        construction. Catch the case earlier and raise a clear error
        that names the affected split + label.
        """
        # Pre-fit guard — applies only to classifier models. Use a
        # duck-type check (class name + estimator_type) instead of
        # isinstance(model, XGBClassifier): tests sometimes patch
        # `sys.modules["xgboost"] = MagicMock()` (see
        # test_trainer_venn_abers.py), which makes the imported
        # XGBClassifier a MagicMock — not a type — and isinstance()
        # raises TypeError before we even reach the guard logic.
        # Duck-typing on attribute strings dodges the mock entirely.
        is_classifier = (
            type(model).__name__.endswith("Classifier")
            or getattr(model, "_estimator_type", "") == "classifier"
        )

        if is_classifier:
            y_tr_classes = pd.Series(y_tr).nunique()
            y_v_classes = pd.Series(y_v).nunique()
            if y_tr_classes < 2:
                raise RuntimeError(
                    f"{label}: y_train has {y_tr_classes} unique classes — "
                    f"XGBClassifier requires >=2. Check the upstream split "
                    f"(temporal carve-out + early-stopping carve-out can both "
                    f"produce single-class folds on small datasets)."
                )
            if y_v_classes < 2:
                raise RuntimeError(
                    f"{label}: y_eval has {y_v_classes} unique classes — "
                    f"XGBClassifier eval_set requires >=2. Same upstream "
                    f"check as y_train."
                )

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
        # NFL C1: Was [val_season-1, val_season] — fold 2 used test year data.
        fold_val_seasons = [val_season - 2, val_season - 1]
        keys = list(self._PARAM_GRID.keys())
        grid_values: list[list[int | float]] = [self._PARAM_GRID[k] for k in keys]
        combos = list(itertools.product(*grid_values))

        best_brier = float("inf")
        best_params: dict[str, Any] = {}

        for combo in combos:
            override = dict(zip(keys, combo))
            fold_briers: list[float] = []

            for fold_val in fold_val_seasons:
                # Get game IDs for this fold
                fold_train_ids = game_seasons[game_seasons < fold_val].index
                fold_val_ids = game_seasons[game_seasons == fold_val].index

                fold_train_ids = fold_train_ids.intersection(X_train.index)
                fold_val_ids = fold_val_ids.intersection(X_train.index)

                if len(fold_train_ids) == 0 or len(fold_val_ids) == 0:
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
                except ValueError:
                    pass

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

    def _prune_features_cv(
        self,
        X_train: pd.DataFrame,
        y_train: pd.DataFrame,
        games_df: pd.DataFrame,
        val_season: int,
        sample_weights: np.ndarray,
        params: dict[str, Any],
        min_importance: float,
    ) -> list[str]:
        """Run feature pruning inside temporal CV folds (val never touched).

        Each fold trains a model and selects features above min_importance.
        The intersection of survivors across all folds is the final feature set.
        If the intersection has < 5 features, returns all features (safety).

        Args:
            X_train: Training features (game_id index)
            y_train: Training targets (game_id index)
            games_df: Games metadata (for season lookup)
            val_season: Validation season (for fold construction)
            sample_weights: Full training sample weights
            params: XGBoost hyperparameters
            min_importance: Minimum feature importance threshold

        Returns:
            List of surviving feature names
        """
        import xgboost as xgb

        game_seasons = games_df.set_index("game_id")["season"]
        # NFL C1: Was [val_season-1, val_season] — fold 2 used test year data.
        fold_val_seasons = [val_season - 2, val_season - 1]
        feature_names = list(X_train.columns)
        fold_survivors: list[set[str]] = []

        for fold_val in fold_val_seasons:
            fold_train_ids = game_seasons[game_seasons < fold_val].index
            fold_val_ids = game_seasons[game_seasons == fold_val].index

            fold_train_ids = fold_train_ids.intersection(X_train.index)
            fold_val_ids = fold_val_ids.intersection(X_train.index)

            if len(fold_train_ids) == 0 or len(fold_val_ids) == 0:
                continue

            X_tr = X_train.loc[fold_train_ids]
            y_tr = y_train.loc[fold_train_ids]
            X_v = X_train.loc[fold_val_ids]
            y_v = y_train.loc[fold_val_ids]

            w = self._compute_sample_weights(games_df, X_tr, fold_val)

            model = xgb.XGBClassifier(
                **params,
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
                "prune_cv",
                sample_weight=w,
            )

            importance = {f: float(v) for f, v in zip(feature_names, model.feature_importances_)}
            survivors = {f for f in feature_names if importance.get(f, 0) >= min_importance}
            fold_survivors.append(survivors)
            logger.info(
                "CV pruning fold (val=%d): %d/%d features survive",
                fold_val,
                len(survivors),
                len(feature_names),
            )

        if not fold_survivors:
            return feature_names

        # Intersection across folds
        intersection = fold_survivors[0]
        for s in fold_survivors[1:]:
            intersection = intersection & s

        # Safety: if intersection too small, keep all
        if len(intersection) < 5:
            logger.warning(
                "CV pruning intersection has only %d features (< 5), keeping all %d features",
                len(intersection),
                len(feature_names),
            )
            return feature_names

        # Preserve original column order
        return [f for f in feature_names if f in intersection]
