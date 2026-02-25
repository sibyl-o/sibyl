"""Kyle's Lambda market impact estimator.

Implements the Kyle (1985) model for estimating permanent price impact
from order flow. The core idea is that informed trading creates a linear
relationship between signed order volume and price changes:

    Dp = alpha + lambda * V + epsilon

where *Dp* is the price change, *V* is the signed volume (positive for
buys, negative for sells), *lambda* quantifies the market's information
content per unit of order flow, and *alpha* is a drift term.

Lambda is estimated via ridge-regularised OLS on a rolling window of
(price_change, signed_volume) observations stored in a ring buffer.

Usage::

    from sibyl.execution.kyle_lambda import KyleLambda, KyleLambdaConfig

    estimator = KyleLambda(KyleLambdaConfig(window=100))
    for dp, sv in observations:
        estimator.update(dp, sv)
    lam = estimator.lambda_value  # slope coefficient
"""

from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class KyleLambdaConfig:
    """Parameters for Kyle's Lambda estimator."""

    window: int = 100
    min_observations: int = 20
    regularization: float = 1e-8


# ---------------------------------------------------------------------------
# KyleLambda
# ---------------------------------------------------------------------------


class KyleLambda:
    """Rolling-window OLS estimator for Kyle's Lambda.

    Maintains a ring buffer of ``(price_change, signed_volume)`` pairs and
    fits the regression ``Dp = alpha + lambda * V + epsilon`` whenever at
    least ``min_observations`` data points are available.

    The ridge regularisation term prevents numerical blow-up when the
    design matrix is near-singular (e.g. constant signed volume).
    """

    def __init__(self, config: KyleLambdaConfig | None = None) -> None:
        self._config = config or KyleLambdaConfig()
        self._buffer: deque[tuple[float, float]] = deque(
            maxlen=self._config.window,
        )
        self._lambda: float | None = None
        self._r_squared: float | None = None

    # ---- streaming updates -------------------------------------------------

    def update(self, price_change: float, signed_volume: float) -> None:
        """Append an observation and recompute the estimate.

        Args:
            price_change: Price movement (e.g. mid-price delta in cents).
            signed_volume: Signed order volume (positive = buy, negative = sell).
        """
        self._buffer.append((price_change, signed_volume))
        self._fit()

    # ---- estimation --------------------------------------------------------

    def estimate(self) -> float | None:
        """Return the current lambda estimate, or ``None`` if insufficient data."""
        return self._lambda

    @property
    def lambda_value(self) -> float | None:
        """Current lambda (slope coefficient), or ``None``."""
        return self._lambda

    @property
    def r_squared(self) -> float | None:
        """Coefficient of determination for the most recent fit, or ``None``."""
        return self._r_squared

    @property
    def n_observations(self) -> int:
        """Number of observations currently in the ring buffer."""
        return len(self._buffer)

    # ---- persistence -------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save estimator state to JSON."""
        data = {
            "config": asdict(self._config),
            "lambda_value": self._lambda,
            "r_squared": self._r_squared,
            "buffer": list(self._buffer),
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> KyleLambda:
        """Reconstruct an estimator from a JSON snapshot."""
        p = Path(path)
        raw = json.loads(p.read_text())

        config_data = raw.get("config", {})
        config = KyleLambdaConfig(**config_data)
        estimator = cls(config)

        # Restore buffer contents (respects maxlen via extend).
        for pair in raw.get("buffer", []):
            estimator._buffer.append(tuple(pair))  # type: ignore[arg-type]

        estimator._lambda = raw.get("lambda_value")
        estimator._r_squared = raw.get("r_squared")
        return estimator

    # ---- internals ---------------------------------------------------------

    def _fit(self) -> None:
        """Run ridge-regularised OLS on the current buffer.

        Sets ``_lambda`` and ``_r_squared`` when the buffer contains at
        least ``min_observations`` points; clears them otherwise.
        """
        n = len(self._buffer)
        if n < self._config.min_observations:
            self._lambda = None
            self._r_squared = None
            return

        # Build arrays from buffer.
        y = np.empty(n, dtype=np.float64)
        X = np.empty((n, 2), dtype=np.float64)
        for i, (dp, sv) in enumerate(self._buffer):
            y[i] = dp
            X[i, 0] = 1.0   # intercept
            X[i, 1] = sv     # signed volume

        # Ridge OLS: beta = (X'X + reg*I)^{-1} X'y
        XtX = X.T @ X
        reg = self._config.regularization
        XtX[0, 0] += reg
        XtX[1, 1] += reg

        Xty = X.T @ y

        try:
            beta = np.linalg.solve(XtX, Xty)
        except np.linalg.LinAlgError:
            logger.warning("Kyle lambda: singular matrix, skipping fit")
            self._lambda = None
            self._r_squared = None
            return

        lam = float(beta[1])

        # R-squared = 1 - SS_res / SS_tot
        residuals = y - X @ beta
        ss_res = float(residuals @ residuals)
        y_mean = float(y.mean())
        ss_tot = float(np.sum((y - y_mean) ** 2))

        if ss_tot == 0.0:
            # Constant response -- model explains nothing (or everything
            # trivially).  Convention: R^2 = 0 when there is no variance.
            r_sq = 0.0
        else:
            r_sq = 1.0 - ss_res / ss_tot

        self._lambda = lam
        self._r_squared = r_sq
