"""TabPFN wrapper for DirichletStacker ensemble.

TabPFN uses in-context learning -- it needs training data at prediction time.
We store the training set and pass it along with each prediction request.

This is an optional dependency: if ``tabpfn`` is not installed, the class
raises ``ImportError`` on instantiation.  Callers (CryptoModel, trainer)
catch this and skip TabPFN gracefully.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import atomic_write_bytes, atomic_write_text

logger = logging.getLogger(__name__)


class TabPFNExpert:
    """TabPFN wrapper for DirichletStacker ensemble.

    TabPFN uses in-context learning -- it needs training data at prediction
    time.  We store the training set and pass it along with each prediction
    request.

    Parameters
    ----------
    n_ensemble:
        Number of ensemble configurations for TabPFNClassifier.
    """

    def __init__(self, n_ensemble: int = 16) -> None:
        """Wrap TabPFNClassifier.  Raises ImportError if tabpfn not installed."""
        try:
            from tabpfn import TabPFNClassifier
        except ImportError:
            raise ImportError(
                "tabpfn is required for TabPFNExpert. Install with: pip install tabpfn"
            )
        self._model: Any = TabPFNClassifier(n_ensemble=n_ensemble)
        self._n_ensemble = n_ensemble
        self._is_fitted = False
        self._X_train: np.ndarray | None = None
        self._y_train: np.ndarray | None = None

    def fit(self, X: np.ndarray, y: np.ndarray) -> None:
        """Store training data and fit the TabPFN model.

        Parameters
        ----------
        X:
            Training feature matrix (n_samples, n_features).
        y:
            Binary labels (0 or 1).
        """
        if len(X) == 0:
            raise ValueError("Training data must not be empty")
        self._X_train = np.asarray(X, dtype=np.float64)
        self._y_train = np.asarray(y, dtype=np.float64)
        self._model.fit(self._X_train, self._y_train)
        self._is_fitted = True

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Return P(Y=1) for each row.

        Parameters
        ----------
        X:
            Feature matrix (n_samples, n_features).

        Returns
        -------
        1-D array of probabilities in [0, 1].
        """
        if not self._is_fitted:
            raise ValueError("TabPFNExpert has not been fitted yet")
        X = np.asarray(X, dtype=np.float64)
        proba = self._model.predict_proba(X)
        result = proba[:, 1] if proba.ndim == 2 else proba
        return np.asarray(result)

    def predict_single(self, features: dict[str, float], feature_names: list[str]) -> float:
        """Single prediction for live use.

        Constructs a 1-row feature matrix from *features* dict using the
        column order given by *feature_names*.
        """
        X = np.array(
            [[features.get(f, float("nan")) for f in feature_names]],
            dtype=np.float64,
        )
        return float(self.predict_proba(X)[0])

    @property
    def is_fitted(self) -> bool:
        return self._is_fitted

    @property
    def n_ensemble(self) -> int:
        return self._n_ensemble

    # -- Persistence -----------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save training data (TabPFN doesn't have traditional model weights).

        Creates a directory containing:
        - ``X_train.npy``: training features
        - ``y_train.npy``: training labels
        - ``config.json``: hyperparameters (n_ensemble)
        """
        if not self._is_fitted:
            raise ValueError("Cannot save unfitted TabPFNExpert")
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        assert self._X_train is not None and self._y_train is not None
        # No torch weights here -- just numpy arrays + json, so this is
        # atomic-write-only (no weights_sha256/CheckpointIntegrityError
        # machinery, per the module note in atomic_io.py). Config written
        # LAST since it's the cheapest of the three and least likely to be
        # the one a reader checks for "is this checkpoint complete".
        import io

        buf = io.BytesIO()
        np.save(buf, self._X_train)
        atomic_write_bytes(p / "X_train.npy", buf.getvalue())

        buf = io.BytesIO()
        np.save(buf, self._y_train)
        atomic_write_bytes(p / "y_train.npy", buf.getvalue())

        atomic_write_text(p / "config.json", json.dumps({"n_ensemble": self._n_ensemble}))
        logger.info("TabPFNExpert saved to %s", p)

    @classmethod
    def load(cls, path: str | Path) -> TabPFNExpert:
        """Load training data and refit.

        Requires ``tabpfn`` to be installed (raises ImportError otherwise).
        """
        p = Path(path)
        config = json.loads((p / "config.json").read_text())
        X = np.load(p / "X_train.npy")
        y = np.load(p / "y_train.npy")
        expert = cls(n_ensemble=config.get("n_ensemble", 16))
        expert.fit(X, y)
        logger.info("TabPFNExpert loaded from %s (%d training samples)", p, len(X))
        return expert
