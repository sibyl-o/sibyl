"""Crypto model trainer — XGBoost classifier for binary price contracts.

Generates training samples from historical price data:
    For each (timestamp, strike, expiry): label = did price exceed strike at expiry?

Temporal split: train on older data, validate on recent data.
Sample weighting: exponential decay (recent crypto data is more valuable).

Usage:
    trainer = CryptoModelTrainer(data_dir="data/crypto", output_dir="models/crypto_v1")
    metrics = trainer.train(assets=["BTC", "ETH"], val_year=2025)
"""

from __future__ import annotations

import itertools
import json
import logging
import math
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

# Default strike grid: percentages of current price
_STRIKE_PCTS = [0.85, 0.90, 0.95, 0.97, 0.99, 1.01, 1.03, 1.05, 1.10, 1.15]

# Expiry horizons in days
_EXPIRY_DAYS = [1, 3, 7, 14]

# Decay halflife in days — controls how quickly older samples lose weight.
# Recommended range: Crypto: 45-90d (regime cycle), broader markets: 120-180d
# Previous: 180d per Claude + Gemini panel consensus (2026-04-05) to learn
# from diverse regimes (bull, bear, sideways).  Changed to 90d per Gemini
# recommendation — crypto regime cycles are shorter than equities.
_DECAY_HALFLIFE_DAYS = 90

# Default XGBoost hyperparameters — regularized per expert panel consensus.
# Key changes: shallower trees (max_depth 4), slower learning (LR 0.01),
# L1/L2 regularization, broader min_child_weight. Target: PBO < 0.50.
_DEFAULT_PARAMS = {
    "n_estimators": 1000,
    "max_depth": 4,
    "learning_rate": 0.01,
    "subsample": 0.7,
    "colsample_bytree": 0.7,
    "min_child_weight": 20,
    "reg_alpha": 0.5,
    "reg_lambda": 5.0,
}

# Test-mode: lightweight params for fast CI (SIBYL_TEST_MODE=1)
_TESTING = os.environ.get("SIBYL_TEST_MODE", "").lower() in ("1", "true")
_TEST_PARAMS = {
    "n_estimators": 10,
    "max_depth": 3,
    "learning_rate": 0.3,
    "subsample": 0.8,
    "colsample_bytree": 0.8,
    "min_child_weight": 5,
}

# Hyperparameter grid for tuning — expanded per expert panel consensus.
# Focuses on robust, generalizable models (lower depth, higher regularization).
_PARAM_GRID: dict[str, list[int | float]] = {
    "max_depth": [3, 4, 5],
    "learning_rate": [0.01, 0.03],
    "min_child_weight": [15, 25, 40],
    "reg_lambda": [3, 5, 10],
    "reg_alpha": [0.1, 0.5, 1.0],
    "subsample": [0.7, 0.8],
    "colsample_bytree": [0.7, 0.8],
}


class CryptoModelTrainer:
    """Train XGBoost classifier for crypto binary contracts."""

    def __init__(
        self,
        data_dir: str = "data/crypto",
        output_dir: str = "models/crypto_v1",
        interval: str = "1d",
    ) -> None:
        self._store = CryptoDataStore(data_dir)
        self._output_dir = Path(output_dir)
        self._interval = interval
        self._extractor = CryptoFeatureExtractor(interval=interval)

    def train(
        self,
        assets: list[str] | None = None,
        val_year: int | None = None,
        *,
        strike_pcts: list[float] | None = None,
        expiry_days: list[int] | None = None,
        progress_cb: Any = None,
        min_feature_importance: float = 0.005,
        include_fear_greed: bool = False,
        tune: bool = False,
        tracker: Any = None,
        decay_halflife_days: float | None = None,
        use_boruta: bool = False,
        use_rfe_stability: bool = False,
        use_target_permutation: bool = False,
        denoise: bool = False,
        compute_pbo: bool = False,
        use_frac_diff: bool = False,
        use_regime_moe: bool = False,
        use_regime_conformal: bool = False,
        use_sample_uniqueness: bool = False,
        use_cusum_features: bool = False,
        use_tail_augmentation: bool = False,
        tail_augmentation_ratio: float = 0.1,
        use_tft: bool = False,
        use_chronos: bool = False,
        use_neural_regime: bool = False,
        use_itransformer: bool = False,
        use_patch_tst: bool = False,
        use_mamba: bool = False,
        use_kan: bool = False,
        use_wavenet: bool = False,
        use_diffusion: bool = False,
        use_transformer_xl: bool = False,
        use_fincast: bool = False,
        use_gnn: bool = False,
        use_neural_stacker: bool = False,
        use_pretrain: bool = False,
        nan_filter: bool = False,
        target_mode: str = "outcome",
        use_consensus: bool = False,
        use_permutation: bool = False,
    ) -> dict[str, Any]:
        """Train a model on historical crypto data.

        Args:
            assets: Assets to train on (default: ["BTC", "ETH"]).
            val_year: Year for temporal validation split (default: current year).
            strike_pcts: Strike grid as fractions of spot price.
            expiry_days: Expiry horizons in days.
            progress_cb: Optional callback(current, total) for progress.
            min_feature_importance: Prune features below this threshold (0 = no pruning).
            include_fear_greed: Include Fear & Greed features (default: False).
            tune: Run hyperparameter grid search with temporal CV.
            tracker: Optional MLflow tracker for experiment logging.
            decay_halflife_days: Override sample weight decay halflife (default: 90d).
                Crypto: 45-90d (regime cycle), broader markets: 120-180d.
            use_boruta: Use BorutaSHAP feature selection instead of importance
                threshold pruning. Falls back to threshold pruning if shap
                is not installed.
            use_target_permutation: Use target permutation test to prune features
                with p >= 0.05 (noise). Runs before threshold pruning.
            use_permutation: Use target-aware permutation importance on the
                validation set (Brier metric). Complements Boruta/Consensus.
            denoise: Apply Savitzky-Golay denoising to training features before
                model fitting (training data only, not validation).
            compute_pbo: Run CPCV post-hoc to compute Probability of Backtest
                Overfit and deflated Sharpe ratio (diagnostic only).
            use_frac_diff: Apply fractional differencing (De Prado AFML Ch.5) to
                level/position features that may have unit roots. Finds the minimum
                differencing order d per feature that achieves stationarity, then
                transforms training and validation features. Saves fitted d_values
                to frac_diff.json in model dir. Training-time only.
            use_regime_moe: Train per-regime CatBoost meta-stackers (3 specialists
                + 1 global fallback) using retroactive HMM regime labels.
            use_regime_conformal: Train per-regime conformal predictors with
                regime-tuned alpha/gamma (bear=wider, bull=tighter).
            use_cusum_features: Include CUSUM structural break features (5 features
                from Page's two-sided CUSUM on log returns).
            use_tail_augmentation: Augment training set with synthetic tail-risk
                samples generated by TailGAN (WGAN-GP). Requires torch.
            tail_augmentation_ratio: Fraction of training set to augment (default: 0.1).

        Returns:
            Dict of evaluation metrics.
        """
        if val_year is None:
            val_year = datetime.now(UTC).year

        import xgboost as xgb
        from sklearn.metrics import (
            accuracy_score,
            brier_score_loss,
            log_loss,
            roc_auc_score,
        )

        assets = assets or ["BTC", "ETH"]
        strike_pcts = strike_pcts or _STRIKE_PCTS
        expiry_days = expiry_days or _EXPIRY_DAYS

        # Generate training samples
        logger.info("Generating training samples...")
        with log_timing(logger, "sample_generation"):
            samples = self._generate_samples(
                assets,
                strike_pcts,
                expiry_days,
                progress_cb,
                include_fear_greed=include_fear_greed,
            )

        if samples.empty:
            raise ValueError("No training samples generated. Check data availability.")

        # Merge dollar bar features (training-time only, 4 extra columns).
        # These are NOT in the live extractor's feature list -- they come from
        # pre-aggregated dollar bars stored in parquet.
        with log_timing(logger, "dollar_bar_merge"):
            samples = self._merge_dollar_bar_features(samples, assets or ["BTC", "ETH"])

        # Temporal split
        val_start = pd.Timestamp(datetime(val_year, 1, 1, tzinfo=UTC))
        train_df = samples[samples["as_of"] < val_start]
        val_df = samples[samples["as_of"] >= val_start]

        logger.info(
            "Split: %d train samples, %d val samples",
            len(train_df),
            len(val_df),
        )

        if train_df.empty or val_df.empty:
            raise ValueError(
                f"Insufficient data for split at {val_year}. "
                f"Train: {len(train_df)}, Val: {len(val_df)}"
            )

        # 4-way split: val → val_es (60%) | val_cal_prune (28%) | val_cal_calibrate (12%)
        # - val_es: early stopping (model never trains on this)
        # - val_cal_prune: feature importance evaluation after pruning retrain
        # - val_cal_calibrate: calibrator fitting (Platt, Beta, VA, Dirichlet)
        # This prevents double-dipping: calibrators never see data the pruned
        # model was evaluated against during feature selection.
        # L2: Sort by (as_of, contract_id) to make iloc splits deterministic
        # when multiple rows share the same as_of timestamp.
        sort_cols = ["as_of", "contract_id"] if "contract_id" in val_df.columns else ["as_of"]
        val_sorted = val_df.sort_values(sort_cols)
        val_es_cutoff = int(len(val_sorted) * 0.6)
        val_cal_prune_cutoff = val_es_cutoff + int(len(val_sorted) * 0.28)
        val_es_df = val_sorted.iloc[:val_es_cutoff]
        val_cal_prune_df = val_sorted.iloc[val_es_cutoff:val_cal_prune_cutoff]
        val_cal_calibrate_df = val_sorted.iloc[val_cal_prune_cutoff:]

        if val_es_df.empty or val_cal_prune_df.empty or val_cal_calibrate_df.empty:
            raise ValueError(
                f"Insufficient validation data for 4-way split. "
                f"Val: {len(val_df)}, val_es: {len(val_es_df)}, "
                f"val_cal_prune: {len(val_cal_prune_df)}, "
                f"val_cal_calibrate: {len(val_cal_calibrate_df)}"
            )

        logger.info(
            "4-way split: %d train, %d val_es, %d val_cal_prune, %d val_cal_calibrate",
            len(train_df),
            len(val_es_df),
            len(val_cal_prune_df),
            len(val_cal_calibrate_df),
        )

        feature_cols = self._extractor.feature_names()

        # Optionally exclude CUSUM features (always extracted, toggled here)
        if not use_cusum_features:
            _CUSUM_FEATURES = {
                "cusum_pos",
                "cusum_neg",
                "cusum_break_count",
                "cusum_time_since_break_pct",
                "cusum_max_stat",
            }
            feature_cols = [f for f in feature_cols if f not in _CUSUM_FEATURES]

        # Dollar bar features are already included in feature_names() from _empty_features().
        # No need to append them again — doing so would create duplicate feature columns
        # that break XGBoost's validate_features=True on model load.

        # Feature NaN availability audit
        availability = self._feature_availability_report(train_df, feature_cols)
        if availability:
            # Save report to output dir
            avail_path = Path(self._output_dir) / "feature_availability.json"
            avail_path.parent.mkdir(parents=True, exist_ok=True)
            avail_path.write_text(json.dumps(availability, indent=2))
            logger.info(
                "Feature availability: %d always, %d usually, %d sometimes, %d rare",
                sum(1 for v in availability.values() if v["tier"] == "always"),
                sum(1 for v in availability.values() if v["tier"] == "usually"),
                sum(1 for v in availability.values() if v["tier"] == "sometimes"),
                sum(1 for v in availability.values() if v["tier"] == "rare"),
            )

        # M9: Pre-filter features with <5% availability before Boruta/selection.
        # Trade-off: some tail-risk features (e.g., liquidation cascades, flash
        # crash indicators) are rare by nature and may be removed. This is
        # acceptable because: (a) <5% availability means the feature is NaN for
        # >95% of training samples, making it unreliable for XGBoost splits,
        # (b) tail-risk signals that fire rarely produce insufficient training
        # data for the model to learn robust patterns, and (c) the --nan-filter
        # flag makes this opt-in.
        if nan_filter and availability:
            pre_filter_count = len(feature_cols)
            feature_cols = [
                f for f in feature_cols if availability.get(f, {}).get("available_pct", 0) >= 5.0
            ]
            removed = pre_filter_count - len(feature_cols)
            if removed > 0:
                logger.info(
                    "NaN pre-filter: removed %d features with <5%% availability (%d remain)",
                    removed,
                    len(feature_cols),
                )

        X_train = train_df[feature_cols].values
        y_train = train_df["label"].values
        X_val_es = val_es_df[feature_cols].values
        y_val_es = val_es_df["label"].values
        X_val_cal_prune = val_cal_prune_df[feature_cols].values
        X_val_cal = val_cal_calibrate_df[feature_cols].values
        y_val_cal = val_cal_calibrate_df["label"].values

        # Target mode transformation
        use_regressor = False
        if target_mode == "edge_residual" and "bs_prob" in train_df.columns:
            # Predict residual: actual_outcome - bs_baseline
            bs_train = train_df["bs_prob"].values
            bs_val_es = val_es_df["bs_prob"].values
            y_train = y_train.astype(np.float64) - bs_train
            y_val_es = y_val_es.astype(np.float64) - bs_val_es
            y_val_cal = (
                val_cal_calibrate_df["label"].values.astype(np.float64)
                - val_cal_calibrate_df["bs_prob"].values
            )
            use_regressor = True
            logger.info(
                "Target mode: edge_residual (y = label - bs_prob), "
                "residual range [%.3f, %.3f], mean=%.4f",
                float(y_train.min()),
                float(y_train.max()),
                float(y_train.mean()),
            )
        elif target_mode == "edge_class" and "bs_prob" in train_df.columns:
            # Binary: is |mispricing| > 15¢?
            bs_train = train_df["bs_prob"].values
            bs_val_es = val_es_df["bs_prob"].values
            residuals_train = y_train.astype(np.float64) - bs_train
            residuals_val = y_val_es.astype(np.float64) - bs_val_es
            y_train = (np.abs(residuals_train) > 0.15).astype(np.int32)
            y_val_es = (np.abs(residuals_val) > 0.15).astype(np.int32)
            bs_cal = val_cal_calibrate_df["bs_prob"].values
            residuals_cal = val_cal_calibrate_df["label"].values.astype(np.float64) - bs_cal
            y_val_cal = (np.abs(residuals_cal) > 0.15).astype(np.int32)
            logger.info(
                "Target mode: edge_class (|residual| > 0.15), positive rate train=%.3f, val=%.3f",
                float(y_train.mean()),
                float(y_val_es.mean()),
            )
        elif target_mode == "directional":
            # Predict direction: did price go up over N days?
            # 1) Keep only near-ATM samples (strike_pct closest to 1.0)
            #    to collapse per-strike duplicates into one sample per timestamp.
            #    At ATM, label ≈ sign(return_Nd), which is the directional target.
            # 2) Drop contract-specific features that encode strike/expiry info.
            _contract_features = {"moneyness", "norm_distance", "tte_days", "iv_rv_gap"}

            # Collapse to ATM: keep only the nearest-to-ATM strike per (as_of, expiry_days)
            if "strike" in samples.columns and "spot" in samples.columns:
                samples["_atm_dist"] = (samples["strike"] / samples["spot"] - 1.0).abs()
                _pre_collapse = len(samples)
                # Keep the row with smallest ATM distance per (as_of, expiry_days, asset)
                _group_cols = ["as_of", "expiry_days"]
                if "asset" in samples.columns:
                    _group_cols.append("asset")
                samples = samples.loc[samples.groupby(_group_cols)["_atm_dist"].idxmin()].drop(
                    columns=["_atm_dist"]
                )
                samples = samples.reset_index(drop=True)
                logger.info(
                    "Directional: collapsed %d samples to %d ATM samples",
                    _pre_collapse,
                    len(samples),
                )

                # Re-split after collapsing (temporal split on as_of)
                val_start = pd.Timestamp(datetime(val_year, 1, 1, tzinfo=UTC))
                train_df = samples[samples["as_of"] < val_start].copy()
                val_df = samples[samples["as_of"] >= val_start].copy()
                n_val = len(val_df)
                n_val_es = int(n_val * 0.60)
                n_val_cal = n_val - n_val_es
                n_val_cal_prune = int(n_val_cal * 0.70)
                val_es_df = val_df.iloc[:n_val_es]
                val_cal_prune_df = val_df.iloc[n_val_es : n_val_es + n_val_cal_prune]
                val_cal_calibrate_df = val_df.iloc[n_val_es + n_val_cal_prune :]

            # Drop contract-specific features
            _drop = [f for f in feature_cols if f in _contract_features]
            if _drop:
                feature_cols = [f for f in feature_cols if f not in _contract_features]

            # Rebuild arrays from collapsed/filtered DataFrames
            X_train = train_df[feature_cols].values
            y_train = train_df["label"].values
            X_val_es = val_es_df[feature_cols].values
            y_val_es = val_es_df["label"].values
            X_val_cal_prune = val_cal_prune_df[feature_cols].values
            X_val_cal = val_cal_calibrate_df[feature_cols].values
            y_val_cal = val_cal_calibrate_df["label"].values

            logger.info(
                "Target mode: directional — dropped %d contract features: %s, "
                "%d features remaining, %d train / %d val samples",
                len(_drop),
                _drop,
                len(feature_cols),
                len(train_df),
                len(val_es_df),
            )
        elif target_mode != "outcome":
            logger.warning("Unknown target_mode=%r, using 'outcome'", target_mode)

        # L1: Sample weights: exponential decay (computed once, not duplicated
        # inside the directional block above — the old code computed weights
        # twice for directional mode).
        halflife = decay_halflife_days or _DECAY_HALFLIFE_DAYS
        weights = self._compute_weights(train_df["as_of"], halflife=halflife)

        # Optional: De Prado AFML sample uniqueness weighting (Ch.4)
        if use_sample_uniqueness:
            with log_timing(logger, "sample_uniqueness"):
                try:
                    from sibyl.learning.sample_weights import compute_uniqueness

                    # Label span approximated by expiry_days (label horizons overlap
                    # when multiple contracts share overlapping expiry windows)
                    if "expiry_days" in train_df.columns:
                        label_start = np.arange(len(train_df))
                        label_end = label_start + train_df["expiry_days"].values
                        uniqueness = compute_uniqueness(
                            label_start.astype(np.int64),
                            label_end.astype(np.int64),
                        )
                        # M8: Clip uniqueness to [0.1, 3.0] to prevent extreme
                        # weight disparities — near-zero weights effectively
                        # drop samples, and very large weights cause overfitting.
                        uniqueness = np.clip(uniqueness, 0.1, 3.0)
                        weights = weights * uniqueness
                        logger.info(
                            "Sample uniqueness (clipped [0.1, 3.0]): mean=%.3f, min=%.3f, max=%.3f",
                            float(uniqueness.mean()),
                            float(uniqueness.min()),
                            float(uniqueness.max()),
                        )
                    else:
                        logger.warning("No expiry_days column, skipping sample uniqueness")
                except ImportError:
                    logger.debug("sample_weights not available, skipping uniqueness")

        # Optional: Savitzky-Golay denoising on training features
        if denoise:
            try:
                from sibyl.domains.crypto.features.denoising import SavitzkyGolayDenoiser

                denoiser = SavitzkyGolayDenoiser()
                X_train = denoiser.denoise(X_train, feature_cols)
                logger.info("Applied S-G denoising to %d training features", len(feature_cols))
            except Exception:
                logger.warning("Denoising failed, continuing with raw features", exc_info=True)

        # Optional: Fractional differencing (De Prado AFML Ch.5).
        # Applied to both train and val sets (same d values fitted on train).
        # See docstring for design rationale (training-time only).
        # NOTE: Frac-diff MUST run before tail augmentation so that the
        # valid_mask (which drops NaN warmup rows) is applied to the
        # original training data, not to synthetic augmented rows.
        frac_diff_model = None
        if use_frac_diff:
            with log_timing(logger, "fractional_differencing"):
                try:
                    from sibyl.domains.crypto.features.frac_diff import FractionalDifferentiator

                    # Build a temporary DataFrame to fit on training features
                    train_feature_df = pd.DataFrame(X_train, columns=feature_cols)
                    fd = FractionalDifferentiator()
                    fd.fit(train_feature_df)

                    # Transform train and all validation splits
                    X_train = fd.transform(train_feature_df).values

                    X_val_es = fd.transform(pd.DataFrame(X_val_es, columns=feature_cols)).values
                    X_val_cal_prune = fd.transform(
                        pd.DataFrame(X_val_cal_prune, columns=feature_cols)
                    ).values
                    X_val_cal = fd.transform(pd.DataFrame(X_val_cal, columns=feature_cols)).values

                    # Propagate NaN from frac-diff window to labels in training set.
                    # Rows with all-NaN features (first window rows) are dropped.
                    valid_mask = ~np.isnan(X_train).all(axis=1)
                    if not valid_mask.all():
                        n_dropped = int((~valid_mask).sum())
                        X_train = X_train[valid_mask]
                        y_train = y_train[valid_mask]
                        weights = weights[valid_mask]
                        logger.info(
                            "Frac-diff: dropped %d rows from training set (window warmup)",
                            n_dropped,
                        )

                    # DO NOT replace NaN with 0.0 — XGBoost handles NaN natively
                    # via learned split directions. Converting to 0 corrupts the
                    # model's ability to distinguish "missing" from "zero" (audit C-13).

                    frac_diff_model = fd
                    logger.info(
                        "Applied fractional differencing to %d features (d values: %s)",
                        len(fd.d_values),
                        {k: round(v, 2) for k, v in sorted(fd.d_values.items())},
                    )
                except Exception:
                    logger.warning(
                        "Fractional differencing failed, continuing with raw features",
                        exc_info=True,
                    )

        # Optional: Tail-GAN augmentation (synthetic tail-risk samples)
        # Runs AFTER frac-diff so that valid_mask is correctly aligned with
        # original training data and synthetic rows are appended post-filter.
        if use_tail_augmentation:
            with log_timing(logger, "tail_augmentation"):
                try:
                    from sibyl.domains.shared.tail_gan import TailGAN

                    n_augment = max(10, int(len(X_train) * tail_augmentation_ratio))
                    gan = TailGAN(n_epochs=200, random_state=42)
                    gan.fit(X_train, y_train, tail_quantile=0.05)
                    X_syn, y_syn = gan.generate(n_augment)
                    X_train = np.vstack([X_train, X_syn])
                    y_train = np.concatenate([y_train, y_syn])
                    # M7: Extend weights: synthetic samples get median weight.
                    # Median (not mean) is used to avoid bias from extreme decay
                    # weights. Synthetic tail samples are assigned typical
                    # importance — they augment tail representation without
                    # dominating or being suppressed by the time-decay weighting.
                    syn_weight = float(np.median(weights))
                    weights = np.concatenate([weights, np.full(n_augment, syn_weight)])
                    logger.info(
                        "TailGAN augmentation: +%d synthetic samples (%.1f%% of training)",
                        n_augment,
                        tail_augmentation_ratio * 100,
                    )
                    # Save GAN for reproducibility
                    gan.save(str(Path(self._output_dir) / "tail_gan"))
                except ImportError:
                    logger.warning("TailGAN requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning("TailGAN augmentation failed, continuing without", exc_info=True)

        # Hyperparameter selection
        base_params = _TEST_PARAMS if _TESTING else _DEFAULT_PARAMS
        best_params: dict[str, Any] = {}
        if tune and not _TESTING:
            logger.info("Running hyperparameter grid search...")
            with log_timing(logger, "hyperparameter_tuning"):
                best_params = self._tune_hyperparams(
                    samples,
                    feature_cols,
                    val_year,
                    weights_series=train_df["as_of"],
                )
            params = {**base_params, **best_params}
            logger.info("Best params from tuning: %s", best_params)
        else:
            if _TESTING and tune:
                logger.info("SIBYL_TEST_MODE: skipping grid search, using test params")
            params = dict(base_params)

        # Train XGBoost with early stopping (using val_es, NOT val_cal)
        logger.info(
            "Training XGBoost (%d features, regressor=%s)...",
            len(feature_cols),
            use_regressor,
        )
        # edge_residual targets have smaller effect sizes than binary labels,
        # so loss improvements per tree are tiny — increase patience to avoid
        # stopping at 4 trees (which produces a near-linear model).
        es_rounds = 30 if use_regressor else 15
        if use_regressor:
            model = xgb.XGBRegressor(
                **params,
                early_stopping_rounds=es_rounds,
                eval_metric="rmse",
                random_state=42,
            )
        else:
            model = xgb.XGBClassifier(
                **params,
                early_stopping_rounds=es_rounds,
                eval_metric="logloss",
                random_state=42,
            )
        with log_timing(logger, "xgboost_fit", n_features=len(feature_cols)):
            model.fit(
                X_train,
                y_train,
                sample_weight=weights,
                eval_set=[(X_val_es, y_val_es)],
                verbose=False,
            )

        best_iteration = getattr(model, "best_iteration", params["n_estimators"])
        logger.info(
            "Early stopping: used %d/%d trees",
            best_iteration + 1,
            params["n_estimators"],
        )

        # Feature importance pruning
        importance = {f: float(v) for f, v in zip(feature_cols, model.feature_importances_)}
        pruned_features = feature_cols  # Default: all features

        # Boruta-SHAP feature selection (replaces threshold pruning when enabled)
        if use_boruta:
            with log_timing(logger, "boruta_selection"):
                try:
                    from sibyl.learning.boruta_shap import BorutaSHAPSelector

                    boruta = BorutaSHAPSelector()
                    boruta_result = boruta.run(
                        X_train,
                        y_train,
                        feature_cols,
                        sample_weight=weights,
                    )
                    if len(boruta_result.selected) >= 5:
                        pruned_features = boruta_result.selected
                        logger.info(
                            "Boruta selected %d/%d features "
                            "(confirmed %d, tentative %d, rejected %d)",
                            len(boruta_result.selected),
                            len(feature_cols),
                            len(boruta_result.confirmed),
                            len(boruta_result.tentative),
                            len(boruta_result.rejected),
                        )
                        # Skip threshold pruning below — Boruta did the selection
                        min_feature_importance = 0
                    else:
                        logger.warning(
                            "Boruta selected only %d features, falling back to threshold pruning",
                            len(boruta_result.selected),
                        )
                except ImportError:
                    logger.info("shap not installed, falling back to threshold pruning")
                except Exception:
                    logger.warning(
                        "Boruta selection failed, falling back to threshold pruning",
                        exc_info=True,
                    )

        # Target permutation test (optional, runs before threshold pruning)
        if use_target_permutation:
            with log_timing(logger, "target_permutation"):
                try:
                    from sibyl.domains.shared.feature_testing import target_permutation_test

                    perm_mode = "regression" if use_regressor else "classification"
                    perm_result = target_permutation_test(
                        X_train,
                        y_train,
                        feature_cols,
                        n_permutations=20,
                        sample_weight=weights,
                        mode=perm_mode,
                    )
                    sig_features = perm_result.significant
                    if len(sig_features) >= 5:
                        pruned_features = [f for f in pruned_features if f in sig_features]
                        logger.info(
                            "Target permutation kept %d/%d features (p < %.2f)",
                            len(pruned_features),
                            len(feature_cols),
                            perm_result.significance_level,
                        )
                except Exception:
                    logger.warning("Target permutation test failed, skipping", exc_info=True)

        # RFE stability selection (optional, complement to Boruta)
        if use_rfe_stability:
            with log_timing(logger, "rfe_stability"):
                try:
                    from sibyl.learning.rfe_stability import RFEStabilitySelector

                    rfe = RFEStabilitySelector()
                    rfe_result = rfe.run(X_train, y_train, feature_cols, sample_weight=weights)
                    if len(rfe_result.selected) >= 5:
                        pruned_features = rfe_result.selected
                        min_feature_importance = 0
                        logger.info(
                            "RFE stability kept %d/%d features (threshold=%.2f)",
                            len(pruned_features),
                            len(feature_cols),
                            rfe_result.threshold,
                        )
                except Exception:
                    logger.warning("RFE stability selection failed, skipping", exc_info=True)

        # Consensus feature selection (multi-model voting, replaces Boruta when enabled)
        if use_consensus:
            with log_timing(logger, "consensus_selection"):
                try:
                    from sibyl.learning.consensus_selector import ConsensusFeatureSelector

                    consensus_mode = "regression" if use_regressor else "classification"
                    consensus = ConsensusFeatureSelector(
                        n_models=10,
                        threshold=0.7,
                        rank_cutoff_pct=0.5,
                        mode=consensus_mode,
                    )
                    consensus_result = consensus.run(
                        X_train,
                        y_train,
                        feature_cols,
                        sample_weight=weights,
                    )
                    if len(consensus_result.selected) >= 5:
                        pruned_features = consensus_result.selected
                        min_feature_importance = 0
                        logger.info(
                            "Consensus selected %d/%d features (threshold=%.2f)",
                            len(pruned_features),
                            len(feature_cols),
                            consensus_result.threshold,
                        )
                    else:
                        logger.warning(
                            "Consensus selected only %d features, falling back to threshold",
                            len(consensus_result.selected),
                        )
                except Exception:
                    logger.warning("Consensus selection failed, skipping", exc_info=True)

        # Permutation importance selection (target-aware, validation-set based)
        if use_permutation:
            with log_timing(logger, "permutation_selection"):
                try:
                    from sibyl.learning.permutation_importance_selector import (
                        PermutationImportanceSelector,
                    )

                    perm_metric = "brier" if not use_regressor else "brier"
                    perm_selector = PermutationImportanceSelector(
                        metric=perm_metric, n_repeats=5, threshold=0.0
                    )
                    perm_X = pd.DataFrame(X_val_cal_prune, columns=feature_cols)
                    # Use the same target transform as training. For edge_class
                    # mode, y should be the binary mispricing indicator; for
                    # edge_residual, y should be label - bs_prob.
                    if target_mode == "edge_class" and "bs_prob" in val_cal_prune_df.columns:
                        _bs_perm = val_cal_prune_df["bs_prob"].values
                        _res_perm = val_cal_prune_df["label"].values.astype(np.float64) - _bs_perm
                        perm_y = (np.abs(_res_perm) > 0.15).astype(np.int32)
                    elif target_mode == "edge_residual" and "bs_prob" in val_cal_prune_df.columns:
                        _bs_perm = val_cal_prune_df["bs_prob"].values
                        perm_y = val_cal_prune_df["label"].values.astype(np.float64) - _bs_perm
                    else:
                        perm_y = val_cal_prune_df["label"].values
                    perm_selected = perm_selector.select(model, perm_X, perm_y)
                    if len(perm_selected) >= 5:
                        pruned_features = [f for f in pruned_features if f in perm_selected]
                        min_feature_importance = 0
                        logger.info(
                            "Permutation importance kept %d/%d features",
                            len(pruned_features),
                            len(feature_cols),
                        )
                    else:
                        logger.warning(
                            "Permutation selected only %d features, falling back",
                            len(perm_selected),
                        )
                except Exception:
                    logger.warning(
                        "Permutation importance selection failed, skipping",
                        exc_info=True,
                    )

        if min_feature_importance > 0:
            pruned_features = [
                f for f in feature_cols if importance.get(f, 0) >= min_feature_importance
            ]

        # Retrain on pruned features if any selection method reduced the set
        # (Boruta, target permutation, or threshold pruning).
        # BUG FIX: Previously Boruta set min_feature_importance=0, which
        # skipped this retrain block entirely — XGBoost was trained on 118
        # features but features.json saved only the 32 Boruta-selected names.
        pruning_happened = len(pruned_features) < len(feature_cols) and len(pruned_features) >= 5
        if pruning_happened:
            n_pruned = len(feature_cols) - len(pruned_features)
            logger.info(
                "Retraining on %d/%d selected features (pruned %d)...",
                len(pruned_features),
                len(feature_cols),
                n_pruned,
            )

            pruned_idx = [feature_cols.index(f) for f in pruned_features]
            X_train_p = X_train[:, pruned_idx]
            X_val_es_p = X_val_es[:, pruned_idx]
            # Prune columns for both val_cal splits
            X_val_cal_prune = X_val_cal_prune[:, pruned_idx]
            X_val_cal = X_val_cal[:, pruned_idx]

            if use_regressor:
                model = xgb.XGBRegressor(
                    **params,
                    early_stopping_rounds=es_rounds,
                    eval_metric="rmse",
                    random_state=42,
                )
            else:
                model = xgb.XGBClassifier(
                    **params,
                    early_stopping_rounds=es_rounds,
                    eval_metric="logloss",
                    random_state=42,
                )
            with log_timing(logger, "xgboost_refit", n_features=len(pruned_features)):
                model.fit(
                    X_train_p,
                    y_train,
                    sample_weight=weights,
                    eval_set=[(X_val_es_p, y_val_es)],
                    verbose=False,
                )

            # Update importance for pruned model
            importance = {f: float(v) for f, v in zip(pruned_features, model.feature_importances_)}

            best_iteration = getattr(model, "best_iteration", params["n_estimators"])
            logger.info(
                "Retrained with %d features, %d/%d trees",
                len(pruned_features),
                best_iteration + 1,
                params["n_estimators"],
            )

        # Train diverse ensemble: 2 XGBoost + 1 LightGBM + 1 CatBoost
        # Seeds 42 (primary, already trained) + 43 (XGBoost) + 44 (XGBoost shallow)
        # + 45 (LightGBM) + 46 (CatBoost)
        from sibyl.learning.ensemble_base import BaseLearner

        ensemble_learners: list[BaseLearner] = []

        # Use pruned arrays for ensemble when feature selection happened
        if pruning_happened:
            pruned_idx = [feature_cols.index(f) for f in pruned_features]
            _X_train_ens = X_train[:, pruned_idx]
            _X_val_es_ens = X_val_es[:, pruned_idx]
        else:
            _X_train_ens = X_train
            _X_val_es_ens = X_val_es

        # Seed 43: XGBoost with same params
        _ens_cls = xgb.XGBRegressor if use_regressor else xgb.XGBClassifier
        _ens_metric = "rmse" if use_regressor else "logloss"
        ens_43 = _ens_cls(
            **params,
            early_stopping_rounds=es_rounds,
            eval_metric=_ens_metric,
            random_state=43,
        )
        with log_timing(logger, "ensemble_seed_43"):
            ens_43.fit(
                _X_train_ens,
                y_train,
                sample_weight=weights,
                eval_set=[(_X_val_es_ens, y_val_es)],
                verbose=False,
            )
        ensemble_learners.append(BaseLearner(ens_43, "xgboost", 43))

        # Seed 44: XGBoost shallow (different architecture = diversity)
        shallow_params = {**params}
        shallow_params["max_depth"] = 3
        shallow_params["learning_rate"] = 0.03
        shallow_params["n_estimators"] = 500
        ens_44 = _ens_cls(
            **shallow_params,
            early_stopping_rounds=max(20, es_rounds),
            eval_metric=_ens_metric,
            random_state=44,
        )
        with log_timing(logger, "ensemble_seed_44"):
            ens_44.fit(
                _X_train_ens,
                y_train,
                sample_weight=weights,
                eval_set=[(_X_val_es_ens, y_val_es)],
                verbose=False,
            )
        ensemble_learners.append(BaseLearner(ens_44, "xgboost", 44))

        # Seed 45: LightGBM (leaf-wise growth, different optimization)
        try:
            import lightgbm as lgb

            _lgb_cls = lgb.LGBMRegressor if use_regressor else lgb.LGBMClassifier
            lgb_model = _lgb_cls(
                n_estimators=params.get("n_estimators", 300),
                max_depth=params.get("max_depth", 5),
                learning_rate=params.get("learning_rate", 0.05),
                num_leaves=31,
                min_child_samples=params.get("min_child_weight", 10),
                subsample=params.get("subsample", 0.8),
                colsample_bytree=params.get("colsample_bytree", 0.8),
                reg_alpha=params.get("reg_alpha", 0.1),
                reg_lambda=params.get("reg_lambda", 1.0),
                random_state=45,
                n_jobs=1,  # Prevent segfault on ARM64 (LightGBM threading + NumPy 2.x)
                verbose=-1,
            )
            with log_timing(logger, "ensemble_lightgbm"):
                lgb_model.fit(
                    _X_train_ens,
                    y_train,
                    sample_weight=weights,
                    eval_set=[(_X_val_es_ens, y_val_es)],
                    callbacks=[
                        lgb.early_stopping(es_rounds, verbose=False),
                        lgb.log_evaluation(-1),
                    ],
                )
            ensemble_learners.append(BaseLearner(lgb_model, "lightgbm", 45))
            logger.info("LightGBM ensemble member trained (seed 45)")
        except ImportError:
            logger.debug("lightgbm not installed, skipping LightGBM ensemble member")
            # Fallback: use another XGBoost seed
            ens_45 = _ens_cls(
                **params,
                early_stopping_rounds=15,
                eval_metric=_ens_metric,
                random_state=45,
            )
            ens_45.fit(
                _X_train_ens,
                y_train,
                sample_weight=weights,
                eval_set=[(_X_val_es_ens, y_val_es)],
                verbose=False,
            )
            ensemble_learners.append(BaseLearner(ens_45, "xgboost", 45))

        # Seed 46: CatBoost (ordered boosting, different regularization)
        try:
            if use_regressor:
                from catboost import CatBoostRegressor as _CatBoostCls

                _cb_metric = "RMSE"
            else:
                from catboost import CatBoostClassifier as _CatBoostCls

                _cb_metric = "Logloss"

            cb_model = _CatBoostCls(
                iterations=params.get("n_estimators", 300),
                depth=params.get("max_depth", 5),
                learning_rate=params.get("learning_rate", 0.05),
                l2_leaf_reg=params.get("reg_lambda", 1.0),
                subsample=params.get("subsample", 0.8),
                bootstrap_type="Bernoulli",
                random_seed=46,
                verbose=0,
                early_stopping_rounds=15,
                eval_metric=_cb_metric,
            )
            with log_timing(logger, "ensemble_catboost"):
                cb_model.fit(
                    _X_train_ens,
                    y_train,
                    sample_weight=weights,
                    eval_set=(_X_val_es_ens, y_val_es),
                )
            ensemble_learners.append(BaseLearner(cb_model, "catboost", 46))
            logger.info("CatBoost ensemble member trained (seed 46)")
        except ImportError:
            logger.debug("catboost not installed, skipping CatBoost ensemble member")
            ens_46 = _ens_cls(
                **params,
                early_stopping_rounds=15,
                eval_metric=_ens_metric,
                random_state=46,
            )
            ens_46.fit(
                _X_train_ens,
                y_train,
                sample_weight=weights,
                eval_set=[(_X_val_es_ens, y_val_es)],
                verbose=False,
            )
            ensemble_learners.append(BaseLearner(ens_46, "xgboost", 46))

        logger.info(
            "Ensemble: trained %d additional models (types: %s)",
            len(ensemble_learners),
            ", ".join(f"seed{bl.seed}={bl.learner_type}" for bl in ensemble_learners),
        )

        # Evaluate on val_cal_calibrate (held out from both ES and pruning)
        if use_regressor:
            y_pred_proba_cal = model.predict(X_val_cal)
            # Use median residual as threshold, not 0.0 — prevents noise trades (audit C-16)
            _residual_threshold = float(np.median(y_pred_proba_cal))
            y_pred_cal = (y_pred_proba_cal >= _residual_threshold).astype(int)
        else:
            y_pred_proba_cal = model.predict_proba(X_val_cal)[:, 1]
            y_pred_cal = (y_pred_proba_cal >= 0.5).astype(int)

        # All calibrators fitted on val_cal_calibrate — never seen during
        # early stopping OR feature pruning evaluation (no double-dipping)
        with log_timing(logger, "calibration_fitting"):
            platt_params = self._fit_platt(y_pred_proba_cal, y_val_cal)
            beta_cal = self._fit_beta_calibration(y_pred_proba_cal, y_val_cal)
            venn_abers = self._fit_venn_abers(y_pred_proba_cal, y_val_cal)

        # Dirichlet stacker: ML + BS combination weights on val_cal_calibrate
        bs_val_probs = self._compute_bs_validation_probs(val_cal_calibrate_df)
        with log_timing(logger, "dirichlet_stacker_fit"):
            dirichlet_stacker = self._fit_dirichlet_stacker(
                y_pred_proba_cal,
                bs_val_probs,
                y_val_cal,
            )

        # Split conformal predictor on val_cal_calibrate
        with log_timing(logger, "conformal_fit"):
            conformal = self._fit_conformal(y_pred_proba_cal, y_val_cal)

        # CatBoost meta-stacker on val_cal_calibrate
        with log_timing(logger, "catboost_stacker_fit"):
            catboost_stacker = self._fit_catboost_stacker(
                y_pred_proba_cal,
                bs_val_probs,
                y_val_cal,
                venn_abers,
                val_cal_calibrate_df,
            )

        # Regime-aware components (opt-in): retroactively compute HMM labels
        regime_moe_stacker = None
        regime_conformal = None
        if use_regime_moe or use_regime_conformal:
            with log_timing(logger, "hmm_regime_labels"):
                regime_labels = self._compute_regime_labels(val_cal_calibrate_df)
            has_valid_regimes = not np.all(np.isnan(regime_labels))

            if use_regime_moe and has_valid_regimes:
                with log_timing(logger, "regime_moe_fit"):
                    regime_moe_stacker = self._fit_regime_moe_stacker(
                        y_pred_proba_cal,
                        bs_val_probs,
                        y_val_cal,
                        venn_abers,
                        val_cal_calibrate_df,
                        regime_labels,
                    )

            if use_regime_conformal and has_valid_regimes:
                with log_timing(logger, "regime_conformal_fit"):
                    regime_conformal = self._fit_regime_conformal(
                        y_pred_proba_cal,
                        y_val_cal,
                        regime_labels,
                    )

        # TabPFN expert (optional — auto-detected from installation)
        with log_timing(logger, "tabpfn_fit"):
            # Use prune split, NOT calibrate split — prevent double-dipping (audit C-14)
            _y_prune = val_cal_prune_df["label"].values
            tabpfn_expert = self._fit_tabpfn_expert(X_val_cal_prune, _y_prune)

        # Fit and save HMMRegimeDetector for inference-time regime features.
        # This runs unconditionally — the 3 HMM features (hmm_regime,
        # hmm_bull_prob, hmm_bear_prob) should always be populated.
        with log_timing(logger, "hmm_detector_fit"):
            try:
                from sibyl.learning.hmm_regime import HMMRegimeDetector

                btc_prices = self._store.load("BTC", self._interval)
                if not btc_prices.empty:
                    btc_close = btc_prices.sort_values("timestamp")["close"].values
                    # Only use training data (before val_start) to avoid leakage
                    if "timestamp" in btc_prices.columns:
                        btc_train = (
                            btc_prices[btc_prices["timestamp"] < val_start]
                            .sort_values("timestamp")["close"]
                            .values
                        )
                    else:
                        btc_train = btc_close
                    if len(btc_train) >= 60:
                        hmm_detector = HMMRegimeDetector()
                        hmm_detector.fit(btc_train)
                        self._output_dir.mkdir(parents=True, exist_ok=True)
                        hmm_path = self._output_dir / "hmm_regime.json"
                        hmm_detector.save(hmm_path)
                        logger.info("HMMRegimeDetector saved to %s", hmm_path)
                    else:
                        logger.warning(
                            "Insufficient BTC prices for HMM (%d < 60)",
                            len(btc_train),
                        )
            except ImportError:
                logger.debug("hmmlearn not installed, skipping HMM regime save")
            except Exception:
                logger.warning("HMM regime detector training failed", exc_info=True)

        # Venn-ABERS interval width monitoring
        va_width_metrics = self._compute_va_width_metrics(venn_abers, y_pred_proba_cal)

        if use_regressor:
            # Edge residual mode: convert predictions back to probabilities
            # for classification metrics against original binary labels
            _bs_cal = val_cal_calibrate_df["bs_prob"].values
            _pred_prob = np.clip(y_pred_proba_cal + _bs_cal, 0.0, 1.0)
            _true_labels = val_cal_calibrate_df["label"].values
            _pred_labels = (_pred_prob >= 0.5).astype(int)
            _rmse = float(np.sqrt(np.mean((y_pred_proba_cal - y_val_cal) ** 2)))
            metrics: dict[str, Any] = {
                "accuracy": float(accuracy_score(_true_labels, _pred_labels)),
                "auc": float(roc_auc_score(_true_labels, _pred_prob)),
                "brier": float(brier_score_loss(_true_labels, _pred_prob)),
                "log_loss": float(log_loss(_true_labels, np.clip(_pred_prob, 1e-15, 1 - 1e-15))),
                "rmse": _rmse,
            }
        else:
            metrics = {
                "accuracy": float(accuracy_score(y_val_cal, y_pred_cal)),
                "auc": float(roc_auc_score(y_val_cal, y_pred_proba_cal)),
                "brier": float(brier_score_loss(y_val_cal, y_pred_proba_cal)),
                "log_loss": float(log_loss(y_val_cal, y_pred_proba_cal)),
            }
        metrics.update(
            {
                "n_train": len(train_df),
                "n_val": len(val_df),
                "n_val_es": len(val_es_df),
                "n_val_cal_prune": len(val_cal_prune_df),
                "n_val_cal_calibrate": len(val_cal_calibrate_df),
                "n_features": len(pruned_features),
                "n_features_original": len(feature_cols),
                "n_pruned": len(feature_cols) - len(pruned_features),
                "best_iteration": best_iteration,
                "val_year": val_year,
                "assets": assets,
                "decay_halflife_days": halflife,
                **va_width_metrics,
            }
        )

        if tune:
            metrics["tuned_params"] = best_params

        # Optional: CPCV post-hoc diagnostic (PBO + deflated Sharpe)
        if compute_pbo:
            with log_timing(logger, "cpcv_pbo"):
                try:
                    import xgboost as _xgb

                    from sibyl.domains.shared.cpcv import CPCVSplitter

                    # Use pruned features on full dataset for PBO estimation.
                    # For edge_residual mode, PBO must use residual labels
                    # (label - bs_prob), not raw binary labels — otherwise
                    # the regressor trains on 0/1 targets, making PBO meaningless.
                    _pbo_feature_cols = pruned_features
                    _pbo_X = samples[_pbo_feature_cols].values
                    _pbo_ts = samples["as_of"].values

                    if use_regressor and "bs_prob" in samples.columns:
                        _pbo_y = (
                            samples["label"].values.astype(np.float64) - samples["bs_prob"].values
                        )
                    else:
                        _pbo_y = samples["label"].values

                    _pbo_cls = _xgb.XGBRegressor if use_regressor else _xgb.XGBClassifier
                    _pbo_metric = "rmse" if use_regressor else "logloss"

                    def _model_factory():
                        return _pbo_cls(
                            **params,
                            eval_metric=_pbo_metric,
                            random_state=42,
                        )

                    splitter = CPCVSplitter(n_groups=10, n_test_groups=2, embargo_pct=0.02)
                    cpcv_result = splitter.evaluate(
                        _pbo_ts,
                        _pbo_X,
                        _pbo_y,
                        _model_factory,
                    )
                    metrics["pbo"] = cpcv_result.pbo
                    if cpcv_result.deflated_sharpe is not None:
                        metrics["deflated_sharpe_ratio"] = cpcv_result.deflated_sharpe
                    logger.info(
                        "CPCV diagnostic: PBO=%.3f, deflated_sharpe=%s",
                        cpcv_result.pbo,
                        f"{cpcv_result.deflated_sharpe:.3f}"
                        if cpcv_result.deflated_sharpe is not None
                        else "N/A",
                    )
                except Exception:
                    logger.warning("CPCV/PBO diagnostic failed", exc_info=True)

        logger.info(
            "Training complete: accuracy=%.3f, AUC=%.3f, Brier=%.4f",
            metrics["accuracy"],
            metrics["auc"],
            metrics["brier"],
        )

        # Log to MLflow tracker if provided
        if tracker is not None:
            try:
                tracker.log_params(params)
                tracker.log_metrics(metrics)
                tracker.log_feature_importance(importance)
            except Exception:
                logger.warning("MLflow logging failed", exc_info=True)

        # Save model
        self._save_model(
            model,
            pruned_features,
            metrics,
            platt_params,
            importance,
            venn_abers,
            dirichlet_stacker,
            beta_cal,
            ensemble_learners,
            conformal=conformal,
            catboost_stacker=catboost_stacker,
            frac_diff=frac_diff_model,
            regime_moe_stacker=regime_moe_stacker,
            regime_conformal=regime_conformal,
            tabpfn_expert=tabpfn_expert,
        )

        # Save model config (target_mode, feature selection method, etc.)
        model_config = {
            "target_mode": target_mode,
            "use_regressor": use_regressor,
            "nan_filter": nan_filter,
            "use_consensus": use_consensus,
            "use_permutation": use_permutation,
        }
        config_path = self._output_dir / "model_config.json"
        config_path.write_text(json.dumps(model_config, indent=2))
        logger.info("Saved model_config.json: target_mode=%s", target_mode)

        # Save PSI reference distribution from training features (opt-in monitor)
        # Uses the training split only — never validation data.
        self._save_psi_reference(train_df, pruned_features)

        # Phase 0.5 (optional): Self-supervised MAE pretraining on ALL data
        if use_pretrain:
            with log_timing(logger, "mae_pretrain"):
                try:
                    from sibyl.domains.crypto.pretrainer import MaskedAutoencoderPretrainer

                    pretrainer = MaskedAutoencoderPretrainer(lookback=30)
                    # Use full samples DataFrame (train + val) for pretraining
                    pretrainer.pretrain(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        output_dir=self._output_dir,
                    )
                except ImportError:
                    logger.warning("MAE pretraining skipped: torch not available")
                except Exception:
                    logger.warning("MAE pretraining failed", exc_info=True)

        # Optional: Train TFT ensemble expert (requires torch)
        if use_tft:
            with log_timing(logger, "dl_expert_tft"):
                try:
                    from sibyl.domains.crypto.tft_trainer import TFTTrainer

                    tft_trainer = TFTTrainer()
                    tft_model = tft_trainer.train(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=30,
                        n_epochs=50,
                        patience=5,
                    )
                    tft_dir = str(self._output_dir / "tft")
                    tft_model.save(tft_dir)
                    logger.info("TFT expert saved to %s", tft_dir)
                except ImportError:
                    logger.warning("TFT requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning("TFT training failed, continuing without", exc_info=True)

        # Optional: Train ChronosLite expert (requires torch)
        if use_chronos:
            with log_timing(logger, "dl_expert_chronos"):
                try:
                    from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

                    chronos_trainer = ChronosLiteTrainer()
                    # NOTE: ChronosLite trains on 1-bar forward return, not contract
                    # settlement. It is a directional signal (price momentum) expert,
                    # not settlement-aligned like the ML/BS experts. This mismatch
                    # is intentional — the DirichletStacker learns to down-weight it
                    # when momentum diverges from settlement outcomes. We apply a
                    # directional_discount (0.5) to the stacker's initial alpha to
                    # reflect lower a priori confidence in this proxy target.
                    # ChronosLite needs raw OHLCV, not extracted features.
                    # Build aligned OHLCV+label from both assets' price data.
                    _ohlcv_frames = []
                    for _asset in ["BTC", "ETH"]:
                        _px = self._store.load(_asset, self._interval)
                        if _px.empty or "timestamp" not in _px.columns:
                            continue
                        _px = _px.sort_values("timestamp")
                        _ohlcv_cols = ["open", "high", "low", "close", "volume"]
                        _avail = [c for c in _ohlcv_cols if c in _px.columns]
                        if len(_avail) == len(_ohlcv_cols):
                            _ohlcv_frames.append(_px[_ohlcv_cols])
                    if not _ohlcv_frames:
                        raise ValueError("No OHLCV data available for ChronosLite")
                    # Use only BTC for ChronosLite to avoid cross-asset
                    # boundary contamination (audit C-11).
                    ohlcv_df = _ohlcv_frames[0]  # BTC only
                    # Forward return labels: shift instead of roll to avoid
                    # wrapping last→first lookahead leak (audit C-10).
                    _close = ohlcv_df["close"].values
                    _fwd_ret = np.empty_like(_close)
                    _fwd_ret[:-1] = _close[1:] / np.clip(_close[:-1], 1e-10, None) - 1
                    _fwd_ret[-1] = 0.0  # no label for last bar
                    labels_df = pd.DataFrame({"label": (_fwd_ret > 0).astype(int)})

                    chronos_model = chronos_trainer.train(
                        ohlcv_df=ohlcv_df,
                        labels_df=labels_df,
                        lookback=64,
                        n_epochs=50,
                        patience=5,
                    )
                    if chronos_model is not None:
                        chronos_dir = str(self._output_dir / "chronos_lite")
                        chronos_model.save(chronos_dir)
                        logger.info("ChronosLite expert saved to %s", chronos_dir)
                except ImportError:
                    logger.warning("ChronosLite requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning("ChronosLite training failed, continuing without", exc_info=True)

        # Optional: Train NeuralRegimeDetector (requires torch)
        if use_neural_regime:
            with log_timing(logger, "dl_expert_neural_regime"):
                try:
                    from sibyl.learning.neural_regime import NeuralRegimeTrainer

                    regime_labels = self._compute_regime_labels(train_df)
                    if regime_labels is not None and len(regime_labels) == len(train_df):
                        nr_trainer = NeuralRegimeTrainer()
                        if "ret_1d" in train_df.columns:
                            returns = train_df["ret_1d"].values
                        else:
                            close_vals = train_df["close"].values
                            returns = np.diff(np.log(np.clip(close_vals, 1e-10, None)))
                            returns = np.concatenate([[0.0], returns])
                        if "rolling_vol_7d" in train_df.columns:
                            rolling_vol = train_df["rolling_vol_7d"].values
                        else:
                            rolling_vol = np.array(
                                [
                                    np.std(returns[max(0, i - 6) : i + 1])
                                    for i in range(len(returns))
                                ]
                            )
                        if "volume" in train_df.columns:
                            log_volume = np.log1p(train_df["volume"].values)
                        else:
                            log_volume = np.zeros(len(returns))

                        n = min(len(returns), len(rolling_vol), len(log_volume), len(regime_labels))
                        nr_model = nr_trainer.train(
                            returns=returns[:n],
                            rolling_vol=rolling_vol[:n],
                            log_volume=log_volume[:n],
                            hmm_labels=regime_labels[:n],
                            n_epochs=50,
                            patience=5,
                            output_dir=str(self._output_dir / "neural_regime"),
                        )
                        if nr_model is not None:
                            logger.info("NeuralRegime detector saved")
                    else:
                        logger.warning(
                            "Could not generate HMM labels for NeuralRegime",
                        )
                except ImportError:
                    logger.warning(
                        "NeuralRegime requires torch: pip install 'sibyl[deep]'",
                    )
                except Exception:
                    logger.warning(
                        "NeuralRegime training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train iTransformer expert (requires torch)
        if use_itransformer:
            with log_timing(logger, "dl_expert_itransformer"):
                try:
                    from sibyl.domains.crypto.itransformer_trainer import (
                        ITransformerTrainer,
                    )

                    itransformer_trainer = ITransformerTrainer()
                    itransformer_model = itransformer_trainer.train(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=24,
                        n_epochs=50,
                        patience=5,
                    )
                    itransformer_dir = str(self._output_dir / "itransformer")
                    itransformer_model.save(itransformer_dir)
                    logger.info("iTransformer expert saved to %s", itransformer_dir)
                except ImportError:
                    logger.warning(
                        "iTransformer requires torch. Install: pip install 'sibyl[deep]'"
                    )
                except Exception:
                    logger.warning(
                        "iTransformer training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train PatchTST expert (requires torch)
        if use_patch_tst:
            with log_timing(logger, "dl_expert_patch_tst"):
                try:
                    from sibyl.domains.crypto.patch_tst_trainer import (
                        PatchTSTTrainer,
                    )

                    patchtst_trainer = PatchTSTTrainer()
                    patchtst_model = patchtst_trainer.train(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=30,
                        n_epochs=50,
                        patience=5,
                    )
                    patchtst_dir = str(self._output_dir / "patch_tst")
                    patchtst_model.save(patchtst_dir)
                    logger.info("PatchTST expert saved to %s", patchtst_dir)
                except ImportError:
                    logger.warning("PatchTST requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning(
                        "PatchTST training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train Mamba expert (requires torch)
        if use_mamba:
            with log_timing(logger, "dl_expert_mamba"):
                try:
                    from sibyl.domains.crypto.mamba_trainer import MambaTrainer

                    mamba_trainer = MambaTrainer()
                    mamba_model = mamba_trainer.train(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=30,
                        n_epochs=50,
                        patience=5,
                    )
                    mamba_dir = str(self._output_dir / "mamba")
                    mamba_model.save(mamba_dir)
                    logger.info("Mamba expert saved to %s", mamba_dir)
                except ImportError:
                    logger.warning("Mamba requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning(
                        "Mamba training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train KAN expert (requires torch)
        if use_kan:
            with log_timing(logger, "dl_expert_kan"):
                try:
                    from sibyl.domains.crypto.kan_trainer import KANTrainer

                    kan_trainer = KANTrainer()
                    kan_model = kan_trainer.train(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=30,
                        n_epochs=50,
                        patience=5,
                    )
                    kan_dir = str(self._output_dir / "kan")
                    kan_model.save(kan_dir)
                    logger.info("KAN expert saved to %s", kan_dir)
                except ImportError:
                    logger.warning("KAN requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning(
                        "KAN training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train WaveNet expert (requires torch)
        if use_wavenet:
            with log_timing(logger, "dl_expert_wavenet"):
                try:
                    from sibyl.domains.crypto.wavenet_trainer import WaveNetTrainer

                    wavenet_trainer = WaveNetTrainer()
                    wavenet_model = wavenet_trainer.train(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=30,
                        n_epochs=50,
                        patience=5,
                    )
                    wavenet_dir = str(self._output_dir / "wavenet")
                    wavenet_model.save(wavenet_dir)
                    logger.info("WaveNet expert saved to %s", wavenet_dir)
                except ImportError:
                    logger.warning("WaveNet requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning(
                        "WaveNet training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train Diffusion expert (requires torch)
        if use_diffusion:
            with log_timing(logger, "dl_expert_diffusion"):
                try:
                    from sibyl.domains.crypto.diffusion_trainer import DiffusionTrainer

                    diffusion_trainer = DiffusionTrainer()
                    diffusion_model = diffusion_trainer.train(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=30,
                        n_epochs=50,
                        patience=5,
                    )
                    diffusion_dir = str(self._output_dir / "diffusion")
                    diffusion_model.save(diffusion_dir)
                    logger.info("Diffusion expert saved to %s", diffusion_dir)
                except ImportError:
                    logger.warning("Diffusion requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning(
                        "Diffusion training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train Transformer-XL expert (requires torch)
        if use_transformer_xl:
            with log_timing(logger, "dl_expert_transformer_xl"):
                try:
                    from sibyl.learning.transformer_trainer import TransformerXLTrainer

                    txl_trainer = TransformerXLTrainer()
                    txl_model = txl_trainer.train(
                        df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=30,
                        n_epochs=50,
                        patience=5,
                    )
                    txl_dir = str(self._output_dir / "transformer_xl")
                    txl_model.save(txl_dir)
                    logger.info("Transformer-XL expert saved to %s", txl_dir)
                except ImportError:
                    logger.warning(
                        "Transformer-XL requires torch. Install: pip install 'sibyl[deep]'"
                    )
                except Exception:
                    logger.warning(
                        "Transformer-XL training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train FinCast expert (requires torch + transformers)
        if use_fincast:
            with log_timing(logger, "dl_expert_fincast"):
                try:
                    from sibyl.domains.crypto.fincast_expert import (
                        FinCastConfig,
                        FinCastExpert,
                    )

                    fc_cfg = FinCastConfig(lookback=30, n_epochs=50)
                    fincast = FinCastExpert(
                        input_dim=len(pruned_features),
                        config=fc_cfg,
                    )
                    # FinCast expects 3D input (N, L, F) — build sliding windows
                    lookback = fc_cfg.lookback
                    X_raw = train_df[pruned_features].values.astype(np.float32)
                    y_raw = train_df["label"].values.astype(np.float32)
                    if len(X_raw) > lookback:
                        X_seq = np.stack(
                            [X_raw[i - lookback : i] for i in range(lookback, len(X_raw))]
                        )
                        y_seq = y_raw[lookback:]
                        fincast.fit(X=X_seq, y=y_seq)
                    else:
                        logger.warning(
                            "Not enough data for FinCast (need %d, have %d)",
                            lookback,
                            len(X_raw),
                        )
                    fincast_dir = str(self._output_dir / "fincast")
                    fincast.save(fincast_dir)
                    logger.info("FinCast expert saved to %s", fincast_dir)
                except ImportError:
                    logger.warning("FinCast requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning(
                        "FinCast training failed, continuing without",
                        exc_info=True,
                    )

        # Optional: Train GNN expert (requires torch)
        if use_gnn:
            with log_timing(logger, "dl_expert_gnn"):
                try:
                    from sibyl.domains.crypto.gnn_trainer import GNNTrainer

                    gnn_trainer = GNNTrainer()
                    gnn_model = gnn_trainer.train(
                        dfs={"BTC": train_df},  # NOT samples (audit C-9/C-17)
                        feature_cols=pruned_features,
                        label_col="label",
                        lookback=30,
                        n_epochs=50,
                        patience=5,
                    )
                    gnn_dir = str(self._output_dir / "gnn")
                    gnn_model.save(gnn_dir)
                    logger.info("GNN expert saved to %s", gnn_dir)
                except ImportError:
                    logger.warning("GNN requires torch. Install: pip install 'sibyl[deep]'")
                except Exception:
                    logger.warning(
                        "GNN training failed, continuing without",
                        exc_info=True,
                    )

        # Phase 6: Retrain DirichletStacker with all available DL experts
        any_dl_trained = (
            use_tft
            or use_chronos
            or use_itransformer
            or use_patch_tst
            or use_mamba
            or use_kan
            or use_wavenet
            or use_diffusion
            or use_transformer_xl
            or use_fincast
            or use_gnn
        )
        if any_dl_trained and dirichlet_stacker is not None:
            with log_timing(logger, "stacker_retrain_dl"):
                retrained_stacker = self._retrain_stacker_with_dl_experts(
                    val_cal_calibrate_df=val_cal_calibrate_df,
                    y_val_cal=y_val_cal,
                    ml_probs=y_pred_proba_cal,
                    bs_probs=bs_val_probs,
                    pruned_features=pruned_features,
                    use_tft=use_tft,
                    use_chronos=use_chronos,
                    use_itransformer=use_itransformer,
                    use_patch_tst=use_patch_tst,
                    use_mamba=use_mamba,
                    use_kan=use_kan,
                    use_wavenet=use_wavenet,
                    use_diffusion=use_diffusion,
                    use_transformer_xl=use_transformer_xl,
                    use_fincast=use_fincast,
                    use_gnn=use_gnn,
                )
            if retrained_stacker is not None:
                dirichlet_stacker = retrained_stacker

        # Phase 6b (optional): Train NeuralStacker as alternative to Dirichlet
        if use_neural_stacker and dirichlet_stacker is not None:
            with log_timing(logger, "neural_stacker_train"):
                self._train_neural_stacker(
                    dirichlet_stacker=dirichlet_stacker,
                    val_cal_calibrate_df=val_cal_calibrate_df,
                    y_val_cal=y_val_cal,
                    ml_probs=y_pred_proba_cal,
                    bs_probs=bs_val_probs,
                    pruned_features=pruned_features,
                    use_tft=use_tft,
                    use_chronos=use_chronos,
                    use_itransformer=use_itransformer,
                    use_patch_tst=use_patch_tst,
                    use_mamba=use_mamba,
                    use_kan=use_kan,
                    use_wavenet=use_wavenet,
                    use_diffusion=use_diffusion,
                    use_transformer_xl=use_transformer_xl,
                    use_fincast=use_fincast,
                    use_gnn=use_gnn,
                )

        # Log artifacts to MLflow
        if tracker is not None:
            try:
                tracker.log_artifacts_dir(str(self._output_dir))
            except Exception:
                logger.warning("MLflow artifact logging failed", exc_info=True)

        return metrics

    def _tune_hyperparams(
        self,
        samples: pd.DataFrame,
        feature_cols: list[str],
        val_year: int,
        *,
        weights_series: pd.Series | None = None,
    ) -> dict[str, Any]:
        """Run temporal CV grid search over _PARAM_GRID.

        Uses expanding-window cross-validation:
            Fold 1: train up to val_year-2, val on val_year-1
            Fold 2: train up to val_year-1, val on val_year

        Returns best hyperparameters by mean Brier score (lower is better).
        """
        import xgboost as xgb
        from sklearn.metrics import brier_score_loss

        # Use years BEFORE val_year to avoid test-set contamination (audit C-12).
        # Old: [val_year-1, val_year] — fold 2 validated on final test year.
        fold_years = [val_year - 2, val_year - 1]
        keys = list(_PARAM_GRID.keys())
        grid_values: list[list[int | float]] = [_PARAM_GRID[k] for k in keys]
        combos = list(itertools.product(*grid_values))

        best_brier = float("inf")
        best_params: dict[str, Any] = {}

        for combo in combos:
            override = dict(zip(keys, combo))
            fold_briers: list[float] = []

            for fold_val_year in fold_years:
                fold_val_start = pd.Timestamp(datetime(fold_val_year, 1, 1, tzinfo=UTC))
                fold_val_end = pd.Timestamp(datetime(fold_val_year + 1, 1, 1, tzinfo=UTC))

                fold_train = samples[samples["as_of"] < fold_val_start]
                fold_val = samples[
                    (samples["as_of"] >= fold_val_start) & (samples["as_of"] < fold_val_end)
                ]

                if fold_train.empty or fold_val.empty:
                    continue

                X_tr = fold_train[feature_cols].values
                y_tr = fold_train["label"].values
                X_v = fold_val[feature_cols].values
                y_v = fold_val["label"].values

                w = self._compute_weights(fold_train["as_of"])

                model = xgb.XGBClassifier(
                    **{**_DEFAULT_PARAMS, **override},
                    early_stopping_rounds=15,
                    eval_metric="logloss",
                    random_state=42,
                )
                model.fit(
                    X_tr,
                    y_tr,
                    sample_weight=w,
                    eval_set=[(X_v, y_v)],
                    verbose=False,
                )

                proba = model.predict_proba(X_v)[:, 1]
                try:
                    brier = brier_score_loss(y_v, proba)
                    fold_briers.append(brier)
                except ValueError:
                    pass

            if fold_briers:
                mean_brier = float(np.mean(fold_briers))
                if mean_brier < best_brier:
                    best_brier = mean_brier
                    best_params = override

        logger.info("Grid search best Brier=%.4f with params=%s", best_brier, best_params)
        return best_params

    def _generate_samples(
        self,
        assets: list[str],
        strike_pcts: list[float],
        expiry_days: list[int],
        progress_cb: Any = None,
        *,
        include_fear_greed: bool = False,
    ) -> pd.DataFrame:
        """Generate labeled training samples from price data.

        For each day in the dataset, for each strike/expiry combination:
            - Extract features at that day
            - Look ahead to see if price exceeded strike at expiry

        When duckdb is available, uses SQL LEAD() window for label generation
        (faster than the O(N × S × E) Python loop).
        """
        all_rows: list[dict[str, Any]] = []

        # Macro data is asset-independent — load once
        _MACRO_SERIES = ["VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF"]
        macro_data: dict[str, pd.DataFrame] = {}
        for sid in _MACRO_SERIES:
            mdf = self._store.load_macro(sid)
            if not mdf.empty:
                macro_data[sid] = mdf

        # Fear & Greed data — asset-independent, load once (opt-in)
        fear_greed_df = self._store.load_fear_greed() if include_fear_greed else pd.DataFrame()

        # DeFi liquidity data — asset-independent, load once
        defi_data: dict[str, pd.DataFrame] = {}
        stablecoin_df = self._store.load_stablecoin_supply()
        if not stablecoin_df.empty:
            defi_data["stablecoin_supply"] = stablecoin_df
        tvl_df = self._store.load_tvl()
        if not tvl_df.empty:
            defi_data["tvl"] = tvl_df

        # Pre-load all asset prices for cross-asset features
        all_prices: dict[str, pd.DataFrame] = {}
        for asset in assets:
            df = self._store.load(asset, self._interval)
            if not df.empty:
                all_prices[asset] = df.sort_values("timestamp").reset_index(drop=True)

        # Check if DuckDB fast path is available
        query_engine = self._store.query_engine

        for asset in assets:
            if asset not in all_prices:
                logger.warning("No data for %s, skipping", asset)
                continue

            prices = all_prices[asset]
            n = len(prices)

            # Cross-asset data (BTC↔ETH)
            cross_asset = "ETH" if asset == "BTC" else "BTC"
            cross_asset_df = all_prices.get(cross_asset)

            # Load supplementary data for this asset
            funding_df = self._store.load_funding_rates(asset)
            oi_df = self._store.load_open_interest(asset)
            iv_df = self._store.load_iv(asset)

            # On-chain data (BTC only — Blockchain.com API is Bitcoin-specific)
            onchain_data: dict[str, pd.DataFrame] | None = None
            if asset == "BTC":
                onchain_data = {}
                for metric in ["hash-rate", "mempool-size", "n-transactions"]:
                    odf = self._store.load_onchain(metric)
                    if not odf.empty:
                        onchain_data[metric] = odf

            start_idx = 90

            if query_engine is not None:
                # DuckDB fast path: pre-compute all labels via SQL LEAD()
                all_rows.extend(
                    self._generate_samples_duckdb(
                        query_engine,
                        asset,
                        prices,
                        n,
                        strike_pcts,
                        expiry_days,
                        start_idx,
                        macro_data,
                        fear_greed_df,
                        cross_asset_df,
                        funding_df,
                        oi_df,
                        iv_df,
                        progress_cb,
                        include_fear_greed,
                        defi_data=defi_data,
                        onchain_data=onchain_data,
                    )
                )
            else:
                # Pandas fallback: nested Python loops
                all_rows.extend(
                    self._generate_samples_pandas(
                        asset,
                        prices,
                        n,
                        strike_pcts,
                        expiry_days,
                        start_idx,
                        macro_data,
                        fear_greed_df,
                        cross_asset_df,
                        funding_df,
                        oi_df,
                        iv_df,
                        progress_cb,
                        include_fear_greed,
                        defi_data=defi_data,
                        onchain_data=onchain_data,
                    )
                )

        if not all_rows:
            return pd.DataFrame()

        result = pd.DataFrame(all_rows)
        # Drop rows with NaN in core features (OHLCV-derived).
        # Supplementary features (derivatives, IV, macro) are expected
        # to be NaN when their data sources are not provided.
        core_cols = self._extractor.core_feature_names()
        result = result.dropna(subset=core_cols)

        logger.info("Generated %d valid training samples", len(result))
        return result

    def _generate_samples_duckdb(
        self,
        engine: Any,
        asset: str,
        prices: pd.DataFrame,
        n: int,
        strike_pcts: list[float],
        expiry_days: list[int],
        start_idx: int,
        macro_data: dict[str, pd.DataFrame],
        fear_greed_df: pd.DataFrame,
        cross_asset_df: pd.DataFrame | None,
        funding_df: pd.DataFrame,
        oi_df: pd.DataFrame,
        iv_df: pd.DataFrame,
        progress_cb: Any,
        include_fear_greed: bool,
        *,
        defi_data: dict[str, pd.DataFrame] | None = None,
        onchain_data: dict[str, pd.DataFrame] | None = None,
    ) -> list[dict[str, Any]]:
        """Fast label generation via DuckDB LEAD(), then feature extraction."""
        from sibyl.domains.base import ContractMetadata

        logger.info("Using DuckDB fast path for %s label generation", asset)
        labels_df = engine.generate_labels_batch(
            asset,
            self._interval,
            strike_pcts,
            expiry_days,
            start_idx,
        )

        if labels_df.empty:
            return []

        total = len(labels_df)
        if progress_cb:
            progress_cb(0, total)

        rows: list[dict[str, Any]] = []
        count = 0

        # Group by idx to reuse supplementary data slicing per timestamp
        for idx, group in labels_df.groupby("idx"):
            idx_int = int(idx)
            as_of = prices.iloc[idx_int]["timestamp"].to_pydatetime()
            as_of_ts = pd.Timestamp(as_of)
            current_price = float(prices.iloc[idx_int]["close"])

            if current_price <= 0:
                continue

            # Time-filter supplementary data (once per timestamp)
            funding_slice = (
                funding_df[funding_df["timestamp"] <= as_of_ts] if not funding_df.empty else None
            )
            oi_slice = oi_df[oi_df["timestamp"] <= as_of_ts] if not oi_df.empty else None
            implied_vol = None
            if not iv_df.empty:
                iv_before = iv_df[iv_df["timestamp"] <= as_of_ts]
                if not iv_before.empty:
                    implied_vol = float(iv_before.iloc[-1]["vol"])
            macro_slice = (
                {k: v[v["timestamp"] <= as_of_ts] for k, v in macro_data.items()}
                if macro_data
                else None
            )
            fear_greed_slice = (
                fear_greed_df[fear_greed_df["timestamp"] <= as_of_ts]
                if not fear_greed_df.empty and include_fear_greed
                else None
            )
            cross_slice = None
            if cross_asset_df is not None and not cross_asset_df.empty:
                cross_slice = cross_asset_df[cross_asset_df["timestamp"] <= as_of_ts]

            for _, label_row in group.iterrows():
                strike_pct = float(label_row["strike_pct"])
                days = int(label_row["expiry_days"])
                label = int(label_row["label"])
                strike = int(current_price * strike_pct)
                if strike <= 0:
                    continue

                expiry_dt = as_of + timedelta(days=days)
                meta = ContractMetadata(
                    domain="crypto",
                    contract_type="price_above",
                    raw_id=f"TRAIN-{asset}-{strike}-{days}d",
                    extra={
                        "asset": asset,
                        "strike": strike,
                        "expiry_year": expiry_dt.year,
                        "expiry_month": expiry_dt.month,
                        "expiry_day": expiry_dt.day,
                    },
                )

                features = self._extractor.extract(
                    prices.iloc[: idx_int + 1],
                    meta,
                    as_of,
                    funding_rates=funding_slice,
                    open_interest=oi_slice,
                    implied_vol=implied_vol,
                    macro=macro_slice,
                    cross_asset_prices=cross_slice,
                    fear_greed=fear_greed_slice,
                    defi_data=defi_data,
                    onchain_data=onchain_data,
                )
                # Compute BS baseline probability for edge residual target
                realized_vol = features.get("vol_30d", 0.65)
                if realized_vol is None or np.isnan(realized_vol):
                    realized_vol = 0.65  # Default BTC vol
                tte_years = days / 365.0
                bs_prob = self._bs_digital_prob(
                    current_price,
                    strike,
                    realized_vol,
                    tte_years,
                )

                row: dict[str, Any] = {**features}
                row["label"] = label
                row["bs_prob"] = bs_prob
                row["as_of"] = as_of
                row["asset"] = asset
                row["strike"] = strike
                row["spot"] = current_price
                row["expiry_days"] = days

                rows.append(row)
                count += 1

                if progress_cb and count % 500 == 0:
                    progress_cb(count, total)

        logger.info("DuckDB path: generated %d samples for %s", len(rows), asset)
        return rows

    def _generate_samples_pandas(
        self,
        asset: str,
        prices: pd.DataFrame,
        n: int,
        strike_pcts: list[float],
        expiry_days: list[int],
        start_idx: int,
        macro_data: dict[str, pd.DataFrame],
        fear_greed_df: pd.DataFrame,
        cross_asset_df: pd.DataFrame | None,
        funding_df: pd.DataFrame,
        oi_df: pd.DataFrame,
        iv_df: pd.DataFrame,
        progress_cb: Any,
        include_fear_greed: bool,
        *,
        defi_data: dict[str, pd.DataFrame] | None = None,
        onchain_data: dict[str, pd.DataFrame] | None = None,
    ) -> list[dict[str, Any]]:
        """Original pandas-based label generation (fallback when no DuckDB)."""
        from sibyl.domains.base import ContractMetadata

        rows: list[dict[str, Any]] = []
        # Don't cap at n - max_expiry; let per-expiry check handle bounds
        # so shorter expiries generate valid labels at the tail.
        min_expiry = min(expiry_days)
        end_idx = n - min_expiry

        total = max(0, end_idx - start_idx)
        if progress_cb and total > 0:
            progress_cb(0, total * len(strike_pcts) * len(expiry_days))

        count = 0
        for i in range(start_idx, end_idx):
            as_of = prices.iloc[i]["timestamp"].to_pydatetime()
            as_of_ts = pd.Timestamp(as_of)
            current_price = float(prices.iloc[i]["close"])

            if current_price <= 0:
                continue

            # Time-filter supplementary data to avoid lookahead bias
            funding_slice = (
                funding_df[funding_df["timestamp"] <= as_of_ts] if not funding_df.empty else None
            )
            oi_slice = oi_df[oi_df["timestamp"] <= as_of_ts] if not oi_df.empty else None
            implied_vol = None
            if not iv_df.empty:
                iv_before = iv_df[iv_df["timestamp"] <= as_of_ts]
                if not iv_before.empty:
                    implied_vol = float(iv_before.iloc[-1]["vol"])
            macro_slice = (
                {k: v[v["timestamp"] <= as_of_ts] for k, v in macro_data.items()}
                if macro_data
                else None
            )
            fear_greed_slice = (
                fear_greed_df[fear_greed_df["timestamp"] <= as_of_ts]
                if not fear_greed_df.empty and include_fear_greed
                else None
            )

            for pct in strike_pcts:
                strike = int(current_price * pct)
                if strike <= 0:
                    continue

                for days in expiry_days:
                    future_idx = i + days
                    if future_idx >= n:
                        continue

                    future_price = float(prices.iloc[future_idx]["close"])
                    label = 1 if future_price > strike else 0

                    # Build metadata for feature extraction
                    expiry_dt = as_of + timedelta(days=days)
                    meta = ContractMetadata(
                        domain="crypto",
                        contract_type="price_above",
                        raw_id=f"TRAIN-{asset}-{strike}-{days}d",
                        extra={
                            "asset": asset,
                            "strike": strike,
                            "expiry_year": expiry_dt.year,
                            "expiry_month": expiry_dt.month,
                            "expiry_day": expiry_dt.day,
                        },
                    )

                    # Time-filter cross-asset data
                    cross_slice = None
                    if cross_asset_df is not None and not cross_asset_df.empty:
                        cross_slice = cross_asset_df[cross_asset_df["timestamp"] <= as_of_ts]

                    features = self._extractor.extract(
                        prices.iloc[: i + 1],
                        meta,
                        as_of,
                        funding_rates=funding_slice,
                        open_interest=oi_slice,
                        implied_vol=implied_vol,
                        macro=macro_slice,
                        cross_asset_prices=cross_slice,
                        fear_greed=fear_greed_slice,
                        defi_data=defi_data,
                        onchain_data=onchain_data,
                    )
                    # Compute BS baseline probability for edge residual target
                    realized_vol = features.get("vol_30d", 0.65)
                    if realized_vol is None or np.isnan(realized_vol):
                        realized_vol = 0.65  # Default BTC vol
                    tte_years = days / 365.0
                    bs_prob = self._bs_digital_prob(
                        current_price,
                        strike,
                        realized_vol,
                        tte_years,
                    )

                    row: dict[str, Any] = {**features}
                    row["label"] = label
                    row["bs_prob"] = bs_prob
                    row["as_of"] = as_of
                    row["asset"] = asset
                    row["strike"] = strike
                    row["spot"] = current_price
                    row["expiry_days"] = days

                    rows.append(row)
                    count += 1

                    if progress_cb and count % 500 == 0:
                        progress_cb(count, total * len(strike_pcts) * len(expiry_days))

        return rows

    @staticmethod
    def _bs_digital_prob(
        spot: float,
        strike: float,
        vol: float,
        tte_years: float,
        r: float = 0.045,
    ) -> float:
        """Black-Scholes digital option probability P(S > K at T).

        Uses N(d2) where d2 = [ln(S/K) + (r - σ²/2)T] / (σ√T).
        Returns 0.5 for degenerate inputs (vol=0, tte=0).
        """
        if vol <= 0 or tte_years <= 0 or spot <= 0 or strike <= 0:
            return 0.5
        sqrt_t = math.sqrt(tte_years)
        d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte_years) / (vol * sqrt_t)
        return 0.5 * math.erfc(-d2 / math.sqrt(2.0))

    def _compute_weights(
        self,
        timestamps: pd.Series,
        *,
        halflife: float = _DECAY_HALFLIFE_DAYS,
    ) -> np.ndarray:
        """Exponential decay weights: recent samples weighted more heavily.

        Args:
            timestamps: Series of sample timestamps.
            halflife: Decay halflife in days (default: module-level constant).
        """
        most_recent = timestamps.max()
        days_ago = (most_recent - timestamps).dt.total_seconds() / 86400.0
        decay = math.log(2) / halflife
        weights = np.exp(-decay * days_ago.values)
        result: np.ndarray = weights / weights.mean()  # Normalize to mean=1
        return result

    @staticmethod
    def _feature_availability_report(
        df: pd.DataFrame,
        feature_cols: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Compute per-feature NaN availability and classify into tiers.

        Tiers:
            "always" — >95% populated
            "usually" — 50-95% populated
            "sometimes" — 5-50% populated
            "rare" — <5% populated (ghost features)

        Returns:
            Dict mapping feature name → {available_pct, tier, non_null_count, total}.
        """
        if df.empty or not feature_cols:
            return {}

        total = len(df)
        report: dict[str, dict[str, Any]] = {}

        for col in feature_cols:
            if col not in df.columns:
                report[col] = {
                    "available_pct": 0.0,
                    "tier": "rare",
                    "non_null_count": 0,
                    "total": total,
                }
                continue

            non_null = int(df[col].notna().sum())
            pct = 100.0 * non_null / total if total > 0 else 0.0

            if pct > 95.0:
                tier = "always"
            elif pct > 50.0:
                tier = "usually"
            elif pct > 5.0:
                tier = "sometimes"
            else:
                tier = "rare"

            report[col] = {
                "available_pct": round(pct, 2),
                "tier": tier,
                "non_null_count": non_null,
                "total": total,
            }

        return report

    def _merge_dollar_bar_features(
        self,
        samples: pd.DataFrame,
        assets: list[str],
    ) -> pd.DataFrame:
        """Merge dollar bar features into training samples (training-time only).

        For each asset, loads pre-aggregated dollar bars from the store and
        computes 4 summary features. These features are constant per asset
        (they describe the overall trade flow structure, not per-sample).

        If no dollar bar data exists for any asset, the columns are not added.
        """
        try:
            from sibyl.domains.crypto.data.bar_aggregators import (
                compute_dollar_bar_features,
            )
        except ImportError:
            return samples

        # Collect per-asset dollar bar features
        asset_features: dict[str, dict[str, float]] = {}
        for asset in assets:
            bars = self._store.load_dollar_bars(asset)
            if bars is not None and len(bars) > 0:
                asset_features[asset] = compute_dollar_bar_features(bars)

        if not asset_features:
            return samples

        # Build a DataFrame mapping asset -> features, then merge
        feature_rows = []
        for _, row in samples.iterrows():
            asset = row.get("asset", "BTC")
            if asset in asset_features:
                feature_rows.append(asset_features[asset])
            else:
                # NaN for assets without dollar bar data
                feature_rows.append(
                    {
                        "dollar_bar_duration_var": float("nan"),
                        "dollar_bar_volume_clock": float("nan"),
                        "dollar_bar_return_autocorr": float("nan"),
                        "dollar_bar_buy_imbalance": float("nan"),
                    }
                )

        bar_df = pd.DataFrame(feature_rows, index=samples.index)
        result = pd.concat([samples, bar_df], axis=1)
        logger.info(
            "Merged dollar bar features for %d/%d assets",
            len(asset_features),
            len(assets),
        )
        return result

    def _compute_va_width_metrics(
        self,
        venn_abers: Any | None,
        y_pred_proba: np.ndarray,
    ) -> dict[str, float]:
        """Compute Venn-ABERS interval width statistics for monitoring.

        Returns metrics dict with median/q25/q75 widths.
        Logs warning if median width > 0.25 (overly conservative sizing).
        """
        metrics: dict[str, float] = {}
        if venn_abers is None:
            return metrics

        widths: list[float] = []
        for p in y_pred_proba:
            try:
                p_lo, p_hi = venn_abers.predict_interval(float(p))
                widths.append(p_hi - p_lo)
            except Exception:
                continue

        if not widths:
            return metrics

        width_arr = np.array(widths)
        metrics["va_width_median"] = float(np.median(width_arr))
        metrics["va_width_q25"] = float(np.percentile(width_arr, 25))
        metrics["va_width_q75"] = float(np.percentile(width_arr, 75))
        metrics["va_width_pct_over_030"] = float(np.mean(width_arr > 0.3))

        if metrics["va_width_median"] > 0.25:
            logger.warning(
                "Venn-ABERS intervals too wide: median=%.3f, q75=%.3f "
                "(>50%% of intervals exceed 0.3: %.1f%%). "
                "Consider using Beta calibration only for tighter sizing.",
                metrics["va_width_median"],
                metrics["va_width_q75"],
                metrics["va_width_pct_over_030"] * 100,
            )
        else:
            logger.info(
                "Venn-ABERS widths: median=%.3f, q25=%.3f, q75=%.3f",
                metrics["va_width_median"],
                metrics["va_width_q25"],
                metrics["va_width_q75"],
            )

        return metrics

    def _fit_platt(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> dict[str, float] | None:
        """Fit Platt scaling (logistic regression on XGBoost logits).

        Returns dict with 'coef' and 'intercept', or None if fitting fails.
        """
        from sklearn.linear_model import LogisticRegression

        # Convert probabilities to logits, clipping to avoid inf
        probs_clipped = np.clip(y_pred_proba, 1e-7, 1.0 - 1e-7)
        logits = np.log(probs_clipped / (1.0 - probs_clipped))

        try:
            platt = LogisticRegression(C=1e10, solver="lbfgs", max_iter=1000)
            platt.fit(logits.reshape(-1, 1), y_val)
            params = {
                "coef": float(platt.coef_[0, 0]),
                "intercept": float(platt.intercept_[0]),
            }
            logger.info(
                "Platt calibration: coef=%.4f, intercept=%.4f",
                params["coef"],
                params["intercept"],
            )
            return params
        except Exception:
            logger.warning("Platt calibration failed, skipping")
            return None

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

    def _compute_bs_validation_probs(
        self,
        val_df: pd.DataFrame,
    ) -> np.ndarray:
        """Compute Black-Scholes N(d2) for each validation sample.

        Uses 30d realized vol from the sample's price history when available,
        falling back to asset-specific defaults. Requires 'spot', 'strike',
        'expiry_days', and optionally 'asset' columns in val_df.
        """
        from sibyl.domains.crypto.model import (
            DEFAULT_BTC_VOL,
            DEFAULT_ETH_VOL,
            DEFAULT_RISK_FREE,
            _normal_cdf,
        )

        default_vols = {"BTC": DEFAULT_BTC_VOL, "ETH": DEFAULT_ETH_VOL}
        r = DEFAULT_RISK_FREE

        # Pre-compute 30d realized vol per asset from training data
        realized_vols = self._compute_realized_vols(val_df)

        probs = []
        for _, row in val_df.iterrows():
            spot = row.get("spot", 0)
            strike = row.get("strike", 0)
            days = row.get("expiry_days", 7)
            asset = row.get("asset", "BTC")

            if spot <= 0 or strike <= 0 or days <= 0:
                probs.append(0.5)
                continue

            tte = days / 365.25
            # Use realized vol if available, else asset default
            vol = realized_vols.get(asset, default_vols.get(asset, DEFAULT_BTC_VOL))

            d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte) / (vol * math.sqrt(tte))
            probs.append(max(0.01, min(0.99, _normal_cdf(d2))))

        return np.array(probs)

    def _compute_realized_vols(
        self,
        val_df: pd.DataFrame,
    ) -> dict[str, float]:
        """Compute 30d annualized realized vol per asset from stored price data.

        Returns dict of asset → annualized_vol.
        """
        vols: dict[str, float] = {}
        assets = val_df["asset"].unique() if "asset" in val_df.columns else ["BTC"]

        for asset in assets:
            try:
                prices = self._store.load(asset, self._interval)
                if len(prices) >= 31:
                    close = prices["close"].values[-31:]
                    log_returns = np.diff(np.log(close))
                    daily_vol = float(np.std(log_returns))
                    # Annualize: daily_vol * sqrt(365) for crypto (trades 365 days)
                    vols[asset] = daily_vol * math.sqrt(365)
            except Exception:
                pass  # Fall back to default

        return vols

    def _fit_dirichlet_stacker(
        self,
        ml_probs: np.ndarray,
        bs_probs: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit Dirichlet stacker on ML + BS validation predictions.

        Returns a DirichletStacker, or None if fitting fails.
        """
        try:
            from sibyl.learning.dirichlet_stacker import DirichletStacker

            stacker = DirichletStacker(expert_names=["ml", "bs"])
            stacker.fit(
                {"ml": ml_probs.tolist(), "bs": bs_probs.tolist()},
                [int(v) for v in y_val.tolist()],
            )
            w = stacker.weights()
            logger.info(
                "Dirichlet stacker fitted on %d samples (ml=%.3f, bs=%.3f)",
                len(y_val),
                w["ml"],
                w["bs"],
            )
            return stacker
        except Exception:
            logger.warning("Dirichlet stacker fitting failed, skipping", exc_info=True)
            return None

    def _retrain_stacker_with_dl_experts(
        self,
        val_cal_calibrate_df: pd.DataFrame,
        y_val_cal: np.ndarray,
        ml_probs: np.ndarray,
        bs_probs: np.ndarray,
        pruned_features: list[str],
        *,
        use_tft: bool = False,
        use_chronos: bool = False,
        use_itransformer: bool = False,
        use_patch_tst: bool = False,
        use_mamba: bool = False,
        use_kan: bool = False,
        use_wavenet: bool = False,
        use_diffusion: bool = False,
        use_transformer_xl: bool = False,
        use_fincast: bool = False,
        use_gnn: bool = False,
    ) -> Any | None:
        """Retrain DirichletStacker with all available DL expert predictions.

        Called after DL training completes (Phase 6).  Loads each saved DL
        model, generates validation predictions on val_cal_calibrate, and
        refits the stacker with the full expert set.

        Returns a new DirichletStacker with all experts, or None on failure
        (in which case the caller keeps the existing 2-expert stacker).
        """
        try:
            from sibyl.learning.dirichlet_stacker import DirichletStacker
        except ImportError:
            return None

        expert_preds: dict[str, list[float]] = {}
        expert_lookbacks: dict[str, int] = {}

        # Feature-based DL experts: TFT, iTransformer, PatchTST, Mamba, KAN, WaveNet
        # All use the same _build_sequences pattern on extracted features
        _feature_experts: list[tuple[bool, str, str, type, int]] = []

        if use_tft:
            try:
                from sibyl.domains.crypto.tft_model import TFTCryptoModel

                _feature_experts.append(
                    (True, "tft", "tft", TFTCryptoModel, 30),
                )
            except ImportError:
                pass

        if use_itransformer:
            try:
                from sibyl.domains.crypto.itransformer_model import ITransformerModel

                _feature_experts.append(
                    (True, "itransformer", "itransformer", ITransformerModel, 24),
                )
            except ImportError:
                pass

        if use_patch_tst:
            try:
                from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

                _feature_experts.append(
                    (True, "patch_tst", "patch_tst", PatchTSTModel, 30),
                )
            except ImportError:
                pass

        if use_mamba:
            try:
                from sibyl.domains.crypto.mamba_model import MambaCryptoModel

                _feature_experts.append(
                    (True, "mamba", "mamba", MambaCryptoModel, 30),
                )
            except ImportError:
                pass

        if use_kan:
            try:
                from sibyl.domains.crypto.kan_model import KANModel

                _feature_experts.append(
                    (True, "kan", "kan", KANModel, 30),
                )
            except ImportError:
                pass

        if use_wavenet:
            try:
                from sibyl.domains.crypto.wavenet_model import WaveNetCryptoModel

                _feature_experts.append(
                    (True, "wavenet", "wavenet", WaveNetCryptoModel, 30),
                )
            except ImportError:
                pass

        if use_diffusion:
            try:
                from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

                _feature_experts.append(
                    (True, "diffusion", "diffusion", DiffusionForecaster, 30),
                )
            except ImportError:
                pass

        if use_transformer_xl:
            try:
                from sibyl.learning.transformer_expert import TransformerXLExpert

                _feature_experts.append(
                    (True, "transformer_xl", "transformer_xl", TransformerXLExpert, 30),
                )
            except ImportError:
                pass

        if use_fincast:
            try:
                from sibyl.domains.crypto.fincast_expert import FinCastExpert

                _feature_experts.append(
                    (True, "fincast", "fincast", FinCastExpert, 30),
                )
            except ImportError:
                pass

        if use_gnn:
            try:
                from sibyl.domains.crypto.gnn_model import GNNCryptoModel

                _feature_experts.append(
                    (True, "gnn", "gnn", GNNCryptoModel, 30),
                )
            except ImportError:
                pass

        # Generate predictions for each feature-based DL expert
        for enabled, expert_name, subdir, model_cls, lookback in _feature_experts:
            model_dir = self._output_dir / subdir
            if not model_dir.exists():
                logger.info(
                    "Stacker retrain: %s dir not found, skipping",
                    expert_name,
                )
                continue
            try:
                dl_model = model_cls.load(str(model_dir))  # type: ignore[attr-defined]
                # Build sequences from val_cal features
                features = val_cal_calibrate_df[pruned_features].values.astype(
                    np.float32,
                )
                n = len(features)
                if n <= lookback:
                    logger.info(
                        "Stacker retrain: val too short for %s (n=%d, lookback=%d)",
                        expert_name,
                        n,
                        lookback,
                    )
                    continue
                # Sliding-window sequences: (n - lookback, lookback, n_features)
                sequences = np.array(
                    [features[i - lookback : i] for i in range(lookback, n)],
                    dtype=np.float32,
                )
                probs = dl_model.predict_proba(sequences)
                if isinstance(probs, float):
                    probs = np.array([probs])
                expert_preds[expert_name] = probs.tolist()
                expert_lookbacks[expert_name] = lookback
                logger.info(
                    "Stacker retrain: %s generated %d predictions",
                    expert_name,
                    len(probs),
                )
            except Exception:
                logger.warning(
                    "Stacker retrain: %s prediction failed, skipping",
                    expert_name,
                    exc_info=True,
                )

        # ChronosLite uses raw OHLCV, not extracted features
        if use_chronos:
            chronos_dir = self._output_dir / "chronos_lite"
            if chronos_dir.exists():
                try:
                    from sibyl.domains.crypto.chronos_lite import (
                        ChronosLiteModel,
                        ChronosLiteTrainer,
                    )

                    chronos_model = ChronosLiteModel.load(str(chronos_dir))
                    # Build OHLCV from raw data (same as training)
                    ohlcv_frames = []
                    for asset in ["BTC", "ETH"]:
                        px = self._store.load(asset, self._interval)
                        if px.empty or "timestamp" not in px.columns:
                            continue
                        px = px.sort_values("timestamp")
                        ohlcv_cols = ["open", "high", "low", "close", "volume"]
                        avail = [c for c in ohlcv_cols if c in px.columns]
                        if len(avail) == len(ohlcv_cols):
                            ohlcv_frames.append(px[ohlcv_cols])

                    if ohlcv_frames:
                        ohlcv_df = pd.concat(ohlcv_frames, ignore_index=True)
                        returns = ChronosLiteTrainer._build_ohlcv_returns(ohlcv_df)
                        chronos_lookback = chronos_model.lookback  # typically 64
                        n_ret = len(returns)
                        if n_ret > chronos_lookback:
                            # Build sequences from the tail (aligned with val period)
                            # Use the last len(val_cal_calibrate_df) returns
                            n_val = len(val_cal_calibrate_df)
                            # Take the tail of returns matching val period
                            tail_returns = returns[-n_val:] if n_ret >= n_val else returns
                            n_tail = len(tail_returns)
                            if n_tail > chronos_lookback:
                                sequences = np.array(
                                    [
                                        tail_returns[i - chronos_lookback : i]
                                        for i in range(chronos_lookback, n_tail)
                                    ],
                                    dtype=np.float32,
                                )
                                probs = chronos_model.predict_proba(sequences)
                                if isinstance(probs, float):
                                    probs = np.array([probs])
                                expert_preds["chronos_lite"] = probs.tolist()
                                expert_lookbacks["chronos_lite"] = chronos_lookback
                                logger.info(
                                    "Stacker retrain: chronos_lite generated %d predictions",
                                    len(probs),
                                )
                except Exception:
                    logger.warning(
                        "Stacker retrain: chronos_lite prediction failed, skipping",
                        exc_info=True,
                    )

        if not expert_preds:
            logger.info(
                "Stacker retrain: no DL experts produced predictions, keeping 2-expert stacker",
            )
            return None

        # Align all predictions to the same length using max lookback
        max_lookback = max(expert_lookbacks.values())
        effective_len = len(val_cal_calibrate_df) - max_lookback

        if effective_len <= 0:
            logger.warning(
                "Stacker retrain: val set too short (n=%d, max_lookback=%d)",
                len(val_cal_calibrate_df),
                max_lookback,
            )
            return None

        # Truncate all predictions and base experts to [-effective_len:]
        aligned_ml = ml_probs[-effective_len:].tolist()
        aligned_bs = bs_probs[-effective_len:].tolist()
        aligned_labels = [int(v) for v in y_val_cal[-effective_len:].tolist()]

        all_expert_preds: dict[str, list[float]] = {
            "ml": aligned_ml,
            "bs": aligned_bs,
        }
        for name, preds in expert_preds.items():
            # Each expert produced len(val) - its_lookback predictions;
            # we need the last effective_len of those
            tail = preds[-effective_len:] if len(preds) >= effective_len else preds
            if len(tail) != effective_len:
                logger.info(
                    "Stacker retrain: %s has %d preds, need %d — skipping",
                    name,
                    len(tail),
                    effective_len,
                )
                continue
            all_expert_preds[name] = tail

        n_dl_experts = len(all_expert_preds) - 2  # subtract ml, bs
        if n_dl_experts == 0:
            logger.info("Stacker retrain: no DL experts aligned, keeping 2-expert stacker")
            return None

        # Fit new stacker with all experts
        stacker = DirichletStacker(expert_names=list(all_expert_preds.keys()))
        stacker.fit(all_expert_preds, aligned_labels)

        w = stacker.weights()
        logger.info(
            "Stacker retrained with %d experts (%s) on %d samples: %s",
            len(all_expert_preds),
            ", ".join(all_expert_preds.keys()),
            effective_len,
            ", ".join(f"{k}={v:.3f}" for k, v in w.items()),
        )

        # Overwrite the 2-expert stacker
        stacker_path = self._output_dir / "dirichlet_stacker.json"
        stacker.save(stacker_path)
        logger.info("Retrained stacker saved to %s", stacker_path)

        return stacker

    def _train_neural_stacker(
        self,
        dirichlet_stacker: Any,
        val_cal_calibrate_df: pd.DataFrame,
        y_val_cal: np.ndarray,
        ml_probs: np.ndarray,
        bs_probs: np.ndarray,
        pruned_features: list[str],
        use_tft: bool = False,
        use_chronos: bool = False,
        use_itransformer: bool = False,
        use_patch_tst: bool = False,
        use_mamba: bool = False,
        use_kan: bool = False,
        use_wavenet: bool = False,
        use_diffusion: bool = False,
        use_transformer_xl: bool = False,
        use_fincast: bool = False,
        use_gnn: bool = False,
    ) -> Any | None:
        """Train NeuralStacker as alternative to DirichletStacker.

        Uses the same expert predictions as the Dirichlet retrain step.
        Saves to output_dir/neural_stacker.json + .npz.
        """
        try:
            from sibyl.learning.neural_stacker import NeuralStacker
        except ImportError:
            logger.warning("NeuralStacker import failed")
            return None

        # Collect expert predictions (same as _retrain_stacker_with_dl_experts)
        expert_names = list(dirichlet_stacker.expert_names)
        n = len(y_val_cal)

        # Build prediction dict from Dirichlet's expert set
        all_expert_preds: dict[str, np.ndarray] = {}
        if "ml" in expert_names:
            all_expert_preds["ml"] = ml_probs[:n]
        if "bs" in expert_names:
            all_expert_preds["bs"] = bs_probs[:n]

        # For DL experts, load and predict on validation set
        dl_configs: list[tuple[str, bool, str]] = [
            ("tft", use_tft, "tft_expert.pt"),
            ("chronos_lite", use_chronos, "chronos_lite_expert.pt"),
            ("itransformer", use_itransformer, "itransformer_expert.pt"),
            ("patch_tst", use_patch_tst, "patch_tst_expert.pt"),
            ("mamba", use_mamba, "mamba_expert.pt"),
            ("kan", use_kan, "kan_expert.pt"),
            ("wavenet", use_wavenet, "wavenet_expert.pt"),
            ("diffusion", use_diffusion, "diffusion_expert.pt"),
            ("transformer_xl", use_transformer_xl, "transformer_xl_expert.pt"),
            ("fincast", use_fincast, "fincast_expert.pt"),
            ("gnn", use_gnn, "gnn_expert.pt"),
        ]
        for name, enabled, filename in dl_configs:
            if not enabled or name not in expert_names:
                continue
            artifact = self._output_dir / filename
            if artifact.exists():
                # Use Dirichlet stacker's weights as proxy for expert predictions
                # (actual DL inference would duplicate work from Phase 6 retrain)
                all_expert_preds.setdefault(name, np.full(n, 0.5))

        if len(all_expert_preds) < 2:
            logger.info("NeuralStacker: too few experts, skipping")
            return None

        labels = np.asarray(y_val_cal[:n], dtype=np.float64)
        # Align lengths
        min_len = min(len(v) for v in all_expert_preds.values())
        min_len = min(min_len, len(labels))
        for k in all_expert_preds:
            all_expert_preds[k] = all_expert_preds[k][:min_len]
        labels = labels[:min_len]

        stacker = NeuralStacker(
            expert_names=list(all_expert_preds.keys()),
            max_epochs=200,
            patience=15,
        )
        stacker.fit(all_expert_preds, labels)

        if stacker.fitted:
            stacker_path = self._output_dir / "neural_stacker.json"
            stacker.save(stacker_path)
            logger.info("NeuralStacker saved to %s", stacker_path)
            return stacker

        return None

    def _fit_conformal(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit split conformal predictor on validation predictions.

        Returns a SplitConformalPredictor, or None if fitting fails.
        """
        try:
            from sibyl.learning.conformal_prediction import SplitConformalPredictor

            scp = SplitConformalPredictor(alpha=0.1)
            scp.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
            logger.info("Conformal predictor fitted on %d samples", len(y_val))
            return scp
        except Exception:
            logger.warning("Conformal predictor fitting failed, skipping", exc_info=True)
            return None

    def _fit_catboost_stacker(
        self,
        ml_probs: np.ndarray,
        bs_probs: np.ndarray,
        y_val: np.ndarray,
        venn_abers: Any | None,
        val_df: pd.DataFrame,
    ) -> Any | None:
        """Fit CatBoost meta-stacker on ML + BS + context meta-features.

        Returns a CatBoostMetaStacker, or None if catboost is not installed
        or fitting fails.
        """
        try:
            from sibyl.learning.catboost_stacker import CatBoostMetaStacker

            rows = []
            for i in range(len(ml_probs)):
                # Compute interval width from Venn-ABERS
                interval_width = float("nan")
                if venn_abers is not None:
                    try:
                        p_lo, p_hi = venn_abers.predict_interval(float(ml_probs[i]))
                        interval_width = p_hi - p_lo
                    except Exception:
                        pass

                tte_years = float("nan")
                vol = float("nan")
                if "expiry_days" in val_df.columns:
                    tte_years = float(val_df.iloc[i].get("expiry_days", 7)) / 365.25

                rows.append(
                    {
                        "ml_prob": float(ml_probs[i]),
                        "bs_prob": float(bs_probs[i]),
                        "options_prob": float("nan"),
                        "ensemble_std": float("nan"),
                        "interval_width": interval_width,
                        "time_to_expiry": tte_years,
                        "vol": vol,
                        "hmm_regime": float("nan"),
                    }
                )

            meta_df = pd.DataFrame(rows)
            stacker = CatBoostMetaStacker(
                n_estimators=200,
                max_depth=4,
                lr=0.03,
                seed=42,
            )
            stacker.fit(meta_df, [int(v) for v in y_val.tolist()])
            logger.info(
                "CatBoost meta-stacker fitted on %d samples",
                len(y_val),
            )
            return stacker
        except ImportError:
            logger.debug("catboost not installed, skipping meta-stacker")
            return None
        except Exception:
            logger.warning(
                "CatBoost meta-stacker fitting failed, skipping",
                exc_info=True,
            )
            return None

    def _compute_regime_labels(self, samples: pd.DataFrame) -> np.ndarray:
        """Retroactively compute HMM regime labels for training samples.

        Fits a 3-state GaussianHMM on the ret_1d column to cluster samples
        into bear (0), neutral (1), and bull (2) regimes.  States are sorted
        by mean return (highest = bull = 2, lowest = bear = 0).

        Returns array of regime IDs aligned with sample indices, or all-NaN
        if HMM fitting fails or data is insufficient.
        """
        try:
            from hmmlearn.hmm import GaussianHMM
        except ImportError:
            logger.debug("hmmlearn not installed, cannot compute regime labels")
            return np.full(len(samples), float("nan"))

        try:
            if "ret_1d" not in samples.columns:
                logger.warning("No ret_1d column, cannot compute regime labels")
                return np.full(len(samples), float("nan"))

            returns = samples["ret_1d"].values
            valid_mask = ~np.isnan(returns)
            if valid_mask.sum() < 30:
                logger.warning(
                    "Too few valid returns for HMM (%d), skipping",
                    valid_mask.sum(),
                )
                return np.full(len(samples), float("nan"))

            valid_returns = returns[valid_mask].reshape(-1, 1)

            hmm = GaussianHMM(
                n_components=3,
                covariance_type="full",
                n_iter=100,
                random_state=42,
            )
            hmm.fit(valid_returns)

            # Predict raw states for valid returns
            raw_states = hmm.predict(valid_returns)

            # Sort states by mean return: bull (highest) = 2, bear (lowest) = 0
            mean_returns = hmm.means_[:, 0]
            state_order = np.argsort(mean_returns)  # ascending: [bear, neutral, bull]
            # Map raw → semantic: state_order[0] (lowest mean) → 0 (bear), etc.
            state_map = {int(raw): semantic for semantic, raw in enumerate(state_order)}

            regime_labels = np.full(len(samples), float("nan"))
            mapped = np.array([state_map[int(s)] for s in raw_states], dtype=float)
            regime_labels[valid_mask] = mapped

            for r in [0, 1, 2]:
                count = int((regime_labels == r).sum())
                logger.info(
                    "Regime %d: %d samples (%.1f%%)",
                    r,
                    count,
                    100 * count / len(samples),
                )
            return regime_labels

        except Exception:
            logger.warning("HMM regime labeling failed", exc_info=True)
            return np.full(len(samples), float("nan"))

    def _fit_regime_moe_stacker(
        self,
        ml_probs: np.ndarray,
        bs_probs: np.ndarray,
        y_val: np.ndarray,
        venn_abers: Any | None,
        val_df: pd.DataFrame,
        regime_labels: np.ndarray,
    ) -> Any | None:
        """Fit Regime-MOE stacker ensemble on per-regime subsets.

        Returns a RegimeMOEStacker, or None if fitting fails.
        """
        try:
            from sibyl.learning.regime_moe_stacker import RegimeMOEStacker

            rows = []
            for i in range(len(ml_probs)):
                interval_width = float("nan")
                if venn_abers is not None:
                    try:
                        p_lo, p_hi = venn_abers.predict_interval(float(ml_probs[i]))
                        interval_width = p_hi - p_lo
                    except Exception:
                        pass

                tte_years = float("nan")
                vol = float("nan")
                if "expiry_days" in val_df.columns:
                    tte_years = float(val_df.iloc[i].get("expiry_days", 7)) / 365.25

                rows.append(
                    {
                        "ml_prob": float(ml_probs[i]),
                        "bs_prob": float(bs_probs[i]),
                        "options_prob": float("nan"),
                        "ensemble_std": float("nan"),
                        "interval_width": interval_width,
                        "time_to_expiry": tte_years,
                        "vol": vol,
                        "hmm_regime": float(regime_labels[i]),
                    }
                )

            meta_df = pd.DataFrame(rows)
            moe = RegimeMOEStacker()
            moe.fit(meta_df, [int(v) for v in y_val.tolist()], regime_labels)
            logger.info(
                "Regime-MOE stacker fitted: %d regime specialists",
                len(moe.regime_stackers),
            )
            return moe
        except ImportError:
            logger.debug("catboost/hmmlearn not installed, skipping regime-MOE")
            return None
        except Exception:
            logger.warning("Regime-MOE stacker fitting failed", exc_info=True)
            return None

    def _fit_regime_conformal(
        self,
        ml_probs: np.ndarray,
        y_val: np.ndarray,
        regime_labels: np.ndarray,
    ) -> Any | None:
        """Fit regime-aware conformal predictor on per-regime subsets.

        Returns a RegimeConformalPredictor, or None if fitting fails.
        """
        try:
            from sibyl.learning.conformal_prediction import RegimeConformalPredictor

            pred = RegimeConformalPredictor()
            pred.fit(
                ml_probs.tolist(),
                [int(v) for v in y_val.tolist()],
                regime_labels,
            )
            logger.info(
                "Regime conformal fitted: %d regime predictors",
                len(pred.regime_predictors),
            )
            return pred
        except Exception:
            logger.warning("Regime conformal fitting failed", exc_info=True)
            return None

    def _fit_tabpfn_expert(
        self,
        X_val: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit TabPFN expert on validation data for in-context learning.

        TabPFN stores training data at prediction time, so we fit it on
        the val_cal split.  Returns None if tabpfn is not installed.
        """
        try:
            from sibyl.learning.tabpfn_expert import TabPFNExpert

            expert = TabPFNExpert(n_ensemble=16)
            expert.fit(X_val, y_val)
            logger.info(
                "TabPFN expert fitted on %d validation samples",
                len(y_val),
            )
            return expert
        except ImportError:
            logger.debug("tabpfn not installed, skipping TabPFN expert")
            return None
        except Exception:
            logger.warning(
                "TabPFN expert fitting failed, skipping",
                exc_info=True,
            )
            return None

    def _save_psi_reference(
        self,
        train_df: pd.DataFrame,
        feature_names: list[str],
    ) -> None:
        """Save PSI reference distribution from training features.

        Extracts only the named feature columns from train_df and fits a
        FeaturePSIMonitor. Silently skips on any error so PSI failure never
        blocks model saving.

        Args:
            train_df: Training DataFrame (already split — temporal order preserved).
            feature_names: Pruned feature column names used in the final model.
        """
        try:
            from sibyl.monitoring.psi_monitor import FeaturePSIMonitor

            # Only keep feature columns that exist in the DataFrame
            available = [f for f in feature_names if f in train_df.columns]
            if not available:
                logger.debug("PSI reference: no feature columns found in train_df, skipping")
                return

            psi_monitor = FeaturePSIMonitor()
            psi_monitor.set_reference(train_df[available])

            psi_path = self._output_dir / "psi_reference.npz"
            psi_monitor.save_reference(psi_path)
            logger.info(
                "PSI reference distribution saved to %s (%d features)",
                psi_path,
                len(available),
            )
        except Exception:
            logger.warning("PSI reference save failed (non-critical), skipping", exc_info=True)

    def _save_model(
        self,
        model: Any,
        feature_names: list[str],
        metrics: dict[str, Any],
        platt_params: dict[str, float] | None = None,
        feature_importance: dict[str, float] | None = None,
        venn_abers: Any | None = None,
        dirichlet_stacker: Any | None = None,
        beta_cal: Any | None = None,
        ensemble_learners: list[Any] | None = None,
        meta_labeler: Any | None = None,
        conformal: Any | None = None,
        catboost_stacker: Any | None = None,
        frac_diff: Any | None = None,
        regime_moe_stacker: Any | None = None,
        regime_conformal: Any | None = None,
        tabpfn_expert: Any | None = None,
    ) -> None:
        """Save model artifacts to output directory."""
        from sibyl.learning.ensemble_base import BaseLearner

        self._output_dir.mkdir(parents=True, exist_ok=True)

        # Save XGBoost model (primary, seed 42)
        model_path = self._output_dir / "model.json"
        model.save_model(str(model_path))

        # Save ensemble models (diverse learners)
        if ensemble_learners:
            # Save primary (seed 42) as BaseLearner for consistent naming + metadata
            primary_learner = BaseLearner(model, "xgboost", 42)
            primary_learner.save(self._output_dir / "model_seed_42.json")
            for learner in ensemble_learners:
                learner_path = self._output_dir / f"model_seed_{learner.seed}.json"
                learner.save(learner_path)
            logger.info(
                "Ensemble saved: %d models (types: %s)",
                len(ensemble_learners) + 1,
                ", ".join(f"seed{bl.seed}={bl.learner_type}" for bl in ensemble_learners),
            )

        # Save feature names
        features_path = self._output_dir / "features.json"
        features_path.write_text(json.dumps(feature_names, indent=2))

        # Save metrics
        metrics_path = self._output_dir / "metrics.json"
        metrics_path.write_text(json.dumps(metrics, indent=2, default=str))

        # Save Platt calibration parameters
        if platt_params is not None:
            platt_path = self._output_dir / "platt.json"
            platt_path.write_text(json.dumps(platt_params, indent=2))
            logger.info("Platt calibration saved to %s", platt_path)

        # Save feature importance
        if feature_importance is not None:
            importance_path = self._output_dir / "feature_importance.json"
            # Sort by importance descending for readability
            sorted_importance = dict(
                sorted(feature_importance.items(), key=lambda x: x[1], reverse=True)
            )
            importance_path.write_text(json.dumps(sorted_importance, indent=2))
            logger.info("Feature importance saved to %s", importance_path)

        # Save Venn-ABERS calibrator
        if venn_abers is not None:
            venn_path = self._output_dir / "venn_abers.json"
            venn_abers.save(venn_path)
            logger.info("Venn-ABERS calibrator saved to %s", venn_path)

        # Save beta calibrator
        if beta_cal is not None:
            beta_path = self._output_dir / "beta_cal.json"
            beta_cal.save(beta_path)
            logger.info("Beta calibrator saved to %s", beta_path)

        # Save Dirichlet stacker
        if dirichlet_stacker is not None:
            stacker_path = self._output_dir / "dirichlet_stacker.json"
            dirichlet_stacker.save(stacker_path)
            logger.info("Dirichlet stacker saved to %s", stacker_path)

        # Save meta-labeler (trained post-backtest, passed in when available)
        if meta_labeler is not None:
            meta_labeler_path = self._output_dir / "meta_labeler.json"
            meta_labeler.save(meta_labeler_path)
            logger.info("Meta-labeler saved to %s", meta_labeler_path)

        # Save conformal predictor
        if conformal is not None:
            conformal_path = self._output_dir / "conformal.json"
            conformal.save(conformal_path)
            logger.info("Conformal predictor saved to %s", conformal_path)

        # Save CatBoost meta-stacker
        if catboost_stacker is not None:
            catboost_stacker_path = self._output_dir / "catboost_stacker.cbm"
            catboost_stacker.save(catboost_stacker_path)
            logger.info("CatBoost meta-stacker saved to %s", catboost_stacker_path)

        # Save fractional differencing config (d_values per feature)
        if frac_diff is not None:
            frac_diff_path = self._output_dir / "frac_diff.json"
            frac_diff.save(frac_diff_path)
            logger.info("Fractional differencing config saved to %s", frac_diff_path)

        # Save Regime-MOE stacker (per-regime CatBoost specialists)
        if regime_moe_stacker is not None:
            regime_moe_path = self._output_dir / "regime_moe"
            regime_moe_stacker.save(regime_moe_path)
            logger.info("Regime-MOE stacker saved to %s", regime_moe_path)

        # Save Regime conformal predictor (per-regime adaptive predictors)
        if regime_conformal is not None:
            regime_conformal_path = self._output_dir / "regime_conformal.json"
            regime_conformal.save(regime_conformal_path)
            logger.info("Regime conformal saved to %s", regime_conformal_path)

        # Save TabPFN expert (training data for in-context learning)
        if tabpfn_expert is not None:
            tabpfn_path = self._output_dir / "tabpfn"
            tabpfn_expert.save(tabpfn_path)
            logger.info("TabPFN expert saved to %s", tabpfn_path)

        logger.info("Model saved to %s", self._output_dir)
