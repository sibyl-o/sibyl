"""Weather XGBoost ensemble trainer — binary classification at strike offsets.

Training pipeline:
    1. Split complete observation dates before fitting any bias or spread parameters.
    2. Generate samples: for each (city, date) observation, create 14 training
       examples — 7 strike offsets × 2 contract types (high/low). Label = 1 if
       actual temp exceeded the synthetic threshold.
    3. Whole-date validation: val_es (60%) for early stopping, val_cal (40%)
       for calibration. Metrics on val_es describe model selection, not a holdout.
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

    # Or fetch from APIs directly:
    result = await trainer.train_from_api(n_days=180)
"""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.weather.data.nws_fetcher import NWSFetcher
from sibyl.domains.weather.data.openmeteo_fetcher import (
    CITY_COORDS,
    OpenMeteoFetcher,
)
from sibyl.domains.weather.training_contract import (
    fresh_artifact_directory,
    require_fresh_output,
    valid_temperature_observations,
    write_training_receipt,
)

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

    # Precip/snow threshold offsets (in inches from forecast amount)
    _PRECIP_OFFSETS = [-0.5, -0.2, 0.0, 0.2, 0.5, 1.0]

    def __init__(
        self,
        output_dir: str = "models/weather_v2",
        *,
        bias_corrector: Any | None = None,
    ) -> None:
        self._output_dir = Path(output_dir)
        self._bias_corrector = bias_corrector
        self._injected_bias = bias_corrector is not None

    # ------------------------------------------------------------------
    # API-driven training (called from CLI)
    # ------------------------------------------------------------------

    async def train_from_api(
        self,
        n_days: int = 180,
        *,
        tune: bool = False,
        cities: list[str] | None = None,
        progress_cb: Any | None = None,
    ) -> dict[str, Any]:
        """Fetch historical data from APIs and train the model.

        This is the entry point for CLI training. Fetches historical GFS
        forecast aggregates and NWS/METAR extrema. The endpoint does not pin
        original forecast issue times; observation extrema are not final-report
        targets. These inputs only produce research artifacts with a receipt,
        never a compact-target compatibility manifest.

        Args:
            n_days: Number of days of historical data to fetch.
            tune: Run Optuna hyperparameter search.
            cities: City codes to fetch. None = all 14 cities.
            progress_cb: Optional callback(msg, pct).

        Returns:
            Dict with training metrics and output_path.
        """
        require_fresh_output(self._output_dir)
        target_cities = cities or [c for c in CITY_COORDS if c != "SFO"]
        today = datetime.now(UTC).date()

        # Generate date range (skip most recent 2 days — NWS obs may be incomplete)
        dates = [(today - timedelta(days=d)).isoformat() for d in range(3, n_days + 3)]

        if progress_cb:
            progress_cb("Fetching historical data", 0.0)

        gfs_fetcher = OpenMeteoFetcher()
        nws_fetcher = NWSFetcher()

        observations: list[dict] = []
        total = len(target_cities) * len(dates)
        fetched = 0

        try:
            for city in target_cities:
                for target_date in dates:
                    try:
                        forecast = await gfs_fetcher.fetch_historical_forecast(
                            city,
                            target_date,
                        )
                        obs = await nws_fetcher.fetch_observation(
                            city,
                            target_date,
                        )
                    except Exception:
                        logger.debug(
                            "Skipping %s/%s — fetch error",
                            city,
                            target_date,
                        )
                        fetched += 1
                        continue

                    if (
                        forecast.forecast_high_f is not None
                        and obs.observed_high_f is not None
                        and forecast.forecast_low_f is not None
                        and obs.observed_low_f is not None
                    ):
                        observations.append(
                            {
                                "city": city,
                                "target_date": target_date,
                                # Historical endpoint does not pin the original issue time.
                                "forecast_date": "",
                                "forecast_vintage": "unverified_historical_archive",
                                "forecast_location_basis": getattr(forecast, "location_basis", ""),
                                "observation_source": getattr(obs, "source", "unverified"),
                                "forecast_high_f": forecast.forecast_high_f,
                                "forecast_low_f": forecast.forecast_low_f,
                                "observed_high_f": obs.observed_high_f,
                                "observed_low_f": obs.observed_low_f,
                                "observed_precip_in": obs.precipitation_in,
                                "observed_snowfall_in": obs.snowfall_in,
                                "wind_speed_max_mph": forecast.wind_speed_max_mph,
                                "wind_gusts_max_mph": forecast.wind_gusts_max_mph,
                                "wind_direction_dominant_deg": forecast.wind_direction_dominant_deg,
                                "precip_probability_max": forecast.precip_probability_max,
                                "precip_probability_mean": forecast.precip_probability_mean,
                                "precip_sum_in": forecast.precip_sum_in,
                                "snowfall_sum_in": forecast.snowfall_sum_in,
                                "precip_hours": forecast.precip_hours,
                                "apparent_temp_max_f": forecast.apparent_temp_max_f,
                                "apparent_temp_min_f": forecast.apparent_temp_min_f,
                                "sunshine_duration_s": forecast.sunshine_duration_s,
                                "daylight_duration_s": forecast.daylight_duration_s,
                                "shortwave_radiation_sum_mj": forecast.shortwave_radiation_sum_mj,
                                "et0_evapotranspiration_mm": forecast.et0_evapotranspiration_mm,
                            }
                        )

                    fetched += 1
                    if progress_cb and fetched % 50 == 0:
                        progress_cb(
                            f"Fetched {fetched}/{total}",
                            0.05 + 0.45 * (fetched / total),
                        )
        finally:
            await gfs_fetcher.close()
            await nws_fetcher.close()

        logger.info(
            "Fetched %d valid observations from %d city-date pairs",
            len(observations),
            total,
        )

        if len(observations) < 20:
            raise ValueError(
                f"Only {len(observations)} valid observations fetched "
                f"(need ≥20). Check API connectivity."
            )

        if progress_cb:
            progress_cb("Training XGBoost model", 0.55)

        # Train XGBoost
        return self.train(
            observations,
            tune=tune,
            progress_cb=progress_cb,
        )

    def _train_bias_from_observations(
        self,
        observations: list[dict],
    ) -> None:
        """Train per-city per-season bias corrections from observations.

        Groups observations by (city, season) and trains the BiasCorrector.
        Only the training-date prefix may be supplied. Saving is deferred until
        the complete bundle is ready.
        """
        from sibyl.domains.weather.data.bias_correction import (
            BiasCorrector,
            _get_season,
        )

        bias = BiasCorrector()

        # Group observations by (city, season)
        groups: dict[tuple[str, str], tuple[list[float], list[float]]] = {}
        for obs in observations:
            city = obs.get("city", "")
            target_date = obs.get("target_date", "")
            forecast_high = obs.get("forecast_high_f")
            observed_high = obs.get("observed_high_f")
            if not city or forecast_high is None or observed_high is None:
                continue

            season = _get_season(target_date)
            key = (city.upper(), season)
            if key not in groups:
                groups[key] = ([], [])
            groups[key][0].append(forecast_high)
            groups[key][1].append(observed_high)

        for (city, season), (forecasts, observed) in groups.items():
            bias.train(city, forecasts, observed, season)

        self._bias_corrector = bias

        logger.info(
            "Trained bias corrections for %d city-season groups",
            len(groups),
        )

    # ------------------------------------------------------------------
    # Sample generation
    # ------------------------------------------------------------------

    def _generate_samples(
        self,
        observations: list[dict],
    ) -> tuple[pd.DataFrame, pd.Series, pd.Series, pd.Series]:
        """Generate training samples from historical observations.

        For each observation, creates 14 samples:
            7 offsets × 2 types (high_temp, low_temp).

        Returns:
            (features_df, labels, dates, groups) — aligned by index.
            groups: Series of "city_date" identifiers for group-aware splitting.
        """
        from sibyl.domains.weather.data.bias_correction import BiasCorrector
        from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData
        from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor

        bias = self._bias_corrector or BiasCorrector()
        extractor = WeatherFeatureExtractor(bias_corrector=bias)

        rows: list[dict] = []
        labels_list: list[int] = []
        dates_list: list[str] = []
        groups_list: list[str] = []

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
                precip_probability_mean=obs.get("precip_probability_mean"),
                precip_sum_in=obs.get("precip_sum_in"),
                snowfall_sum_in=obs.get("snowfall_sum_in"),
                precip_hours=obs.get("precip_hours"),
                apparent_temp_max_f=obs.get("apparent_temp_max_f"),
                apparent_temp_min_f=obs.get("apparent_temp_min_f"),
                sunshine_duration_s=obs.get("sunshine_duration_s"),
                daylight_duration_s=obs.get("daylight_duration_s"),
                shortwave_radiation_sum_mj=obs.get("shortwave_radiation_sum_mj"),
                et0_evapotranspiration_mm=obs.get("et0_evapotranspiration_mm"),
            )

            group_id = f"{city}_{target_date}"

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
                groups_list.append(group_id)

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
                groups_list.append(group_id)

            # Precipitation samples: P(actual_precip > threshold)
            forecast_precip = obs.get("precip_sum_in")
            observed_precip = obs.get("observed_precip_in")
            if forecast_precip is not None and observed_precip is not None:
                for p_offset in self._PRECIP_OFFSETS:
                    threshold_precip = max(forecast_precip + p_offset, 0.0)
                    features_precip = extractor.extract(
                        forecast,
                        target_date=target_date,
                        forecast_date=obs.get("forecast_date", ""),
                        is_precip_contract=True,
                        precip_threshold_offset=p_offset,
                    )
                    label_precip = 1 if observed_precip > threshold_precip else 0
                    rows.append(features_precip)
                    labels_list.append(label_precip)
                    dates_list.append(target_date)
                    groups_list.append(group_id)

            # Snowfall samples: P(actual_snow > threshold)
            forecast_snow = obs.get("snowfall_sum_in")
            observed_snow = obs.get("observed_snowfall_in")
            if forecast_snow is not None and observed_snow is not None:
                for p_offset in self._PRECIP_OFFSETS:
                    threshold_snow = max(forecast_snow + p_offset, 0.0)
                    features_snow = extractor.extract(
                        forecast,
                        target_date=target_date,
                        forecast_date=obs.get("forecast_date", ""),
                        is_snow_contract=True,
                        precip_threshold_offset=p_offset,
                    )
                    label_snow = 1 if observed_snow > threshold_snow else 0
                    rows.append(features_snow)
                    labels_list.append(label_snow)
                    dates_list.append(target_date)
                    groups_list.append(group_id)

        features_df = pd.DataFrame(rows)
        labels = pd.Series(labels_list, dtype=int)
        dates = pd.Series(dates_list)
        groups = pd.Series(groups_list)

        # Path 1D: inject FeatureStore-adopted candidates (loop closure).
        from sibyl.learning.feature_injection import inject_adopted_features

        features_df, _injected = inject_adopted_features(features_df, domain="weather")
        if _injected.injected:
            logger.info("FS-injected adopted features: %s", _injected.injected)

        logger.info(
            "Generated %d samples from %d observations (%d valid)",
            len(features_df),
            len(observations),
            len(features_df) // 14 if len(features_df) > 0 else 0,
        )
        return features_df, labels, dates, groups

    # ------------------------------------------------------------------
    # Temporal split
    # ------------------------------------------------------------------

    @staticmethod
    def _temporal_split(
        features_df: pd.DataFrame,
        labels: pd.Series,
        dates: pd.Series,
        val_fraction: float = 0.2,
        *,
        groups: pd.Series | None = None,
    ) -> tuple[
        pd.DataFrame,
        pd.Series,
        pd.Series,
        pd.DataFrame,
        pd.Series,
        pd.Series,
    ]:
        """Group-aware temporal split — prevents train/val leakage.

        All samples from the same observation group (city+date) are assigned
        to the same split. The cutoff is computed on unique observation dates,
        then expanded to all synthetic samples.

        Args:
            groups: Optional series of group IDs (city_date). If None,
                falls back to date-only splitting (backward compat).

        Returns:
            (X_train, y_train, dates_train, X_val, y_val, dates_val)
        """
        sorted_dates = dates.sort_values().unique()
        n_train = max(1, int(len(sorted_dates) * (1 - val_fraction)))
        cutoff_date = sorted_dates[n_train - 1]

        if groups is not None:
            # Group-aware: assign all samples from same group to same split.
            # A group belongs to train if its LATEST date <= cutoff_date.
            # Using max() (not min()) prevents future-data leakage: a group
            # that spans the cutoff goes to val, not train.
            group_dates = pd.DataFrame({"group": groups, "date": dates})
            group_max_date = group_dates.groupby("group")["date"].max()
            train_groups = set(group_max_date[group_max_date <= cutoff_date].index)
            train_mask = groups.isin(train_groups)
            val_mask = ~train_mask
        else:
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
            1. Validate complete observations and partition whole dates
            2. Fit training-only bias, then generate synthetic thresholds
            3. Three-way split by date (validation es=60%, cal=40%)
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

        require_fresh_output(self._output_dir)
        if self._injected_bias:
            raise ValueError("Cannot verify the fit dates of an injected bias corrector")
        if not 0 < val_fraction < 1:
            raise ValueError("val_fraction must be between 0 and 1")
        observations = valid_temperature_observations(observations)
        if len(observations) < 2:
            raise ValueError("Too few samples. Need at least two complete observations.")
        unique_dates = sorted({obs["target_date"] for obs in observations})
        n_train_dates = max(1, int(len(unique_dates) * (1 - val_fraction)))
        validation_dates = unique_dates[n_train_dates:]
        if len(validation_dates) < 2:
            raise ValueError(
                "Need at least two distinct validation dates for early stopping/calibration"
            )
        n_es_dates = max(1, int(len(validation_dates) * 0.6))
        partitions = {
            "train": unique_dates[:n_train_dates],
            "early_stopping": validation_dates[:n_es_dates],
            "calibration": validation_dates[n_es_dates:],
        }
        train_dates = set(partitions["train"])
        training_observations = [o for o in observations if o["target_date"] in train_dates]
        self._train_bias_from_observations(training_observations)
        assert self._bias_corrector is not None

        # Fit preprocessing before sample expansion, using training labels only.
        features_df, labels, dates, _groups = self._generate_samples(observations)
        train_mask = dates.isin(partitions["train"])
        es_mask = dates.isin(partitions["early_stopping"])
        cal_mask = dates.isin(partitions["calibration"])
        X_train, y_train, d_train = features_df[train_mask], labels[train_mask], dates[train_mask]
        X_val_es, y_val_es = features_df[es_mask], labels[es_mask]
        X_val_cal, y_val_cal = features_df[cal_mask], labels[cal_mask]

        if progress_cb:
            progress_cb("Split data", 0.2)

        # Step 4: Sample weights
        cutoff = d_train.max()
        sample_weight = self._compute_sample_weights(d_train, cutoff)

        # Step 5: Train XGBClassifier (optionally with tuning)
        params = {**self.DEFAULT_HYPERPARAMS, **(hyperparams or {})}
        params.setdefault("eval_metric", "logloss")
        params.setdefault("tree_method", "hist")
        params.setdefault("random_state", 42)

        if tune:
            params = self._tune_hyperparams(
                X_train,
                y_train,
                X_val_es,
                y_val_es,
                base_params=params,
                sample_weight=sample_weight,
            )

        model = xgb.XGBClassifier(**params)

        self._fit_with_early_stopping(
            model,
            X_train,
            y_train,
            X_val_es,
            y_val_es,
            "weather_xgb",
            sample_weight=sample_weight,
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
                len(feature_names),
                len(kept_features),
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

        # Evaluate on early-stopping split only (X_val_cal reserved for calibration)
        metrics: dict[str, Any] = {}
        self._evaluate_model(model, X_val_es[feature_names], y_val_es, metrics)

        # Calibration
        y_cal_proba = model.predict_proba(
            X_val_cal[feature_names].values,
        )[:, 1]

        venn_abers_data = self._fit_venn_abers(y_cal_proba, y_val_cal)
        beta_cal_data = self._fit_beta_calibration(y_cal_proba, y_val_cal)

        if progress_cb:
            progress_cb("Calibrated", 0.8)

        # Publish together; never inherit stale optional components or a manifest.
        with fresh_artifact_directory(self._output_dir) as output_path:
            model.save_model(str(output_path / "xgb_model.json"))

            with open(output_path / "feature_names.json", "w") as f:
                json.dump(feature_names, f, indent=2)

            importance_dict = {
                f: float(v)
                for f, v in zip(
                    feature_names,
                    model.feature_importances_,
                )
            }
            with open(output_path / "feature_importance.json", "w") as f:
                json.dump(importance_dict, f, indent=2)

            if venn_abers_data:
                with open(output_path / "venn_abers.json", "w") as f:
                    json.dump(venn_abers_data, f)

            if beta_cal_data:
                with open(output_path / "beta_cal.json", "w") as f:
                    json.dump(beta_cal_data, f)

            metadata = {
                "n_observations": len(observations),
                "n_samples": len(features_df),
                "n_features_initial": len(features_df.columns),
                "n_features_final": len(feature_names),
                "val_fraction": val_fraction,
                "halflife_days": 90.0,
                "strike_offsets": self._STRIKE_OFFSETS,
                "training_scope": "research_only",
                "compact_target_eligible": False,
                "metric_role": "model_selection_uncalibrated",
                "hyperparams": params,
                **{k: float(v) if isinstance(v, float) else v for k, v in metrics.items()},
            }
            with open(output_path / "metadata.json", "w") as f:
                json.dump(metadata, f, indent=2)

            # feature_schema.json — predict-time drift guard (Phase B #22, audit F3).
            # Weather features are sparse by nature — GFS-Ensemble members drop out,
            # bias-correction caches miss cities — so nullable=True is the natural
            # policy here. The check still catches structural drift (missing feature
            # NAMES) which is the bug class we care about.
            from sibyl.models.feature_schema import (
                FeatureSchema,
                FeatureSpec,
                write_feature_schema,
            )

            write_feature_schema(
                output_path,
                FeatureSchema(
                    model_id=self._output_dir.name,
                    model_version="2",
                    features=[
                        FeatureSpec(name=n, dtype="float", nullable=True) for n in feature_names
                    ],
                ),
            )

            # Learned precip sigma
            precip_params = self._fit_precip_sigma(training_observations)
            if precip_params:
                with open(output_path / "precip_params.json", "w") as f:
                    json.dump(precip_params, f, indent=2)

            self._bias_corrector.save(output_path / "bias_corrections.json")
            write_training_receipt(
                output_path,
                observations,
                partitions=partitions,
                metric_role="model_selection_uncalibrated",
            )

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
            "training_scope": "research_only",
            "compact_target_eligible": False,
            "metric_role": "model_selection_uncalibrated",
            **metrics,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _tune_hyperparams(
        X_train: pd.DataFrame,
        y_train: pd.Series,
        X_val: pd.DataFrame,
        y_val: pd.Series,
        *,
        base_params: dict[str, Any],
        sample_weight: np.ndarray | None = None,
        n_trials: int = 50,
    ) -> dict[str, Any]:
        """Optuna-based hyperparameter search optimizing Brier score.

        Gracefully falls back to base_params if optuna is not installed.
        """
        try:
            import optuna
        except ImportError:
            logger.warning("optuna not installed — skipping tuning, using defaults")
            return base_params

        import xgboost as xgb
        from sklearn.metrics import brier_score_loss

        optuna.logging.set_verbosity(optuna.logging.WARNING)

        def objective(trial: optuna.Trial) -> float:
            trial_params = {
                **base_params,
                "max_depth": trial.suggest_int("max_depth", 3, 8),
                "learning_rate": trial.suggest_float("learning_rate", 0.01, 0.3, log=True),
                "n_estimators": trial.suggest_int("n_estimators", 100, 1000, step=50),
                "subsample": trial.suggest_float("subsample", 0.5, 1.0),
                "colsample_bytree": trial.suggest_float("colsample_bytree", 0.5, 1.0),
                "min_child_weight": trial.suggest_int("min_child_weight", 1, 10),
            }
            m = xgb.XGBClassifier(**trial_params)
            try:
                m.fit(
                    X_train.values,
                    y_train.values,
                    eval_set=[(X_val.values, y_val.values)],
                    verbose=False,
                    sample_weight=sample_weight,
                )
            except Exception:
                m.fit(
                    X_train.values,
                    y_train.values,
                    verbose=False,
                    sample_weight=sample_weight,
                )
            proba = m.predict_proba(X_val.values)[:, 1]
            return float(brier_score_loss(y_val, proba))

        study = optuna.create_study(direction="minimize")
        study.optimize(objective, n_trials=n_trials, show_progress_bar=False)

        best = {**base_params, **study.best_params}
        logger.info(
            "Tuning complete: best Brier=%.4f after %d trials",
            study.best_value,
            n_trials,
        )
        return best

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
        self,
        y_pred_proba: np.ndarray,
        y_val: pd.Series,
    ) -> dict | None:
        """Fit Venn-ABERS calibrator, return serializable dict."""
        try:
            from sibyl.learning.venn_abers import VennAbersCalibrator

            cal = VennAbersCalibrator()
            cal.fit(y_pred_proba.tolist(), y_val.values.tolist())
            return {"scores": cal._scores, "labels": cal._labels, "fitted": cal._fitted}
        except Exception:
            logger.warning("Venn-ABERS fitting failed", exc_info=True)
            return None

    @staticmethod
    def _fit_precip_sigma(
        observations: list[dict],
    ) -> dict[str, float]:
        """Learn log-normal sigma from observed vs forecast precip pairs.

        Fits sigma_ln = std(log(observed) - log(forecast)) separately for
        rain and snow, using observations where both values are > 0.

        Returns dict with rain_sigma_ln and snow_sigma_ln.
        """
        rain_log_resid: list[float] = []
        snow_log_resid: list[float] = []

        for obs in observations:
            # Rain
            forecast_precip = obs.get("precip_sum_in")
            observed_precip = obs.get("observed_precip_in")
            if (
                forecast_precip is not None
                and observed_precip is not None
                and forecast_precip > 0.01
                and observed_precip > 0.01
            ):
                rain_log_resid.append(math.log(observed_precip) - math.log(forecast_precip))

            # Snow
            forecast_snow = obs.get("snowfall_sum_in")
            observed_snow = obs.get("observed_snowfall_in")
            if (
                forecast_snow is not None
                and observed_snow is not None
                and forecast_snow > 0.01
                and observed_snow > 0.01
            ):
                snow_log_resid.append(math.log(observed_snow) - math.log(forecast_snow))

        result: dict[str, float] = {}

        if len(rain_log_resid) >= 10:
            mean_r = sum(rain_log_resid) / len(rain_log_resid)
            var_r = sum((r - mean_r) ** 2 for r in rain_log_resid) / (len(rain_log_resid) - 1)
            result["rain_sigma_ln"] = round(math.sqrt(max(var_r, 0.01)), 4)
        else:
            result["rain_sigma_ln"] = 0.8  # default

        if len(snow_log_resid) >= 10:
            mean_s = sum(snow_log_resid) / len(snow_log_resid)
            var_s = sum((s - mean_s) ** 2 for s in snow_log_resid) / (len(snow_log_resid) - 1)
            result["snow_sigma_ln"] = round(math.sqrt(max(var_s, 0.01)), 4)
        else:
            result["snow_sigma_ln"] = 0.9  # default

        logger.info(
            "Precip sigma: rain=%.3f (%d pairs), snow=%.3f (%d pairs)",
            result["rain_sigma_ln"],
            len(rain_log_resid),
            result["snow_sigma_ln"],
            len(snow_log_resid),
        )
        return result

    def _fit_beta_calibration(
        self,
        y_pred_proba: np.ndarray,
        y_val: pd.Series,
    ) -> dict | None:
        """Fit BetaCalibrator, return serializable dict."""
        try:
            from sibyl.learning.beta_calibration import BetaCalibrator

            cal = BetaCalibrator()
            cal.fit(y_pred_proba.tolist(), y_val.values.tolist())
            return {"a": cal.a, "b": cal.b, "c": cal.c}
        except Exception:
            logger.warning("Beta calibration fitting failed", exc_info=True)
            return None
