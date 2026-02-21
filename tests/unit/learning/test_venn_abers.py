"""Tests for VennAbersCalibrator — conformal prediction intervals."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.learning.venn_abers import VennAbersCalibrator, _isotonic_regression


class TestPAVA:
    def test_already_monotone(self):
        result = _isotonic_regression([1.0, 2.0, 3.0, 4.0])
        assert result == [1.0, 2.0, 3.0, 4.0]

    def test_single_violation(self):
        result = _isotonic_regression([1.0, 3.0, 2.0, 4.0])
        assert len(result) == 4
        assert result[1] == result[2]  # merged
        assert result[1] == 2.5

    def test_all_same(self):
        result = _isotonic_regression([5.0, 5.0, 5.0])
        assert result == [5.0, 5.0, 5.0]

    def test_reverse_order(self):
        result = _isotonic_regression([4.0, 3.0, 2.0, 1.0])
        assert len(result) == 4
        mean = 2.5
        assert all(abs(v - mean) < 1e-10 for v in result)

    def test_empty_input(self):
        assert _isotonic_regression([]) == []

    def test_single_element(self):
        assert _isotonic_regression([42.0]) == [42.0]

    def test_non_decreasing_output(self):
        import random

        random.seed(42)
        data = [random.random() for _ in range(50)]
        result = _isotonic_regression(data)
        for i in range(len(result) - 1):
            assert result[i] <= result[i + 1] + 1e-12


class TestFit:
    def test_fit_stores_sorted_data(self):
        cal = VennAbersCalibrator()
        cal.fit([0.9, 0.1, 0.5], [1, 0, 1])
        assert cal._scores == [0.1, 0.5, 0.9]
        assert cal._labels == [0, 1, 1]

    def test_fit_rejects_length_mismatch(self):
        cal = VennAbersCalibrator()
        with pytest.raises(ValueError, match="same length"):
            cal.fit([0.1, 0.5], [0])

    def test_fit_rejects_empty(self):
        cal = VennAbersCalibrator()
        with pytest.raises(ValueError, match="must not be empty"):
            cal.fit([], [])

    def test_fit_marks_as_fitted(self):
        cal = VennAbersCalibrator()
        assert not cal._fitted
        cal.fit([0.5], [1])
        assert cal._fitted


class TestPredictInterval:
    def test_raises_before_fit(self):
        cal = VennAbersCalibrator()
        with pytest.raises(RuntimeError, match="must call fit"):
            cal.predict_interval(0.5)

    def test_interval_bounds_ordered(self):
        cal = VennAbersCalibrator()
        cal.fit([0.1, 0.3, 0.5, 0.7, 0.9], [0, 0, 1, 1, 1])
        lo, hi = cal.predict_interval(0.6)
        assert lo <= hi

    def test_interval_within_01(self):
        cal = VennAbersCalibrator()
        cal.fit([0.1, 0.3, 0.5, 0.7, 0.9], [0, 0, 1, 1, 1])
        lo, hi = cal.predict_interval(0.5)
        assert 0.0 <= lo <= 1.0
        assert 0.0 <= hi <= 1.0

    def test_high_score_maps_to_high_probability(self):
        cal = VennAbersCalibrator()
        scores = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]
        labels = [0, 0, 0, 0, 0, 1, 1, 1, 1]
        cal.fit(scores, labels)
        lo_high, hi_high = cal.predict_interval(0.85)
        lo_low, hi_low = cal.predict_interval(0.15)
        assert lo_high > lo_low  # high score → higher interval

    def test_perfect_calibration_tight_interval(self):
        cal = VennAbersCalibrator()
        # Large calibration set with clear threshold at 0.5
        scores = [i / 100 for i in range(1, 100)]
        labels = [1 if s >= 0.5 else 0 for s in scores]
        cal.fit(scores, labels)
        # Away from the decision boundary, the interval should be tight
        lo, hi = cal.predict_interval(0.8)
        assert hi - lo < 0.15


class TestPredictPoint:
    def test_point_is_midpoint(self):
        cal = VennAbersCalibrator()
        cal.fit([0.1, 0.3, 0.5, 0.7, 0.9], [0, 0, 1, 1, 1])
        lo, hi = cal.predict_interval(0.5)
        point = cal.predict_point(0.5)
        assert abs(point - (lo + hi) / 2) < 1e-10


class TestEdgeCases:
    def test_single_calibration_point(self):
        cal = VennAbersCalibrator()
        cal.fit([0.5], [1])
        lo, hi = cal.predict_interval(0.5)
        assert lo <= hi

    def test_all_same_label(self):
        cal = VennAbersCalibrator()
        cal.fit([0.1, 0.5, 0.9], [1, 1, 1])
        lo, hi = cal.predict_interval(0.5)
        assert lo <= hi

    def test_score_below_calibration_range(self):
        cal = VennAbersCalibrator()
        cal.fit([0.3, 0.5, 0.7], [0, 0, 1])
        lo, hi = cal.predict_interval(0.1)
        assert lo <= hi

    def test_score_above_calibration_range(self):
        cal = VennAbersCalibrator()
        cal.fit([0.3, 0.5, 0.7], [0, 0, 1])
        lo, hi = cal.predict_interval(0.95)
        assert lo <= hi


class TestCoverage:
    def test_empirical_coverage_guarantee(self):
        """Venn-ABERS should have valid coverage on well-separated data."""
        import random

        random.seed(123)
        # Generate calibration set
        n_cal = 200
        cal_scores = sorted([random.random() for _ in range(n_cal)])
        cal_labels = [1 if s > 0.5 + random.gauss(0, 0.1) else 0 for s in cal_scores]

        cal = VennAbersCalibrator()
        cal.fit(cal_scores, cal_labels)

        # Test on new data
        n_test = 100
        covered = 0
        for _ in range(n_test):
            s = random.random()
            true_label = 1 if s > 0.5 + random.gauss(0, 0.1) else 0
            lo, hi = cal.predict_interval(s)
            true_prob = float(true_label)
            if lo <= true_prob <= hi:
                covered += 1
        # Coverage should be reasonable (not testing exact guarantees
        # but ensuring the intervals are not degenerate)
        assert covered > n_test * 0.5


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        cal = VennAbersCalibrator()
        cal.fit([0.1, 0.3, 0.5, 0.7, 0.9], [0, 0, 1, 1, 1])

        save_path = tmp_path / "venn_abers.json"
        cal.save(save_path)
        loaded = VennAbersCalibrator.load(save_path)

        assert loaded._scores == cal._scores
        assert loaded._labels == cal._labels
        assert loaded._fitted

        # Predictions should be identical
        for s in [0.2, 0.5, 0.8]:
            orig_lo, orig_hi = cal.predict_interval(s)
            load_lo, load_hi = loaded.predict_interval(s)
            assert abs(orig_lo - load_lo) < 1e-10
            assert abs(orig_hi - load_hi) < 1e-10

    def test_save_produces_valid_json(self, tmp_path: Path):
        cal = VennAbersCalibrator()
        cal.fit([0.1, 0.5, 0.9], [0, 1, 1])
        save_path = tmp_path / "venn_abers.json"
        cal.save(save_path)
        data = json.loads(save_path.read_text())
        assert "scores" in data
        assert "labels" in data
        assert data["fitted"] is True
