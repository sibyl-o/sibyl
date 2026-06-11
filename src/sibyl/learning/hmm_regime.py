"""Hidden Markov Model regime detection for financial time series.

3-state Gaussian HMM trained on returns + volatility:
  - State 0 (bear): negative mean return, high volatility
  - State 1 (neutral): near-zero return, moderate volatility
  - State 2 (bull): positive mean return, low volatility

The model is fit once on historical data and then used for online inference.
State labels are sorted by mean return (highest=bull, lowest=bear) so they
remain consistent across refits.

Dependency: hmmlearn (optional -- deferred import, graceful fallback)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


class HMMRegimeDetector:
    """3-state Gaussian HMM for market regime detection.

    Uses hmmlearn.GaussianHMM with 2 observation features:
    1. Log returns (1-day)
    2. Rolling volatility (7-day realized vol)

    States are always sorted so state 0 = bear, 1 = neutral, 2 = bull
    (by ASCENDING mean return of each state) — matching
    conformal_prediction.py and the trainer's regime labels. Downstream
    consumers (regime_tactics, equities features) rely on this ordinal.
    """

    def __init__(
        self,
        n_states: int = 3,
        n_iter: int = 100,
        random_state: int = 42,
    ) -> None:
        self._n_states = n_states
        self._n_iter = n_iter
        self._random_state = random_state
        self._model: Any = None  # GaussianHMM instance (optional dep)
        self._state_order: list[int] | None = None
        self._fitted = False

    def fit(self, prices: np.ndarray) -> HMMRegimeDetector:
        """Fit HMM on price series. Requires hmmlearn.

        Args:
            prices: 1D array of close prices (at least 60 observations).

        Returns:
            self for chaining.

        Raises:
            ImportError: if hmmlearn not installed.
            ValueError: if insufficient data.
        """
        try:
            from hmmlearn.hmm import GaussianHMM
        except ImportError:
            raise ImportError(
                "hmmlearn is required for HMM regime detection. Install with: pip install hmmlearn"
            )

        if len(prices) < 60:
            raise ValueError(f"Need at least 60 price observations, got {len(prices)}")

        # Guard against zero/negative prices which would produce NaN/inf log returns
        prices = np.asarray(prices, dtype=np.float64)
        if np.any(prices <= 0):
            raise ValueError("Prices must be strictly positive for log returns")

        # Compute features: log returns + 7d rolling vol
        log_returns = np.diff(np.log(prices))
        # Rolling 7d vol (annualized) — vectorized via stride_tricks
        _window = 7
        n = len(log_returns)
        rolling_vol = np.empty(n)
        # Warmup period: use expanding window
        for i in range(_window - 1):
            rolling_vol[i] = np.std(log_returns[: i + 1]) * np.sqrt(365)
        # Steady state: fixed window via vectorized computation
        if n >= _window:
            from numpy.lib.stride_tricks import sliding_window_view

            windows = sliding_window_view(log_returns, _window)
            rolling_vol[_window - 1 :] = np.std(windows, axis=1) * np.sqrt(365)

        # Stack features (n_samples, 2)
        X = np.column_stack([log_returns, rolling_vol])

        # Fit HMM
        self._model = GaussianHMM(
            n_components=self._n_states,
            covariance_type="full",
            n_iter=self._n_iter,
            random_state=self._random_state,
        )
        self._model.fit(X)

        # Sort states by mean return ascending (state 0 = lowest return = bear)
        # This matches the convention in trainer._compute_regime_labels()
        # and RegimeConformalPredictor (0=bear, 1=neutral, 2=bull).
        mean_returns = self._model.means_[:, 0]  # First feature = returns
        self._state_order = [int(x) for x in np.argsort(mean_returns)]  # Ascending

        self._fitted = True
        logger.info(
            "HMM fitted: %d states, %d observations, mean returns=%s",
            self._n_states,
            len(X),
            [f"{self._model.means_[s, 0]:.6f}" for s in self._state_order],
        )
        return self

    def predict(self, prices: np.ndarray) -> dict[str, float]:
        """Predict current regime from recent prices.

        Args:
            prices: 1D array of recent close prices (at least 8 for rolling vol).

        Returns:
            Dict with:
                hmm_regime: 0 (bear), 1 (neutral), 2 (bull), or NaN
                hmm_bull_prob: P(bull state)
                hmm_bear_prob: P(bear state)
        """
        result: dict[str, float] = {
            "hmm_regime": float("nan"),
            "hmm_bull_prob": float("nan"),
            "hmm_bear_prob": float("nan"),
        }

        if not self._fitted or self._model is None or self._state_order is None:
            return result

        if len(prices) < 8:
            return result

        try:
            log_returns = np.diff(np.log(prices))
            rolling_vol = np.array(
                [
                    np.std(log_returns[max(0, i - 6) : i + 1]) * np.sqrt(365)
                    for i in range(len(log_returns))
                ]
            )
            X = np.column_stack([log_returns, rolling_vol])

            # Get state probabilities for the last observation
            posteriors = self._model.predict_proba(X)
            last_probs = posteriors[-1]  # Probabilities for most recent timestep

            # Map to semantic states (state_order sorted ascending by mean return)
            bear_idx = self._state_order[0]  # Index of bear state (lowest mean return)
            bull_idx = self._state_order[-1]  # Index of bull state (highest mean return)

            # Most likely regime (mapped to semantic ordering)
            raw_state = int(np.argmax(last_probs))
            result["hmm_regime"] = float(self._state_order.index(raw_state))

            result["hmm_bull_prob"] = float(last_probs[bull_idx])
            result["hmm_bear_prob"] = float(last_probs[bear_idx])
        except Exception:
            logger.debug("HMM predict failed, returning NaN defaults", exc_info=True)

        return result

    def save(self, path: str | Path) -> None:
        """Save fitted model to JSON-compatible format."""
        if not self._fitted or self._model is None:
            raise ValueError("Model not fitted")

        data = {
            "n_states": self._n_states,
            "n_iter": self._n_iter,
            "random_state": self._random_state,
            "state_order": self._state_order,
            "means": self._model.means_.tolist(),
            "covars": self._model.covars_.tolist(),
            "transmat": self._model.transmat_.tolist(),
            "startprob": self._model.startprob_.tolist(),
        }

        Path(path).write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> HMMRegimeDetector:
        """Load a previously fitted model."""
        try:
            from hmmlearn.hmm import GaussianHMM
        except ImportError:
            raise ImportError("hmmlearn is required to load HMM models")

        data = json.loads(Path(path).read_text())

        detector = cls(
            n_states=data["n_states"],
            n_iter=data["n_iter"],
            random_state=data["random_state"],
        )

        model = GaussianHMM(
            n_components=data["n_states"],
            covariance_type="full",
        )
        model.means_ = np.array(data["means"])
        model.covars_ = np.array(data["covars"])
        model.transmat_ = np.array(data["transmat"])
        model.startprob_ = np.array(data["startprob"])

        detector._model = model
        detector._state_order = data["state_order"]
        detector._fitted = True

        return detector

    def stability_check(self, min_spread: float = 0.001) -> bool:
        """Check if HMM states are well-separated.

        If the spread between the highest and lowest mean return across
        states is too small, the HMM is not distinguishing regimes
        meaningfully and a deterministic fallback should be used.

        Args:
            min_spread: Minimum absolute difference in mean returns
                between the bull and bear states. Default 0.001 (0.1%).

        Returns:
            True if states are well-separated, False otherwise.
        """
        if not self._fitted or self._model is None or self._state_order is None:
            return False

        mean_returns = self._model.means_[:, 0]
        spread = float(np.max(mean_returns) - np.min(mean_returns))
        well_separated = spread >= min_spread

        if not well_separated:
            logger.warning(
                "HMM states poorly separated (spread=%.6f < min_spread=%.6f), "
                "recommend vol-percentile fallback",
                spread,
                min_spread,
            )

        return well_separated

    @property
    def fitted(self) -> bool:
        """Whether the model has been fitted."""
        return self._fitted
