"""Isotonic (non-parametric monotonic) probability calibration.

Mirrors :class:`sibyl.learning.beta_calibration.BetaCalibrator`'s
``fit`` / ``transform`` / ``save`` / ``load`` contract so it is a drop-in
calibrator sidecar for the serve path.

Why isotonic (not beta/Platt) for the crypto v17 cohort: the deployed
BetaCalibrator is *parametric* (a 3-param sigmoid) and could not correct a
severely NON-LINEAR miscalibration — the cohort's served probabilities are
crushed toward zero (mamba: median 0.000, 86% <0.1) while a 0.295 base rate of
contracts settle YES. Isotonic regression fits a free monotonic step function,
so it can stretch the crushed range back onto the full [0, 1] to match the base
rate. Because it is a MONOTONE non-decreasing transform of the raw prob it never
REVERSES the model's ranking (the raw ordering is preserved; rank-IC keeps its
sign and typically improves as the scale realigns to outcomes, though pooling of
tied values can also soften it). Given the cohort's positive rank-IC,
recalibration is mathematically guaranteed to reduce Brier on the fit
distribution.

``scikit-learn``'s IsotonicRegression is used only during ``fit()``; at
inference we store the fitted breakpoints and apply them with a pure
``numpy.interp``, so ``transform`` carries no sklearn dependency (matching
BetaCalibrator's inference-light design).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


class IsotonicCalibrator:
    """Isotonic calibration: fit on (prob, label) pairs, transform at inference.

    After ``fit`` (or ``load``) the calibrator holds two parallel arrays
    ``x_thresholds`` / ``y_thresholds`` describing a non-decreasing piecewise-
    linear map; ``transform`` is ``clip(interp(p))``.
    """

    def __init__(self) -> None:
        # Identity until fitted/loaded.
        self.x_thresholds: list[float] = [0.0, 1.0]
        self.y_thresholds: list[float] = [0.0, 1.0]

    # -- Fitting ---------------------------------------------------------------

    def fit(self, probs: list[float], labels: list[int]) -> None:
        """Fit a monotonic map from model prob → empirical outcome frequency.

        Args:
            probs:  Model output probabilities (0-1).
            labels: Binary ground-truth labels (0 or 1).
        """
        if len(probs) != len(labels):
            raise ValueError("probs and labels must have the same length")
        if len(probs) == 0:
            raise ValueError("calibration set must not be empty")

        from sklearn.isotonic import IsotonicRegression

        ir = IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip")
        ir.fit(np.asarray(probs, dtype=np.float64), np.asarray(labels, dtype=np.float64))
        # X_thresholds_/y_thresholds_ are the minimal breakpoints of the fitted
        # step function; interp over them reproduces ir.predict exactly.
        xs = np.asarray(ir.X_thresholds_, dtype=np.float64)
        ys = np.asarray(ir.y_thresholds_, dtype=np.float64)
        if xs.size < 2:
            # Degenerate: a single unique input probability (or single-class
            # labels). sklearn's fitted map is the CONSTANT ys[0] (the empirical
            # event rate), NOT the identity — mapping to identity would throw
            # away the one thing we learned (the base rate at that prob) and
            # leave the model miscalibrated. Reproduce the constant.
            const = float(ys[0]) if ys.size else 0.5
            logger.warning(
                "isotonic fit collapsed to a single breakpoint; using constant %.4f", const
            )
            self.x_thresholds, self.y_thresholds = [0.0, 1.0], [const, const]
            return
        self.x_thresholds = [float(v) for v in xs]
        self.y_thresholds = [float(v) for v in ys]

    # -- Transform -------------------------------------------------------------

    def transform(self, prob: float) -> float:
        """Apply isotonic calibration to a single probability (pure numpy)."""
        p = float(np.interp(prob, self.x_thresholds, self.y_thresholds))
        return max(0.0, min(1.0, p))

    def transform_many(self, probs: list[float]) -> list[float]:
        """Vectorised transform for a batch of probabilities."""
        out = np.interp(np.asarray(probs, dtype=np.float64), self.x_thresholds, self.y_thresholds)
        return [float(max(0.0, min(1.0, v))) for v in out]

    # -- Persistence -----------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {"x_thresholds": self.x_thresholds, "y_thresholds": self.y_thresholds}
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> IsotonicCalibrator:
        data = json.loads(path.read_text())
        cal = cls()
        cal.x_thresholds = [float(v) for v in data["x_thresholds"]]
        cal.y_thresholds = [float(v) for v in data["y_thresholds"]]
        return cal
