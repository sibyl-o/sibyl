"""Unified interface for ensemble base learners (XGBoost, LightGBM, CatBoost).

Provides a thin wrapper so diverse learner types present the same
``predict_proba`` / ``save`` / ``load`` interface used by the crypto
ensemble averaging pipeline.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


class BaseLearner:
    """Wrapper providing unified predict_proba + save/load for diverse learners."""

    def __init__(self, model: Any, learner_type: str, seed: int) -> None:
        self._model = model
        self._learner_type = learner_type  # "xgboost", "lightgbm", "catboost"
        self._seed = seed

    @property
    def learner_type(self) -> str:
        return self._learner_type

    @property
    def seed(self) -> int:
        return self._seed

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Return shape (n_samples, 2) array of [P(0), P(1)]."""
        result: np.ndarray = self._model.predict_proba(X)
        return result

    def save(self, path: str | Path) -> None:
        """Save model + metadata alongside *path*.

        Writes:
          - *path*          -- the serialised model file
          - *path*.meta.json -- learner type + seed metadata
        """
        path = Path(path)
        meta = {"learner_type": self._learner_type, "seed": self._seed}
        path.with_suffix(".meta.json").write_text(json.dumps(meta, indent=2))

        if self._learner_type == "xgboost":
            self._model.save_model(str(path))
        elif self._learner_type == "lightgbm":
            self._model.booster_.save_model(str(path))
        elif self._learner_type == "catboost":
            self._model.save_model(str(path))

    @classmethod
    def load(cls, path: str | Path) -> BaseLearner:
        """Load from *path* (auto-detects learner type from metadata)."""
        path = Path(path)
        meta_path = path.with_suffix(".meta.json")

        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
            learner_type: str = meta["learner_type"]
            seed: int = meta["seed"]
        else:
            # Fallback: assume xgboost (backward compat with existing model files)
            learner_type = "xgboost"
            seed = 0

        model: Any
        if learner_type == "xgboost":
            import xgboost as xgb

            model = xgb.XGBClassifier()
            model.load_model(str(path))
        elif learner_type == "lightgbm":
            import lightgbm as lgb

            booster = lgb.Booster(model_file=str(path))
            model = _LGBWrapper(booster)
        elif learner_type == "catboost":
            from catboost import CatBoostClassifier

            model = CatBoostClassifier()
            model.load_model(str(path))
        else:
            raise ValueError(f"Unknown learner type: {learner_type}")

        return cls(model, learner_type, seed)


class _LGBWrapper:
    """Minimal wrapper for LightGBM ``Booster`` to provide ``predict_proba``."""

    def __init__(self, booster: Any) -> None:
        self._booster = booster

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """LightGBM Booster.predict returns P(class=1) directly."""
        p1 = self._booster.predict(X)
        return np.column_stack([1 - p1, p1])
