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
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.training import calibration as cal_helpers
from sibyl.domains.crypto.training import sample_generation as sg_helpers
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


def _should_write_oos_artifact(target_mode: str) -> bool:
    """Only the 'outcome' target mode yields a binary directional (up/down)
    label with predict_proba[:,1] == P(up). edge_class/edge_residual carry
    mispricing-class / residual semantics — NOT directional — so the offline
    directional-Brier gate must not consume them."""
    return target_mode == "outcome"


def _write_directional_oos_artifact(
    model_dir: str,
    pristine_rows: pd.DataFrame,
    p_above: list[float] | np.ndarray,
    *,
    interval: str = "1d",
) -> None:
    """Persist leakage-safe OOS directional predictions for the Phase-2 offline gate.

    ``pristine_rows`` = val_cal_prune rows (out of booster-fit, early-stopping AND
    calibrator-fit). ``p_above`` = raw booster P(up), aligned row-for-row. ``interval``
    is the model's own bar interval (e.g. "1d", "1h") — persisted so the offline gate
    computes trailing returns over the CORRECT horizon instead of assuming "1d" for
    every model. Writes ``<model_dir>/walkforward/directional_oos.parquet``. No-op on
    empty; raises on length mismatch (silent misalignment = silently-wrong RPS
    downstream).
    """
    if pristine_rows is None or len(pristine_rows) == 0:
        return
    preds = np.asarray(p_above, dtype=float)
    if len(preds) != len(pristine_rows):
        raise ValueError(
            f"OOS artifact misalignment: {len(preds)} preds vs {len(pristine_rows)} rows"
        )
    cols = ["as_of", "asset", "strike", "expiry_days", "spot", "label"]
    out = pristine_rows.loc[:, cols].reset_index(drop=True)
    out["p_above"] = preds
    out["interval"] = interval
    out = out[["as_of", "asset", "strike", "expiry_days", "spot", "p_above", "label", "interval"]]
    wf = Path(model_dir) / "walkforward"
    wf.mkdir(parents=True, exist_ok=True)
    out.to_parquet(wf / "directional_oos.parquet", index=False)
    logger.info(
        "Wrote %d OOS directional predictions to %s (offline-gate artifact)",
        len(out),
        wf / "directional_oos.parquet",
    )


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
        val_window_days: int | None = None,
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
        pretrain_only: bool = False,
        nan_filter: bool = False,
        target_mode: str = "outcome",
        use_consensus: bool = False,
        use_permutation: bool = False,
        use_mev_features: bool = False,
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
        # Determine the train/val cutoff date.
        # val_window_days takes precedence: cutoff = today - N days. This
        # is the rolling-window mode that lets new data join train after
        # N days, so daily/hourly retrains actually consume new data.
        # Without it, val_year defaults to current calendar year, which
        # only advances training once at the year boundary — that gap
        # caused 7+ days of bit-identical retrains 2026-04-30 → 2026-05-02.
        if val_window_days is not None:
            val_start = pd.Timestamp(datetime.now(UTC)) - pd.Timedelta(days=val_window_days)
        else:
            if val_year is None:
                val_year = datetime.now(UTC).year
            val_start = pd.Timestamp(datetime(val_year, 1, 1, tzinfo=UTC))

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

        # Pillar-5 MEV/DEX cache (loaded once before sample generation,
        # PIT-sliced per as_of inside the sample loop). When the flag is
        # off (default for v16b production retrains), the cache is None
        # and the extractor's NaN defaults take over — preserves
        # byte-identical retrains for any caller that doesn't explicitly
        # opt in.
        mev_cache = None
        if use_mev_features:
            from pathlib import Path as _Path

            from sibyl.domains.crypto.mev_loader import load_mev_cache

            mev_cache = load_mev_cache(_Path("data/crypto/mev_dex.parquet"))
            if mev_cache.is_empty():
                logger.warning(
                    "use_mev_features=True but data/crypto/mev_dex.parquet "
                    "yielded no signals; check sibyl-ingest-crypto-mev timer"
                )

        # Generate training samples
        logger.info("Generating training samples...")
        with log_timing(logger, "sample_generation"):
            samples = self._generate_samples(
                assets,
                strike_pcts,
                expiry_days,
                progress_cb,
                include_fear_greed=include_fear_greed,
                mev_cache=mev_cache,
            )

        if samples.empty:
            raise ValueError("No training samples generated. Check data availability.")

        # Merge dollar bar features (training-time only, 4 extra columns).
        # These are NOT in the live extractor's feature list -- they come from
        # pre-aggregated dollar bars stored in parquet.
        with log_timing(logger, "dollar_bar_merge"):
            samples = self._merge_dollar_bar_features(samples, assets or ["BTC", "ETH"])

        # Temporal split — val_start computed above (rolling or year-based).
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

        # Stage 3f: --pretrain-only short-circuit. Daily pretrain timer
        # uses this so the daily encoder refresh doesn't trigger the
        # full XGBoost+stacker+DL-expert retrain (which is what
        # --use-pretrain alone does — pretrain is just one phase of
        # that flow). Builds encoder weights from train_df only and
        # returns early; the next labeled retrain (Sun autopilot)
        # consumes the freshest encoder.
        if pretrain_only:
            from sibyl.domains.crypto.training.dl_experts import train_dl_experts

            feature_cols_for_pretrain = self._extractor.feature_names()
            self._output_dir.mkdir(parents=True, exist_ok=True)
            with log_timing(logger, "mae_pretrain_only", n_train=len(train_df)):
                train_dl_experts(
                    train_df=train_df,
                    pruned_features=feature_cols_for_pretrain,
                    output_dir=str(self._output_dir),
                    store=self._store,
                    interval=self._interval,
                    compute_regime_labels_fn=self._compute_regime_labels,
                    use_pretrain=True,
                    # All other DL experts off — pretrain only.
                )
            logger.info(
                "pretrain_only complete: encoder saved to %s (n_train=%d)",
                self._output_dir,
                len(train_df),
            )
            return {
                "pretrain_only": True,
                "n_train": int(len(train_df)),
                "n_features": len(feature_cols_for_pretrain),
                "output_dir": str(self._output_dir),
            }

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

        # Inject FeatureStore-adopted candidates (Path 1B, 2026-05-01).
        # Closes the alpha-discovery loop's last hop: features promoted
        # to "adopted" by Wedge 3A's auto_promote rule are re-evaluated
        # against current training data here and join the feature pool.
        # Soft-fails per feature; FS outage / missing formulas drop a
        # column but never block the retrain.
        from sibyl.learning.feature_injection import inject_adopted_features

        train_df, _injected_train = inject_adopted_features(train_df, domain="crypto")
        val_es_df, _ = inject_adopted_features(val_es_df, domain="crypto")
        val_cal_prune_df, _ = inject_adopted_features(val_cal_prune_df, domain="crypto")
        val_cal_calibrate_df, _ = inject_adopted_features(val_cal_calibrate_df, domain="crypto")
        if _injected_train.injected:
            feature_cols = [
                *feature_cols,
                *[c for c in _injected_train.injected if c not in feature_cols],
            ]
            logger.info(
                "FS-injected adopted features: %s",
                _injected_train.injected,
            )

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
        _cost_aware_weights: np.ndarray | None = None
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

                # Re-split after collapsing (temporal split on as_of) —
                # reuses the val_start computed at the top so the rolling
                # cutoff is consistent across the two split paths.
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
        elif target_mode == "cost_aware" and "bs_prob" in train_df.columns:
            # Cost-aware Sharpe proxy: weight samples by net_edge^2.
            # Teaches the model to prioritize signals profitable after costs.
            # net_edge = |predicted - market| - estimated_cost
            # We approximate predicted ≈ label for training weight computation.
            COST_ESTIMATE = 0.03  # ~3 cents cost (fees + spread + impact)
            bs_train = train_df["bs_prob"].values
            bs_val_es = val_es_df["bs_prob"].values

            # Compute edge for sample weighting (not target transformation)
            train_edge = np.abs(y_train.astype(np.float64) - bs_train) - COST_ESTIMATE
            train_net_edge = np.clip(train_edge, 0, None)

            # Use edge_residual as target (same as edge_residual mode)
            y_train = y_train.astype(np.float64) - bs_train
            y_val_es = y_val_es.astype(np.float64) - bs_val_es
            y_val_cal = (
                val_cal_calibrate_df["label"].values.astype(np.float64)
                - val_cal_calibrate_df["bs_prob"].values
            )
            use_regressor = True

            # Store cost-aware weights to apply during training
            # Will be combined with exponential decay weights below
            _cost_aware_weights = train_net_edge**2 + 1e-6  # Sharpe proxy
            _cost_aware_weights = _cost_aware_weights / _cost_aware_weights.mean()

            logger.info(
                "Target mode: cost_aware (edge_residual + Sharpe weighting), "
                "mean net_edge=%.4f, cost=%.2f, weighted samples=%d/%d",
                float(train_net_edge.mean()),
                COST_ESTIMATE,
                int((train_net_edge > 0).sum()),
                len(train_net_edge),
            )
        elif target_mode != "outcome":
            logger.warning("Unknown target_mode=%r, using 'outcome'", target_mode)

        # L1: Sample weights: exponential decay (computed once, not duplicated
        # inside the directional block above — the old code computed weights
        # twice for directional mode).
        halflife = decay_halflife_days or _DECAY_HALFLIFE_DAYS
        weights = self._compute_weights(train_df["as_of"], halflife=halflife)

        # Apply cost-aware weighting if computed above
        if _cost_aware_weights is not None:
            weights = weights * _cost_aware_weights
            logger.info("Applied cost-aware sample weighting (Sharpe proxy)")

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
            # mypy: val_year is narrowed to int at line ~201 above
            # (None case is replaced with datetime.now(UTC).year before
            # we ever reach this branch — guaranteed by the val_start
            # computation that follows). Mypy can't track that across
            # the long function body, so explicit assert.
            assert val_year is not None  # noqa: S101 — type narrowing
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

        # Delegate feature selection to extracted module
        from sibyl.domains.crypto.training.feature_selection import run_feature_selection

        pruned_features, min_feature_importance = run_feature_selection(
            X_train=X_train,
            y_train=y_train,
            feature_cols=feature_cols,
            weights=weights,
            model=model,
            X_val_cal_prune=X_val_cal_prune,
            val_cal_prune_df=val_cal_prune_df,
            use_boruta=use_boruta,
            use_target_permutation=use_target_permutation,
            use_rfe_stability=use_rfe_stability,
            use_consensus=use_consensus,
            use_permutation=use_permutation,
            use_regressor=use_regressor,
            target_mode=target_mode,
            min_feature_importance=min_feature_importance,
            importance=importance,
        )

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

            # Phase-2 offline-gate artifact: raw OOS directional predictions on the
            # pristine val_cal_prune split (out of booster-fit, early-stopping AND
            # calibrator-fit). Raw booster proba is a slightly-conservative Brier floor.
            # Gated on target_mode == "outcome" — edge_class/edge_residual predict_proba
            # columns are NOT P(up) and must never reach the directional gate.
            if _should_write_oos_artifact(target_mode):
                try:
                    _oos_p_above = model.predict_proba(X_val_cal_prune)[:, 1]
                    _write_directional_oos_artifact(
                        str(self._output_dir),
                        val_cal_prune_df,
                        _oos_p_above,
                        interval=self._interval,
                    )
                except Exception:  # never fail a train because the artifact write hiccuped
                    logger.exception("OOS directional artifact write failed (non-fatal)")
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

                    # Purge on the LABEL SPAN. A contract's label is not
                    # known until expiry, so a training row whose
                    # [as_of, as_of + expiry_days] window reaches into a
                    # test block is resolved by the same price path the
                    # block scores. The splitter previously ran with the
                    # default purge_window=0, so nothing BEFORE a test
                    # block was ever purged and every fold boundary was
                    # straddled — a one-directional leak that inflates the
                    # OOS score and therefore DEFLATES PBO, i.e. it pushes
                    # the gate toward passing. Use the widest label span in
                    # the sample so the purge covers all of them.
                    _pbo_purge = None
                    if "expiry_days" in samples.columns:
                        _expiry = pd.to_numeric(samples["expiry_days"], errors="coerce")
                        _max_expiry = _expiry.max()
                        if pd.notna(_max_expiry):
                            _pbo_purge = np.timedelta64(max(int(_max_expiry), 0), "D")
                    if _pbo_purge is None:
                        logger.warning(
                            "CPCV: no usable expiry_days column — running WITHOUT a "
                            "label-span purge; PBO will be optimistically biased."
                        )

                    splitter = CPCVSplitter(
                        n_groups=10,
                        n_test_groups=2,
                        embargo_pct=0.02,
                        purge_timedelta=_pbo_purge,
                    )
                    cpcv_result = splitter.evaluate(
                        _pbo_ts,
                        _pbo_X,
                        _pbo_y,
                        _model_factory,
                    )
                    metrics["pbo"] = cpcv_result.pbo
                    metrics["pbo_n_splits"] = cpcv_result.n_splits
                    if cpcv_result.deflated_sharpe is not None:
                        metrics["deflated_sharpe_ratio"] = cpcv_result.deflated_sharpe
                    if cpcv_result.pbo is None:
                        logger.error(
                            "CPCV diagnostic: PBO NOT MEASURED over %d fold(s) "
                            "(label-span purge=%s): %s",
                            cpcv_result.n_splits,
                            _pbo_purge,
                            cpcv_result.insufficient_reason,
                        )
                    else:
                        logger.info(
                            "CPCV diagnostic: PBO=%.3f over %d folds "
                            "(label-span purge=%s), deflated_sharpe=%s",
                            cpcv_result.pbo,
                            cpcv_result.n_splits,
                            _pbo_purge,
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

        # DL expert training (MAE pretrain + TFT/Chronos/PatchTST/Mamba/etc.)
        from sibyl.domains.crypto.training.dl_experts import (
            retrain_stacker_with_dl_experts,
            train_dl_experts,
            train_neural_stacker,
        )

        _dl_flags = dict(
            use_pretrain=use_pretrain,
            use_tft=use_tft,
            use_chronos=use_chronos,
            use_neural_regime=use_neural_regime,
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

        train_dl_experts(
            train_df=train_df,
            pruned_features=pruned_features,
            output_dir=str(self._output_dir),
            store=self._store,
            interval=self._interval,
            compute_regime_labels_fn=self._compute_regime_labels,
            **_dl_flags,
        )

        # Phase 6: Retrain DirichletStacker with all available DL experts
        # Build the subset of flags relevant to stacker retrain (no pretrain/neural_regime)
        _stacker_flags = {
            k: v for k, v in _dl_flags.items() if k not in ("use_pretrain", "use_neural_regime")
        }
        any_dl_trained = any(_stacker_flags.values())
        if any_dl_trained and dirichlet_stacker is not None:
            with log_timing(logger, "stacker_retrain_dl"):
                retrained_stacker = retrain_stacker_with_dl_experts(
                    output_dir=str(self._output_dir),
                    store=self._store,
                    interval=self._interval,
                    val_cal_calibrate_df=val_cal_calibrate_df,
                    y_val_cal=y_val_cal,
                    ml_probs=y_pred_proba_cal,
                    bs_probs=bs_val_probs,
                    pruned_features=pruned_features,
                    **_stacker_flags,
                )
            if retrained_stacker is not None:
                dirichlet_stacker = retrained_stacker
                # Phase L observability: surface the post-retrain expert
                # composition into both the run log and the metrics dict
                # so an operator can see whether DL experts actually wired
                # in. Without this, P3A 2026-05-02 saw silent DL training
                # — the stacker was correctly fit with 4 experts but no
                # log line confirmed it.
                _expert_names = list(retrained_stacker.expert_names)
                _alphas = dict(retrained_stacker.alphas)
                logger.info(
                    "DirichletStacker now blends %d experts: %s (alphas=%s, n_updates=%d)",
                    len(_expert_names),
                    _expert_names,
                    _alphas,
                    retrained_stacker.n_updates,
                )
                metrics["dl_experts"] = {
                    "expert_names": _expert_names,
                    "alphas": _alphas,
                    "n_updates": int(retrained_stacker.n_updates),
                    "fitted": bool(retrained_stacker.fitted),
                }

        # Phase 6b (optional): Train NeuralStacker as alternative to Dirichlet
        if use_neural_stacker and dirichlet_stacker is not None:
            with log_timing(logger, "neural_stacker_train"):
                train_neural_stacker(
                    output_dir=str(self._output_dir),
                    dirichlet_stacker=dirichlet_stacker,
                    val_cal_calibrate_df=val_cal_calibrate_df,
                    y_val_cal=y_val_cal,
                    ml_probs=y_pred_proba_cal,
                    bs_probs=bs_val_probs,
                    pruned_features=pruned_features,
                    **_stacker_flags,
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
        mev_cache: Any = None,
    ) -> pd.DataFrame:
        """Generate labeled training samples from price data.

        Delegates to ``training.sample_generation.generate_samples``.
        """
        return sg_helpers.generate_samples(
            self._store,
            self._extractor,
            self._interval,
            assets,
            strike_pcts,
            expiry_days,
            progress_cb,
            include_fear_greed=include_fear_greed,
            mev_cache=mev_cache,
        )

    def _generate_samples_duckdb(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        """Fast label generation via DuckDB LEAD(), then feature extraction.

        Delegates to ``training.sample_generation._generate_samples_duckdb``.
        """
        return sg_helpers._generate_samples_duckdb(
            self._extractor, *args, interval=self._interval, **kwargs
        )

    def _generate_samples_pandas(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        """Original pandas-based label generation (fallback when no DuckDB).

        Delegates to ``training.sample_generation._generate_samples_pandas``.
        """
        return sg_helpers._generate_samples_pandas(self._extractor, *args, **kwargs)

    @staticmethod
    def _bs_digital_prob(
        spot: float,
        strike: float,
        vol: float,
        tte_years: float,
        r: float = 0.045,
    ) -> float:
        """Black-Scholes digital option probability P(S > K at T).

        Delegates to ``training.sample_generation.bs_digital_prob``.
        """
        return sg_helpers.bs_digital_prob(spot, strike, vol, tte_years, r)

    def _compute_weights(
        self,
        timestamps: pd.Series,
        *,
        halflife: float = _DECAY_HALFLIFE_DAYS,
    ) -> np.ndarray:
        """Exponential decay weights: recent samples weighted more heavily.

        Delegates to ``training.sample_generation.compute_weights``.
        """
        return sg_helpers.compute_weights(timestamps, halflife=halflife)

    @staticmethod
    def _feature_availability_report(
        df: pd.DataFrame,
        feature_cols: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Compute per-feature NaN availability and classify into tiers.

        Delegates to ``training.sample_generation.feature_availability_report``.
        """
        return sg_helpers.feature_availability_report(df, feature_cols)

    def _merge_dollar_bar_features(
        self,
        samples: pd.DataFrame,
        assets: list[str],
    ) -> pd.DataFrame:
        """Merge dollar bar features into training samples (training-time only).

        Delegates to ``training.sample_generation.merge_dollar_bar_features``.
        """
        return sg_helpers.merge_dollar_bar_features(self._store, samples, assets)

    def _compute_va_width_metrics(
        self,
        venn_abers: Any | None,
        y_pred_proba: np.ndarray,
    ) -> dict[str, float]:
        """Compute Venn-ABERS interval width statistics for monitoring.

        Delegates to ``training.calibration.compute_va_width_metrics``.
        """
        return cal_helpers.compute_va_width_metrics(venn_abers, y_pred_proba)

    def _fit_platt(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> dict[str, float] | None:
        """Fit Platt scaling. Delegates to ``training.calibration.fit_platt``."""
        return cal_helpers.fit_platt(y_pred_proba, y_val)

    def _fit_venn_abers(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit Venn-ABERS. Delegates to ``training.calibration.fit_venn_abers``."""
        return cal_helpers.fit_venn_abers(y_pred_proba, y_val)

    def _fit_beta_calibration(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit Beta calibration. Delegates to ``training.calibration.fit_beta_calibration``."""
        return cal_helpers.fit_beta_calibration(y_pred_proba, y_val)

    def _compute_bs_validation_probs(
        self,
        val_df: pd.DataFrame,
    ) -> np.ndarray:
        """Compute BS N(d2). Delegates to ``training.calibration.compute_bs_validation_probs``."""
        return cal_helpers.compute_bs_validation_probs(self._store, self._interval, val_df)

    def _compute_realized_vols(
        self,
        val_df: pd.DataFrame,
    ) -> dict[str, float]:
        """Compute realized vols. Delegates to ``training.calibration.compute_realized_vols``."""
        return cal_helpers.compute_realized_vols(self._store, self._interval, val_df)

    def _fit_dirichlet_stacker(
        self,
        ml_probs: np.ndarray,
        bs_probs: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit Dirichlet stacker. Delegates to ``training.calibration.fit_dirichlet_stacker``."""
        return cal_helpers.fit_dirichlet_stacker(ml_probs, bs_probs, y_val)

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
        """Retrain DirichletStacker with DL experts. Delegates to ``training.dl_experts``."""
        from sibyl.domains.crypto.training.dl_experts import retrain_stacker_with_dl_experts

        return retrain_stacker_with_dl_experts(
            output_dir=str(self._output_dir),
            store=self._store,
            interval=self._interval,
            val_cal_calibrate_df=val_cal_calibrate_df,
            y_val_cal=y_val_cal,
            ml_probs=ml_probs,
            bs_probs=bs_probs,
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
        """Train NeuralStacker. Delegates to ``training.dl_experts``."""
        from sibyl.domains.crypto.training.dl_experts import train_neural_stacker

        return train_neural_stacker(
            output_dir=str(self._output_dir),
            dirichlet_stacker=dirichlet_stacker,
            val_cal_calibrate_df=val_cal_calibrate_df,
            y_val_cal=y_val_cal,
            ml_probs=ml_probs,
            bs_probs=bs_probs,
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

    def _fit_conformal(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit conformal predictor. Delegates to ``training.calibration.fit_conformal``."""
        return cal_helpers.fit_conformal(y_pred_proba, y_val)

    def _fit_catboost_stacker(
        self,
        ml_probs: np.ndarray,
        bs_probs: np.ndarray,
        y_val: np.ndarray,
        venn_abers: Any | None,
        val_df: pd.DataFrame,
    ) -> Any | None:
        """Fit CatBoost stacker. Delegates to ``training.calibration.fit_catboost_stacker``."""
        return cal_helpers.fit_catboost_stacker(ml_probs, bs_probs, y_val, venn_abers, val_df)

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

        # feature_schema.json — predict-time drift guard (Phase B #22, audit F3).
        # Crypto extractors emit None for sparse signals (funding rates on small
        # caps, on-chain whale data on quiet windows) so nullable=True is the
        # correct policy. The schema check catches STRUCTURAL drift — a feature
        # name missing from the predictor's output dict — which is the exact
        # bug class that hit pre-`ee5187de` (4 plugin-context keys missing →
        # 8 features silently NaN'd).
        from sibyl.models.feature_schema import (
            FeatureSchema,
            FeatureSpec,
            write_feature_schema,
        )

        schema = FeatureSchema(
            model_id=self._output_dir.name,
            model_version="1",
            features=[FeatureSpec(name=n, dtype="float", nullable=True) for n in feature_names],
        )
        write_feature_schema(self._output_dir, schema)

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
