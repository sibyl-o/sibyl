"""Tests for SequenceNormalizer — per-feature z-score for DL sequence experts.

Pure-numpy (no torch), so this runs in every shard. The end-to-end "saturation
no longer pins the output" proof lives in test_mamba_model.py behind an
importorskip(torch).
"""

from __future__ import annotations

import numpy as np

from sibyl.learning.sequence_expert import SequenceNormalizer


def test_fit_reduces_over_all_but_feature_axis():
    # (N=4, L=3, F=2): feature 0 ~ scale 1000, feature 1 ~ scale 0.01.
    rng = np.random.default_rng(0)
    x = np.stack(
        [
            rng.normal(1000.0, 50.0, size=(4, 3)),
            rng.normal(0.01, 0.002, size=(4, 3)),
        ],
        axis=-1,
    )
    norm = SequenceNormalizer.fit(x)
    assert norm.mean.shape == (2,)
    assert norm.std.shape == (2,)
    assert abs(norm.mean[0] - 1000.0) < 80.0  # near the large-scale mean
    assert norm.mean[1] < 1.0  # near the tiny-scale mean


def test_transform_standardizes_to_unit_scale():
    rng = np.random.default_rng(1)
    x = np.stack(
        [rng.normal(5e4, 1e3, size=(200, 5)), rng.normal(1e-2, 2e-3, size=(200, 5))],
        axis=-1,
    )
    norm = SequenceNormalizer.fit(x)
    z = norm.transform(x)
    # Both features now ~unit std and ~zero mean — the whole point.
    assert abs(float(np.mean(z[..., 0]))) < 0.1
    assert abs(float(np.std(z[..., 0])) - 1.0) < 0.1
    assert abs(float(np.std(z[..., 1])) - 1.0) < 0.1


def test_constant_feature_gets_std_one_no_divide_by_zero():
    # Feature 1 is constant → std would be 0 → must clamp to 1 (no inf/nan).
    x = np.stack(
        [np.arange(30.0).reshape(10, 3), np.full((10, 3), 7.0)],
        axis=-1,
    )
    norm = SequenceNormalizer.fit(x)
    assert norm.std[1] == 1.0
    z = norm.transform(x)
    assert np.isfinite(z).all()
    # Constant feature centers to 0.
    assert np.allclose(z[..., 1], 0.0)


def test_nan_safe_fit():
    x = np.array([[[1.0, np.nan], [2.0, 10.0], [3.0, 20.0]]], dtype=np.float32)
    norm = SequenceNormalizer.fit(x)
    assert np.isfinite(norm.mean).all()
    assert np.isfinite(norm.std).all()


def test_to_from_dict_round_trip():
    x = np.random.default_rng(2).normal(100.0, 5.0, size=(50, 4, 6))
    norm = SequenceNormalizer.fit(x)
    restored = SequenceNormalizer.from_dict(norm.to_dict())
    assert restored is not None
    np.testing.assert_allclose(restored.mean, norm.mean, rtol=1e-6)
    np.testing.assert_allclose(restored.std, norm.std, rtol=1e-6)


def test_from_dict_none_and_empty():
    assert SequenceNormalizer.from_dict(None) is None
    assert SequenceNormalizer.from_dict({}) is None
    assert SequenceNormalizer.from_dict({"mean": [0.0]}) is None  # missing std
