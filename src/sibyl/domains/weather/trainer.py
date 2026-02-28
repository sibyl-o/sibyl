"""Weather XGBoost ensemble trainer — binary classification at strike offsets.

Training pipeline:
    1. Generate samples: for each (city, date) observation, create 14 training
       examples — 7 strike offsets × 2 contract types (high/low). Label = 1 if
       actual temp exceeded the synthetic threshold.
    2. Temporal split: date-based train/val split (no shuffling).
    3. Three-way validation: val_es (60%) for early stopping, val_cal (40%)
       for calibration. Calibrators never see training data.
    4. Sample weights: exponential decay with 90-day halflife.
    5. Train XGBClassifier with early stopping.
    6. Feature pruning: drop features below min_importance threshold.
    7. Calibration: Venn-ABERS + BetaCalibrator.
    8. Save artifacts: xgb_model.json, feature_names.json,
       feature_importance.json, venn_abers.json, beta_cal.json,
       bias_corrections.json, metadata.json.

Usage:
    trainer = WeatherModelTrainer(output_dir="models/weather_v2")
    result = trainer.train(observations)
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


class WeatherModelTrainer:
    """Train an XGBoost binary classifier for weather contracts.

    The model learns P(actual_temp > threshold) from bias-corrected
    GFS forecasts and weather features. Trained across all cities,
    all contract types, and 7 strike offsets per observation.
    """

    DEFAULT_HYPERPARAMS: dict[str, Any] = {
        "max_depth": 5,
        "learning_rate": 0.05,
        "n_estimators": 300,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "reg_alpha": 0.1,
        "reg_lambda": 1.5,
    }

    # Synthetic threshold offsets from forecast temperature
    _STRIKE_OFFSETS = [-10, -5, -3, 0, 3, 5, 10]

    def __init__(
        self,
        output_dir: str = "models/weather_v2",
        *,
        bias_corrector: Any | None = None,
    ) -> None:
        self._output_dir = Path(output_dir)
        self._bias_corrector = bias_corrector

    # ------------------------------------------------------------------
    # Sample generation
    # ------------------------------------------------------------------

    def _generate_samples(
        self,
        observations: list[dict],
    ) -> tuple[pd.DataFrame, pd.Series, pd.Series]:
        """Generate training samples from historical observations.

        For each observation, creates 14 samples:
            7 offsets × 2 types (high_temp, low_temp).

        Returns:
            (features_df, labels, dates) — aligned by index.
        """
        from sibyl.domains.weather.data.bias_correction import BiasCorrector
        from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData
        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor

        bias = self._bias_corrector or BiasCorrector()
        extractor = WeatherFeatureExtractor(bias_corrector=bias)

        rows: list[dict] = []
        labels_list: list[int] = []
        dates_list: list[str] = []

        for obs in observations:
            city = obs.get("city", "")
            target_date = obs.get("target_date", "")
            forecast_high = obs.get("forecast_high_f")
            forecast_low = obs.get("forecast_low_f")
            observed_high = obs.get("observed_high_f")
            observed_low = obs.get("observed_low_f")

            if forecast_high is None or observed_high is None:
                continue
            if forecast_low is None or observed_low is None:
                continue

            forecast = ForecastData(
                city=city,
                target_date=target_date,
                forecast_high_f=forecast_high,
                forecast_low_f=forecast_low,
                forecast_date=obs.get("forecast_date", ""),
                wind_speed_max_mph=obs.get("wind_speed_max_mph"),
                wind_gusts_max_mph=obs.get("wind_gusts_max_mph"),
                wind_direction_dominant_deg=obs.get("wind_direction_dominant_deg"),
                precip_probability_max=obs.get("precip_probability_max"),
                precip_sum_in=obs.get("precip_sum_in"),
                snowfall_sum_in=obs.get("snowfall_sum_in"),
                apparent_temp_max_f=obs.get("apparent_temp_max_f"),
                apparent_temp_min_f=obs.get("apparent_temp_min_f"),
                sunshine_duration_s=obs.get("sunshine_duration_s"),
                shortwave_radiation_sum_mj=obs.get("shortwave_radiation_sum_mj"),
            )

            for offset in self._STRIKE_OFFSETS:
                # High contract: P(actual_high > threshold)
                threshold_high = forecast_high + offset
                features_high = extractor.extract(
                    forecast,
                    target_date=target_date,
                    forecast_date=obs.get("forecast_date", ""),
                    is_low_contract=False,
                    threshold_offset=offset,
                )
                label_high = 1 if observed_high > threshold_high else 0
                rows.append(features_high)
                labels_list.append(label_high)
                dates_list.append(target_date)

                # Low contract: P(actual_low > threshold)
                threshold_low = forecast_low + offset
                features_low = extractor.extract(
                    forecast,
                    target_date=target_date,
                    forecast_date=obs.get("forecast_date", ""),
                    is_low_contract=True,
                    threshold_offset=offset,
                )
                label_low = 1 if observed_low > threshold_low else 0
                rows.append(features_low)
                labels_list.append(label_low)
                dates_list.append(target_date)

        features_df = pd.DataFrame(rows)
        labels = pd.Series(labels_list, dtype=int)
        dates = pd.Series(dates_list)

        logger.info(
            "Generated %d samples from %d observations (%d valid)",
            len(features_df),
            len(observations),
            len(features_df) // 14 if len(features_df) > 0 else 0,
        )
        return features_df, labels, dates

    # ------------------------------------------------------------------
    # Temporal split
    # ------------------------------------------------------------------

    @staticmethod
    def _temporal_split(
        features_df: pd.DataFrame,
        labels: pd.Series,
        dates: pd.Series,
        val_fraction: float = 0.2,
    ) -> tuple[
        pd.DataFrame, pd.Series, pd.Series,
        pd.DataFrame, pd.Series, pd.Series,
    ]:
        """Split into train/val by date (no shuffling).

        Returns:
            (X_train, y_train, dates_train, X_val, y_val, dates_val)
        """
        sorted_dates = dates.sort_values().unique()
        n_train = max(1, int(len(sorted_dates) * (1 - val_fraction)))
        cutoff_date = sorted_dates[n_train - 1]

        train_mask = dates <= cutoff_date
        val_mask = dates > cutoff_date

        return (
            features_df[train_mask].reset_index(drop=True),
            labels[train_mask].reset_index(drop=True),
            dates[train_mask].reset_index(drop=True),
            features_df[val_mask].reset_index(drop=True),
            labels[val_mask].reset_index(drop=True),
            dates[val_mask].reset_index(drop=True),
        )

    # ------------------------------------------------------------------
    # Sample weights
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_sample_weights(
        dates: pd.Series,
        cutoff_date: str,
        *,
        halflife: float = 90.0,
    ) -> np.ndarray:
        """Exponential decay sample weights — recent data matters more.

        Args:
            dates: Series of ISO date strings.
            cutoff_date: Reference date (usually last training date).
            halflife: Halflife in days (default 90 for weather).

        Returns:
            Array of weights, same length as dates.
        """
        from datetime import date

        ref = date.fromisoformat(str(cutoff_date))
        decay = math.log(2) / halflife

        weights = []
        for d in dates:
            try:
                dt = date.fromisoformat(str(d))
                age = (ref - dt).days
                weights.append(math.exp(-decay * max(age, 0)))
            except (ValueError, TypeError):
                weights.append(1.0)

        return np.array(weights)

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def train(
        self,
        observations: list[dict],
        *,
        val_fraction: float = 0.2,
        hyperparams: dict[str, Any] | None = None,
        min_feature_importance: float = 0.005,
        tune: bool = False,
        progress_cb: Any | None = None,
        tracker: Any | None = None,
    ) -> dict[str, Any]:
        """Train XGBoost weather model from historical observations.

        Steps:
            1. Generate samples (14 per observation)
            2. Temporal split
            3. Three-way val split (es=60%, cal=40%)
            4. Compute sample weights
            5. Train XGBClassifier
            6. Feature pruning + recalibration

        Args:
            observations: List of observation dicts.
            val_fraction: Fraction for validation.
            hyperparams: XGBoost hyperparameters override.
            min_feature_importance: Prune features below this.
            tune: Run hyperparameter grid search.
            progress_cb: Optional progress callback.
            tracker: Optional BayesianCalibrationTracker.

        Returns:
            Dict with training metrics and output_path.
        """
        import xgboost as xgb

        # Step 1: Generate samples
        features_df, labels, dates = self._generate_samples(observations)
        if len(features_df) < 20:
            raise ValueError(
                f"Too few samples ({len(features_df)}). Need ≥20."
            )

        if progress_cb:
            progress_cb("Generated samples", 0.1)

        # Step 2: Temporal split
        X_train, y_train, d_train, X_val, y_val, d_val = self._temporal_split(
            features_df, labels, dates, val_fraction,
        )

        if len(X_val) < 10:
            raise ValueError(
                f"Too few validation samples ({len(X_val)}). Need ≥10."
            )

        # Step 3: Three-way val split
        n_es = int(len(X_val) * 0.6)
        X_val_es = X_val.iloc[:n_es]
        y_val_es = y_val.iloc[:n_es]
        X_val_cal = X_val.iloc[n_es:]
        y_val_cal = y_val.iloc[n_es:]

        if progress_cb:
            progress_cb("Split data", 0.2)

        # Step 4: Sample weights
        cutoff = d_train.max()
        sample_weight = self._compute_sample_weights(d_train, cutoff)

        # Step 5: Train XGBClassifier
        params = {**self.DEFAULT_HYPERPARAMS, **(hyperparams or {})}
        params.setdefault("eval_metric", "logloss")
        params.setdefault("tree_method", "hist")
        params.setdefault("random_state", 42)

        model = xgb.XGBClassifier(**params)

        self._fit_with_early_stopping(
            model, X_train, y_train, X_val_es, y_val_es,
            "weather_xgb", sample_weight=sample_weight,
        )

        if progress_cb:
            progress_cb("Trained model", 0.5)

        # Step 6: Feature pruning
        importances = model.feature_importances_
        feature_names = list(X_train.columns)
        keep_mask = importances >= min_feature_importance
        kept_features = [f for f, k in zip(feature_names, keep_mask) if k]

        if len(kept_features) < len(feature_names):
            logger.info(
                "Pruned %d → %d features",
                len(feature_names), len(kept_features),
            )
            # Retrain on pruned features
            model = xgb.XGBClassifier(**params)
            self._fit_with_early_stopping(
                model,
                X_train[kept_features],
                y_train,
                X_val_es[kept_features],
                y_val_es,
                "weather_xgb_pruned",
                sample_weight=sample_weight,
            )
            feature_names = kept_features

        if progress_cb:
            progress_cb("Pruned features", 0.6)

        # Evaluate
        metrics: dict[str, Any] = {}
        self._evaluate_model(model, X_val[feature_names], y_val, metrics)

        # Calibration
        y_cal_proba = model.predict_proba(
            X_val_cal[feature_names].values,
        )[:, 1]

        venn_abers_data = self._fit_venn_abers(y_cal_proba, y_val_cal)
        beta_cal_data = self._fit_beta_calibration(y_cal_proba, y_val_cal)

        if progress_cb:
            progress_cb("Calibrated", 0.8)

        # Save artifacts
        self._output_dir.mkdir(parents=True, exist_ok=True)

        model.save_model(str(self._output_dir / "xgb_model.json"))

        with open(self._output_dir / "feature_names.json", "w") as f:
            json.dump(feature_names, f, indent=2)

        importance_dict = {
            f: float(v)
            for f, v in zip(
                feature_names,
                model.feature_importances_,
            )
        }
        with open(self._output_dir / "feature_importance.json", "w") as f:
            json.dump(importance_dict, f, indent=2)

        if venn_abers_data:
            with open(self._output_dir / "venn_abers.json", "w") as f:
                json.dump(venn_abers_data, f)

        if beta_cal_data:
            with open(self._output_dir / "beta_cal.json", "w") as f:
                json.dump(beta_cal_data, f)

        metadata = {
            "n_observations": len(observations),
            "n_samples": len(features_df),
            "n_features_initial": len(features_df.columns),
            "n_features_final": len(feature_names),
            "val_fraction": val_fraction,
            "halflife_days": 90.0,
            "strike_offsets": self._STRIKE_OFFSETS,
            **{k: float(v) if isinstance(v, float) else v for k, v in metrics.items()},
        }
        with open(self._output_dir / "metadata.json", "w") as f:
            json.dump(metadata, f, indent=2)

        if progress_cb:
            progress_cb("Saved artifacts", 1.0)

        logger.info(
            "Weather model trained: %d features, accuracy=%.3f, AUC=%.3f",
            len(feature_names),
            metrics.get("accuracy", 0),
            metrics.get("auc", 0),
        )

        return {
            "output_path": str(self._output_dir),
            "n_features": len(feature_names),
            **metrics,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _fit_with_early_stopping(
        model: Any,
        X_train: pd.DataFrame,
        y_train: pd.Series,
        X_val: pd.DataFrame,
        y_val: pd.Series,
        label: str,
        *,
        sample_weight: np.ndarray | None = None,
    ) -> None:
        """Fit XGBoost with early stopping, fallback to plain fit."""
        try:
            model.fit(
                X_train.values,
                y_train.values,
                eval_set=[(X_val.values, y_val.values)],
                verbose=False,
                sample_weight=sample_weight,
            )
        except Exception:
            logger.warning(
                "Early stopping failed for %s, falling back to plain fit",
                label,
            )
            model.fit(
                X_train.values,
                y_train.values,
                verbose=False,
                sample_weight=sample_weight,
            )

    @staticmethod
    def _evaluate_model(
        model: Any,
        X_val: pd.DataFrame,
        y_val: pd.Series,
        metrics: dict[str, Any],
    ) -> None:
        """Compute accuracy, AUC, Brier score on validation set."""
        from sklearn.metrics import accuracy_score, brier_score_loss, roc_auc_score

        y_pred = model.predict(X_val.values)
        y_proba = model.predict_proba(X_val.values)[:, 1]

        metrics["accuracy"] = float(accuracy_score(y_val, y_pred))
        try:
            metrics["auc"] = float(roc_auc_score(y_val, y_proba))
        except ValueError:
            metrics["auc"] = 0.5
        metrics["brier"] = float(brier_score_loss(y_val, y_proba))

    def _fit_venn_abers(
        self, y_pred_proba: np.ndarray, y_val: pd.Series,
    ) -> dict | None:
        """Fit Venn-ABERS calibrator, return serializable dict."""
        try:
            from sibyl.learning.venn_abers import VennAbersCalibrator

            cal = VennAbersCalibrator()
            cal.fit(y_pred_proba, y_val.values)
            return cal.to_dict()
        except Exception:
            logger.warning("Venn-ABERS fitting failed", exc_info=True)
            return None

    def _fit_beta_calibration(
        self, y_pred_proba: np.ndarray, y_val: pd.Series,
    ) -> dict | None:
        """Fit BetaCalibrator, return serializable dict."""
        try:
            from sibyl.learning.beta_calibration import BetaCalibrator

            cal = BetaCalibrator()
            cal.fit(y_pred_proba, y_val.values)
            return cal.to_dict()
        except Exception:
            logger.warning("Beta calibration fitting failed", exc_info=True)
            return None
