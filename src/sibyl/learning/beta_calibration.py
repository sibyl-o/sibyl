"""3-parameter beta calibration (Kull et al. 2017).

Maps raw model probabilities through:
    calibrated(p) = 1 / (1 + 1 / (exp(c) · p^a · (1-p)^b))

When a=1, b=1, c=0 this reduces to Platt scaling, so beta calibration
is strictly more expressive.  The three parameters are fitted by
minimizing log-loss on a held-out calibration set.

No external dependencies at inference time — only ``math.exp``, ``math.log``.
``scipy.optimize.minimize`` (Nelder-Mead) is used only during ``fit()``.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path

from sibyl.atomic_io import atomic_write_text

logger = logging.getLogger(__name__)

_EPS = 1e-12  # clamp for log/pow safety


class BetaCalibrator:
    """3-param beta calibration: fit on (prob, label) pairs, transform at inference."""

    def __init__(self) -> None:
        self.a: float = 1.0
        self.b: float = 1.0
        self.c: float = 0.0

    # -- Fitting ---------------------------------------------------------------

    def fit(self, probs: list[float], labels: list[int]) -> None:
        """Fit a, b, c by minimizing log-loss on a calibration set.

        Args:
            probs:  Model output probabilities (0-1).
            labels: Binary ground-truth labels (0 or 1).
        """
        if len(probs) != len(labels):
            raise ValueError("probs and labels must have the same length")
        if len(probs) == 0:
            raise ValueError("calibration set must not be empty")

        from scipy.optimize import minimize

        # Clamp probabilities away from 0/1 for numerical safety in log/pow
        ps = [max(_EPS, min(1.0 - _EPS, p)) for p in probs]
        ys = list(labels)

        def neg_log_likelihood(params: list[float]) -> float:
            a, b, c = params
            nll = 0.0
            for p, y in zip(ps, ys):
                cal = self._transform_raw(p, a, b, c)
                cal = max(_EPS, min(1.0 - _EPS, cal))
                if y == 1:
                    nll -= math.log(cal)
                else:
                    nll -= math.log(1.0 - cal)
            return nll

        result = minimize(
            neg_log_likelihood,
            x0=[1.0, 1.0, 0.0],
            method="Nelder-Mead",
            options={"maxiter": 2000, "xatol": 1e-6, "fatol": 1e-8},
        )

        if not result.success:
            logger.warning("Beta calibration did not converge: %s", result.message)

        self.a, self.b, self.c = float(result.x[0]), float(result.x[1]), float(result.x[2])
        logger.info(
            "Beta calibration fitted: a=%.4f, b=%.4f, c=%.4f (nll=%.4f)",
            self.a,
            self.b,
            self.c,
            result.fun,
        )

    # -- Transform -------------------------------------------------------------

    def transform(self, prob: float) -> float:
        """Apply beta calibration to a single probability.

        Pure math — no external dependencies.
        """
        return self._transform_raw(prob, self.a, self.b, self.c)

    @staticmethod
    def _transform_raw(p: float, a: float, b: float, c: float) -> float:
        """Core transform: 1 / (1 + 1 / (exp(c) · p^a · (1-p)^b))."""
        p = max(_EPS, min(1.0 - _EPS, p))
        try:
            # log-space for numerical stability:
            # log_odds = c + a*log(p) + b*log(1-p)
            log_odds = c + a * math.log(p) + b * math.log(1.0 - p)
            # Guard against extreme values
            if log_odds > 30:
                return 1.0 - _EPS
            if log_odds < -30:
                return _EPS
            return 1.0 / (1.0 + math.exp(-log_odds))
        except (OverflowError, ValueError):
            return 0.5

    # -- Persistence -----------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {"a": self.a, "b": self.b, "c": self.c}
        atomic_write_text(path, json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> BetaCalibrator:
        data = json.loads(path.read_text())
        cal = cls()
        cal.a = float(data["a"])
        cal.b = float(data["b"])
        cal.c = float(data["c"])
        return cal
