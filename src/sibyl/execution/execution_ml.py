"""XGBoost execution ML selector for order type prediction.

Replaces/augments rule-based AdaptiveAggressionController with a learned
model trained on historical execution outcomes. Predicts which
ExecutionStyle (ioc, limit_best, passive) maximizes net edge captured.

Features (10):
    spread_bps, depth_ratio, mid_volatility, hawkes_intensity,
    fill_probability, vpin, edge_cents, kelly_fraction,
    hour_of_day, regime_state

Usage::

    selector = ExecutionMLSelector.load("exec_ml.json")
    style = selector.predict(features_dict)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from xgboost import XGBClassifier

logger = logging.getLogger(__name__)

FEATURE_NAMES = [
    "spread_bps",
    "depth_ratio",
    "mid_volatility",
    "hawkes_intensity",
    "fill_probability",
    "vpin",
    "edge_cents",
    "kelly_fraction",
    "hour_of_day",
    "regime_state",
]

_LABEL_MAP = {"ioc": 0, "limit_best": 1, "passive": 2}
_LABEL_INV = {v: k for k, v in _LABEL_MAP.items()}
_DEFAULT_STYLE = "ioc"


class ExecutionMLSelector:
    """XGBoost multiclass classifier for execution style prediction.

    Falls back to "ioc" when unfitted.
    """

    def __init__(self) -> None:
        self._model: XGBClassifier | None = None
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict(self, features: dict[str, float]) -> str:
        """Predict the best execution style.

        Args:
            features: Dict with keys from FEATURE_NAMES. Missing keys
                are filled with 0.0.

        Returns:
            One of "ioc", "limit_best", "passive".
        """
        if not self._fitted or self._model is None:
            return _DEFAULT_STYLE

        x = np.array(
            [features.get(f, 0.0) for f in FEATURE_NAMES],
            dtype=np.float32,
        ).reshape(1, -1)

        pred = int(self._model.predict(x)[0])
        return _LABEL_INV.get(pred, _DEFAULT_STYLE)

    def save(self, path: str) -> None:
        """Save model to JSON (XGBoost internal format)."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)

        if not self._fitted or self._model is None:
            p.write_text(json.dumps({"fitted": False}))
            return

        model_path = p.with_suffix(".xgb.json")
        self._model.save_model(str(model_path))
        p.write_text(
            json.dumps(
                {
                    "fitted": True,
                    "model_path": model_path.name,
                    "feature_names": FEATURE_NAMES,
                }
            )
        )

    @classmethod
    def load(cls, path: str) -> ExecutionMLSelector:
        """Load a saved model."""
        p = Path(path)
        raw = json.loads(p.read_text())
        sel = cls()

        if not raw.get("fitted", False):
            return sel

        import xgboost as xgb

        model_path = p.parent / raw["model_path"]
        sel._model = xgb.XGBClassifier()
        sel._model.load_model(str(model_path))
        sel._fitted = True
        return sel


class ExecutionMLTrainer:
    """Offline trainer for ExecutionMLSelector.

    Args:
        n_estimators: Number of boosting rounds.
        max_depth: Maximum tree depth.
        learning_rate: XGBoost learning rate.
    """

    def __init__(
        self,
        n_estimators: int = 100,
        max_depth: int = 4,
        learning_rate: float = 0.1,
    ) -> None:
        self._n_estimators = n_estimators
        self._max_depth = max_depth
        self._lr = learning_rate

    def fit(self, records: list[dict]) -> ExecutionMLSelector:
        """Train from historical execution records.

        Args:
            records: List of dicts with keys "features" (dict) and
                "best_style" (str: ioc/limit_best/passive).

        Returns:
            Fitted ExecutionMLSelector.

        Raises:
            ValueError: If fewer than 5 records provided.
        """
        if len(records) < 5:
            raise ValueError(
                f"Need >= 5 records to train, got {len(records)}"
            )

        import xgboost as xgb

        n = len(records)
        X = np.empty((n, len(FEATURE_NAMES)), dtype=np.float32)
        y = np.empty(n, dtype=np.int32)

        for i, rec in enumerate(records):
            feats = rec["features"]
            for j, fname in enumerate(FEATURE_NAMES):
                X[i, j] = feats.get(fname, 0.0)
            y[i] = _LABEL_MAP.get(rec["best_style"], 0)

        model = xgb.XGBClassifier(
            n_estimators=self._n_estimators,
            max_depth=self._max_depth,
            learning_rate=self._lr,
            objective="multi:softmax",
            num_class=3,
            eval_metric="mlogloss",
            verbosity=0,
        )
        model.fit(X, y)

        selector = ExecutionMLSelector()
        selector._model = model
        selector._fitted = True
        return selector
