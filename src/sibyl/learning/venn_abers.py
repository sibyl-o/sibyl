"""Venn-ABERS conformal calibrator — prediction intervals with coverage guarantees.

Produces ``[p_lower, p_upper]`` intervals by fitting isotonic regression
(Pool Adjacent Violators) on a calibration set under two hypothetical
labellings of the test point.

No external dependencies — pure Python PAVA implementation.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def _isotonic_regression(y: list[float]) -> list[float]:
    """Pool Adjacent Violators Algorithm for isotonic (non-decreasing) regression.

    Given values ``y``, returns the isotonic regression solution that minimizes
    sum of squared errors subject to the constraint that the output is
    non-decreasing.

    Time complexity: O(n).
    """
    n = len(y)
    if n == 0:
        return []

    # Each block: [sum_of_values, count, start_index]
    blocks: list[list[float]] = []

    for val in y:
        blocks.append([val, 1.0, 0.0])
        # Merge with previous block if it violates monotonicity
        while len(blocks) >= 2:
            last = blocks[-1]
            prev = blocks[-2]
            if prev[0] / prev[1] <= last[0] / last[1]:
                break
            # Merge: combine sums and counts
            prev[0] += last[0]
            prev[1] += last[1]
            blocks.pop()

    # Expand blocks back to per-element values
    result = []
    for block in blocks:
        mean = block[0] / block[1]
        count = int(block[1])
        result.extend([mean] * count)

    return result


class VennAbersCalibrator:
    """Venn-ABERS: fit on calibration set, produce [p_lower, p_upper] intervals."""

    def __init__(self) -> None:
        self._scores: list[float] = []
        self._labels: list[int] = []
        self._fitted = False

    def fit(self, scores: list[float], labels: list[int]) -> None:
        """Fit on a calibration set of (score, label) pairs.

        Args:
            scores: Model output scores (predicted probabilities).
            labels: Binary labels (0 or 1).
        """
        if len(scores) != len(labels):
            raise ValueError("scores and labels must have the same length")
        if len(scores) == 0:
            raise ValueError("calibration set must not be empty")
        # Store sorted by score
        paired = sorted(zip(scores, labels), key=lambda x: x[0])
        self._scores = [p[0] for p in paired]
        self._labels = [p[1] for p in paired]
        self._fitted = True

    def predict_interval(self, score: float) -> tuple[float, float]:
        """Produce a [p_lower, p_upper] prediction interval.

        For a new score ``s``, hypothetically insert (s, 0) and (s, 1)
        into the calibration set, fit isotonic regression for each, and
        read off the calibrated probability at ``s``.
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_interval()")

        p0 = self._predict_with_hypothesis(score, 0)
        p1 = self._predict_with_hypothesis(score, 1)

        return (min(p0, p1), max(p0, p1))

    def predict_point(self, score: float) -> float:
        """Return the midpoint of the prediction interval."""
        lo, hi = self.predict_interval(score)
        return (lo + hi) / 2.0

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {
            "scores": self._scores,
            "labels": self._labels,
            "fitted": self._fitted,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> VennAbersCalibrator:
        data = json.loads(path.read_text())
        cal = cls()
        cal._scores = data["scores"]
        cal._labels = data["labels"]
        cal._fitted = data.get("fitted", True)
        return cal

    # -- Internal ---------------------------------------------------------

    def _predict_with_hypothesis(self, score: float, label: int) -> float:
        """Insert (score, label) into calibration set and fit isotonic regression."""
        import bisect

        idx = bisect.bisect_left(self._scores, score)

        # Build augmented labels list with the hypothetical insertion
        augmented = self._labels[:idx] + [label] + self._labels[idx:]

        # Fit isotonic regression
        iso = _isotonic_regression([float(v) for v in augmented])

        # Return the calibrated value at the inserted index
        return iso[idx]
