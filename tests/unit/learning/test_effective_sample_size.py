"""Effective sample size from overlapping label spans (AFML Ch.4)."""

from __future__ import annotations

import numpy as np

from sibyl.learning.sample_weights import effective_sample_size


def test_non_overlapping_equals_n():
    start = np.array([0, 10, 20, 30, 40], dtype=np.int64)
    end = start + 5
    assert abs(effective_sample_size(start, end) - 5.0) < 1e-9


def test_fully_overlapping_collapses_to_one():
    start = np.zeros(10, dtype=np.int64)
    end = start + 100
    assert abs(effective_sample_size(start, end) - 1.0) < 1e-6


def test_partial_overlap_between_one_and_n():
    start = np.arange(0, 50, 5, dtype=np.int64)
    end = start + 50
    eff = effective_sample_size(start, end)
    assert 1.0 < eff < 10.0
