"""Fill probability model for order execution.

Estimates the probability that a limit order will be filled given current
market microstructure conditions. Uses a lightweight logistic regression
trained via gradient descent on observed fill/no-fill outcomes.

Features (7):
    1. spread_bps        — bid-ask spread in basis points
    2. depth_ratio       — order-book depth at best bid/ask relative to order size
    3. mid_volatility    — recent mid-price volatility (e.g. rolling std)
    4. order_size_pct    — order size as fraction of average daily volume
    5. time_horizon_s    — seconds until order expiry or cancel
    6. queue_depth_ratio — queue depth ahead / order size (from QueuePositionModel)
    7. hawkes_intensity  — current Hawkes process intensity (order flow clustering)

The model learns that fills are more likely when spreads are tight, depth
is high, order size is small relative to the book, and the time horizon
is long. Higher Hawkes intensity indicates clustered order flow, which
increases fill probability for limit orders.

Backwards compatibility: models saved with 5 or 6 features are
automatically zero-padded on load.

Usage::

    from sibyl.execution.fill_probability import (
        FillProbabilityModel,
        FillRecord,
    )

    records = [FillRecord(spread_bps=5.0, depth_ratio=2.1, ...)]
    model = FillProbabilityModel()
    model.fit(records)
    p = model.predict(spread_bps=3.0, depth_ratio=1.5, ...)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

N_FEATURES = 7

# Old models saved with 5 or 6 features are auto-padded on load.
_LEGACY_N_FEATURES_V1 = 5
_LEGACY_N_FEATURES_V2 = 6


# ---------------------------------------------------------------------------
# Data record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FillRecord:
    """Single observation of an order's fill outcome.

    Attributes:
        spread_bps: Bid-ask spread in basis points at order submission.
        depth_ratio: Book depth at best level / order size.
        mid_volatility: Rolling mid-price standard deviation.
        order_size_pct: Order size as percentage of average volume.
        time_horizon_s: Seconds until order expiry or cancel.
        filled: Whether the order was filled.
        queue_depth_ratio: Queue depth ahead / order size (from
            :class:`QueuePositionModel`). Defaults to 0.0 for backwards
            compatibility with records created before this feature.
        hawkes_intensity: Current Hawkes process intensity (from
            :class:`HawkesEstimator`). Higher values indicate clustered
            order flow. Defaults to 0.0 for backwards compatibility.
    """

    spread_bps: float
    depth_ratio: float
    mid_volatility: float
    order_size_pct: float
    time_horizon_s: float
    filled: bool
    queue_depth_ratio: float = 0.0
    hawkes_intensity: float = 0.0


# ---------------------------------------------------------------------------
# FillProbabilityModel
# ---------------------------------------------------------------------------


class FillProbabilityModel:
    """Logistic regression for predicting order fill probability.

    Pure-numpy implementation — no scikit-learn dependency. Uses z-score
    normalisation and L2-regularised gradient descent.
    """

    def __init__(
        self,
        learning_rate: float = 0.01,
        l2_reg: float = 0.01,
    ) -> None:
        self._lr = learning_rate
        self._l2 = l2_reg
        self._weights: np.ndarray | None = None
        self._bias: float | None = None
        self._mean: np.ndarray | None = None
        self._std: np.ndarray | None = None
        self._fitted = False

    # ---- properties --------------------------------------------------------

    @property
    def is_fitted(self) -> bool:
        """Whether the model has been fitted."""
        return self._fitted

    # ---- numerics ----------------------------------------------------------

    @staticmethod
    def _sigmoid(z: np.ndarray) -> np.ndarray:
        """Numerically stable sigmoid function.

        Uses the identity ``sigmoid(z) = exp(z) / (1 + exp(z))`` for
        negative *z* to avoid overflow in ``exp(-z)``.
        """
        with np.errstate(over="ignore", invalid="ignore"):
            return np.where(  # type: ignore[no-any-return]
                z >= 0,
                1.0 / (1.0 + np.exp(-z)),
                np.exp(z) / (1.0 + np.exp(z)),
            )

    # ---- training ----------------------------------------------------------

    def fit(
        self,
        records: list[FillRecord],
        max_iter: int = 1000,
    ) -> None:
        """Train the logistic regression on historical fill records.

        Args:
            records: At least 2 :class:`FillRecord` instances.
            max_iter: Maximum gradient-descent iterations.

        Raises:
            ValueError: If fewer than 2 records are provided.
        """
        if len(records) < 2:
            raise ValueError(f"Need >= 2 records to fit, got {len(records)}")

        n = len(records)

        # Build feature matrix and label vector.
        X = np.empty((n, N_FEATURES), dtype=np.float64)
        y = np.empty(n, dtype=np.float64)

        for i, r in enumerate(records):
            X[i, 0] = r.spread_bps
            X[i, 1] = r.depth_ratio
            X[i, 2] = r.mid_volatility
            X[i, 3] = r.order_size_pct
            X[i, 4] = r.time_horizon_s
            X[i, 5] = r.queue_depth_ratio
            X[i, 6] = r.hawkes_intensity
            y[i] = 1.0 if r.filled else 0.0

        # Z-score normalisation (clamp std to avoid division by zero).
        mean = X.mean(axis=0)
        std = X.std(axis=0)
        std[std < 1e-12] = 1.0
        X_norm = (X - mean) / std

        # Gradient descent.
        w = np.zeros(N_FEATURES, dtype=np.float64)
        b = 0.0

        for _ in range(max_iter):
            p = self._sigmoid(X_norm @ w + b)
            err = p - y
            w -= self._lr * (X_norm.T @ err / n + 2.0 * self._l2 * w)
            b -= self._lr * float(err.mean())

        self._weights = w
        self._bias = b
        self._mean = mean
        self._std = std
        self._fitted = True

    # ---- inference ---------------------------------------------------------

    def predict(
        self,
        spread_bps: float,
        depth_ratio: float,
        mid_vol: float,
        size_pct: float,
        horizon_s: float,
        queue_depth_ratio: float = 0.0,
        hawkes_intensity: float = 0.0,
    ) -> float:
        """Predict fill probability for a single order.

        Args:
            spread_bps: Bid-ask spread in basis points.
            depth_ratio: Book depth at best level / order size.
            mid_vol: Rolling mid-price standard deviation.
            size_pct: Order size as fraction of average volume.
            horizon_s: Seconds until order expiry or cancel.
            queue_depth_ratio: Queue depth ahead / order size (from
                :class:`QueuePositionModel`). Default 0.0 for backwards
                compatibility.
            hawkes_intensity: Current Hawkes process intensity (from
                :class:`HawkesEstimator`). Default 0.0 for backwards
                compatibility.

        Returns:
            Float in [0, 1] representing estimated fill probability.

        Raises:
            RuntimeError: If the model has not been fitted.
        """
        if not self._fitted:
            raise RuntimeError("Model not fitted — call fit() first")

        x = np.array(
            [
                spread_bps,
                depth_ratio,
                mid_vol,
                size_pct,
                horizon_s,
                queue_depth_ratio,
                hawkes_intensity,
            ],
            dtype=np.float64,
        )
        x_norm = (x - self._mean) / self._std  # type: ignore[operator]
        z = float(x_norm @ self._weights + self._bias)  # type: ignore[operator]
        return float(self._sigmoid(np.array([z]))[0])

    # ---- persistence -------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save model parameters to JSON.

        Raises:
            RuntimeError: If the model has not been fitted.
        """
        if not self._fitted:
            raise RuntimeError("Cannot save unfitted model")

        data = {
            "n_features": N_FEATURES,
            "weights": self._weights.tolist(),  # type: ignore[union-attr]
            "bias": self._bias,
            "mean": self._mean.tolist(),  # type: ignore[union-attr]
            "std": self._std.tolist(),  # type: ignore[union-attr]
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> FillProbabilityModel:
        """Load a fitted model from JSON.

        Supports backwards-compatible loading of legacy 5- and 6-feature
        models. Missing feature slots are zero-padded so they contribute
        zero to predictions.

        Args:
            path: Path to a JSON file written by :meth:`save`.

        Returns:
            A fitted :class:`FillProbabilityModel`.
        """
        p = Path(path)
        raw = json.loads(p.read_text())

        model = cls()
        weights = np.array(raw["weights"], dtype=np.float64)
        mean = np.array(raw["mean"], dtype=np.float64)
        std = np.array(raw["std"], dtype=np.float64)

        # Backwards-compat: zero-pad legacy models to current N_FEATURES.
        n_loaded = len(weights)
        if n_loaded < N_FEATURES:
            pad = N_FEATURES - n_loaded
            logger.info(
                "Loading legacy %d-feature model, zero-padding to %d features",
                n_loaded,
                N_FEATURES,
            )
            weights = np.append(weights, [0.0] * pad)
            mean = np.append(mean, [0.0] * pad)
            std = np.append(std, [1.0] * pad)  # std=1.0 so normalisation is no-op

        model._weights = weights
        model._bias = float(raw["bias"])
        model._mean = mean
        model._std = std
        model._fitted = True
        return model
