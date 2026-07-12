"""IsotonicCalibrator — the recalibration primitive for the v17 cohort.

Pins the two properties the recalibration build depends on: (1) it REDUCES
Brier on a miscalibrated-but-ranked stream, and (2) it PRESERVES the ranking
(isotonic is monotonic), so a positive rank-IC survives recalibration.
"""

from __future__ import annotations

import numpy as np

from sibyl.domains.crypto.diagnostics import signal_viability as sv
from sibyl.learning.isotonic_calibration import IsotonicCalibrator


def _ranked_but_miscalibrated(n: int = 400, base_rate: float = 0.3, seed: int = 0):
    """A predictor that ranks well but is crushed toward 0 (the v17 pathology)."""
    rng = np.random.default_rng(seed)
    # latent score decides the outcome; the served prob is a crushed function of it
    score = rng.random(n)
    y = (score > (1.0 - base_rate)).astype(int)
    probs = (0.15 * score).tolist()  # monotonic in score, but all in [0, 0.15]
    return probs, y.tolist()


def test_recalibration_reduces_brier_and_beats_baseline():
    probs, y = _ranked_but_miscalibrated()
    cal = IsotonicCalibrator()
    cal.fit(probs, y)
    recal = cal.transform_many(probs)
    assert sv.brier(recal, y) < sv.brier(probs, y)  # Brier improves
    # crushed raw probs are worse than a constant (neg skill); recal flips it >0
    assert sv.brier_skill(probs, y) < 0.0
    assert sv.brier_skill(recal, y) > 0.0


def test_recalibration_never_reverses_ranking():
    probs, y = _ranked_but_miscalibrated(seed=1)
    cal = IsotonicCalibrator()
    cal.fit(probs, y)
    recal = cal.transform_many(probs)
    # isotonic is a monotone non-decreasing transform of the raw prob: sorting by
    # raw prob must leave recal non-decreasing (no order reversals, ever).
    order = np.argsort(probs)
    r_sorted = np.asarray(recal)[order]
    assert all(r_sorted[i] <= r_sorted[i + 1] + 1e-9 for i in range(len(r_sorted) - 1))
    # and the rank signal vs outcomes is not destroyed (keeps its sign).
    assert sv.rank_ic(recal, y) > 0


def test_transform_is_monotone_and_bounded():
    probs, y = _ranked_but_miscalibrated(seed=2)
    cal = IsotonicCalibrator()
    cal.fit(probs, y)
    xs = [i / 100 for i in range(101)]
    ys = cal.transform_many(xs)
    assert all(0.0 <= v <= 1.0 for v in ys)
    assert all(ys[i] <= ys[i + 1] + 1e-9 for i in range(len(ys) - 1))  # non-decreasing


def test_save_load_roundtrip(tmp_path):
    probs, y = _ranked_but_miscalibrated(seed=3)
    cal = IsotonicCalibrator()
    cal.fit(probs, y)
    p = tmp_path / "iso.json"
    cal.save(p)
    loaded = IsotonicCalibrator.load(p)
    for x in [0.0, 0.05, 0.1, 0.5, 1.0]:
        assert abs(loaded.transform(x) - cal.transform(x)) < 1e-12


def test_empty_fit_raises():
    import pytest

    with pytest.raises(ValueError):
        IsotonicCalibrator().fit([], [])


def test_single_unique_prob_maps_to_base_rate_not_identity():
    # all inputs are the same prob; the calibrated value is the empirical base
    # rate at that prob (0.5), NOT the identity input (0.3).
    cal = IsotonicCalibrator()
    cal.fit([0.3, 0.3, 0.3, 0.3], [1, 0, 1, 0])
    assert abs(cal.transform(0.3) - 0.5) < 1e-6
    assert abs(cal.transform(0.9) - 0.5) < 1e-6  # constant everywhere


def test_single_class_labels_maps_to_that_class_not_identity():
    # all-zero labels => everything calibrates to ~0, not the identity input.
    cal = IsotonicCalibrator()
    cal.fit([0.1, 0.3, 0.5, 0.7], [0, 0, 0, 0])
    assert cal.transform(0.5) < 1e-6
