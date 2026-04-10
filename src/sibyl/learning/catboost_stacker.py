"""CatBoost meta-level stacker — non-linear expert combination.

Learns **when** each expert (ML, BS, Options) is most reliable based on
context, replacing/augmenting the linear DirichletStacker weights.

Meta-features capture expert reliability context:
    - Expert predictions (ml_prob, bs_prob, options_prob)
    - Epistemic uncertainty (ensemble_std)
    - Interval width (Venn-ABERS or conformal)
    - Market context (time_to_expiry, vol, hmm_regime)

CatBoost ordered boosting prevents target leakage in meta-level training.
NaN handling is native (options_prob is frequently NaN).

Graceful fallback: constructor always succeeds.  fit()/predict() raise
ImportError if catboost is not installed → model falls back to DirichletStacker.

Usage:
    stacker = CatBoostMetaStacker()
    stacker.fit(meta_features_df, labels)
    combined = stacker.predict(meta_features)

    # Or from settlement bus:
    stacker.on_settlement(event)  # batch-caches for periodic retrain
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# Meta-features that capture expert reliability context
_STACKER_FEATURES = [
    "ml_prob",  # ML expert prediction
    "bs_prob",  # Black-Scholes expert prediction
    "options_prob",  # Options-implied expert (frequently NaN)
    "ensemble_std",  # Epistemic uncertainty from ensemble
    "interval_width",  # Venn-ABERS or conformal interval width
    "time_to_expiry",  # TTE in years
    "vol",  # Realized or implied volatility
    "hmm_regime",  # HMM regime state (0/1/2 or NaN)
]


@dataclass
class _SettlementCache:
    """Batch cache for settlement events (retrain periodically, not per-event)."""

    features: list[dict[str, float]] = field(default_factory=list)
    labels: list[int] = field(default_factory=list)
    retrain_threshold: int = 100


class CatBoostMetaStacker:
    """Non-linear meta-level stacker using CatBoost ordered boosting.

    Learns context-dependent expert weighting from 8 meta-features.
    Falls back gracefully when catboost is not installed.

    Args:
        n_estimators: Number of boosting iterations.
        max_depth: Maximum tree depth.
        lr: Learning rate.
        seed: Random seed.
        l2_leaf_reg: L2 regularization coefficient.
        retrain_threshold: Number of settlements before periodic retrain.
    """

    def __init__(
        self,
        n_estimators: int = 200,
        max_depth: int = 4,
        lr: float = 0.03,
        seed: int = 42,
        l2_leaf_reg: float = 3.0,
        retrain_threshold: int = 100,
        feature_names: list[str] | None = None,
    ) -> None:
        self._n_estimators = n_estimators
        self._max_depth = max_depth
        self._lr = lr
        self._seed = seed
        self._l2_leaf_reg = l2_leaf_reg
        self._feature_names = feature_names or list(_STACKER_FEATURES)
        self._model: Any = None
        self._fitted = False
        self._settlement_cache = _SettlementCache(
            retrain_threshold=retrain_threshold,
        )

    @property
    def fitted(self) -> bool:
        return self._fitted

    @staticmethod
    def extract_meta_features(
        ml_prob: float,
        bs_prob: float,
        options_prob: float | None,
        full_output: dict[str, Any],
    ) -> dict[str, float]:
        """Extract meta-features from expert predictions and model output.

        Args:
            ml_prob: ML expert probability.
            bs_prob: Black-Scholes expert probability.
            options_prob: Options-implied probability (may be None).
            full_output: Full prediction output dict from the domain model.

        Returns:
            Dict of meta-feature name → value.  NaN for missing values.
        """
        # Interval width: prefer conformal, then Venn-ABERS
        interval_width = float("nan")
        conformal_lo = full_output.get("conformal_lower")
        conformal_hi = full_output.get("conformal_upper")
        if conformal_lo is not None and conformal_hi is not None:
            interval_width = conformal_hi - conformal_lo
        else:
            prob_lo = full_output.get("prob_lower")
            prob_hi = full_output.get("prob_upper")
            if prob_lo is not None and prob_hi is not None:
                interval_width = prob_hi - prob_lo

        return {
            "ml_prob": ml_prob,
            "bs_prob": bs_prob,
            "options_prob": options_prob if options_prob is not None else float("nan"),
            "ensemble_std": full_output.get("ensemble_std", float("nan")),
            "interval_width": interval_width,
            "time_to_expiry": full_output.get("tte_years", float("nan")),
            "vol": full_output.get("vol", float("nan")),
            "hmm_regime": full_output.get("hmm_regime", float("nan")),
        }

    def fit(
        self,
        meta_features_df: Any,
        labels: Any,
        eval_set: tuple[Any, Any] | None = None,
    ) -> CatBoostMetaStacker:
        """Train the CatBoost meta-stacker.

        Args:
            meta_features_df: DataFrame or 2D array with _STACKER_FEATURES columns.
            labels: Binary labels (0 or 1).
            eval_set: Optional (X_eval, y_eval) for early stopping.

        Returns:
            self (for chaining).

        Raises:
            ImportError: If catboost is not installed.
        """
        import pandas as pd
        from catboost import CatBoostClassifier, Pool

        # Convert to DataFrame if needed
        if not isinstance(meta_features_df, pd.DataFrame):
            meta_features_df = pd.DataFrame(
                meta_features_df,
                columns=self._feature_names,
            )

        # Ensure columns match expected features
        for col in self._feature_names:
            if col not in meta_features_df.columns:
                meta_features_df[col] = float("nan")

        X = meta_features_df[self._feature_names]
        y = np.array(labels, dtype=int)

        self._model = CatBoostClassifier(
            iterations=self._n_estimators,
            depth=self._max_depth,
            learning_rate=self._lr,
            l2_leaf_reg=self._l2_leaf_reg,
            random_seed=self._seed,
            verbose=0,
            eval_metric="Logloss",
            early_stopping_rounds=20 if eval_set is not None else None,
        )

        train_pool = Pool(X, label=y)
        eval_pool = None
        if eval_set is not None:
            X_eval, y_eval = eval_set
            if not isinstance(X_eval, pd.DataFrame):
                X_eval = pd.DataFrame(X_eval, columns=self._feature_names)
            for col in self._feature_names:
                if col not in X_eval.columns:
                    X_eval[col] = float("nan")
            eval_pool = Pool(X_eval[self._feature_names], label=np.array(y_eval, dtype=int))

        self._model.fit(train_pool, eval_set=eval_pool)
        self._fitted = True

        logger.info(
            "CatBoostMetaStacker fitted: %d samples, %d features, %d trees",
            len(y),
            len(self._feature_names),
            self._model.tree_count_,
        )

        return self

    def predict(self, meta_features: dict[str, float]) -> float:
        """Predict combined probability from meta-features.

        Args:
            meta_features: Dict of meta-feature name → value.

        Returns:
            Combined probability in [0.01, 0.99].

        Raises:
            ImportError: If catboost is not installed.
            RuntimeError: If not fitted.
        """
        if not self._fitted or self._model is None:
            raise RuntimeError("must call fit() before predict()")

        import pandas as pd

        row = {f: meta_features.get(f, float("nan")) for f in self._feature_names}
        X = pd.DataFrame([row], columns=self._feature_names)

        proba = self._model.predict_proba(X)[0, 1]
        return float(max(0.01, min(0.99, proba)))

    def predict_batch(self, meta_features_df: Any) -> np.ndarray:
        """Predict combined probabilities for a batch.

        Args:
            meta_features_df: DataFrame or 2D array.

        Returns:
            1D array of combined probabilities.
        """
        if not self._fitted or self._model is None:
            raise RuntimeError("must call fit() before predict_batch()")

        import pandas as pd

        if not isinstance(meta_features_df, pd.DataFrame):
            meta_features_df = pd.DataFrame(
                meta_features_df,
                columns=self._feature_names,
            )

        for col in self._feature_names:
            if col not in meta_features_df.columns:
                meta_features_df[col] = float("nan")

        X = meta_features_df[self._feature_names]
        proba = self._model.predict_proba(X)[:, 1]
        result: np.ndarray = np.clip(proba, 0.01, 0.99)
        return result

    def on_settlement(self, event: Any) -> None:
        """SettlementBus subscriber: cache settlement for periodic retrain.

        Extracts meta-features from the event and caches them.
        When cache reaches retrain_threshold, triggers retrain().
        """
        meta_features = getattr(event, "meta_features", None)
        outcome = getattr(event, "outcome", None)

        if meta_features is None or outcome is None:
            return

        if isinstance(meta_features, dict):
            self._settlement_cache.features.append(meta_features)
            self._settlement_cache.labels.append(int(outcome))

            # Bound cache to prevent unbounded growth if retrain keeps failing.
            # 10x retrain threshold gives plenty of data while capping memory.
            _MAX_CACHE = self._settlement_cache.retrain_threshold * 10
            if len(self._settlement_cache.labels) > _MAX_CACHE:
                self._settlement_cache.features = self._settlement_cache.features[-_MAX_CACHE:]
                self._settlement_cache.labels = self._settlement_cache.labels[-_MAX_CACHE:]
                logger.warning(
                    "CatBoostMetaStacker settlement cache capped at %d entries",
                    _MAX_CACHE,
                )

            if len(self._settlement_cache.labels) >= self._settlement_cache.retrain_threshold:
                self.retrain()

    def retrain(self) -> bool:
        """Retrain on accumulated settlement cache.

        Returns:
            True if retrain succeeded, False if insufficient data.
        """
        cache = self._settlement_cache
        if len(cache.labels) < 20:
            return False

        try:
            import pandas as pd

            df = pd.DataFrame(cache.features)
            labels = cache.labels

            self.fit(df, labels)
            # Log BEFORE clearing cache so the count is still accurate
            n_samples = len(labels)
            cache.features.clear()
            cache.labels.clear()
            logger.info("CatBoostMetaStacker retrained on %d settlements", n_samples)
            return True
        except Exception:
            logger.warning("CatBoostMetaStacker retrain failed", exc_info=True)
            return False

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        """Save model to .cbm + .meta.json sidecar."""
        if not self._fitted or self._model is None:
            raise RuntimeError("must call fit() before save()")

        # Save CatBoost native format
        cbm_path = path.with_suffix(".cbm")
        self._model.save_model(str(cbm_path))

        # Save metadata sidecar
        meta = {
            "type": "catboost_meta_stacker",
            "n_estimators": self._n_estimators,
            "max_depth": self._max_depth,
            "lr": self._lr,
            "seed": self._seed,
            "l2_leaf_reg": self._l2_leaf_reg,
            "features": self._feature_names,
            "retrain_threshold": self._settlement_cache.retrain_threshold,
        }
        meta_path = path.with_suffix(".meta.json")
        meta_path.write_text(json.dumps(meta, indent=2))

        logger.info("CatBoostMetaStacker saved to %s", cbm_path)

    @classmethod
    def load(cls, path: Path) -> CatBoostMetaStacker:
        """Load model from .cbm + .meta.json sidecar.

        Raises:
            ImportError: If catboost is not installed.
        """
        from catboost import CatBoostClassifier

        meta_path = path.with_suffix(".meta.json")
        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
        else:
            meta = {}

        feature_names = meta.get("features")
        # Backwards compat: old models stored _STACKER_FEATURES as list
        if feature_names is not None and feature_names == list(_STACKER_FEATURES):
            feature_names = None  # Use default

        stacker = cls(
            n_estimators=meta.get("n_estimators", 200),
            max_depth=meta.get("max_depth", 4),
            lr=meta.get("lr", 0.03),
            seed=meta.get("seed", 42),
            l2_leaf_reg=meta.get("l2_leaf_reg", 3.0),
            retrain_threshold=meta.get("retrain_threshold", 100),
            feature_names=feature_names,
        )

        cbm_path = path.with_suffix(".cbm")
        stacker._model = CatBoostClassifier()
        stacker._model.load_model(str(cbm_path))
        stacker._fitted = True

        logger.info("CatBoostMetaStacker loaded from %s", cbm_path)
        return stacker
