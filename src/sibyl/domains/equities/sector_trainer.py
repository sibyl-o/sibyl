"""Sector ETF rotation model trainer.

Trains an XGBoost classifier to predict which GICS sector ETFs will
outperform SPY over the next 21 trading days. Uses ~40 features from
the SectorETFFeatureExtractor: momentum, technical, relative strength,
macro regime, and cross-domain signals.

This is a simpler, more tractable problem than individual stock picking:
- 11 assets with strong regime dependence (vs 445 stocks)
- All features always available (no NaN from missing API data)
- Sector rotation has well-documented momentum effects (Asness 2013)

Training pipeline:
1. Load ETF + SPY price data from parquet store
2. Build feature matrix: all 11 ETFs at each trading date
3. Target: 1 if ETF_return_21d > SPY_return_21d
4. Walk-forward temporal split (3yr train / 1yr val / 6mo test)
5. Optional Boruta+SHAP feature selection
6. Train XGBoost classifier with early stopping
7. Calibrate (VennAbers + Beta)
8. Evaluate on test set

Usage:
    from sibyl.domains.equities.sector_trainer import SectorETFTrainer, SectorTrainerConfig
    config = SectorTrainerConfig(output_dir="models/sector_etf_v1")
    trainer = SectorETFTrainer(config=config)
    metrics = trainer.train()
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

SECTOR_ETFS = [
    "XLK",
    "XLF",
    "XLE",
    "XLV",
    "XLI",
    "XLY",
    "XLP",
    "XLU",
    "XLRE",
    "XLC",
    "XLB",
]
BENCHMARK = "SPY"


@dataclass
class SectorTrainerConfig:
    """Configuration for sector ETF rotation model trainer."""

    data_dir: str = "data/equities"
    output_dir: str = "models/sector_etf_v1"
    target_horizon_days: int = 21
    train_years: int = 3
    val_years: int = 1
    test_months: int = 6
    sample_weight_halflife_days: int = 120
    min_samples: int = 500
    use_boruta: bool = True
    boruta_iterations: int = 30
    n_estimators: int = 500
    early_stopping_rounds: int = 50
    xgb_params: dict[str, Any] = field(
        default_factory=lambda: {
            "max_depth": 4,
            "learning_rate": 0.03,
            "subsample": 0.7,
            "colsample_bytree": 0.8,
            "reg_alpha": 0.1,
            "reg_lambda": 1.5,
        }
    )


class SectorETFTrainer:
    """Train XGBoost classifier for sector ETF rotation.

    Produces artifacts in output_dir:
    - model.json: XGBClassifier
    - feature_names.json: Ordered feature list
    - feature_importance.json: Sorted importance
    - venn_abers.json: Conformal calibrator
    - beta_cal.json: Beta calibrator
    - metadata.json: Hyperparams, metrics, timing
    """

    def __init__(self, config: SectorTrainerConfig | None = None) -> None:
        self.config = config or SectorTrainerConfig()
        self.output_dir = Path(self.config.output_dir)

    def train(self, *, progress_cb: Any = None) -> dict[str, Any]:
        """Run the full training pipeline.

        Returns dict with evaluation metrics.
        """
        import xgboost as xgb

        start_time = time.time()
        cfg = self.config

        # Step 1: Load ETF + SPY price data
        logger.info("Step 1/8: Loading ETF price data...")
        etf_prices, spy_prices = self._load_prices()

        # Step 2: Build feature matrix
        logger.info("Step 2/8: Building feature matrix...")
        feature_df, target_series = self._build_feature_matrix(
            etf_prices,
            spy_prices,
            progress_cb=progress_cb,
        )

        if len(feature_df) < cfg.min_samples:
            raise ValueError(
                f"Insufficient data: {len(feature_df)} samples "
                f"(minimum {cfg.min_samples}). Ingest ETF data first."
            )

        logger.info(
            "Feature matrix: %d samples x %d features, target mean=%.3f",
            len(feature_df),
            len(feature_df.columns),
            target_series.mean(),
        )

        # Step 3: Walk-forward split
        logger.info("Step 3/8: Walk-forward temporal split...")
        splits = self._walk_forward_split(feature_df, target_series)
        X_train, X_val_es, X_val_cal, X_test = splits[:4]
        y_train, y_val_es, y_val_cal, y_test = splits[4:]

        logger.info(
            "Split: %d train, %d val_es, %d val_cal, %d test",
            len(X_train),
            len(X_val_es),
            len(X_val_cal),
            len(X_test),
        )

        # Replace inf with NaN
        for df in [X_train, X_val_es, X_val_cal, X_test]:
            df.replace([np.inf, -np.inf], np.nan, inplace=True)

        # Step 4: Sample weights
        logger.info("Step 4/8: Computing sample weights...")
        sample_weights = self._exponential_weights(
            X_train.index.get_level_values("date"),
            cfg.sample_weight_halflife_days,
        )

        # Step 5: Feature selection
        feature_names = list(X_train.columns)
        boruta_result = None

        if cfg.use_boruta:
            logger.info("Step 5/8: Running Boruta+SHAP feature selection...")
            try:
                from sibyl.learning.boruta_shap import BorutaSHAPSelector

                selector = BorutaSHAPSelector(n_iterations=cfg.boruta_iterations)
                boruta_result = selector.run(
                    X_train.values,
                    y_train.values,
                    feature_names=feature_names,
                )
                selected = boruta_result.selected
                if len(selected) >= 5:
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

        # Step 6: Train XGBoost classifier
        logger.info("Step 6/8: Training XGBoost classifier...")
        params = {**cfg.xgb_params, "n_estimators": cfg.n_estimators}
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

        # Step 7: Calibrate
        logger.info("Step 7/8: Calibrating predictions...")
        val_cal_probs = model.predict_proba(X_val_cal)[:, 1]
        venn_abers = self._fit_venn_abers(val_cal_probs, y_val_cal.values)
        beta_cal = self._fit_beta_calibration(val_cal_probs, y_val_cal.values)

        # Step 8: Evaluate
        logger.info("Step 8/8: Evaluating on test set...")
        metrics = self._evaluate(model, X_test, y_test)

        # Feature importance
        feature_importance = {
            f: float(v) for f, v in zip(feature_names, model.feature_importances_)
        }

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

        logger.info(
            "Training complete: accuracy=%.1f%%, AUC=%.3f, Brier=%.4f, %d features, saved to %s",
            metrics["accuracy"] * 100,
            metrics["auc"],
            metrics["brier"],
            len(feature_names),
            self.output_dir,
        )

        return metrics

    def _load_prices(self) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
        """Load ETF and SPY price DataFrames from parquet store."""
        from sibyl.domains.equities.data.store import EquityDataStore

        store = EquityDataStore(self.config.data_dir)

        etf_prices: dict[str, pd.DataFrame] = {}
        for etf in SECTOR_ETFS:
            df = store.load_prices(etf)
            if df.empty:
                logger.warning("Missing price data for %s", etf)
            else:
                etf_prices[etf] = df

        spy = store.load_prices(BENCHMARK)
        if spy.empty:
            raise ValueError(
                "Missing SPY price data. Run: uv run python scripts/ingest_alpaca_etfs.py"
            )

        logger.info(
            "Loaded %d ETFs + SPY (total %d tickers with data)",
            len(etf_prices),
            len(etf_prices) + 1,
        )
        return etf_prices, spy

    def _build_feature_matrix(
        self,
        etf_prices: dict[str, pd.DataFrame],
        spy_prices: pd.DataFrame,
        *,
        progress_cb: Any = None,
    ) -> tuple[pd.DataFrame, pd.Series]:
        """Build feature matrix: 11 ETFs × trading dates.

        Unlike the stock trainer which processes one ticker at a time,
        this processes all ETFs at each date (needed for cross-sectional
        rank features).

        Returns (feature_df, target_series) with MultiIndex (etf, date).
        """
        from sibyl.domains.equities.sector_extractor import SectorETFFeatureExtractor

        extractor = SectorETFFeatureExtractor()
        horizon = self.config.target_horizon_days

        # Load macro data once
        fred_macro: dict[str, pd.DataFrame] | None = None
        try:
            from sibyl.domains.shared.macro_provider import MacroDataProvider

            macro_provider = MacroDataProvider(data_dir="data/equities")  # was data/crypto
            fred_macro = macro_provider.load() or None
        except Exception:
            logger.debug("FRED macro data unavailable", exc_info=True)

        # Get common trading dates across all ETFs + SPY
        spy_close = spy_prices.copy()
        spy_close["date"] = pd.to_datetime(spy_close["date"], utc=True)
        spy_close = spy_close.sort_values("date")
        spy_indexed = spy_close.set_index("date")["close"]

        # Find date range where we have data for most ETFs
        all_dates: set[pd.Timestamp] = set(spy_indexed.index)
        for etf, df in etf_prices.items():
            df_copy = df.copy()
            df_copy["date"] = pd.to_datetime(df_copy["date"], utc=True)
            etf_dates = set(df_copy["date"])
            all_dates &= etf_dates

        sorted_dates = sorted(all_dates)
        if len(sorted_dates) < horizon + 252:
            raise ValueError(
                f"Insufficient overlapping dates: {len(sorted_dates)} "
                f"(need at least {horizon + 252})"
            )

        # Compute SPY forward returns for target
        spy_fwd_return: dict[pd.Timestamp, float] = {}
        for i, dt in enumerate(sorted_dates):
            if i + horizon < len(sorted_dates):
                future_dt = sorted_dates[i + horizon]
                if dt in spy_indexed.index and future_dt in spy_indexed.index:
                    spy_fwd_return[dt] = float(
                        spy_indexed.loc[future_dt] / spy_indexed.loc[dt] - 1.0
                    )

        # Sample every trading day that has a forward return
        sample_dates = [d for d in sorted_dates if d in spy_fwd_return]

        # Need lookback buffer (252 days for momentum features)
        min_date_idx = 252  # Skip first 252 dates for lookback
        if min_date_idx >= len(sorted_dates):
            min_date_idx = max(63, len(sorted_dates) // 4)
        earliest_sample = sorted_dates[min_date_idx]
        sample_dates = [d for d in sample_dates if d >= earliest_sample]

        logger.info(
            "Sample dates: %d (from %s to %s)",
            len(sample_dates),
            sample_dates[0].date() if sample_dates else "N/A",
            sample_dates[-1].date() if sample_dates else "N/A",
        )

        all_rows: list[dict[str, Any]] = []
        total = len(sample_dates) * len(SECTOR_ETFS)
        done = 0

        # Pre-compute ETF close series indexed by date (for forward returns)
        etf_close_indexed: dict[str, pd.Series] = {}
        for etf, df in etf_prices.items():
            df_c = df.copy()
            df_c["date"] = pd.to_datetime(df_c["date"], utc=True)
            etf_close_indexed[etf] = df_c.set_index("date")["close"].sort_index()

        for dt in sample_dates:
            spy_fwd = spy_fwd_return[dt]

            for etf in SECTOR_ETFS:
                if etf not in etf_prices:
                    continue

                # Compute ETF forward return
                etf_close = etf_close_indexed.get(etf)
                if etf_close is None or dt not in etf_close.index:
                    continue

                future_dt_idx = sorted_dates.index(dt) + horizon
                if future_dt_idx >= len(sorted_dates):
                    continue
                future_dt = sorted_dates[future_dt_idx]

                if future_dt not in etf_close.index:
                    continue

                etf_fwd = float(etf_close.loc[future_dt] / etf_close.loc[dt] - 1.0)

                # Target: does this ETF outperform SPY?
                target = 1 if etf_fwd > spy_fwd else 0

                # Extract features
                try:
                    features = extractor.extract(
                        etf_prices=etf_prices,
                        spy_prices=spy_prices,
                        target_etf=etf,
                        macro=fred_macro,
                        as_of=dt,
                    )
                except Exception:
                    logger.debug(
                        "Feature extraction failed for %s on %s",
                        etf,
                        dt,
                        exc_info=True,
                    )
                    continue

                features["_etf"] = etf  # type: ignore[assignment]
                features["_date"] = dt  # type: ignore[assignment]
                features["_target"] = target
                all_rows.append(features)

                done += 1
                if progress_cb and done % 500 == 0:
                    progress_cb(done, total)

        if not all_rows:
            raise ValueError("No samples extracted. Ensure ETF price data is ingested.")

        df = pd.DataFrame(all_rows)
        target = df["_target"].astype(int)

        # Drop internal columns
        internal_cols = ["_etf", "_date", "_target"]
        feature_cols = [c for c in df.columns if c not in internal_cols]
        feature_df = df[feature_cols].copy()

        # Set multi-index (etf, date)
        feature_df.index = pd.MultiIndex.from_arrays(
            [df["_etf"], pd.to_datetime(df["_date"])],
            names=["etf", "date"],
        )
        target.index = feature_df.index

        return feature_df, target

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
        """Walk-forward temporal split: train / val_es / val_cal / test."""
        cfg = self.config
        dates = feature_df.index.get_level_values("date")
        max_date = dates.max()

        test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
        val_start = test_start - pd.Timedelta(days=cfg.val_years * 365)
        train_start = val_start - pd.Timedelta(days=cfg.train_years * 365)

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
            raise ValueError(f"Training set is empty. Need data before {val_start.date()}")
        if len(X_val) == 0:
            raise ValueError(
                f"Validation set is empty. Need data between "
                f"{val_start.date()} and {test_start.date()}"
            )

        # Split val: 60% for ES, 40% for calibration
        val_sorted = X_val.sort_index(level="date")
        val_target_sorted = y_val.loc[val_sorted.index]
        cutoff = int(len(val_sorted) * 0.6)

        if cutoff == 0 or cutoff >= len(val_sorted):
            X_val_es, y_val_es = X_val, y_val
            X_val_cal, y_val_cal = X_val, y_val
        else:
            X_val_es = val_sorted.iloc[:cutoff]
            y_val_es = val_target_sorted.iloc[:cutoff]
            X_val_cal = val_sorted.iloc[cutoff:]
            y_val_cal = val_target_sorted.iloc[cutoff:]

        return (
            X_train,
            X_val_es,
            X_val_cal,
            X_test,
            y_train,
            y_val_es,
            y_val_cal,
            y_test,
        )

    @staticmethod
    def _exponential_weights(
        dates: pd.DatetimeIndex | pd.Index,
        halflife_days: int,
    ) -> np.ndarray:
        """Exponential-decay sample weights (recent data weighted higher)."""
        max_date = pd.Timestamp(dates.max())
        delta = max_date - pd.to_datetime(dates)
        days_ago = delta.values / np.timedelta64(1, "D")
        weights = 2.0 ** (-days_ago / halflife_days)
        return np.asarray(weights)

    @staticmethod
    def _fit_with_early_stopping(
        model: Any,
        X_tr: pd.DataFrame,
        y_tr: pd.Series,
        X_v: pd.DataFrame,
        y_v: pd.Series,
        *,
        sample_weight: np.ndarray | None = None,
    ) -> None:
        """Fit with early stopping; fall back to plain fit on failure."""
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
        """Evaluate classifier on test set."""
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

        # Per-ETF accuracy breakdown
        etfs = X_test.index.get_level_values("etf")
        per_etf: dict[str, dict[str, float]] = {}
        for etf in etfs.unique():
            mask = etfs == etf
            if mask.sum() >= 5:
                etf_probs = probs[mask]
                etf_preds = (etf_probs >= 0.5).astype(int)
                etf_actual = y_test[mask]
                per_etf[etf] = {
                    "accuracy": round(float(accuracy_score(etf_actual, etf_preds)), 4),
                    "n_samples": int(mask.sum()),
                    "positive_rate": round(float(etf_actual.mean()), 4),
                }
        metrics["per_etf"] = per_etf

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
            pass

        return metrics

    @staticmethod
    def _fit_venn_abers(
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit Venn-ABERS conformal calibrator."""
        try:
            from sibyl.learning.venn_abers import VennAbersCalibrator

            cal = VennAbersCalibrator()
            cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
            return cal
        except Exception:
            logger.warning("Venn-ABERS calibration failed", exc_info=True)
            return None

    @staticmethod
    def _fit_beta_calibration(
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit 3-param beta calibration."""
        try:
            from sibyl.learning.beta_calibration import BetaCalibrator

            cal = BetaCalibrator()
            cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
            return cal
        except Exception:
            logger.warning("Beta calibration failed", exc_info=True)
            return None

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

        classifier.save_model(str(self.output_dir / "model.json"))

        with open(self.output_dir / "feature_names.json", "w") as f:
            json.dump(feature_names, f, indent=2)

        sorted_importance = dict(
            sorted(feature_importance.items(), key=lambda x: x[1], reverse=True)
        )
        with open(self.output_dir / "feature_importance.json", "w") as f:
            json.dump(sorted_importance, f, indent=2)

        if venn_abers is not None:
            venn_abers.save(self.output_dir / "venn_abers.json")

        if beta_cal is not None:
            beta_cal.save(self.output_dir / "beta_cal.json")

        metadata: dict[str, Any] = {
            "domain": "equities",
            "model_type": "sector_etf_rotation",
            "target": f"outperform_spy_{self.config.target_horizon_days}d",
            "universe": SECTOR_ETFS,
            "benchmark": BENCHMARK,
            "n_features": len(feature_names),
            "n_features_original": n_features_original,
            "n_features_pruned": n_features_original - len(feature_names),
            "target_horizon_days": self.config.target_horizon_days,
            "train_years": self.config.train_years,
            "val_years": self.config.val_years,
            "test_months": self.config.test_months,
            "sample_weight_halflife_days": self.config.sample_weight_halflife_days,
            "xgb_params": self.config.xgb_params,
            "n_estimators": self.config.n_estimators,
            "use_boruta": self.config.use_boruta,
            "metrics": metrics,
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

        n_artifacts = 5 + int(venn_abers is not None) + int(beta_cal is not None)
        logger.info("Saved %d artifacts to %s", n_artifacts, self.output_dir)
