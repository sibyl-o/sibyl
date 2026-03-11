"""GMM 4-regime macro detector for cross-domain regime conditioning.

Fits a Gaussian Mixture Model on 6 macro features to identify:
  - State 0 (growth): low spreads, healthy activity
  - State 1 (inflation): elevated breakevens, moderate spreads
  - State 2 (precarious): widening spreads, mixed signals
  - State 3 (crisis): wide spreads, high VIX, correlated sell-off

States are sorted by ascending mean HY spread: growth has lowest,
crisis has highest.

Reference:
    Ang & Bekaert (2002) — Regime switches in interest rates.
    Guidolin & Timmermann (2008) — GMM regime detection for asset allocation.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MacroRegimeConfig:
    """Configuration for GMM macro regime detection."""

    n_components: int = 4
    min_observations: int = 60
    random_state: int = 42


# Feature indices for build_features_from_macro
_FEATURE_SERIES = [
    "BAMLH0A0HYM2",  # HY OAS
    "T10YIE",         # 10Y breakeven
    "DGS10",          # 10Y yield (for yield curve)
    "DGS2",           # 2Y yield (for yield curve)
    "VIXCLS",         # VIX
    "GDPC1",          # Real GDP
]


class MacroRegimeDetector:
    """4-state GMM for macro regime detection.

    Uses sklearn.mixture.GaussianMixture on 6 macro features:
    1. HY OAS (BAMLH0A0HYM2)
    2. 10Y breakeven (T10YIE)
    3. Yield curve slope (DGS10 - DGS2)
    4. VIX (VIXCLS)
    5. GDP QoQ change (GDPC1)
    6. Stock-bond correlation proxy

    States sorted by ascending mean HY spread.
    """

    def __init__(self, config: MacroRegimeConfig | None = None) -> None:
        self._config = config or MacroRegimeConfig()
        self._model: Any = None
        self._state_order: list[int] | None = None
        self._fitted = False

    @property
    def config(self) -> MacroRegimeConfig:
        return self._config

    @property
    def fitted(self) -> bool:
        return self._fitted

    def fit(self, feature_matrix: np.ndarray) -> MacroRegimeDetector:
        """Fit GMM on macro feature matrix.

        Args:
            feature_matrix: (n_samples, 6) array of macro features.

        Returns:
            self for chaining.
        """
        from sklearn.mixture import GaussianMixture

        X = np.asarray(feature_matrix, dtype=np.float64)
        if X.ndim != 2 or X.shape[1] < 1:
            logger.warning("Invalid feature matrix shape: %s", X.shape)
            return self

        if len(X) < self._config.min_observations:
            logger.warning(
                "Insufficient data for GMM fit: %d < %d",
                len(X), self._config.min_observations,
            )
            return self

        self._model = GaussianMixture(
            n_components=self._config.n_components,
            random_state=self._config.random_state,
            n_init=3,
        )
        self._model.fit(X)

        # Sort states by ascending mean of first feature (HY OAS)
        mean_hy = self._model.means_[:, 0]
        self._state_order = [int(x) for x in np.argsort(mean_hy)]

        self._fitted = True
        logger.info(
            "MacroRegimeDetector fitted: %d components, %d observations, "
            "mean HY OAS per state=%s",
            self._config.n_components, len(X),
            [f"{self._model.means_[s, 0]:.1f}" for s in self._state_order],
        )
        return self

    def predict(self, features: np.ndarray) -> dict[str, float] | None:
        """Predict macro regime for a single observation.

        Args:
            features: 1D array of 6 macro features (same order as fit).

        Returns:
            Dict with macro_regime (0-3) and macro_regime_prob, or None
            if model not fitted.
        """
        if not self._fitted or self._model is None or self._state_order is None:
            return None

        x = np.asarray(features, dtype=np.float64).reshape(1, -1)
        probs = self._model.predict_proba(x)[0]
        raw_state = int(np.argmax(probs))

        # Map to semantic label via state_order
        semantic = self._state_order.index(raw_state)
        prob = float(probs[raw_state])

        return {
            "macro_regime": float(semantic),
            "macro_regime_prob": prob,
        }

    @staticmethod
    def build_features_from_macro(
        macro: dict | None,
        as_of: object,
    ) -> np.ndarray | None:
        """Extract 6 GMM input features from macro data provider.

        Returns:
            1D array of [hy_oas, breakeven_10y, yield_slope, vix, gdp_qoq, sb_corr],
            or None if insufficient data.
        """
        if macro is None:
            return None

        from sibyl.domains.shared.macro_provider import MacroDataProvider

        hy = MacroDataProvider.latest_value(macro, "BAMLH0A0HYM2", as_of)
        be10 = MacroDataProvider.latest_value(macro, "T10YIE", as_of)
        y10 = MacroDataProvider.latest_value(macro, "DGS10", as_of)
        y2 = MacroDataProvider.latest_value(macro, "DGS2", as_of)
        vix = MacroDataProvider.latest_value(macro, "VIXCLS", as_of)
        gdp = MacroDataProvider.latest_value(macro, "GDPC1", as_of)

        # Require at least HY + VIX
        if hy is None or vix is None:
            return None

        yield_slope = (y10 - y2) if (y10 is not None and y2 is not None) else 0.0
        be10_val = be10 if be10 is not None else 0.0
        gdp_val = gdp if gdp is not None else 0.0
        # Stock-bond correlation proxy: 0 when data unavailable
        sb_corr = 0.0

        return np.array(
            [hy, be10_val, yield_slope, vix, gdp_val, sb_corr],
            dtype=np.float64,
        )

    def save(self, path: str | Path) -> None:
        """Save fitted model to JSON."""
        if not self._fitted or self._model is None:
            raise ValueError("Model not fitted — nothing to save")

        data: dict[str, Any] = {
            "config": {
                "n_components": self._config.n_components,
                "min_observations": self._config.min_observations,
                "random_state": self._config.random_state,
            },
            "state_order": self._state_order,
            "means": self._model.means_.tolist(),
            "covariances": self._model.covariances_.tolist(),
            "weights": self._model.weights_.tolist(),
        }
        Path(path).write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> MacroRegimeDetector:
        """Restore a previously saved detector from JSON."""
        from sklearn.mixture import GaussianMixture

        data = json.loads(Path(path).read_text())
        cfg = MacroRegimeConfig(**data["config"])
        detector = cls(config=cfg)

        model = GaussianMixture(
            n_components=cfg.n_components,
            random_state=cfg.random_state,
        )
        model.means_ = np.array(data["means"])
        model.covariances_ = np.array(data["covariances"])
        model.weights_ = np.array(data["weights"])
        # Required for predict_proba
        model.precisions_cholesky_ = np.linalg.cholesky(
            np.linalg.inv(model.covariances_)
        )

        detector._model = model
        detector._state_order = data["state_order"]
        detector._fitted = True
        return detector
