"""Equities model trainer -- XGBoost with Boruta+SHAP feature selection.

Training pipeline:
1. Load price + fundamental + LLM + insider data from parquet store
2. Build feature matrix using EquitiesFeatureExtractor
3. Create target:
   - "binary" mode: outperforms cross-sectional median (XGBClassifier)
   - "cross_sectional" mode: percentile rank regression (XGBRegressor)
4. Feature selection via BorutaSHAPSelector
5. Train XGBoost with walk-forward validation
6. Calibrate with VennAbers (binary) or evaluate with Rank IC (cross_sectional)
7. Save model artifacts

Usage:
    from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig
    config = EquitiesTrainerConfig(mode="cross_sectional", output_dir="models/equities_v4")
    trainer = EquitiesModelTrainer(config=config)
    trainer.train()
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def _pit_utc_ts(dt: Any) -> pd.Timestamp:
    """Coerce ``dt`` (naive datetime, tz-aware datetime, str, or
    ``pd.Timestamp``) to a UTC-aware ``pd.Timestamp``.

    Pandas 2.x strictness: ``pd.Timestamp(dt, tz="UTC")`` raises
    ``ValueError: Cannot pass a datetime or Timestamp with tzinfo with
    the tz parameter. Use tz_convert instead.`` when ``dt`` is already
    tz-aware. The training panel uses dates from heterogeneous sources
    (parquet files, runtime ``datetime.now(UTC)``, point-in-time iter
    walk), so the input can be either flavor. This helper handles both.
    """
    ts = pd.Timestamp(dt)
    return ts.tz_localize("UTC") if ts.tz is None else ts.tz_convert("UTC")


@dataclass
class EquitiesTrainerConfig:
    """Configuration for the equities model trainer.

    mode:
        "binary" - original binary classification (outperform median)
        "cross_sectional" - regression on percentile rank (Gu, Kelly & Xiu 2020)
    """

    data_dir: str = "data/equities"
    output_dir: str = "models/equities_v1"
    universe_file: str | None = None  # optional fixed ticker list (one per line)
    feature_allowlist_file: str | None = None  # optional feature list (one per line)
    mode: str = "cross_sectional"  # "binary" or "cross_sectional"
    target_horizon_days: int = 21  # 21 trading days ≈ 1 month
    sample_frequency_days: int = 5  # sample every Nth trading day (5=weekly)
    target_winsor_pct: float = 0.01  # clip per-date target tails before ranking
    sector_neutral: bool = True  # subtract sector median before ranking
    vol_adjust: bool = True  # divide returns by trailing vol before ranking
    nan_threshold: float = 0.50  # drop features with >50% NaN pre-Boruta
    model_type: str = "xgboost"  # "xgboost" or "lambdarank"
    train_years: int = 2  # shorter window adapts to regime shifts
    val_years: int = 1
    test_months: int = 12
    sample_weight_halflife_days: int = 90  # aggressive recency bias
    regime_weight_alpha: float = 0.0  # 0.0=disabled, 0.3-0.5=moderate regime upweight
    min_samples: int = 1000
    use_boruta: bool = True
    use_causal: bool = False  # PC algorithm post-Boruta pruning
    expanding_window: bool = False  # expanding vs fixed training window
    multi_horizon: bool = False  # train 63d+126d+252d ensemble
    quality_gate_pct: float = 0.0  # drop bottom N% on quality_composite (AQR: 0.20)
    residualize_target: bool = False  # strip FF5+Mom factor exposure from target
    rank_normalize: bool = False  # cross-sectional rank normalize features per date
    use_meta_features: bool = False  # add z-score/trend/instability meta-features
    meta_feature_top_n: int = 30  # number of top features to compute meta-features for
    options_nan_threshold: float = 0.70  # separate (higher) NaN threshold for options features
    compute_pbo: bool = False  # compute Probability of Backtest Overfitting post-training
    use_retrieval_features: bool = False  # RAFT: k-NN over historical cohorts
    retrieval_index_path: str = "models/raft_v1"  # where the FAISS index lives
    retrieval_k: int = 50  # neighbors per query

    # Deep learning expert toggles (Phase 2 alpha recovery plan)
    use_tft: bool = False  # Temporal Fusion Transformer expert
    use_autoencoder: bool = False  # Conditional autoencoder (Gu-Kelly-Xiu 2021)
    use_factor_timing: bool = False  # Factor timing macro overlay

    # Pillar 4 altdata toggle: when True, trainer hydrates BLS / AIS /
    # USPTO signals from their parquet stores (written by the
    # corresponding fetcher timers) and passes them into
    # EquitiesFeatureExtractor.extract(). When False (default), the
    # three signal dicts default to None and the new feature columns
    # are all NaN — production v7 retrains stay byte-identical.
    use_altdata_features: bool = False

    n_estimators: int = 500
    early_stopping_rounds: int = 50
    xgb_params: dict[str, Any] = field(
        default_factory=lambda: {
            "max_depth": 6,
            "learning_rate": 0.05,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "reg_alpha": 0.1,
            "reg_lambda": 1.5,
        }
    )

    @classmethod
    def value_preset(cls, **overrides: Any) -> EquitiesTrainerConfig:
        """Config preset for buy-and-hold value investing.

        126-day horizon (6 months), shallower trees, slower learning,
        and heavier regularization suited to fundamental value signals.
        """
        defaults = {
            "mode": "cross_sectional",
            "target_horizon_days": 126,
            "sample_frequency_days": 21,
            "sample_weight_halflife_days": 365,
            "sector_neutral": True,
            "vol_adjust": True,
            "train_years": 2,
            "val_years": 1,
            "test_months": 6,
            "n_estimators": 500,
            "early_stopping_rounds": 50,
            "xgb_params": {
                "max_depth": 4,
                "learning_rate": 0.03,
                "subsample": 0.7,
                "colsample_bytree": 0.7,
                "reg_alpha": 0.3,
                "reg_lambda": 2.0,
                "min_child_weight": 20,
            },
        }
        defaults.update(overrides)
        return cls(**defaults)  # type: ignore[arg-type]

    @classmethod
    def v8_alpha_preset(cls, **overrides: Any) -> EquitiesTrainerConfig:
        """Config preset for equities v8 — maximum alpha.

        Builds on v7's proven config (252d horizon, LambdaRank) and adds
        target residualization, rank normalization, and PBO validation.
        Meta-features and quality gate are off by default — enable
        individually after validating baseline IC lift.
        """
        defaults = {
            "mode": "cross_sectional",
            "target_horizon_days": 252,  # Match v7 production horizon
            "model_type": "lambdarank",
            "sample_frequency_days": 5,  # Match v7 (daily-ish sampling)
            "sample_weight_halflife_days": 365,
            "sector_neutral": True,
            "vol_adjust": True,
            "train_years": 2,  # Match v7
            "val_years": 1,
            "test_months": 12,
            "n_estimators": 500,  # Match v7
            "early_stopping_rounds": 50,
            "residualize_target": True,
            "rank_normalize": False,  # Enable after baseline validation
            "use_meta_features": False,  # Enable after baseline validation
            "meta_feature_top_n": 30,
            "quality_gate_pct": 0.0,  # Enable after baseline validation
            "options_nan_threshold": 0.70,
            "compute_pbo": True,
            "use_boruta": True,
            "use_causal": False,
            "xgb_params": {
                "max_depth": 6,  # Match v7
                "learning_rate": 0.05,  # Match v7
                "subsample": 0.8,  # Match v7
                "colsample_bytree": 0.8,  # Match v7
                "reg_alpha": 0.1,  # Match v7
                "reg_lambda": 1.5,  # Match v7
            },
        }
        defaults.update(overrides)
        return cls(**defaults)  # type: ignore[arg-type]


class EquitiesModelTrainer:
    """Train XGBoost model for stock outperformance prediction.

    Produces artifacts:
    - model.json: XGBClassifier for outperformance probability
    - feature_names.json: Ordered feature names used in training
    - feature_importance.json: Sorted feature importance
    - venn_abers.json: Venn-ABERS conformal calibrator
    - beta_cal.json: 3-param beta calibrator
    - metadata.json: Hyperparams, metrics, training info
    """

    MAX_WORKERS = 8

    def __init__(self, config: EquitiesTrainerConfig | None = None) -> None:
        self.config = config or EquitiesTrainerConfig()
        self.output_dir = Path(self.config.output_dir)

    def train(self, *, progress_cb: Any = None) -> dict[str, Any]:
        """Run the full training pipeline.

        Args:
            progress_cb: Optional callback(current, total) for progress.

        Returns:
            Dictionary with evaluation metrics.
        """
        import xgboost as xgb

        start_time = time.time()
        cfg = self.config
        is_cross_sectional = cfg.mode == "cross_sectional"

        # Step 1: Load data
        logger.info("Step 1/8: Loading data from parquet store...")
        from sibyl.domains.equities.data.store import EquityDataStore
        from sibyl.domains.equities.data.universe import EquityUniverse

        store = EquityDataStore(cfg.data_dir)
        universe = EquityUniverse()
        fixed_tickers: list[str] | None = None
        if cfg.universe_file:
            path = Path(cfg.universe_file)
            if not path.exists():
                raise ValueError(f"Universe file not found: {path}")
            fixed_tickers = [
                line.strip().upper()
                for line in path.read_text().splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            if not fixed_tickers:
                raise ValueError(f"Universe file is empty: {path}")
            logger.info("Using fixed universe from %s (%d tickers)", path, len(fixed_tickers))

        # Step 2: Build feature matrix + targets
        logger.info("Step 2/8: Building feature matrix (mode=%s)...", cfg.mode)
        feature_df, target_series = self._build_feature_matrix(
            store,
            universe,
            progress_cb=progress_cb,
            tickers=fixed_tickers,
        )

        if cfg.feature_allowlist_file:
            path = Path(cfg.feature_allowlist_file)
            if not path.exists():
                raise ValueError(f"Feature allowlist file not found: {path}")
            allow = [
                line.strip()
                for line in path.read_text().splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            if not allow:
                raise ValueError(f"Feature allowlist file is empty: {path}")
            before = len(feature_df.columns)
            allow_set = set(allow)
            keep_cols = [c for c in feature_df.columns if c in allow_set]
            if len(keep_cols) < 10:
                raise ValueError(f"Allowlist kept too few features ({len(keep_cols)}).")
            feature_df = feature_df[keep_cols]
            logger.info(
                "Applied feature allowlist %s: %d -> %d features",
                path,
                before,
                len(keep_cols),
            )

        # Quality exclusion gate (AQR: "avoiding the worst > distinguishing good from great")
        if cfg.quality_gate_pct > 0 and "quality_composite" in feature_df.columns:
            before = len(feature_df)
            # Per-date quality threshold: exclude bottom N% within each date slice
            qc = feature_df["quality_composite"]
            # Group by date level of the MultiIndex (ticker, date)
            date_level = (
                feature_df.index.get_level_values("date")
                if "date" in feature_df.index.names
                else None
            )
            if date_level is not None:
                thresholds = feature_df.groupby(level="date")["quality_composite"].transform(
                    lambda s: s.quantile(cfg.quality_gate_pct)
                )
                mask = qc >= thresholds
            else:
                threshold = qc.quantile(cfg.quality_gate_pct)
                mask = qc >= threshold
            # Also keep rows where quality_composite is NaN (don't penalize missing data)
            mask = mask | qc.isna()
            feature_df = feature_df.loc[mask]
            target_series = target_series.loc[feature_df.index]
            after = len(feature_df)
            logger.info(
                "Quality gate (bottom %.0f%%): %d -> %d samples (dropped %d)",
                cfg.quality_gate_pct * 100,
                before,
                after,
                before - after,
            )

        if len(feature_df) < cfg.min_samples:
            raise ValueError(
                f"Insufficient data: {len(feature_df)} samples "
                f"(minimum {cfg.min_samples}). Ingest more data first."
            )

        logger.info(
            "Feature matrix: %d samples x %d features",
            len(feature_df),
            len(feature_df.columns),
        )

        # Step 3: Walk-forward split
        logger.info("Step 3/8: Walk-forward temporal split...")
        X_train, X_val_es, X_val_cal, X_test, y_train, y_val_es, y_val_cal, y_test = (
            self._walk_forward_split(feature_df, target_series)
        )

        logger.info(
            "Split: %d train, %d val_es, %d val_cal, %d test",
            len(X_train),
            len(X_val_es),
            len(X_val_cal),
            len(X_test),
        )

        # Replace inf with NaN -- XGBoost handles NaN natively
        X_train = X_train.replace([np.inf, -np.inf], np.nan)
        X_val_es = X_val_es.replace([np.inf, -np.inf], np.nan)
        X_val_cal = X_val_cal.replace([np.inf, -np.inf], np.nan)
        X_test = X_test.replace([np.inf, -np.inf], np.nan)

        # Step 3b: Meta-features added BEFORE Boruta (needs raw values).
        # Rank normalization applied AFTER Boruta (preserves Boruta signal detection).

        # Step 3c: Feature meta-features (v8 alpha lever)
        if cfg.use_meta_features:
            logger.info(
                "Adding meta-features for top %d features...",
                cfg.meta_feature_top_n,
            )
            X_train, X_val_es, X_val_cal, X_test = self._add_meta_features(
                X_train,
                X_val_es,
                X_val_cal,
                X_test,
                top_n=cfg.meta_feature_top_n,
            )

        # Step 4: Sample weights (exponential decay + optional regime conditioning)
        logger.info("Step 4/8: Computing sample weights...")
        sample_weights = self._exponential_weights(
            X_train.index.get_level_values("date"),
            cfg.sample_weight_halflife_days,
        )

        # Regime-conditional weighting: upweight same-regime training samples
        if cfg.regime_weight_alpha > 0.0 and "regime_state" in X_train.columns:
            train_dates = X_train.index.get_level_values("date")
            # Build regime series from training data
            regime_col = X_train["regime_state"].copy()
            regime_col.index = train_dates
            regime_series = regime_col.dropna().astype(int)

            if not regime_series.empty:
                # Current regime = regime at test-period start
                test_dates = X_test.index.get_level_values("date")
                test_start = test_dates.min()

                # Get regime at test start from the regime column
                pre_test = regime_series[regime_series.index <= test_start]
                if not pre_test.empty:
                    current_regime = int(pre_test.iloc[-1])
                    regime_multipliers = self._compute_regime_weights(
                        train_dates,
                        regime_series,
                        current_regime,
                        cfg.regime_weight_alpha,
                    )
                    sample_weights = sample_weights * regime_multipliers

        # Step 5a: Pre-Boruta NaN column pruning
        # Drop features that are >nan_threshold NaN in training set.
        # Options/IV features use a separate, more permissive threshold
        # since many stocks lack liquid options data.
        OPTIONS_FEATURE_PREFIXES = (
            "iv_",
            "options_",
            "uw_premium",
            "uw_max_pain",
            "uw_oi_",
            "uw_options_",
            "uw_gamma",
            "uw_seasonality",
            "pc_ratio",
        )
        feature_names = list(X_train.columns)
        nan_frac = X_train.isna().mean()

        sparse_cols = []
        for col in feature_names:
            frac = nan_frac[col]
            is_options = any(col.startswith(p) for p in OPTIONS_FEATURE_PREFIXES)
            threshold = cfg.options_nan_threshold if is_options else cfg.nan_threshold
            if frac > threshold:
                sparse_cols.append(col)

        # Capture per-feature health BEFORE pruning so the saved artifact
        # records the pre-prune state. Future runs compare this to detect
        # silent degradation — a feature that suddenly crosses from
        # <10% NaN to >50% NaN is the FMP-field-migration class of bug
        # (see #304 / task #66). Without this artifact the prune step's
        # INFO log was the only signal — too easy to miss.
        # Distribution stats per feature (#69 — catches the wrong-value
        # class of bug that NaN-rate alone misses). The 2026-05-21 PR
        # #304's 300x-scaled fmp_fcf_yield_ttm wasn't NaN — it was just
        # wrong-by-300x (FMP's per-share dollar amount substituted for
        # the yield). NaN-rate looked fine. Distribution-vs-prior would
        # have flagged it: a feature whose mean jumps from 0.03 to 8.78
        # between runs is suspicious regardless of NaN coverage.
        #
        # Skip stats for non-numeric columns (categoricals via dtype.kind
        # not in 'fc'). pandas describe() returns NaN for all-NaN cols;
        # bound the result to JSON-serializable floats only.
        sparse_cols_set = set(sparse_cols)
        self._feature_health: dict[str, dict[str, Any]] = {}
        for col in feature_names:
            entry: dict[str, Any] = {
                "nan_rate": float(nan_frac[col]),
                "kept": col not in sparse_cols_set,
                "is_options": any(col.startswith(p) for p in OPTIONS_FEATURE_PREFIXES),
            }
            # Distribution stats — only for numeric, non-all-NaN columns.
            series = X_train[col]
            if series.dtype.kind in ("f", "i") and series.notna().any():
                desc = series.describe(percentiles=[0.01, 0.5, 0.99])

                # describe() can return numpy scalars or NaN; coerce to
                # plain float and drop non-finite (else JSON serialization
                # fails or downstream diff math breaks).
                def _to_float(x: Any) -> float | None:
                    try:
                        v = float(x)
                    except (TypeError, ValueError):
                        return None
                    return v if v == v and v not in (float("inf"), float("-inf")) else None

                entry["mean"] = _to_float(desc.get("mean"))
                entry["std"] = _to_float(desc.get("std"))
                entry["min"] = _to_float(desc.get("min"))
                entry["max"] = _to_float(desc.get("max"))
                entry["p1"] = _to_float(desc.get("1%"))
                entry["p50"] = _to_float(desc.get("50%"))
                entry["p99"] = _to_float(desc.get("99%"))
            self._feature_health[col] = entry

        if sparse_cols:
            logger.info(
                "Pruning %d/%d features with >NaN threshold: %s",
                len(sparse_cols),
                len(feature_names),
                sparse_cols[:10],  # log first 10 as sample
            )
            keep_cols = [c for c in feature_names if c not in sparse_cols]
            X_train = X_train[keep_cols]
            X_val_es = X_val_es[keep_cols]
            X_val_cal = X_val_cal[keep_cols]
            X_test = X_test[keep_cols]
            feature_names = keep_cols

        # Step 5b: Feature selection via Boruta+SHAP
        boruta_result = None

        if cfg.use_boruta:
            logger.info("Step 5/8: Running Boruta+SHAP feature selection...")
            try:
                from sibyl.learning.boruta_shap import BorutaSHAPSelector

                selector = BorutaSHAPSelector(
                    n_iterations=20,
                    mode="regression" if is_cross_sectional else "classification",
                )
                boruta_result = selector.run(
                    X_train.values,
                    y_train.values,
                    feature_names=feature_names,
                )
                selected = boruta_result.selected
                if len(selected) >= 10:
                    logger.info(
                        "Boruta selected %d/%d features (rejected %d, tentative %d)",
                        len(selected),
                        len(feature_names),
                        len(boruta_result.rejected),
                        len(boruta_result.tentative),
                    )
                    feature_names = selected
                    X_train = X_train[feature_names]
                    X_val_es = X_val_es[feature_names]
                    X_val_cal = X_val_cal[feature_names]
                    X_test = X_test[feature_names]
                else:
                    logger.warning(
                        "Boruta selected only %d features, keeping all %d",
                        len(selected),
                        len(feature_names),
                    )
            except Exception:
                logger.warning(
                    "Boruta feature selection failed, using all features",
                    exc_info=True,
                )
        else:
            logger.info("Step 5/8: Skipping Boruta (disabled)...")

        # Step 5b: Causal feature selection (optional post-Boruta pruning)
        if cfg.use_causal and len(feature_names) > 5:
            try:
                from sibyl.learning.causal_selector import CausalFeatureSelector

                logger.info(
                    "Step 5b: Causal feature selection (PC algorithm, %d features)...",
                    len(feature_names),
                )
                causal_selector = CausalFeatureSelector()
                causal_result = causal_selector.select(
                    X_train[list(feature_names)],
                    y_train,
                )
                causal_features = causal_result.causal_features
                if causal_features and len(causal_features) >= 5:
                    n_before = len(feature_names)
                    feature_names = list(causal_features)
                    X_train = X_train[feature_names]
                    X_val_es = X_val_es[feature_names]
                    X_test = X_test[feature_names]
                    X_val_cal = X_val_cal[feature_names]
                    logger.info(
                        "Causal selection: %d → %d features",
                        n_before,
                        len(feature_names),
                    )
                else:
                    logger.info("Causal selection returned < 5 features, keeping Boruta set")
            except Exception:
                logger.warning(
                    "Causal feature selection failed, keeping current set",
                    exc_info=True,
                )

        # Step 5c: Cross-sectional rank normalization (v8 alpha lever)
        # Applied AFTER Boruta so feature selection uses raw signal magnitudes.
        # Tree models (LightGBM/XGBoost) handle rank-normalized data natively.
        if cfg.rank_normalize:
            logger.info("Applying cross-sectional rank normalization (post-Boruta)...")
            for df_split in [X_train, X_val_es, X_val_cal, X_test]:
                if "date" in df_split.index.names:
                    cols = list(feature_names)
                    valid_cols = [c for c in cols if c in df_split.columns]
                    if valid_cols:
                        ranked = df_split[valid_cols].groupby(level="date").rank(pct=True)
                        df_split[valid_cols] = ranked

        # Step 6: Train model
        is_lambdarank = cfg.model_type == "lambdarank"

        if is_lambdarank and is_cross_sectional:
            logger.info("Step 6/8: Training LightGBM LambdaRank (NDCG)...")
            model = self._train_lambdarank(
                X_train,
                y_train,
                X_val_es,
                y_val_es,
                sample_weights,
                list(feature_names),
            )
        else:
            params = {
                **cfg.xgb_params,
                "n_estimators": cfg.n_estimators,
                "n_jobs": -1,  # use all CPU cores
                "tree_method": "hist",  # fastest for CPU training
            }

            if is_cross_sectional:
                logger.info("Step 6/8: Training XGBoost regressor (cross-sectional rank)...")
                model = xgb.XGBRegressor(
                    **params,
                    early_stopping_rounds=cfg.early_stopping_rounds,
                    random_state=42,
                    eval_metric="rmse",
                    objective="reg:squarederror",
                )
            else:
                logger.info("Step 6/8: Training XGBoost classifier (binary)...")
                model = xgb.XGBClassifier(
                    **params,
                    early_stopping_rounds=cfg.early_stopping_rounds,
                    random_state=42,
                    eval_metric="logloss",
                )

            self._fit_with_early_stopping(
                model,
                X_train,
                y_train,
                X_val_es,
                y_val_es,
                sample_weight=sample_weights,
            )

        # Step 7: Calibrate / Evaluate
        venn_abers = None
        beta_cal = None

        if is_cross_sectional:
            logger.info("Step 7/8: Computing Rank IC on validation set...")
            # No calibration needed for regression - evaluate with Rank IC
        else:
            logger.info("Step 7/8: Calibrating predictions...")
            val_cal_probs = model.predict_proba(X_val_cal)[:, 1]
            venn_abers = self._fit_venn_abers(val_cal_probs, y_val_cal.values)
            beta_cal = self._fit_beta_calibration(val_cal_probs, y_val_cal.values)

        # Step 8: Evaluate on test set
        logger.info("Step 8/8: Evaluating on test set...")
        if is_cross_sectional:
            metrics = self._evaluate_cross_sectional(model, X_test, y_test)
        else:
            metrics = self._evaluate(model, X_test, y_test)

        # Feature importance
        feature_importance = {
            f: float(v) for f, v in zip(feature_names, model.feature_importances_)
        }

        # PBO validation (v8: hard gate against overfitting)
        if cfg.compute_pbo:
            logger.info("Computing PBO (Probability of Backtest Overfitting)...")
            pbo_result = self._compute_pbo(
                model,
                X_train,
                y_train,
                list(feature_names),
                sample_weights,
            )
            pbo_val = pbo_result.get("pbo")
            metrics["pbo"] = pbo_val
            metrics["pbo_n_splits"] = pbo_result.get("n_splits", 0)
            if pbo_val is not None and float(pbo_val) >= 0.50:
                logger.warning(
                    "PBO GATE FAILED: %.3f >= 0.50. Model saved but flagged.",
                    pbo_result["pbo"],
                )
                metrics["pbo_gate_passed"] = False
            else:
                metrics["pbo_gate_passed"] = True

        # Record v8 config flags in metrics for provenance
        metrics["residualize_target"] = cfg.residualize_target
        metrics["rank_normalize"] = cfg.rank_normalize
        metrics["use_meta_features"] = cfg.use_meta_features
        metrics["quality_gate_pct"] = cfg.quality_gate_pct

        # Save artifacts
        self._save_artifacts(
            classifier=model,
            feature_names=feature_names,
            feature_importance=feature_importance,
            venn_abers=venn_abers,
            beta_cal=beta_cal,
            metrics=metrics,
            boruta_result=boruta_result,
            n_features_original=len(feature_df.columns),
            training_time=time.time() - start_time,
        )

        # Slice E1: dump the cross-sectional panel for downstream consumers
        # (DL-expert orchestrator at sibyl.domains.equities.dl_experts.train_all).
        # Best-effort — failures here don't break v7 retrain.
        self._dump_training_panel(feature_df, store)

        if is_cross_sectional:
            logger.info(
                "Training complete (cross-sectional): Rank IC=%.4f, "
                "IC IR=%.2f, NDCG=%.4f, L/S=%.4f, %d features, saved to %s",
                metrics.get("rank_ic", 0.0),
                metrics.get("rank_ic_ir", 0.0),
                metrics.get("ndcg", 0.0),
                metrics.get("long_short_return", 0.0),
                len(feature_names),
                self.output_dir,
            )
        else:
            logger.info(
                "Training complete: accuracy=%.1f%%, AUC=%.3f, Brier=%.4f, "
                "%d features, saved to %s",
                metrics["accuracy"] * 100,
                metrics["auc"],
                metrics["brier"],
                len(feature_names),
                self.output_dir,
            )

        # Phase 2: Train optional deep learning experts
        self._train_dl_experts(X_train, y_train, feature_names)

        # Multi-horizon blend: train additional horizon models as siblings
        if cfg.multi_horizon:
            self._train_multi_horizon_siblings(store, universe, fixed_tickers)

        return metrics

    def _train_multi_horizon_siblings(
        self,
        store: Any,
        universe: Any,
        tickers: list[str] | None,
    ) -> None:
        """Train companion horizon models for ensemble blending.

        When the primary model is 252d (value backbone), trains a 63d
        model (earnings catalyst overlay) as a sibling directory.
        The HorizonEnsemble auto-discovers these at inference time.
        """
        cfg = self.config
        primary_h = cfg.target_horizon_days

        # Define sibling horizons based on primary. For the v9/E2 multi-
        # horizon shadow (task #37) we want 21d + 63d as siblings of the
        # canonical 252d so the operator can compare monthly + quarterly
        # alongside annual on a single --multi-horizon invocation.
        if primary_h >= 252:
            siblings = [21, 63]  # E2 shadow slate
        elif primary_h >= 126:
            siblings = [21, 252]
        else:
            siblings = [63, 126, 252]

        base_dir = Path(cfg.output_dir)

        for horizon in siblings:
            sibling_dir = base_dir.parent / f"{base_dir.name}_{horizon}d"
            logger.info(
                "Multi-horizon: training %dd sibling model -> %s",
                horizon,
                sibling_dir,
            )

            try:
                sibling_config = EquitiesTrainerConfig(
                    data_dir=cfg.data_dir,
                    output_dir=str(sibling_dir),
                    universe_file=cfg.universe_file,
                    feature_allowlist_file=cfg.feature_allowlist_file,
                    mode=cfg.mode,
                    target_horizon_days=horizon,
                    model_type=cfg.model_type,
                    use_boruta=cfg.use_boruta,
                    expanding_window=cfg.expanding_window,
                    use_causal=cfg.use_causal,
                    quality_gate_pct=cfg.quality_gate_pct,
                    multi_horizon=False,  # prevent recursion
                )
                sibling_trainer = EquitiesModelTrainer(config=sibling_config)
                sibling_metrics = sibling_trainer.train()
                logger.info(
                    "Multi-horizon %dd done: Rank IC=%.4f",
                    horizon,
                    sibling_metrics.get("rank_ic", 0.0),
                )
            except Exception:
                logger.warning("Multi-horizon %dd training failed", horizon, exc_info=True)

    def _build_feature_matrix(
        self,
        store: Any,
        universe: Any,
        *,
        progress_cb: Any = None,
        tickers: list[str] | None = None,
    ) -> tuple[pd.DataFrame, pd.Series]:
        """Build (ticker x date) feature matrix with forward-return targets.

        Args:
            store: EquityDataStore instance.
            universe: EquityUniverse instance.
            progress_cb: Optional callback for progress.
            tickers: Optional override for tickers to process.

        Returns:
            (feature_df, target_series) with MultiIndex (ticker, date).
        """
        from sibyl.domains.equities.data.congressional_fetcher import (
            CongressionalFetcher,
        )
        from sibyl.domains.equities.data.institutional_fetcher import (
            InstitutionalFetcher,
        )
        from sibyl.domains.equities.data.news_fetcher import EquityNewsFetcher
        from sibyl.domains.equities.data.options_flow_fetcher import (
            OptionsFlowFetcher,
        )
        from sibyl.domains.equities.data.short_interest_fetcher import (
            ShortInterestFetcher,
        )
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        extractor = EquitiesFeatureExtractor()
        tickers = tickers if tickers is not None else universe.get_tickers()
        horizon = self.config.target_horizon_days

        # UW market-wide tide (single file, not per-ticker). Loaded once
        # and PIT-filtered per date inside the ticker loop.
        try:
            uw_market_tide_df = store.load_uw_market_tide()
        except Exception:
            uw_market_tide_df = pd.DataFrame()

        # Tier-1-3 fan-out cross-ticker loads (ADR-004). All optional —
        # any missing parquet returns empty DataFrame and the per-date
        # PIT lookups produce NaN signal dicts.
        try:
            fmp_dividends_df = store.load_fmp_dividends_calendar()
        except Exception:
            fmp_dividends_df = pd.DataFrame()
        try:
            fmp_splits_df = store.load_fmp_splits_calendar()
        except Exception:
            fmp_splits_df = pd.DataFrame()
        try:
            # Load but ignore the result for now — the IPO calendar feature
            # extractor isn't wired into per-ticker bucketing yet. Calling
            # the loader keeps the parquet warm + surfaces missing-file
            # errors at training time rather than first-prediction time.
            _ = store.load_fmp_ipos_calendar()
        except Exception:
            pass
        try:
            finnhub_earnings_df = store.load_finnhub_earnings_calendar()
        except Exception:
            finnhub_earnings_df = pd.DataFrame()

        # Pre-bucket cross-ticker calendars by symbol so per-ticker
        # lookups are O(1) hash hits inside the date loop instead of
        # O(N_calendar) filters.
        finnhub_earnings_by_ticker: dict[str, list[dict]] = {}
        if not finnhub_earnings_df.empty:
            for sym, group in finnhub_earnings_df.groupby("symbol"):
                finnhub_earnings_by_ticker[str(sym).upper()] = group.to_dict("records")

        fmp_dividends_by_ticker: dict[str, pd.DataFrame] = {}
        if not fmp_dividends_df.empty:
            for sym, group in fmp_dividends_df.groupby("symbol"):
                fmp_dividends_by_ticker[str(sym).upper()] = group

        fmp_splits_by_ticker: dict[str, pd.DataFrame] = {}
        if not fmp_splits_df.empty:
            for sym, group in fmp_splits_df.groupby("symbol"):
                fmp_splits_by_ticker[str(sym).upper()] = group

        # uw_etf_passive: aggregate weights across the ETF universe per holding.
        # Done here once (not per ticker) — the result is a {ticker: features} map
        # we look up by symbol in the per-date loop.
        uw_etf_passive_by_ticker: dict[str, dict[str, float]] = {}
        try:
            from sibyl.domains.equities.data.uw_etf_holdings_fetcher import (
                UWETFHoldingsFetcher,
            )
            from sibyl.domains.equities.ingestion import EquityIngestion as _EI

            per_etf_holdings: dict[str, list[dict]] = {}
            for etf in _EI._ETF_UNIVERSE:
                try:
                    df = store.load_uw_etf_holdings(etf)
                    if not df.empty:
                        # PIT not needed here — passive exposure is current-state
                        # at training time; we'll PIT-filter inside the loop only
                        # if drift becomes an issue. For now use latest snapshot.
                        latest_date = df["date"].max()
                        latest = df[df["date"] == latest_date]
                        per_etf_holdings[etf] = latest.to_dict("records")
                except Exception:
                    continue
            # For each holding-ticker, sum weights across ETFs
            unique_holdings: set[str] = set()
            for rows in per_etf_holdings.values():
                for r in rows:
                    h = str(r.get("holding_ticker", "")).upper()
                    if h:
                        unique_holdings.add(h)
            for h in unique_holdings:
                uw_etf_passive_by_ticker[h] = UWETFHoldingsFetcher.aggregate_passive_exposure(
                    per_etf_holdings, h
                )
        except Exception:
            logger.debug("uw_etf_passive aggregation skipped", exc_info=True)

        # Pillar-4 altdata (BLS / AIS / USPTO). When the trainer config
        # enables it, hydrate signals from data/equities/altdata/ —
        # otherwise the bundle is empty and the extractor's NaN defaults
        # take over (preserves byte-identical v7 retrains).
        altdata_bundle = None
        if self.config.use_altdata_features:
            from sibyl.domains.equities.altdata_loader import AltdataBundle

            altdata_bundle = AltdataBundle.from_root(Path("data/equities/altdata"))
            if altdata_bundle.is_empty():
                logger.warning(
                    "use_altdata_features=True but data/equities/altdata/ "
                    "yielded no signals; check ingest_equities_altdata timer"
                )

        # Load FRED macro DataFrames once (shared across all tickers).
        # The extractor's _latest_value() handles point-in-time filtering.
        fred_macro: dict[str, pd.DataFrame] | None = None
        try:
            from sibyl.domains.shared.macro_provider import MacroDataProvider

            # was data/crypto (C3 missed in trainer)
            macro_provider = MacroDataProvider(data_dir="data/equities")
            fred_macro = macro_provider.load() or None
        except Exception:
            logger.debug("FRED macro data unavailable for training", exc_info=True)

        # Fit regime feature provider on SPY + sector ETFs (shared across all tickers)
        regime_provider = None
        spy_prices = pd.DataFrame()
        sector_etf_dict: dict[str, Any] = {}
        try:
            from sibyl.domains.equities.regime_features import (
                SECTOR_ETFS,
                EquitiesRegimeFeatureProvider,
            )

            spy_prices = store.load_prices("SPY")
            for etf in SECTOR_ETFS:
                try:
                    etf_prices = store.load_prices(etf)
                    if not etf_prices.empty and len(etf_prices) >= 60:
                        sector_etf_dict[etf] = etf_prices
                except Exception:
                    pass

            if not spy_prices.empty and len(spy_prices) >= 60 and len(sector_etf_dict) >= 4:
                regime_provider = EquitiesRegimeFeatureProvider()
                regime_provider.fit(spy_prices, sector_etf_dict)
                logger.info("Regime feature provider fitted (%d sector ETFs)", len(sector_etf_dict))
        except Exception:
            logger.debug("Regime features unavailable", exc_info=True)

        all_rows: list[dict[str, Any]] = []
        ticker_returns: dict[str, pd.Series] = {}  # ticker -> date-indexed fwd returns
        ticker_daily_vol: dict[str, pd.Series] = {}  # ticker -> date-indexed trailing vol

        # v6: Cross-ticker context for peer momentum
        ticker_rets_1m: dict[str, pd.Series] = {}
        ticker_rets_3m: dict[str, pd.Series] = {}
        ticker_pe: dict[str, pd.Series] = {}
        ticker_peers: dict[str, list[str]] = {}

        total = len(tickers)
        logger.info("Pre-calculating cross-ticker data...")
        for t in tickers:
            p = store.load_prices(t)
            if p.empty:
                continue
            c = p.sort_values("date").set_index("date")["close"]
            ticker_rets_1m[t] = c.pct_change(21)
            ticker_rets_3m[t] = c.pct_change(63)

            f = store.load_fundamentals(t)
            if f is not None and not f.empty and "pe" in f.columns:
                ticker_pe[t] = f.sort_values("date").set_index("date")["pe"]

            peers_df = store.load_peers(t)
            if not peers_df.empty:
                ticker_peers[t] = peers_df["peer"].tolist()

        for i, ticker in enumerate(tickers):
            if progress_cb:
                progress_cb(i, total)

            prices = store.load_prices(ticker)
            if prices.empty or len(prices) < horizon + 30:
                logger.debug(
                    "Skipping %s: insufficient price data (%d rows, horizon=%d)",
                    ticker,
                    len(prices),
                    horizon,
                )
                continue

            fundamentals = store.load_fundamentals(ticker)
            earnings = store.load_earnings(ticker)
            insider = store.load_insider_txns(ticker)

            # LLM analyses are optional
            try:
                analyses = store.load_analyses(ticker)
            except Exception:
                analyses = pd.DataFrame()

            # Tier 2/3 data sources
            news_df = store.load_news(ticker)
            institutional_df = store.load_institutional(ticker)
            short_df = store.load_short_interest(ticker)
            estimates_df = store.load_estimates(ticker)
            options_df = store.load_options_flow(ticker)
            congressional_df = store.load_congressional(ticker)
            grades_df = store.load_grades(ticker)
            growth_df = store.load_growth(ticker)

            # Unusual Whales (UW) per-ticker frames — loaded once, PIT-sliced
            # per date in the loop below. All 7 loaders exist and return
            # empty DataFrames on missing tickers, so exception-handling is
            # only defensive against store-level failures (schema drift).
            try:
                uw_flow_df = store.load_uw_flow(ticker)
            except Exception:
                uw_flow_df = pd.DataFrame()
            try:
                uw_congressional_df = store.load_uw_congressional(ticker)
            except Exception:
                uw_congressional_df = pd.DataFrame()
            try:
                uw_insider_df = store.load_uw_insider(ticker)
            except Exception:
                uw_insider_df = pd.DataFrame()
            try:
                uw_greeks_df = store.load_uw_greeks(ticker)
            except Exception:
                uw_greeks_df = pd.DataFrame()
            try:
                uw_volatility_df = store.load_uw_volatility(ticker)
            except Exception:
                uw_volatility_df = pd.DataFrame()
            try:
                uw_shorts_df = store.load_uw_shorts(ticker)
            except Exception:
                uw_shorts_df = pd.DataFrame()

            # Tier-1-3 per-ticker loads (ADR-004)
            try:
                uw_insider_flow_df = store.load_uw_insider_flow(ticker)
            except Exception:
                uw_insider_flow_df = pd.DataFrame()
            try:
                sec_8k_df = store.load_sec_8k_events(ticker)
            except Exception:
                sec_8k_df = pd.DataFrame()
            try:
                sec_13d_df = store.load_sec_13d_filings(ticker)
            except Exception:
                sec_13d_df = pd.DataFrame()

            # Price targets and financial scores (per-ticker)
            try:
                price_targets_df = store.load_price_targets(ticker)
            except Exception:
                price_targets_df = pd.DataFrame()
            try:
                financial_scores_df = store.load_financial_scores(ticker)
            except Exception:
                financial_scores_df = pd.DataFrame()

            # FMP value bundle (DCF, EV, dividends, TTM ratios+metrics,
            # owner earnings, ratings) — 25 features via _FMP_VALUE_KEYS
            # in extractor.py:443. Pre-2026-05-21 the extractor accepted
            # `fmp_value_signals` but the trainer never passed it: every
            # trained equities model had 25 silently-NaN value features.
            # Caught by the post-#304 retrain — the FMP fetcher fix
            # corrected the values, the ingest job wrote them to
            # data/equities/fmp_value/<ticker>.parquet, but the
            # feature_health.json artifact still showed fmp_roe_ttm /
            # fmp_roa_ttm / fmp_fcf_yield_ttm at 100% NaN.
            try:
                fmp_value_df = store.load_fmp_value(ticker)
            except Exception:
                fmp_value_df = pd.DataFrame()

            # Compute forward returns for target creation
            prices_sorted = prices.sort_values("date").reset_index(drop=True)
            closes = prices_sorted.set_index("date")["close"]
            fwd_return = closes.shift(-horizon) / closes - 1.0
            fwd_return = fwd_return.dropna()
            if fwd_return.empty:
                logger.warning(
                    "Skipping %s: no forward returns (len=%d, horizon=%d)",
                    ticker,
                    len(closes),
                    horizon,
                )
                continue
            ticker_returns[ticker] = fwd_return

            # Pre-compute trailing 60-day realized vol for vol-adjustment
            if self.config.vol_adjust:
                daily_ret = closes.pct_change().dropna()
                ticker_daily_vol[ticker] = daily_ret.rolling(60, min_periods=10).std()

            # Sample dates: subsample to reduce autocorrelation.
            # With 21-day forward returns, consecutive daily samples
            # overlap by 20/21 = 95%.  Sampling every N-th trading day
            # yields informationally independent observations.
            all_dates = fwd_return.index.tolist()
            step = max(1, self.config.sample_frequency_days)
            sample_dates = all_dates[::step]

            for dt in sample_dates:
                # Filter data up to this date for point-in-time correctness
                prices_pit = prices[prices["date"] <= dt]
                fund_pit = (
                    fundamentals[fundamentals["date"] <= dt]
                    if not fundamentals.empty
                    else fundamentals
                )
                _earn_pit = earnings[earnings["date"] <= dt] if not earnings.empty else earnings

                # Insider: look back 90 days for activity
                if not insider.empty:
                    insider_pit = insider[
                        (insider["date"] <= dt) & (insider["date"] >= dt - pd.Timedelta(days=90))
                    ]
                    insider_signals = self._summarize_insider(insider_pit)
                else:
                    insider_signals = None

                # LLM analysis: most recent before this date
                llm_analysis = None
                if not analyses.empty:
                    recent = analyses[analyses["date"] <= dt]
                    if not recent.empty:
                        latest = recent.iloc[-1]
                        llm_analysis = {
                            "signal": latest.get("signal"),
                            "confidence": latest.get("confidence"),
                        }

                # News signals (point-in-time)
                news_signals = None
                if not news_df.empty:
                    news_pit = news_df[news_df["date"] <= dt]
                    if not news_pit.empty:
                        news_signals = EquityNewsFetcher.compute_news_signals(
                            news_pit.to_dict("records")
                        )

                # Institutional signals (point-in-time)
                inst_signals = None
                if not institutional_df.empty:
                    inst_pit = institutional_df[institutional_df["date"] <= dt]
                    if not inst_pit.empty:
                        inst_signals = InstitutionalFetcher.compute_institutional_signals(
                            inst_pit.to_dict("records")
                        )

                # Ownership composite (insider + institutional)
                ownership_composite = None
                if not insider.empty:
                    from sibyl.domains.equities.ownership_signals import (
                        OwnershipSignalGenerator,
                    )

                    _own_gen = OwnershipSignalGenerator()
                    _insider_full = insider[insider["date"] <= dt]
                    _inst_full = (
                        institutional_df[institutional_df["date"] <= dt]
                        if not institutional_df.empty
                        else None
                    )
                    if not _insider_full.empty:
                        try:
                            own_sig = _own_gen.compute(
                                _insider_full,
                                _inst_full,
                                as_of_date=str(dt.date()) if hasattr(dt, "date") else str(dt),
                            )
                            ownership_composite = {
                                "ownership_buy_ratio": own_sig.insider_buy_ratio,
                                "ownership_net_shares": own_sig.insider_net_shares,
                                "ownership_institutional_change": own_sig.institutional_change,
                                "ownership_n_buyers": own_sig.n_institutional_buyers,
                                "ownership_n_sellers": own_sig.n_institutional_sellers,
                                "ownership_hhi": own_sig.concentration_hhi,
                                "ownership_smart_flow": own_sig.smart_money_flow,
                                "ownership_composite": own_sig.composite_signal,
                            }
                        except Exception:
                            logger.debug("Ownership signal failed for %s", ticker, exc_info=True)

                # Short interest signals (point-in-time)
                short_signals = None
                if not short_df.empty:
                    short_pit = short_df[short_df["date"] <= dt]
                    if not short_pit.empty:
                        short_signals = ShortInterestFetcher.compute_short_signals(
                            short_pit.to_dict("records")
                        )

                # Estimates data (most recent before this date)
                estimates_data = None
                if not estimates_df.empty:
                    est_pit = estimates_df[estimates_df["date"] <= dt]
                    if not est_pit.empty:
                        estimates_data = est_pit.sort_values("date").iloc[-1].to_dict()

                # Options flow (most recent before this date)
                options_flow = None
                if not options_df.empty:
                    opt_pit = options_df[options_df["date"] <= dt]
                    if not opt_pit.empty:
                        options_flow = OptionsFlowFetcher.compute_options_signals(
                            opt_pit.sort_values("date").iloc[-1].to_dict()
                        )

                # Congressional signals (point-in-time)
                cong_signals = None
                if not congressional_df.empty:
                    cong_pit = congressional_df[congressional_df["date"] <= dt]
                    if not cong_pit.empty:
                        cong_signals = CongressionalFetcher.compute_congressional_signals(
                            cong_pit.to_dict("records")
                        )

                # Price target (point-in-time)
                pt_data = None
                if not price_targets_df.empty:
                    pt_pit = price_targets_df[price_targets_df["date"] <= dt]
                    if not pt_pit.empty:
                        pt_data = pt_pit.sort_values("date").iloc[-1].to_dict()

                # Financial scores (point-in-time)
                fs_data = None
                if not financial_scores_df.empty:
                    fs_pit = financial_scores_df[financial_scores_df["date"] <= dt]
                    if not fs_pit.empty:
                        latest_fs = fs_pit.sort_values("date").iloc[-1]
                        fs_data = {
                            "altman_z": latest_fs.get("altman_z"),
                            "piotroski_f": latest_fs.get("piotroski_f"),
                            "interest_coverage": latest_fs.get("interest_coverage"),
                        }

                # Grades signals (point-in-time)
                grades_signals = None
                if not grades_df.empty:
                    grades_pit = grades_df[grades_df["date"] <= dt]
                    if not grades_pit.empty:
                        from sibyl.domains.equities.data.grades_fetcher import GradesFetcher

                        grades_signals = GradesFetcher.compute_grades_signals(
                            grades_pit.to_dict("records")
                        )

                # Growth signals (point-in-time)
                growth_signals = None
                if not growth_df.empty:
                    growth_pit = growth_df[growth_df["date"] <= dt]
                    if not growth_pit.empty:
                        from sibyl.domains.equities.data.growth_fetcher import GrowthFetcher

                        growth_signals = GrowthFetcher.compute_growth_signals(
                            growth_pit.to_dict("records")
                        )

                # Convert fundamentals DataFrame to most-recent-row dict.
                # The extractor expects a flat dict with snake_case keys
                # matching the ingestion store columns (pe, pb, roe, etc.).
                fund_dict = (
                    fund_pit.sort_values("date").iloc[-1].to_dict() if not fund_pit.empty else None
                )

                # Fundamentals history for valuation-vs-history features
                fund_history = (
                    fund_pit.sort_values("date").to_dict("records")
                    if not fund_pit.empty and len(fund_pit) >= 2
                    else None
                )

                # Merge earnings signals into the fundamentals dict
                if fund_dict is not None and not _earn_pit.empty:
                    from sibyl.domains.equities.data.earnings_fetcher import (
                        EarningsFetcher,
                    )

                    earn_signals = EarningsFetcher.compute_earnings_signals(
                        _earn_pit.to_dict("records"),
                    )
                    fund_dict["earnings_surprise_avg"] = earn_signals["avg_surprise_pct"]
                    fund_dict["earnings_surprise_streak"] = earn_signals["surprise_streak"]
                    fund_dict["revenue_beat_rate"] = earn_signals["revenue_beat_rate"]

                    # Event-driven earnings features (drift, recency, z-score)
                    event_signals = EarningsFetcher.compute_earnings_event_signals(
                        _earn_pit.to_dict("records"),
                        prices_pit,
                        as_of=dt,
                    )
                    fund_dict.update(event_signals)

                # Peer signals (v6)
                peer_signals = None
                peers = ticker_peers.get(ticker)
                if peers:
                    m1_rets = []
                    m3_rets = []
                    pe_values = []
                    for p in peers:
                        if p in ticker_rets_1m:
                            # Use PIT value for each peer
                            p_m1 = ticker_rets_1m[p][ticker_rets_1m[p].index <= dt]
                            if not p_m1.empty:
                                m1_rets.append(p_m1.iloc[-1])

                            p_m3 = ticker_rets_3m[p][ticker_rets_3m[p].index <= dt]
                            if not p_m3.empty:
                                m3_rets.append(p_m3.iloc[-1])

                            if p in ticker_pe:
                                p_pe = ticker_pe[p][ticker_pe[p].index <= dt]
                                if not p_pe.empty:
                                    pe_values.append(p_pe.iloc[-1])

                    if m1_rets or m3_rets or pe_values:
                        peer_signals = {
                            "avg_momentum_1m": np.mean(m1_rets) if m1_rets else np.nan,
                            "avg_momentum_3m": np.mean(m3_rets) if m3_rets else np.nan,
                        }
                        if pe_values:
                            own_pe = fund_dict.get("pe") if fund_dict else None
                            if own_pe is not None and np.mean(pe_values) > 0:
                                peer_signals["relative_valuation"] = float(own_pe) / np.mean(
                                    pe_values
                                )

                # UW signals (point-in-time). Shape: take the last PIT row
                # as a dict — mirrors the `estimates_data` / `options_flow`
                # pattern above. Column schemas match what the extractor
                # expects in `uw_<name>_signals` kwargs (extractor.py:112+).
                def _uw_pit_dict(df: pd.DataFrame) -> dict[str, float] | None:
                    if df is None or df.empty:
                        return None
                    pit = df[df["date"] <= dt]
                    if pit.empty:
                        return None
                    row = pit.sort_values("date").iloc[-1]
                    # Drop the date column itself; extractor wants signal
                    # columns keyed by name. NaN-valued floats are fine —
                    # extractor uses .get(key, nan) per-field.
                    return {
                        k: float(v)
                        for k, v in row.items()
                        if k != "date" and pd.notna(v) and isinstance(v, (int, float))
                    } or None

                uw_flow_signals = _uw_pit_dict(uw_flow_df)
                uw_congressional_signals = _uw_pit_dict(uw_congressional_df)
                uw_market_tide_signals = _uw_pit_dict(uw_market_tide_df)
                uw_insider_signals = _uw_pit_dict(uw_insider_df)
                uw_greeks_signals = _uw_pit_dict(uw_greeks_df)
                uw_volatility_signals = _uw_pit_dict(uw_volatility_df)
                uw_shorts_signals = _uw_pit_dict(uw_shorts_df)

                # Tier-1-3 fan-out signal compute (ADR-004) ─────────────
                # Per-ticker sources use the rolling-aggregate compute_signals
                # helpers from the fetchers. Cross-ticker calendars use the
                # pre-bucketed maps built before the ticker loop.
                from sibyl.domains.equities.data.finnhub_earnings_calendar_fetcher import (
                    FinnhubEarningsCalendarFetcher,
                )
                from sibyl.domains.equities.data.sec_events_fetcher import (
                    SECEventsFetcher,
                )
                from sibyl.domains.equities.data.uw_insider_ticker_flow_fetcher import (
                    UWInsiderTickerFlowFetcher,
                )

                # SEC 8-K: PIT filter by filing_date <= dt, then 90-day lookback
                sec_8k_signals = None
                if not sec_8k_df.empty and "filing_date" in sec_8k_df.columns:
                    pit_8k = sec_8k_df[sec_8k_df["filing_date"] <= _pit_utc_ts(dt)]
                    if not pit_8k.empty:
                        events = []
                        for _, row in pit_8k.iterrows():
                            events.append(
                                {
                                    "filing_date": str(row["filing_date"])[:10],
                                    "item_codes": (
                                        str(row.get("item_codes", "")).split(",")
                                        if row.get("item_codes")
                                        else []
                                    ),
                                    "categories": (
                                        str(row.get("categories", "")).split(",")
                                        if row.get("categories")
                                        else []
                                    ),
                                    "is_high_impact": bool(row.get("is_high_impact", False)),
                                }
                            )
                        sec_8k_signals = SECEventsFetcher.compute_8k_signals(events)

                # SEC 13D: PIT filter, 365-day lookback
                sec_13d_signals = None
                if not sec_13d_df.empty and "filing_date" in sec_13d_df.columns:
                    pit_13d = sec_13d_df[sec_13d_df["filing_date"] <= _pit_utc_ts(dt)]
                    if not pit_13d.empty:
                        rows = []
                        for _, row in pit_13d.iterrows():
                            rows.append(
                                {
                                    "filing_date": str(row["filing_date"])[:10],
                                    "form_type": row.get("form_type", "SC 13D"),
                                    "is_amendment": bool(row.get("is_amendment", False)),
                                }
                            )
                        sec_13d_signals = SECEventsFetcher.compute_13d_signals(rows)

                # UW insider ticker-flow: PIT filter by date, then aggregate
                uw_insider_flow_signals = None
                if not uw_insider_flow_df.empty:
                    pit_if = uw_insider_flow_df[uw_insider_flow_df["date"] <= _pit_utc_ts(dt)]
                    if not pit_if.empty:
                        rows = []
                        for _, r in pit_if.sort_values("date", ascending=False).iterrows():
                            rows.append(
                                {
                                    "date": str(r["date"])[:10],
                                    "buy_sell": str(r.get("buy_sell", "")).lower(),
                                    "premium": float(r.get("premium", 0) or 0),
                                    "transactions": int(r.get("transactions", 0) or 0),
                                    "uniq_insiders": int(r.get("uniq_insiders", 0) or 0),
                                    "volume": float(r.get("volume", 0) or 0),
                                    "avg_price": float(r.get("avg_price", 0) or 0),
                                }
                            )
                        uw_insider_flow_signals = UWInsiderTickerFlowFetcher.compute_signals(rows)

                # Finnhub earnings: forward calendar lookup for ticker
                finnhub_earnings_signals = None
                if ticker in finnhub_earnings_by_ticker:
                    ticker_rows = finnhub_earnings_by_ticker[ticker]
                    finnhub_earnings_signals = FinnhubEarningsCalendarFetcher.compute_signals(
                        ticker_rows, as_of=dt.date()
                    )

                # FMP value bundle: PIT-filter the per-ticker parquet and
                # take the most recent row as the snapshot. Wires
                # _FMP_VALUE_KEYS (extractor.py:443, 25 features) into
                # the feature panel. Pre-fix every fmp_* feature was
                # silently NaN despite the ingest job writing correct
                # values to fmp_value/<ticker>.parquet.
                fmp_value_signals = None
                if not fmp_value_df.empty and "date" in fmp_value_df.columns:
                    pit_fv = fmp_value_df[fmp_value_df["date"] <= _pit_utc_ts(dt)]
                    if not pit_fv.empty:
                        latest = pit_fv.sort_values("date").iloc[-1]
                        # Pass every numeric column — the extractor picks
                        # the ones in _FMP_VALUE_KEYS and ignores the rest.
                        fmp_value_signals = {
                            col: float(latest[col])
                            for col in latest.index
                            if col != "date"
                            and isinstance(latest[col], (int, float))
                            and latest[col] == latest[col]  # not NaN
                        }

                # FMP forward dividend: pick next event by date column
                fmp_dividend_signals = None
                if ticker in fmp_dividends_by_ticker:
                    div_df = fmp_dividends_by_ticker[ticker]
                    upcoming = div_df[
                        div_df["date"] >= pd.Timestamp(dt.date()).strftime("%Y-%m-%d")
                    ]
                    if not upcoming.empty:
                        nxt = upcoming.sort_values("date").iloc[0]
                        fmp_dividend_signals = {
                            "fmp_div_days_until_next": (
                                pd.Timestamp(nxt["date"]).date() - dt.date()
                            ).days,
                            "fmp_div_amount_next": float(nxt.get("dividend", 0) or 0),
                            "fmp_div_yield_implied": float(nxt.get("yield", 0) or 0),
                        }

                # FMP forward split: same pattern
                fmp_split_signals = None
                if ticker in fmp_splits_by_ticker:
                    split_df = fmp_splits_by_ticker[ticker]
                    upcoming = split_df[
                        split_df["date"] >= pd.Timestamp(dt.date()).strftime("%Y-%m-%d")
                    ]
                    if not upcoming.empty:
                        nxt = upcoming.sort_values("date").iloc[0]
                        fmp_split_signals = {
                            "fmp_split_days_until_next": (
                                pd.Timestamp(nxt["date"]).date() - dt.date()
                            ).days,
                            "fmp_split_ratio_next": float(nxt.get("ratio", 1) or 1),
                        }

                # FMP IPO sector density: defer until per-sector data is curated.
                fmp_ipo_signals = None  # NaN-defaults via _inject_signals

                # UW ETF passive exposure: pre-computed map
                uw_etf_passive_signals = uw_etf_passive_by_ticker.get(ticker)

                # Regime features (point-in-time, shared across tickers)
                regime_feats = None
                if regime_provider is not None:
                    try:
                        regime_feats = regime_provider.compute_at_date(
                            spy_prices,
                            sector_etf_dict,
                            dt,
                        )
                    except Exception:
                        pass

                # Pillar-4 altdata PIT lookup (None when use_altdata_features=False).
                bls_employment_signals = None
                ais_shipping_signals = None
                uspto_patents_signals = None
                if altdata_bundle is not None:
                    (
                        bls_employment_signals,
                        ais_shipping_signals,
                        uspto_patents_signals,
                    ) = altdata_bundle.signals_for(dt)

                try:
                    features = extractor.extract(
                        prices=prices_pit,
                        fundamentals=fund_dict,
                        llm_analysis=llm_analysis,
                        insider_signals=insider_signals,
                        macro=fred_macro,
                        as_of=dt,
                        news_signals=news_signals,
                        institutional_signals=inst_signals,
                        short_interest_signals=short_signals,
                        estimates_data=estimates_data,
                        options_flow=options_flow,
                        congressional_signals=cong_signals,
                        price_target_data=pt_data,
                        financial_scores=fs_data,
                        grades_signals=grades_signals,
                        growth_signals=growth_signals,
                        peer_signals=peer_signals,
                        regime_features=regime_feats,
                        fundamentals_history=fund_history,
                        ownership_composite=ownership_composite,
                        # Unusual Whales signals (2026-04-23 v7.5 wiring).
                        # Prior v7 model used ZERO UW features despite all
                        # 7 loaders existing — this closes that gap so the
                        # composite gate and the options overlay share an
                        # information surface with the ranker.
                        uw_flow_signals=uw_flow_signals,
                        uw_congressional_signals=uw_congressional_signals,
                        uw_market_tide_signals=uw_market_tide_signals,
                        uw_insider_signals=uw_insider_signals,
                        uw_greeks_signals=uw_greeks_signals,
                        uw_volatility_signals=uw_volatility_signals,
                        uw_shorts_signals=uw_shorts_signals,
                        # Pillar-4 altdata (None when not enabled).
                        bls_employment_signals=bls_employment_signals,
                        ais_shipping_signals=ais_shipping_signals,
                        uspto_patents_signals=uspto_patents_signals,
                        # Tier-1-3 fan-out signals (ADR-004).
                        # All NaN-tolerant — extractor's _inject_signals
                        # writes NaN for any None or missing key.
                        uw_etf_passive_signals=uw_etf_passive_signals,
                        uw_insider_flow_signals=uw_insider_flow_signals,
                        fmp_dividend_signals=fmp_dividend_signals,
                        fmp_split_signals=fmp_split_signals,
                        fmp_ipo_signals=fmp_ipo_signals,
                        sec_8k_signals=sec_8k_signals,
                        sec_13d_signals=sec_13d_signals,
                        finnhub_earnings_signals=finnhub_earnings_signals,
                        # FMP value bundle (25 features: DCF, EV, dividends,
                        # TTM ratios/metrics, owner earnings, ratings scores).
                        # Pre-2026-05-21 this kwarg was never set, so all 25
                        # fmp_* features defaulted to NaN.
                        fmp_value_signals=fmp_value_signals,
                    )
                except Exception:
                    logger.debug(
                        "Feature extraction failed for %s on %s, skipping",
                        ticker,
                        dt,
                        exc_info=True,
                    )
                    continue

                # GKX firm characteristics (Gu-Kelly-Xiu 2020)
                try:
                    from sibyl.domains.equities.firm_characteristics import (
                        FirmCharacteristicsCalculator,
                    )

                    _gkx = FirmCharacteristicsCalculator()
                    # GKX needs DatetimeIndex on price_df
                    _gkx_prices = prices_pit.copy()
                    _gkx_prices = _gkx_prices.set_index(pd.DatetimeIndex(_gkx_prices["date"]))
                    _spy_rets = None
                    if not spy_prices.empty:
                        _spy = spy_prices[spy_prices["date"] <= dt].sort_values("date")
                        if len(_spy) > 20:
                            _spy_rets = _spy.set_index("date")["close"].pct_change().dropna()

                    _gkx_result = _gkx.compute_all(
                        _gkx_prices,
                        fund_dict or {},
                        ticker,
                        str(dt.date()) if hasattr(dt, "date") else str(dt),
                        market_returns=_spy_rets,
                    )
                    for k, v in _gkx_result.characteristics.items():
                        features[f"gkx_{k}"] = v
                except Exception:
                    pass  # GKX features are optional; extractor features suffice

                features["_ticker"] = ticker
                features["_date"] = dt
                features["_fwd_return"] = float(fwd_return.loc[dt])
                all_rows.append(features)

        if not all_rows:
            raise ValueError("No samples extracted. Check that data is ingested.")

        # Build DataFrame
        df = pd.DataFrame(all_rows)
        df["date"] = pd.to_datetime(df["_date"], utc=True)
        df["ticker"] = df["_ticker"]
        df["fwd_return"] = df["_fwd_return"]

        # Residualize target: strip FF5+momentum factor exposure (v8 alpha lever)
        if self.config.residualize_target:
            logger.info("Residualizing forward returns against FF5+Mom factors...")
            try:
                from sibyl.domains.equities.data.factor_fetcher import (
                    FactorReturnFetcher,
                    construct_factors_from_etfs,
                )
                from sibyl.domains.equities.labeling import TargetGenerator

                tgt_gen = TargetGenerator(data_dir=self.config.data_dir)

                # Try Kenneth French data first, fall back to ETF construction
                try:
                    factor_fetcher = FactorReturnFetcher(cache_dir=self.config.data_dir)
                    factor_df = factor_fetcher.get_factors()
                except Exception:
                    logger.info("French data unavailable, constructing from sector ETFs")
                    factor_df = construct_factors_from_etfs(spy_prices, sector_etf_dict)

                if not factor_df.empty:
                    # Build daily prices dict for per-stock beta estimation
                    daily_price_dict: dict[str, pd.DataFrame] = {}
                    for t in df["ticker"].unique():
                        p = store.load_prices(t)
                        if not p.empty:
                            daily_price_dict[t] = p

                    returns_for_resid = df[["date", "ticker", "fwd_return"]].copy()
                    residualized = tgt_gen.residualize_with_betas(
                        returns_for_resid,
                        daily_price_dict,
                        factor_df,
                        horizon=self.config.target_horizon_days,
                        window=252,
                    )
                    df["fwd_return"] = residualized["fwd_return"].values
                    logger.info(
                        "Target residualized: mean shift %.4f",
                        residualized["fwd_return"].mean() - returns_for_resid["fwd_return"].mean(),
                    )
                else:
                    logger.warning("Empty factor returns, skipping residualization")
            except Exception:
                logger.warning(
                    "Factor residualization failed, using raw returns",
                    exc_info=True,
                )

        # Compute target based on mode
        if self.config.mode == "cross_sectional":
            # Cross-sectional percentile rank: continuous [0, 1]
            from sibyl.domains.equities.cross_sectional import (
                build_regression_target,
            )

            returns_for_target = df[["date", "ticker", "fwd_return"]].copy()

            # Industry neutralization: subtract sector median per date
            sector_map_arg = None
            if self.config.sector_neutral:
                sector_map_arg = universe.sector_map
                logger.info(
                    "Applying sector neutralization (%d sectors)",
                    len(set(sector_map_arg.values())),
                )

            # Volatility adjustment: normalize by trailing 60-day realized vol
            vol_series = None
            if self.config.vol_adjust:
                vol_rows: list[float] = []
                for _, row in df.iterrows():
                    t = row["ticker"]
                    if t in ticker_daily_vol:
                        vol_s = ticker_daily_vol[t]
                        # Point-in-time: use vol as of this date
                        mask = vol_s.index <= row["date"]
                        trailing = vol_s.loc[mask]
                        if not trailing.empty and not np.isnan(trailing.iloc[-1]):
                            vol_rows.append(float(trailing.iloc[-1]))
                        else:
                            vol_rows.append(1.0)
                    else:
                        vol_rows.append(1.0)
                vol_series = pd.Series(vol_rows, index=df.index)
                logger.info(
                    "Applying vol adjustment: median vol=%.4f",
                    vol_series.median(),
                )

            target = build_regression_target(
                returns_for_target,
                sector_map=sector_map_arg,
                vol_series=vol_series,
                winsor_pct=self.config.target_winsor_pct,
            )
            target.index = df.index  # Align index
            if target.isna().any():
                raise ValueError("Cross-sectional target contains NaN values.")
            if float(target.min()) < -1e-9 or float(target.max()) > 1.0 + 1e-9:
                raise ValueError(
                    f"Cross-sectional target out of range: [{target.min()}, {target.max()}]"
                )
            logger.info(
                "Cross-sectional target: mean=%.3f, std=%.3f, winsor=%.3f",
                target.mean(),
                target.std(),
                self.config.target_winsor_pct,
            )
        else:
            # Binary target: outperform cross-sectional median
            grouped = df.groupby("date")["fwd_return"].transform("median")
            target = (df["fwd_return"] > grouped).astype(int)

        # Sector-relative fundamental features (Step 2)
        df = self._add_sector_relative_features(df, universe.sector_map)

        # Inject FeatureStore-adopted candidates (Path 1C, 2026-05-01).
        # Closes the alpha-discovery loop's last hop: features promoted
        # to "adopted" by Wedge 3A's auto_promote rule are re-evaluated
        # against current training data here and join the feature pool.
        # Soft-fails per feature; FS outage / missing formulas drop a
        # column but never block the retrain. Same wiring as the crypto
        # trainer (path 1B) and all other domain trainers (path 1D).
        from sibyl.learning.feature_injection import inject_adopted_features

        df, _injected = inject_adopted_features(df, domain="equities")
        if _injected.injected:
            logger.info(
                "FS-injected adopted features: %s",
                _injected.injected,
            )

        # Drop internal columns
        internal_cols = ["_ticker", "_date", "_fwd_return", "ticker", "date", "fwd_return"]
        feature_cols = [c for c in df.columns if c not in internal_cols]
        feature_df = df[feature_cols].copy()

        # Set multi-index (ticker, date) for temporal splitting
        feature_df.index = pd.MultiIndex.from_arrays(
            [df["ticker"], df["date"]],
            names=["ticker", "date"],
        )
        target.index = feature_df.index

        logger.info(
            "Built feature matrix: %d samples, %d features, %d tickers, target mean=%.3f",
            len(feature_df),
            len(feature_cols),
            len(ticker_returns),
            target.mean(),
        )

        return feature_df, target

    # ------------------------------------------------------------------ #
    #  Sector-relative features                                          #
    # ------------------------------------------------------------------ #

    SECTOR_RELATIVE_BASES: list[str] = [
        "pe_ratio",
        "pb_ratio",
        "ev_ebitda",
        "roic",
        "roe",
        "gross_margin",
        "operating_margin",
        "debt_to_equity",
        "revenue_growth_yoy",
        "ret_3m",
    ]

    @staticmethod
    def _add_sector_relative_features(
        df: pd.DataFrame,
        sector_map: dict[str, str],
    ) -> pd.DataFrame:
        """Add sector-relative fundamental features.

        For each base feature, compute ``feature - median(sector, date)``.
        Sectors with <5 tickers on a given date are skipped (NaN).

        Args:
            df: Feature matrix with ``ticker`` and ``date`` columns.
            sector_map: ticker -> GICS sector name.

        Returns:
            DataFrame with 10 additional ``sr_*`` columns.
        """
        df = df.copy()
        df["_sector"] = df["ticker"].map(sector_map)

        for base in EquitiesModelTrainer.SECTOR_RELATIVE_BASES:
            col_name = f"sr_{base}"
            df[col_name] = np.nan

            if base not in df.columns:
                continue

            # Only compute for rows that have both a sector and a value
            mask = df["_sector"].notna() & df[base].notna()
            if not mask.any():
                continue

            # Sector-date group median, only for groups with ≥5 tickers
            grouped = df.loc[mask].groupby(["date", "_sector"])[base]
            sector_median = grouped.transform(
                lambda g: g.median() if len(g) >= 5 else np.nan,
            )
            df.loc[sector_median.index, col_name] = (
                df.loc[sector_median.index, base] - sector_median
            )

        df.drop(columns=["_sector"], inplace=True)
        logger.info(
            "Added %d sector-relative features",
            len(EquitiesModelTrainer.SECTOR_RELATIVE_BASES),
        )
        return df

    def _walk_forward_split(
        self,
        feature_df: pd.DataFrame,
        target: pd.Series,
    ) -> tuple[
        pd.DataFrame,
        pd.DataFrame,
        pd.DataFrame,
        pd.DataFrame,
        pd.Series,
        pd.Series,
        pd.Series,
        pd.Series,
    ]:
        """Walk-forward temporal split: train / val_es / val_cal / test.

        Split boundaries based on dates, not random:
        - test: most recent test_months
        - val: val_years before test
        - train: train_years before val

        The val set is further split 60/40 into val_es (early stopping)
        and val_cal (calibration), matching the NHL/MLB pattern.
        """
        cfg = self.config
        dates = feature_df.index.get_level_values("date")
        max_date = dates.max()

        test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
        val_start = test_start - pd.Timedelta(days=cfg.val_years * 365)

        if cfg.expanding_window:
            train_start = dates.min()  # expanding: use all available history
        else:
            train_start = val_start - pd.Timedelta(days=cfg.train_years * 365)

        # Masks
        train_mask = (dates >= train_start) & (dates < val_start)
        val_mask = (dates >= val_start) & (dates < test_start)
        test_mask = dates >= test_start

        X_train = feature_df.loc[train_mask]
        y_train = target.loc[train_mask]
        X_val = feature_df.loc[val_mask]
        y_val = target.loc[val_mask]
        X_test = feature_df.loc[test_mask]
        y_test = target.loc[test_mask]

        if len(X_train) == 0:
            raise ValueError(
                f"Training set is empty. Need data before {val_start.date()}. "
                f"Available dates: {dates.min().date()} to {max_date.date()}"
            )
        if len(X_val) == 0:
            raise ValueError(
                f"Validation set is empty. Need data between "
                f"{val_start.date()} and {test_start.date()}"
            )

        # 3-way split of val: 60% for early stopping, 40% for calibration.
        # Use UNIQUE dates (not row count) so the cutoff is temporal, not
        # inflated by the number of tickers per date.
        val_dates_all = X_val.index.get_level_values("date").sort_values()
        unique_val_dates = val_dates_all.unique().sort_values()
        n_unique = len(unique_val_dates)
        val_es_date_idx = int(n_unique * 0.6)

        if val_es_date_idx == 0 or val_es_date_idx >= n_unique:
            logger.warning(
                "Insufficient val data for 3-way split (%d unique dates), "
                "using full val for both ES and calibration",
                n_unique,
            )
            X_val_es, y_val_es = X_val, y_val
            X_val_cal, y_val_cal = X_val, y_val
        else:
            # Sort by date, split temporally using the unique date cutoff
            val_sorted = X_val.sort_index(level="date")
            val_target_sorted = y_val.loc[val_sorted.index]

            es_cutoff_date = unique_val_dates[val_es_date_idx]
            es_mask = val_sorted.index.get_level_values("date") <= es_cutoff_date
            X_val_es = val_sorted[es_mask]
            y_val_es = val_target_sorted[es_mask]
            X_val_cal = val_sorted[~es_mask]
            y_val_cal = val_target_sorted[~es_mask]

            logger.info(
                "Val split: %d val_es (60%%), %d val_cal (40%%)",
                len(X_val_es),
                len(X_val_cal),
            )

        return X_train, X_val_es, X_val_cal, X_test, y_train, y_val_es, y_val_cal, y_test

    def _exponential_weights(
        self,
        dates: pd.DatetimeIndex | pd.Index,
        halflife_days: int,
    ) -> np.ndarray:
        """Compute exponential-decay sample weights so recent data matters more.

        Args:
            dates: Sample timestamps.
            halflife_days: Weight halving period in days.

        Returns:
            Array of weights in [0, 1].
        """
        max_date = pd.Timestamp(dates.max())
        delta = max_date - pd.to_datetime(dates)
        # .values gives numpy timedelta64 for both TimedeltaIndex and Series
        days_ago = delta.values / np.timedelta64(1, "D")
        weights = 2.0 ** (-days_ago / halflife_days)
        logger.info(
            "Sample weights: min=%.4f (%.0f days ago), max=%.4f",
            weights.min(),
            days_ago.max(),
            weights.max(),
        )
        return np.asarray(weights)

    @staticmethod
    def _compute_regime_weights(
        train_dates: pd.Index,
        regime_series: pd.Series,
        current_regime: int,
        alpha: float,
    ) -> np.ndarray:
        """Compute regime-conditional weight multipliers.

        Same-regime samples get weight 1.0; different-regime samples
        get weight ``(1 - alpha)``.

        Args:
            train_dates: DatetimeIndex of training samples.
            regime_series: Date-indexed series of regime labels (int).
            current_regime: Regime label at test-period start.
            alpha: Blending strength. 0.0 = no regime weighting (all 1s).

        Returns:
            Array of multipliers in [(1-alpha), 1.0].
        """
        if alpha <= 0.0:
            return np.ones(len(train_dates))

        multipliers = np.full(len(train_dates), 1.0 - alpha)
        for i, dt in enumerate(train_dates):
            # Find the regime for this date (last known regime ≤ dt)
            mask = regime_series.index <= dt
            if mask.any():
                sample_regime = int(regime_series.loc[mask].iloc[-1])
                if sample_regime == current_regime:
                    multipliers[i] = 1.0

        n_same = int(np.sum(multipliers == 1.0))
        logger.info(
            "Regime weights: alpha=%.2f, %d/%d same-regime samples (regime=%d)",
            alpha,
            n_same,
            len(train_dates),
            current_regime,
        )
        return multipliers

    def _train_lambdarank(
        self,
        X_train: pd.DataFrame,
        y_train: pd.Series,
        X_val_es: pd.DataFrame,
        y_val_es: pd.Series,
        sample_weights: np.ndarray | None,
        feature_names: list[str],
    ) -> Any:
        """Train LightGBM LambdaRank model for cross-sectional ranking.

        Each date forms a "query group" - LambdaRank learns to rank stocks
        within each trading day by optimizing NDCG directly.

        Returns the fitted LGBMRanker model.
        """
        import lightgbm as lgb

        cfg = self.config

        # Sort by date so query groups are contiguous (LightGBM requirement).
        # Capture sort permutation for sample_weights (numpy array, not indexed).
        sort_order = X_train.index.sortlevel("date")[1]
        X_train = X_train.iloc[sort_order]
        y_train = y_train.iloc[sort_order]
        if sample_weights is not None:
            sample_weights = sample_weights[sort_order]

        val_sort = X_val_es.index.sortlevel("date")[1]
        X_val_es = X_val_es.iloc[val_sort]
        y_val_es = y_val_es.iloc[val_sort]

        # Build query groups: count of samples per date
        train_dates = X_train.index.get_level_values("date")
        train_groups = train_dates.value_counts().sort_index().values

        val_dates = X_val_es.index.get_level_values("date")
        val_groups = val_dates.value_counts().sort_index().values

        # Convert percentile rank target (0-1) to relevance labels (0-4)
        # LambdaRank expects integer relevance labels
        y_train_rank = np.clip((y_train.values * 4).astype(int), 0, 4)
        y_val_rank = np.clip((y_val_es.values * 4).astype(int), 0, 4)

        lgb_params = {
            "objective": "lambdarank",
            "metric": "ndcg",
            "ndcg_at": [5, 10],
            "n_estimators": cfg.n_estimators,
            "max_depth": cfg.xgb_params.get("max_depth", 6),
            "learning_rate": cfg.xgb_params.get("learning_rate", 0.05),
            "subsample": cfg.xgb_params.get("subsample", 0.8),
            "colsample_bytree": cfg.xgb_params.get("colsample_bytree", 0.8),
            "reg_alpha": cfg.xgb_params.get("reg_alpha", 0.1),
            "reg_lambda": cfg.xgb_params.get("reg_lambda", 1.5),
            "random_state": 42,
            "verbose": -1,
            "num_leaves": 63,
            "min_child_samples": 50,
        }

        model = lgb.LGBMRanker(**lgb_params)

        try:
            model.fit(
                X_train.values,
                y_train_rank,
                group=train_groups,
                eval_set=[(X_val_es.values, y_val_rank)],
                eval_group=[val_groups],
                eval_metric="ndcg",
                eval_at=[5, 10],
                sample_weight=sample_weights,
                feature_name=feature_names,
                callbacks=[
                    lgb.early_stopping(cfg.early_stopping_rounds),
                    lgb.log_evaluation(50),
                ],
            )
        except Exception as e:
            logger.warning(
                "LambdaRank early stopping failed (%s), retraining without",
                e,
            )
            model.fit(
                X_train.values,
                y_train_rank,
                group=train_groups,
                sample_weight=sample_weights,
                feature_name=feature_names,
            )

        logger.info(
            "LambdaRank training complete: best_iteration=%s",
            getattr(model, "best_iteration_", "N/A"),
        )
        return model

    def _fit_with_early_stopping(
        self,
        model: Any,
        X_tr: pd.DataFrame,
        y_tr: pd.Series,
        X_v: pd.DataFrame,
        y_v: pd.Series,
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
                "Early stopping failed (%s), retraining without eval_set",
                e,
            )
            model.set_params(early_stopping_rounds=None)
            model.fit(X_tr, y_tr, sample_weight=sample_weight, verbose=False)

    @staticmethod
    def _evaluate(
        classifier: Any,
        X_test: pd.DataFrame,
        y_test: pd.Series,
    ) -> dict[str, Any]:
        """Evaluate classifier on test set.

        Returns dict with accuracy, AUC, Brier score, calibration curve.
        """
        from sklearn.metrics import accuracy_score, brier_score_loss, roc_auc_score

        probs = classifier.predict_proba(X_test)[:, 1]
        preds = (probs >= 0.5).astype(int)

        metrics: dict[str, Any] = {
            "accuracy": round(float(accuracy_score(y_test, preds)), 4),
            "auc": round(float(roc_auc_score(y_test, probs)), 4),
            "brier": round(float(brier_score_loss(y_test, probs)), 4),
            "n_test": int(len(y_test)),
            "test_positive_rate": round(float(y_test.mean()), 4),
        }

        # Calibration curve (5 bins)
        try:
            from sklearn.calibration import calibration_curve

            fraction_pos, mean_pred = calibration_curve(
                y_test,
                probs,
                n_bins=5,
                strategy="uniform",
            )
            metrics["calibration_curve"] = {
                "fraction_positive": [round(float(x), 4) for x in fraction_pos],
                "mean_predicted": [round(float(x), 4) for x in mean_pred],
            }
        except Exception:
            logger.debug("Calibration curve computation failed", exc_info=True)

        return metrics

    def _evaluate_cross_sectional(
        self,
        model: Any,
        X_test: pd.DataFrame,
        y_test: pd.Series,
    ) -> dict[str, Any]:
        """Evaluate cross-sectional regressor with Rank IC and portfolio metrics.

        Uses the actual forward returns (stored in the target as percentile
        ranks) and predicted scores to compute information coefficient.
        """
        from sibyl.domains.equities.cross_sectional import compute_rank_ic

        predicted = model.predict(X_test)
        dates = X_test.index.get_level_values("date").values

        # For rank IC we need actual returns, not percentile ranks.
        # Reconstruct from the percentile rank by noting that the target
        # preserves ordering. We use the target values themselves
        # (percentile ranks ∈ [0,1]) as a proxy for actual returns
        # since rank IC only cares about relative ordering.
        actual = y_test.values

        ic_result = compute_rank_ic(predicted, actual, dates)

        # NDCG: convert actual percentile ranks to relevance labels (0-4)
        # and compute NDCG per date, then average
        from sklearn.metrics import ndcg_score as _ndcg_score

        unique_dates = np.unique(dates)
        ndcg_scores = []
        for d in unique_dates:
            mask = dates == d
            if mask.sum() < 2:
                continue
            p, a = predicted[mask], actual[mask]
            ndcg_scores.append(float(_ndcg_score([a], [p])))
        avg_ndcg = float(np.mean(ndcg_scores)) if ndcg_scores else 0.0

        # Sharpe of the long-short portfolio — DSR input for the
        # overfitting_gate (sibyl.autopilot.overfitting_gate.check_overfitting).
        # Annualized by sqrt(252/horizon) so the magnitude is comparable
        # across horizons. n_trials=1 is the honest value when there is
        # no hyperparameter search (the current trainer fixes xgb_params),
        # making the DSR adjustment a no-op per Bailey-Lopez de Prado.
        ls = ic_result.long_short_returns
        if ls and len(ls) > 1:
            ls_mean = float(np.mean(ls))
            ls_std = float(np.std(ls, ddof=1))
            # Default to 21 if config attribute missing (e.g. legacy path).
            horizon = max(int(getattr(getattr(self, "config", None), "target_horizon_days", 21)), 1)
            sharpe = (ls_mean / ls_std * np.sqrt(252.0 / horizon)) if ls_std > 0 else 0.0
            n_observations = int(len(ls))
        else:
            sharpe = 0.0
            n_observations = 0

        metrics: dict[str, Any] = {
            "rank_ic": ic_result.rank_ic,
            "rank_ic_std": ic_result.rank_ic_std,
            "rank_ic_ir": ic_result.rank_ic_ir,
            "ndcg": avg_ndcg,
            "n_periods": ic_result.n_periods,
            "hit_rate": ic_result.hit_rate,
            "long_short_return": ic_result.long_short_return,
            "long_return": ic_result.long_return,
            "short_return": ic_result.short_return,
            "monotonicity": ic_result.monotonicity,
            "n_test": int(len(y_test)),
            # RMSE for regression quality
            "rmse": round(float(np.sqrt(np.mean((predicted - actual) ** 2))), 6),
            # ── DSR substrate (#39): consumed by overfitting_gate.check_overfitting ──
            "sharpe": round(float(sharpe), 4),
            "n_observations": n_observations,
            # 1 = no hyperparameter search performed this run. Bump when a
            # search loop is introduced. Honest value preserves DSR-gate
            # semantics (Bailey-Lopez de Prado: searched models incur a
            # multiple-testing adjustment; un-searched models do not).
            "n_trials": 1,
        }

        logger.info(
            "Cross-sectional eval: Rank IC=%.4f (std=%.4f), IR=%.2f, "
            "NDCG=%.4f, hit=%.1f%%, L/S=%.4f, mono=%.2f, %d periods",
            ic_result.rank_ic,
            ic_result.rank_ic_std,
            ic_result.rank_ic_ir,
            avg_ndcg,
            ic_result.hit_rate * 100,
            ic_result.long_short_return,
            ic_result.monotonicity,
            ic_result.n_periods,
        )

        # v8: Regime-conditional IC — how does model perform in each regime?
        if "regime_state" in X_test.columns:
            regime_ic = self._compute_regime_conditional_ic(
                model,
                X_test,
                y_test,
                dates,
            )
            if regime_ic:
                metrics["regime_ic"] = regime_ic
                logger.info("Regime-conditional IC: %s", regime_ic)

        return metrics

    def _compute_regime_conditional_ic(
        self,
        model: Any,
        X_test: pd.DataFrame,
        y_test: pd.Series,
        dates: np.ndarray,
    ) -> dict[str, float]:
        """Compute Rank IC per regime for regime-conditional Kelly sizing.

        Splits the test set by regime_state (0=bull, 1=neutral, 2=bear)
        and computes IC in each slice.  Saved to metadata so the
        portfolio can scale Kelly by regime-specific IC.
        """
        from scipy.stats import spearmanr

        regime_names = {0: "bull", 1: "neutral", 2: "bear"}
        regime_col = X_test["regime_state"]
        predicted = model.predict(X_test)
        actual = y_test.values

        result: dict[str, float] = {}
        for regime_id, regime_name in regime_names.items():
            mask = regime_col == regime_id
            if mask.sum() < 20:
                continue
            p = predicted[mask.values]
            a = actual[mask.values]
            corr, _ = spearmanr(p, a)
            if np.isfinite(corr):
                result[f"ic_{regime_name}"] = round(float(corr), 4)
                logger.info(
                    "Regime %s (%d samples): IC=%.4f",
                    regime_name,
                    mask.sum(),
                    corr,
                )

        return result

    def _train_dl_experts(
        self,
        X_train: Any,
        y_train: Any,
        feature_names: list[str],
    ) -> None:
        """Train optional deep learning experts after main model.

        Each expert is independent — failures don't affect the main model.
        Following crypto domain pattern (crypto/trainer.py lines 1274-1368).
        """
        from sibyl.log_config import log_timing

        cfg = self.config

        if cfg.use_tft:
            with log_timing(logger, "dl_expert_tft"):
                try:
                    from sibyl.domains.equities.temporal_fusion import (
                        EquitiesTFTConfig,
                        EquitiesTFTModel,
                    )

                    # Config dimensions must match actual inputs:
                    # static_dim=1 (dummy zeros), temporal_dim=n_features, seq_length=1
                    n_feat = len(feature_names)
                    tft = EquitiesTFTModel(
                        config=EquitiesTFTConfig(
                            seq_length=1,
                            static_dim=1,
                            temporal_dim=n_feat,
                            n_epochs=20,
                            batch_size=512,
                            patience=3,
                        )
                    )
                    import numpy as np

                    X_arr = np.nan_to_num(np.asarray(X_train, dtype=np.float32), nan=0.0)
                    y_arr = np.asarray(y_train, dtype=np.float32)
                    static = np.zeros((len(X_arr), 1), dtype=np.float32)
                    temporal = X_arr.reshape(len(X_arr), 1, n_feat)
                    labels = (y_arr > 0.5).astype(int) if y_arr.max() <= 1.0 else y_arr.astype(int)
                    tft.fit(static, temporal, labels)
                    tft_dir = str(self.output_dir / "tft")
                    tft.save(tft_dir)
                    logger.info("TFT expert saved to %s", tft_dir)
                except ImportError:
                    logger.warning("TFT requires torch")
                except Exception:
                    logger.warning("TFT training failed", exc_info=True)

        if cfg.use_autoencoder:
            with log_timing(logger, "dl_expert_autoencoder"):
                try:
                    from sibyl.domains.equities.conditional_autoencoder import (
                        ConditionalAEConfig,
                        ConditionalAutoencoder,
                    )

                    ae = ConditionalAutoencoder(config=ConditionalAEConfig(n_factors=5))
                    import numpy as np

                    X_arr = np.nan_to_num(np.asarray(X_train, dtype=np.float32), nan=0.0)
                    y_arr = np.nan_to_num(np.asarray(y_train, dtype=np.float32), nan=0.0)
                    # Reshape: (T=1, N, P) — single time step with all samples
                    chars = X_arr.reshape(1, *X_arr.shape)
                    rets = y_arr.reshape(1, -1)
                    ae.fit(chars, rets)
                    ae_dir = str(self.output_dir / "autoencoder")
                    ae.save(ae_dir)
                    logger.info("Autoencoder expert saved to %s", ae_dir)
                except ImportError:
                    logger.warning("Autoencoder requires torch")
                except Exception:
                    logger.warning("Autoencoder training failed", exc_info=True)

        if cfg.use_factor_timing:
            with log_timing(logger, "dl_expert_factor_timing"):
                try:
                    import json as _json
                    from pathlib import Path

                    ft_dir = Path(str(self.output_dir)) / "factor_timing"
                    ft_dir.mkdir(parents=True, exist_ok=True)
                    ft_config = {
                        "factors": ["value", "momentum", "quality", "size", "low_vol"],
                        "lookback": 252,
                    }
                    (ft_dir / "config.json").write_text(_json.dumps(ft_config, indent=2))
                    logger.info("Factor timing config saved to %s", ft_dir)
                except Exception:
                    logger.warning("Factor timing setup failed", exc_info=True)

    def _fit_venn_abers(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit Venn-ABERS conformal calibrator on validation predictions."""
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
        """Fit 3-param beta calibration on validation predictions."""
        try:
            from sibyl.learning.beta_calibration import BetaCalibrator

            cal = BetaCalibrator()
            cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
            logger.info("Beta calibrator fitted on %d samples", len(y_val))
            return cal
        except Exception:
            logger.warning("Beta calibration failed, skipping", exc_info=True)
            return None

    def _dump_training_panel(self, feature_df: pd.DataFrame, store: Any) -> None:
        """Dump the cross-sectional feature panel to parquet.

        Consumed by the equities DL-expert orchestrator
        (``sibyl.domains.equities.dl_experts.train_all``), which trains 5
        DL experts on the same panel v7 was trained on.  The orchestrator
        derives 21d forward-return labels from the ``close`` column, so
        we have to materialize close alongside the features.

        Output: ``data/equities/training_panel.parquet`` with columns
        ``[as_of, ticker, close, <feature_cols...>]``.

        Best-effort: failures here log a warning but don't break v7
        retrain.  The downstream DL retrain timer will fail with a clear
        "panel parquet not found" message until this dump succeeds at
        least once.
        """
        try:
            # The trainer's feature_df has a (ticker, date) MultiIndex per
            # _build_feature_matrix's contract; flatten to columns.
            flat = feature_df.reset_index()
            # Normalize the date column name. Older code paths may emit
            # 'date' instead of 'as_of'.
            if "date" in flat.columns and "as_of" not in flat.columns:
                flat = flat.rename(columns={"date": "as_of"})
            if "as_of" not in flat.columns or "ticker" not in flat.columns:
                logger.warning(
                    "feature_df missing (ticker, date) MultiIndex (cols=%s); "
                    "skipping training_panel.parquet dump",
                    list(flat.columns)[:8],
                )
                return

            # Pull close prices per ticker — done as a list of DataFrames then
            # concat'd (cheaper than a per-row lookup).
            tickers = flat["ticker"].unique().tolist()
            price_frames: list[pd.DataFrame] = []
            for ticker in tickers:
                try:
                    pdf = store.load_prices(ticker)
                except Exception:
                    logger.debug("load_prices failed for %s in panel dump", ticker, exc_info=True)
                    continue
                if pdf.empty or "close" not in pdf.columns or "date" not in pdf.columns:
                    continue
                subset = pdf[["date", "close"]].copy()
                subset["ticker"] = ticker
                subset = subset.rename(columns={"date": "as_of"})
                price_frames.append(subset)

            if not price_frames:
                logger.warning("No tickers had price data; skipping training_panel.parquet dump")
                return

            prices_df = pd.concat(price_frames, ignore_index=True)

            # Inner-join on (ticker, as_of) so we drop feature rows missing
            # a close price — the DL trainer would skip them anyway when
            # computing forward-return labels.
            panel = flat.merge(prices_df, on=["ticker", "as_of"], how="inner")
            feature_cols = [c for c in panel.columns if c not in {"as_of", "ticker", "close"}]
            panel = panel[["as_of", "ticker", "close", *feature_cols]]

            # Default location matches train_all.py's --panel-parquet default.
            # Operators wanting a per-output-dir copy can re-dump from a notebook.
            out_dir = Path("data/equities")
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / "training_panel.parquet"
            panel.to_parquet(out_path, index=False)
            logger.info(
                "Dumped training panel to %s (rows=%d, features=%d, tickers=%d)",
                out_path,
                len(panel),
                len(feature_cols),
                panel["ticker"].nunique(),
            )
        except Exception:
            logger.warning("Failed to dump training_panel.parquet", exc_info=True)

    def _save_artifacts(
        self,
        *,
        classifier: Any,
        feature_names: list[str],
        feature_importance: dict[str, float],
        venn_abers: Any | None,
        beta_cal: Any | None,
        metrics: dict[str, Any],
        boruta_result: Any | None,
        n_features_original: int,
        training_time: float,
    ) -> None:
        """Save all model artifacts to output directory."""
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Model — LightGBM and XGBoost have different save APIs
        if hasattr(classifier, "booster_"):
            # LightGBM LGBMRanker
            classifier.booster_.save_model(str(self.output_dir / "model.json"))
        else:
            # XGBoost
            classifier.save_model(str(self.output_dir / "model.json"))

        # Feature names
        with open(self.output_dir / "feature_names.json", "w") as f:
            json.dump(feature_names, f, indent=2)

        # Feature importance (sorted descending)
        sorted_importance = dict(
            sorted(feature_importance.items(), key=lambda x: x[1], reverse=True)
        )
        with open(self.output_dir / "feature_importance.json", "w") as f:
            json.dump(sorted_importance, f, indent=2)

        # Feature health (#66 — catch silent-NaN degradation).
        # Records pre-prune NaN rate + keep/drop decision per feature so
        # future trainer runs can diff to detect data-source drift. The
        # FMP field migration in #304 silently dropped 3 features for
        # ~2 weeks; this artifact would have surfaced it immediately.
        feature_health_summary = getattr(self, "_feature_health", None)
        if feature_health_summary is not None:
            n_kept = sum(1 for v in feature_health_summary.values() if v["kept"])
            n_pruned = len(feature_health_summary) - n_kept
            health_artifact = {
                "trained_at": datetime.now(UTC).isoformat(),
                "total_features": len(feature_health_summary),
                "kept": n_kept,
                "pruned": n_pruned,
                "nan_threshold": self.config.nan_threshold,
                "options_nan_threshold": self.config.options_nan_threshold,
                "per_feature": feature_health_summary,
            }
            with open(self.output_dir / "feature_health.json", "w") as f:
                json.dump(health_artifact, f, indent=2)

        # Venn-ABERS calibrator
        if venn_abers is not None:
            venn_abers.save(self.output_dir / "venn_abers.json")

        # Beta calibrator
        if beta_cal is not None:
            beta_cal.save(self.output_dir / "beta_cal.json")

        # Metadata
        metadata: dict[str, Any] = {
            "domain": "equities",
            "mode": self.config.mode,
            "target": (
                f"cross_sectional_rank_{self.config.target_horizon_days}d"
                if self.config.mode == "cross_sectional"
                else f"outperformance_{self.config.target_horizon_days}d"
            ),
            "n_features": len(feature_names),
            "n_features_original": n_features_original,
            "n_features_pruned": n_features_original - len(feature_names),
            "target_horizon_days": self.config.target_horizon_days,
            "sample_frequency_days": self.config.sample_frequency_days,
            "sector_neutral": self.config.sector_neutral,
            "vol_adjust": self.config.vol_adjust,
            "nan_threshold": self.config.nan_threshold,
            "model_type": self.config.model_type,
            "train_years": self.config.train_years,
            "val_years": self.config.val_years,
            "test_months": self.config.test_months,
            "xgb_params": self.config.xgb_params,
            "n_estimators": self.config.n_estimators,
            "use_boruta": self.config.use_boruta,
            "metrics": metrics,
            "regime_weight_alpha": self.config.regime_weight_alpha,
            "training_time_seconds": round(training_time, 1),
            "trained_at": datetime.now(UTC).isoformat(),
        }

        if boruta_result is not None:
            metadata["boruta"] = {
                "n_confirmed": len(boruta_result.confirmed),
                "n_rejected": len(boruta_result.rejected),
                "n_tentative": len(boruta_result.tentative),
                "shadow_threshold": boruta_result.shadow_threshold,
                "n_iterations": boruta_result.n_iterations,
            }

        with open(self.output_dir / "metadata.json", "w") as f:
            json.dump(metadata, f, indent=2, default=str)

        # feature_schema.json — predict-time drift guard (Phase B #22, audit F3).
        # Equities trainer post-prunes features (Boruta + NaN threshold), so the
        # `feature_names` list reflects the actual contract the predictor needs.
        # nullable=True: extractors always emit every key but legitimately
        # produce None for sparse signals (LLM analysis on quiet tickers,
        # insider data on small caps, etc.). The schema check catches
        # structural drift — a feature NAME missing from the predictor's
        # output dict — not value-level sparsity.
        from sibyl.models.feature_schema import (
            FeatureSchema,
            FeatureSpec,
            write_feature_schema,
        )

        schema = FeatureSchema(
            model_id=self.output_dir.name,
            model_version=str(self.config.target_horizon_days),
            features=[FeatureSpec(name=n, dtype="float", nullable=True) for n in feature_names],
        )
        write_feature_schema(self.output_dir, schema)

        n_artifacts = 6 + int(venn_abers is not None) + int(beta_cal is not None)
        logger.info("Saved %d artifacts to %s", n_artifacts, self.output_dir)

    @staticmethod
    def _summarize_insider(insider_df: pd.DataFrame) -> dict[str, Any] | None:
        """Summarize insider transactions into signal features.

        Normalizes FMP transaction types (P/S → buy/sell) and delegates to
        InsiderFetcher.compute_insider_signals() so the returned keys match
        what EquitiesFeatureExtractor._insider_features() expects.

        Args:
            insider_df: Filtered insider transactions (last 90 days).

        Returns:
            Dict with insider signal features, or None if no data.
        """
        if insider_df.empty:
            return None

        from sibyl.domains.equities.data.insider_fetcher import InsiderFetcher

        # Normalize FMP parquet format → InsiderFetcher expected format.
        # FMP uses "P"/"S" for purchase/sale; InsiderFetcher expects "buy"/"sell".
        txns: list[dict] = []
        for _, row in insider_df.iterrows():
            tt = str(row.get("transaction_type", ""))
            if tt.upper().startswith("P"):
                norm_type = "buy"
            elif tt.upper().startswith("S"):
                norm_type = "sell"
            else:
                norm_type = tt.lower()
            txns.append(
                {
                    "transaction_type": norm_type,
                    "title": str(row.get("title", "")),
                    "insider_name": str(row.get("insider_name", "")),
                    "date": str(row.get("date", ""))[:10],
                    "value": (
                        float(row["value"])
                        if "value" in row.index and pd.notna(row.get("value"))
                        else 0.0
                    ),
                }
            )

        signals = InsiderFetcher.compute_insider_signals(txns)

        # Add total_buy_value and recency_days (expected by extractor but
        # not in the base compute_insider_signals output).
        buy_txns = [t for t in txns if t["transaction_type"] == "buy"]
        signals["total_buy_value"] = sum(t["value"] for t in buy_txns)

        if buy_txns:
            from datetime import datetime as _dt

            buy_dates = []
            for b in buy_txns:
                try:
                    buy_dates.append(_dt.strptime(b["date"], "%Y-%m-%d"))
                except (ValueError, KeyError):
                    pass
            if buy_dates:
                most_recent = max(buy_dates)
                ref = insider_df["date"].max()
                ref_date: Any = ref
                mr_date: Any = most_recent
                if hasattr(ref, "date"):
                    ref_date = ref.date()
                    mr_date = most_recent.date()
                signals["recency_days"] = (ref_date - mr_date).days
            else:
                signals["recency_days"] = None
        else:
            signals["recency_days"] = None

        return signals

    # ------------------------------------------------------------------ #
    #  v8 Meta-features: z-score, trend, instability                      #
    # ------------------------------------------------------------------ #

    def _add_meta_features(
        self,
        X_train: pd.DataFrame,
        X_val_es: pd.DataFrame,
        X_val_cal: pd.DataFrame,
        X_test: pd.DataFrame,
        *,
        top_n: int = 30,
    ) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        """Add time-series meta-features for top-N features by variance.

        For each selected feature F, computes per-ticker rolling stats:
        - F_zscore: (F - rolling_mean_252d) / rolling_std_252d
        - F_trend: linear slope over last 63 trading days
        - F_instability: rolling std over 252 days

        These capture dynamics: "P/E is low AND falling" is more
        informative than "P/E is low" alone.
        """
        # Select top features by cross-sectional variance in training set
        variances = X_train.var().dropna().sort_values(ascending=False)
        top_features = variances.head(top_n).index.tolist()

        if not top_features:
            logger.warning("No features with variance for meta-feature computation")
            return X_train, X_val_es, X_val_cal, X_test

        logger.info("Computing meta-features for %d features", len(top_features))

        # Combine all splits for per-ticker rolling computation, then split back
        all_dfs = [X_train, X_val_es, X_val_cal, X_test]
        split_sizes = [len(df) for df in all_dfs]
        combined = pd.concat(all_dfs, axis=0)

        new_cols: dict[str, pd.Series] = {}

        for feat in top_features:
            if feat not in combined.columns:
                continue

            # Group by ticker and compute rolling stats
            if "ticker" in combined.index.names:
                grouped = combined[feat].groupby(level="ticker")
            else:
                # Fallback: treat entire column as one group
                grouped = combined[feat]

            # Z-score: (value - rolling_mean) / rolling_std
            if hasattr(grouped, "transform"):
                roll_mean = grouped.transform(lambda s: s.rolling(252, min_periods=20).mean())
                roll_std = grouped.transform(lambda s: s.rolling(252, min_periods=20).std())
            else:
                roll_mean = grouped.rolling(252, min_periods=20).mean()
                roll_std = grouped.rolling(252, min_periods=20).std()

            zscore = (combined[feat] - roll_mean) / roll_std.clip(lower=1e-8)
            new_cols[f"{feat}_zscore"] = zscore

            # Trend: simplified as (current - value_63d_ago) / value_63d_ago
            if hasattr(grouped, "transform"):
                lagged = grouped.transform(lambda s: s.shift(63))
            else:
                lagged = grouped.shift(63)
            trend = (combined[feat] - lagged) / lagged.abs().clip(lower=1e-8)
            new_cols[f"{feat}_trend"] = trend

            # Instability: rolling std over 252 days
            new_cols[f"{feat}_instability"] = roll_std

        # Add new columns to combined DataFrame
        meta_df = pd.DataFrame(new_cols, index=combined.index)
        combined = pd.concat([combined, meta_df], axis=1)

        # Split back
        result = []
        offset = 0
        for size in split_sizes:
            result.append(combined.iloc[offset : offset + size])
            offset += size

        logger.info(
            "Added %d meta-features (%d original features -> %d total)",
            len(new_cols),
            len(X_train.columns),
            len(result[0].columns),
        )
        return tuple(result)  # type: ignore[return-value]

    # ------------------------------------------------------------------ #
    #  PBO: Probability of Backtest Overfitting                           #
    # ------------------------------------------------------------------ #

    def _compute_pbo(
        self,
        model: Any,
        X_train: pd.DataFrame,
        y_train: pd.Series,
        feature_names: list[str],
        sample_weights: np.ndarray | None = None,
    ) -> dict[str, Any]:
        """Compute PBO using Combinatorial Purged Cross-Validation.

        Uses CPCVSplitter from shared/cpcv.py to estimate the
        probability that the trained model is overfit to the training data.

        Returns:
            Dict with 'pbo', 'n_splits'.
        """
        from sibyl.domains.shared.cpcv import CPCVSplitter

        is_cross_sectional = self.config.mode == "cross_sectional"

        splitter = CPCVSplitter(
            n_groups=6,
            n_test_groups=2,
            purge_window=self.config.target_horizon_days,
            embargo_pct=0.01,
        )

        # Use dates for temporal splitting
        dates = X_train.index.get_level_values("date").values

        # Scorer: Rank IC for cross-sectional, accuracy for classification
        def _scorer(m: Any, X: np.ndarray, y: np.ndarray) -> float:
            if is_cross_sectional:
                pred = m.predict(X)
                from scipy.stats import spearmanr

                corr, _ = spearmanr(pred, y)
                return float(corr) if np.isfinite(corr) else 0.0
            else:
                pred = m.predict(X)
                return float(np.mean(pred.round() == y))

        try:
            result = splitter.evaluate(
                timestamps=dates,
                X=X_train[feature_names].values,
                y=y_train.values,
                model_factory=lambda: type(model)(**model.get_params()),
                scorer=_scorer,
            )

            pbo_val = result.pbo
            pbo_result: dict[str, Any] = {
                "pbo": pbo_val,
                "n_splits": result.n_splits,
            }

            logger.info(
                "PBO analysis: PBO=%.3f (threshold <0.50), %d splits",
                pbo_val,
                result.n_splits,
            )

            if pbo_val >= 0.50:
                logger.warning(
                    "PBO >= 0.50 (%.3f) — model may be overfit! "
                    "Consider reducing complexity or increasing training data.",
                    pbo_val,
                )

            return pbo_result

        except Exception:
            logger.warning("PBO computation failed", exc_info=True)
            return {"pbo": None, "n_splits": 0}
