"""Multi-horizon ensemble for equities prediction.

Loads XGBoost models trained at different forward-return horizons
(e.g. 5d, 21d, 63d) and combines predictions via inverse-variance
weighting.  When one horizon is noisy, the ensemble automatically
down-weights it.

Each sub-model predicts a cross-sectional percentile rank (0-1).
The ensemble output is a blended rank that is more regime-robust
than any single horizon.

Usage:
    ensemble = HorizonEnsemble.from_dirs({
        5:  "models/equities_v7_5d",
        21: "models/equities_v7a_short",
        63: "models/equities_v7_63d",
    })
    rank = ensemble.predict(feature_dict)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


class HorizonEnsemble:
    """Combine multiple horizon models via inverse-variance weighting.

    Each sub-model is an XGBoost model that predicts cross-sectional
    percentile rank at its horizon.  The ensemble weights each model
    inversely proportional to its OOS rank-IC variance (from metadata).
    If variance info is missing, equal weights are used.
    """

    def __init__(self) -> None:
        self._models: dict[int, Any] = {}  # horizon_days -> xgb model
        self._feature_names: dict[int, list[str]] = {}
        self._weights: dict[int, float] = {}
        self._metadata: dict[int, dict[str, Any]] = {}
        self._loaded = False

    @classmethod
    def from_dirs(cls, horizon_dirs: dict[int, str]) -> HorizonEnsemble:
        """Load sub-models from their artifact directories.

        Args:
            horizon_dirs: Mapping of horizon_days -> model directory path.
                E.g. {5: "models/equities_v7_5d", 21: "models/equities_v7a_short"}

        Returns:
            Loaded ensemble instance.
        """
        ens = cls()
        ic_vars: dict[int, float] = {}

        for horizon, model_dir in horizon_dirs.items():
            path = Path(model_dir)
            if not path.exists():
                logger.warning("Horizon %dd model dir %s not found", horizon, path)
                continue

            model_path = path / "model.json"
            names_path = path / "feature_names.json"
            meta_path = path / "metadata.json"

            if not model_path.exists() or not names_path.exists():
                logger.warning("Missing artifacts in %s", path)
                continue

            try:
                # Detect model format from file header.
                # XGBoost JSON starts with '{', LightGBM text starts with 'tree' or 'version'.
                # Equities v4a+ are LightGBM LambdaRank per ADR-002; crypto and early
                # equities are XGBoost. Pre-fix this loader assumed XGBoost only and
                # failed all v4a+ horizon ensembles with "Invalid model format".
                with open(model_path, "rb") as _hdr:
                    _head = _hdr.read(20)

                # `model` may hold either XGBRegressor or lgb.Booster — typed
                # Any so the conditional reassignment below typechecks.
                model: Any
                if _head.startswith(b"{"):
                    import xgboost as xgb

                    model = xgb.XGBRegressor()
                    model.load_model(str(model_path))
                elif _head.startswith(b"tree") or _head.startswith(b"version"):
                    import lightgbm as lgb

                    model = lgb.Booster(model_file=str(model_path))
                else:
                    logger.warning(
                        "Horizon %dd: unknown model format header %r in %s",
                        horizon,
                        _head[:20],
                        model_path,
                    )
                    continue

                with open(names_path) as f:
                    feature_names = json.load(f)

                metadata: dict[str, Any] = {}
                if meta_path.exists():
                    with open(meta_path) as f:
                        metadata = json.load(f)

                ens._models[horizon] = model
                ens._feature_names[horizon] = feature_names
                ens._metadata[horizon] = metadata

                # Extract IC variance for weighting
                metrics = metadata.get("metrics", {})
                ic_std = metrics.get("rank_ic_std", 0.0)
                if ic_std > 0:
                    ic_vars[horizon] = ic_std**2
                else:
                    ic_vars[horizon] = 1.0  # fallback

                logger.info(
                    "Loaded horizon %dd model: %d features, IC=%.3f",
                    horizon,
                    len(feature_names),
                    metrics.get("rank_ic", 0.0),
                )

            except Exception:
                logger.warning(
                    "Failed to load horizon %dd model from %s",
                    horizon,
                    path,
                    exc_info=True,
                )

        if not ens._models:
            logger.warning("No horizon models loaded")
            return ens

        # Compute inverse-variance weights
        inv_vars = {h: 1.0 / v for h, v in ic_vars.items() if h in ens._models}
        total = sum(inv_vars.values())
        if total > 0:
            ens._weights = {h: w / total for h, w in inv_vars.items()}
        else:
            n = len(ens._models)
            ens._weights = {h: 1.0 / n for h in ens._models}

        ens._loaded = True
        logger.info(
            "Horizon ensemble loaded: %d models, weights=%s",
            len(ens._models),
            {h: round(w, 3) for h, w in sorted(ens._weights.items())},
        )
        return ens

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def horizons(self) -> list[int]:
        return sorted(self._models.keys())

    @property
    def weights(self) -> dict[int, float]:
        return dict(self._weights)

    def predict(self, features: dict[str, float | None]) -> float:
        """Predict blended cross-sectional rank from all horizons.

        Args:
            features: Feature dict (key -> value, NaN for missing).

        Returns:
            Blended percentile rank (0-1). Returns 0.5 if no models loaded.
        """
        if not self._loaded:
            return 0.5

        predictions: dict[int, float] = {}
        for horizon, model in self._models.items():
            feature_cols = self._feature_names[horizon]
            X = np.array(
                [[features.get(col, float("nan")) for col in feature_cols]],
                dtype=np.float32,
            )
            try:
                pred = float(model.predict(X)[0])
                # Clamp rank to [0, 1]
                pred = max(0.0, min(1.0, pred))
                predictions[horizon] = pred
            except Exception:
                logger.debug("Horizon %dd prediction failed", horizon, exc_info=True)

        if not predictions:
            return 0.5

        # Weighted combination
        blended = sum(predictions[h] * self._weights.get(h, 0.0) for h in predictions)
        # Re-normalize if some models failed
        weight_sum = sum(self._weights.get(h, 0.0) for h in predictions)
        if weight_sum > 0 and weight_sum != 1.0:
            blended /= weight_sum

        return max(0.0, min(1.0, blended))

    def predict_all(self, features: dict[str, float | None]) -> dict[str, Any]:
        """Predict with diagnostics from all horizons.

        Returns:
            Dict with blended rank, per-horizon ranks, and weights.
        """
        per_horizon: dict[int, float] = {}
        for horizon, model in self._models.items():
            feature_cols = self._feature_names[horizon]
            X = np.array(
                [[features.get(col, float("nan")) for col in feature_cols]],
                dtype=np.float32,
            )
            try:
                pred = float(model.predict(X)[0])
                per_horizon[horizon] = max(0.0, min(1.0, pred))
            except Exception:
                pass

        blended = self.predict(features)
        return {
            "blended_rank": blended,
            "per_horizon": per_horizon,
            "weights": dict(self._weights),
            "n_models": len(self._models),
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize ensemble config for persistence."""
        return {
            "horizons": {
                h: {
                    "weight": self._weights.get(h, 0.0),
                    "n_features": len(self._feature_names.get(h, [])),
                    "metrics": self._metadata.get(h, {}).get("metrics", {}),
                }
                for h in sorted(self._models.keys())
            },
        }
