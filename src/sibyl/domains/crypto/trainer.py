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

import json
import logging
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

logger = logging.getLogger(__name__)

# Default strike grid: percentages of current price
_STRIKE_PCTS = [0.85, 0.90, 0.95, 0.97, 0.99, 1.01, 1.03, 1.05, 1.10, 1.15]

# Expiry horizons in days
_EXPIRY_DAYS = [1, 3, 7, 14]

# Decay halflife in days
_DECAY_HALFLIFE_DAYS = 180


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
        self._extractor = CryptoFeatureExtractor()

    def train(
        self,
        assets: list[str] | None = None,
        val_year: int = 2025,
        *,
        strike_pcts: list[float] | None = None,
        expiry_days: list[int] | None = None,
        progress_cb: Any = None,
    ) -> dict[str, Any]:
        """Train a model on historical crypto data.

        Args:
            assets: Assets to train on (default: ["BTC", "ETH"]).
            val_year: Year for temporal validation split.
            strike_pcts: Strike grid as fractions of spot price.
            expiry_days: Expiry horizons in days.
            progress_cb: Optional callback(current, total) for progress.

        Returns:
            Dict of evaluation metrics.
        """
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
        samples = self._generate_samples(assets, strike_pcts, expiry_days, progress_cb)

        if samples.empty:
            raise ValueError("No training samples generated. Check data availability.")

        # Temporal split
        val_start = pd.Timestamp(datetime(val_year, 1, 1, tzinfo=UTC))
        train_df = samples[samples["as_of"] < val_start]
        val_df = samples[samples["as_of"] >= val_start]

        logger.info(
            "Split: %d train samples, %d val samples",
            len(train_df), len(val_df),
        )

        if train_df.empty or val_df.empty:
            raise ValueError(
                f"Insufficient data for split at {val_year}. "
                f"Train: {len(train_df)}, Val: {len(val_df)}"
            )

        feature_cols = self._extractor.feature_names()

        X_train = train_df[feature_cols].values
        y_train = train_df["label"].values
        X_val = val_df[feature_cols].values
        y_val = val_df["label"].values

        # Sample weights: exponential decay
        weights = self._compute_weights(train_df["as_of"])

        # Train XGBoost
        logger.info("Training XGBoost (%d features)...", len(feature_cols))
        model = xgb.XGBClassifier(
            n_estimators=300,
            max_depth=6,
            learning_rate=0.05,
            subsample=0.8,
            colsample_bytree=0.8,
            min_child_weight=5,
            eval_metric="logloss",
            random_state=42,
        )
        model.fit(
            X_train, y_train,
            sample_weight=weights,
            eval_set=[(X_val, y_val)],
            verbose=False,
        )

        # Evaluate
        y_pred_proba = model.predict_proba(X_val)[:, 1]
        y_pred = (y_pred_proba >= 0.5).astype(int)

        # Platt calibration: logistic regression on XGBoost logits
        platt_params = self._fit_platt(y_pred_proba, y_val)

        metrics = {
            "accuracy": float(accuracy_score(y_val, y_pred)),
            "auc": float(roc_auc_score(y_val, y_pred_proba)),
            "brier": float(brier_score_loss(y_val, y_pred_proba)),
            "log_loss": float(log_loss(y_val, y_pred_proba)),
            "n_train": len(train_df),
            "n_val": len(val_df),
            "n_features": len(feature_cols),
            "val_year": val_year,
            "assets": assets,
        }

        logger.info(
            "Training complete: accuracy=%.3f, AUC=%.3f, Brier=%.4f",
            metrics["accuracy"], metrics["auc"], metrics["brier"],
        )

        # Save model
        self._save_model(model, feature_cols, metrics, platt_params)

        return metrics

    def _generate_samples(
        self,
        assets: list[str],
        strike_pcts: list[float],
        expiry_days: list[int],
        progress_cb: Any = None,
    ) -> pd.DataFrame:
        """Generate labeled training samples from price data.

        For each day in the dataset, for each strike/expiry combination:
            - Extract features at that day
            - Look ahead to see if price exceeded strike at expiry
        """
        all_rows: list[dict[str, Any]] = []

        from sibyl.domains.base import ContractMetadata

        # Macro data is asset-independent — load once
        _MACRO_SERIES = ["VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF"]
        macro_data: dict[str, pd.DataFrame] = {}
        for sid in _MACRO_SERIES:
            mdf = self._store.load_macro(sid)
            if not mdf.empty:
                macro_data[sid] = mdf

        # Fear & Greed data — asset-independent, load once
        fear_greed_df = self._store.load_fear_greed()

        # Pre-load all asset prices for cross-asset features
        all_prices: dict[str, pd.DataFrame] = {}
        for asset in assets:
            df = self._store.load(asset, self._interval)
            if not df.empty:
                all_prices[asset] = df.sort_values("timestamp").reset_index(drop=True)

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

            # Skip first 90 bars (need history) and last max(expiry_days) bars (need labels)
            max_expiry = max(expiry_days)
            start_idx = 90
            end_idx = n - max_expiry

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
                    funding_df[funding_df["timestamp"] <= as_of_ts]
                    if not funding_df.empty else None
                )
                oi_slice = (
                    oi_df[oi_df["timestamp"] <= as_of_ts]
                    if not oi_df.empty else None
                )
                implied_vol = None
                if not iv_df.empty:
                    iv_before = iv_df[iv_df["timestamp"] <= as_of_ts]
                    if not iv_before.empty:
                        implied_vol = float(iv_before.iloc[-1]["vol"])
                macro_slice = (
                    {k: v[v["timestamp"] <= as_of_ts] for k, v in macro_data.items()}
                    if macro_data else None
                )
                fear_greed_slice = (
                    fear_greed_df[fear_greed_df["timestamp"] <= as_of_ts]
                    if not fear_greed_df.empty else None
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
                            cross_slice = cross_asset_df[
                                cross_asset_df["timestamp"] <= as_of_ts
                            ]

                        features = self._extractor.extract(
                            prices.iloc[: i + 1], meta, as_of,
                            funding_rates=funding_slice,
                            open_interest=oi_slice,
                            implied_vol=implied_vol,
                            macro=macro_slice,
                            cross_asset_prices=cross_slice,
                            fear_greed=fear_greed_slice,
                        )
                        row: dict[str, Any] = {**features}
                        row["label"] = label
                        row["as_of"] = as_of
                        row["asset"] = asset
                        row["strike"] = strike
                        row["expiry_days"] = days

                        all_rows.append(row)
                        count += 1

                        if progress_cb and count % 500 == 0:
                            progress_cb(count, total * len(strike_pcts) * len(expiry_days))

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

    def _compute_weights(self, timestamps: pd.Series) -> np.ndarray:
        """Exponential decay weights: recent samples weighted more heavily."""
        most_recent = timestamps.max()
        days_ago = (most_recent - timestamps).dt.total_seconds() / 86400.0
        decay = math.log(2) / _DECAY_HALFLIFE_DAYS
        weights = np.exp(-decay * days_ago.values)
        result: np.ndarray = weights / weights.mean()  # Normalize to mean=1
        return result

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
                params["coef"], params["intercept"],
            )
            return params
        except Exception:
            logger.warning("Platt calibration failed, skipping")
            return None

    def _save_model(
        self,
        model: Any,
        feature_names: list[str],
        metrics: dict[str, Any],
        platt_params: dict[str, float] | None = None,
    ) -> None:
        """Save model artifacts to output directory."""
        self._output_dir.mkdir(parents=True, exist_ok=True)

        # Save XGBoost model
        model_path = self._output_dir / "model.json"
        model.save_model(str(model_path))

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

        logger.info("Model saved to %s", self._output_dir)
